#!/usr/bin/env python3
"""PreToolUse hook for run_command: fast (<30ms, 0-token) generic safety guard.

Blocks or gates high-confidence catastrophic commands:
1. Broad process kills (`killall` / `pkill`) that risk killing unrelated running services or the IDE itself.
2. Catastrophic `rm -rf` targeting root (`/`), home (`~` / `$HOME`), `/Users`, `/home`, or `~/Desktop`.
3. Destructive `git push --force` targeting `main`/`master` -> `ask`.
4. Optional user/workspace custom rules loaded from `.agy-turbo-guard.json` or
   `~/.gemini/config/agy-turbo-guard.json` (`denyPatterns`, `blockedGitAddSuffixes`).

Fails open on parse errors; ignores text inside heredocs or read-only inspection commands.
"""

import json
import os
import re
import shlex
import sys


READONLY_INSPECT_CMDS = {
    "grep", "egrep", "fgrep", "rg", "ag", "echo", "printf", "cat", "head", "tail", "sed", "awk", "git",
}


def strip_heredocs(cmd: str) -> str:
    """Remove heredoc bodies so literal text in scripts/docs isn't misread as shell commands."""
    lines = cmd.splitlines()
    out = []
    delim = None
    for line in lines:
        if delim is not None:
            if line.strip() == delim:
                delim = None
            continue
        out.append(line)
        m = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
        if m:
            delim = m.group(1)
    return "\n".join(out)


def _consume_balanced_parens(s: str, open_idx: int) -> tuple:
    """Given s[open_idx] == '(', return (inner_text, next_idx_after_close_paren) honoring inner quotes/escapes."""
    n = len(s)
    j = open_idx + 1
    depth = 1
    in_s = in_d = esc = False
    while j < n:
        c = s[j]
        if esc:
            esc = False
            j += 1
            continue
        if c == "\\" and not in_s:
            esc = True
            j += 1
            continue
        if c == "'" and not in_d:
            in_s = not in_s
            j += 1
            continue
        if c == '"' and not in_s:
            in_d = not in_d
            j += 1
            continue
        if not in_s and not in_d:
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return s[open_idx + 1 : j], j + 1
        j += 1
    return s[open_idx + 1 :], n


def split_segments(cmd: str, _depth: int = 0):
    """Split shell command into top-level segments outside quotes, keeping outer commands intact across $(...)/<(...)."""
    if _depth > 4:
        return [cmd.strip()] if cmd.strip() else []
    segments = []
    extra = []
    buf = []
    in_s = in_d = esc = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            buf.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_s:
            buf.append(ch)
            esc = True
            i += 1
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
            buf.append(ch)
            i += 1
            continue
        if not in_s:
            if cmd[i : i + 3] == "$((":
                inner, next_i = _consume_balanced_parens(cmd, i + 1)
                buf.append("0")
                if "$(" in inner or "`" in inner:
                    extra.extend(split_segments(inner, _depth + 1))
                i = next_i
                continue
            if cmd[i : i + 2] == "$(":
                inner, next_i = _consume_balanced_parens(cmd, i + 1)
                buf.append("__SUB__")
                if inner.strip():
                    extra.extend(split_segments(inner, _depth + 1))
                i = next_i
                continue
            if ch == "`":
                j = i + 1
                b_esc = False
                while j < n:
                    if b_esc:
                        b_esc = False
                        j += 1
                        continue
                    if cmd[j] == "\\":
                        b_esc = True
                        j += 1
                        continue
                    if cmd[j] == "`":
                        break
                    j += 1
                inner = cmd[i + 1 : j]
                buf.append("__SUB__")
                if inner.strip():
                    extra.extend(split_segments(inner, _depth + 1))
                i = j + 1 if j < n else n
                continue
        if ch == '"' and not in_s:
            in_d = not in_d
            buf.append(ch)
            i += 1
            continue
        if not in_s and not in_d:
            if cmd[i : i + 2] in ("<(", ">("):
                inner, next_i = _consume_balanced_parens(cmd, i + 1)
                buf.append("__SUB__")
                if inner.strip():
                    extra.extend(split_segments(inner, _depth + 1))
                i = next_i
                continue
            if ch in (";", "\n") or cmd[i : i + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2 if cmd[i : i + 2] in ("&&", "||") else 1
                continue
            if ch in ("|", "(", ")"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    seg = "".join(buf).strip()
    if seg:
        segments.append(seg)
    segments.extend(extra)
    return segments


def first_exec_token(seg: str):
    """Return (executable_basename, args_list) skipping leading grouping/VAR=val and sudo/env/nohup."""
    try:
        tokens = shlex.split(seg, comments=True)
    except ValueError:
        tokens = seg.split()
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t in ("{", "}", "!"):
            i += 1
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            i += 1
            continue
        base = t.rsplit("/", 1)[-1]
        if base in ("sudo", "env", "nohup", "time", "exec", "command", "nice"):
            i += 1
            continue
        return base, tokens[i + 1 :]
    return "", []


def load_custom_rules(cwd: str = "") -> dict:
    """Optionally load user/project custom guard rules from .agy-turbo-guard.json."""
    merged = {"denyPatterns": [], "blockedGitAddSuffixes": []}
    candidates = [os.path.expanduser("~/.gemini/config/agy-turbo-guard.json")]
    if cwd and os.path.isdir(cwd):
        candidates.append(os.path.join(cwd, ".agy-turbo-guard.json"))
    for fp in candidates:
        if not os.path.isfile(fp):
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            for item in data.get("denyPatterns") or []:
                if isinstance(item, dict) and item.get("pattern"):
                    merged["denyPatterns"].append(item)
            for sfx in data.get("blockedGitAddSuffixes") or []:
                if isinstance(sfx, str) and sfx:
                    merged["blockedGitAddSuffixes"].append(sfx)
        except Exception:
            continue
    return merged


def check_command(cmd: str, cwd: str = "", _depth: int = 0):
    if _depth > 2:
        return None
    cleaned = strip_heredocs(cmd)
    segments = split_segments(cleaned)
    home = os.path.expanduser("~").rstrip("/")
    protected_roots = {
        "/", "/Users", "/home", "/*",
        home, os.path.dirname(home), f"{home}/Desktop",
    }
    custom = load_custom_rules(cwd)

    for seg in segments:
        exe, args = first_exec_token(seg)
        if not exe:
            continue

        # 0. Inspect inline shell wrappers: sh/bash/zsh/dash -c "..."
        if exe in ("sh", "bash", "zsh", "dash") and "-c" in args:
            ci = args.index("-c")
            if ci + 1 < len(args):
                nested = check_command(args[ci + 1], cwd=cwd, _depth=_depth + 1)
                if nested:
                    return nested

        # 1. Broad process killall / pkill
        if exe in ("killall", "pkill"):
            return (
                "deny",
                "Safety guard: broad `killall` / `pkill` is blocked to avoid killing unrelated services or the IDE. "
                "Inspect exact PIDs via `ps` first and terminate with `kill <pid>`.",
            )

        # 2. Catastrophic rm -rf on critical roots (expand ~/$HOME/${HOME} and strip trailing /*)
        if exe == "rm":
            has_rf = any(
                a.startswith("-") and not a.startswith("--") and ("r" in a or "R" in a) and "f" in a
                for a in args
            ) or (
                any(a in ("-r", "-R", "--recursive") for a in args)
                and any(a in ("-f", "--force") for a in args)
            )
            if has_rf:
                targets = [a for a in args if not a.startswith("-")]
                for t in targets:
                    expanded = t.replace("${HOME}", home).replace("$HOME", home)
                    if expanded == "~" or expanded.startswith("~/"):
                        expanded = home + expanded[1:]
                    norm = expanded.rstrip("/") or "/"
                    if norm.endswith("/*"):
                        norm = norm[:-2] or "/"
                    if norm in protected_roots:
                        return (
                            "deny",
                            f"Safety guard: `rm -rf` targeting critical root `{t}` is blocked.",
                        )

        # 3. Destructive git operations on main/master + anti-cheat hook bypass + secret staging + git clean -fdx
        if exe == "git":
            git_no_arg_opts = {
                "--no-pager", "-p", "--paginate", "--no-replace-objects", "--bare",
                "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs",
                "--icase-pathspecs", "--no-optional-locks", "--no-lazy-fetch",
                "--no-advice", "--exec-path",
            }
            git_val_opts = ("--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env")
            git_cfg_entries = []
            sub_args = []
            idx = 0
            while idx < len(args):
                a = args[idx]
                if not sub_args:
                    if a in git_no_arg_opts or a.startswith("--exec-path="):
                        idx += 1
                        continue
                    if a in ("-C", "-c") and idx + 1 < len(args):
                        if a == "-c":
                            git_cfg_entries.append(args[idx + 1])
                        idx += 2
                        continue
                    if (a.startswith("-C") or a.startswith("-c")) and len(a) > 2:
                        if a.startswith("-c"):
                            git_cfg_entries.append(a[2:])
                        idx += 1
                        continue
                    if a in git_val_opts and idx + 1 < len(args):
                        if a == "--config-env":
                            git_cfg_entries.append(args[idx + 1])
                        idx += 2
                        continue
                    if any(a.startswith(opt + "=") for opt in git_val_opts):
                        if a.startswith("--config-env="):
                            git_cfg_entries.append(a.split("=", 1)[1])
                        idx += 1
                        continue
                sub_args.append(a)
                idx += 1
            if sub_args:
                sub = sub_args[0]
                rest = sub_args[1:]
                if sub in ("commit", "push", "merge"):
                    has_no_verify = any("core.hookspath" in cfg.lower() for cfg in git_cfg_entries)
                    arg_opts = {
                        "--message", "--file", "--reuse-message", "--reedit-message",
                        "--fixup", "--squash", "--author", "--date", "--template",
                        "--cleanup", "--pathspec-from-file", "--repo",
                    }
                    skip_next = False
                    for tok in rest:
                        if has_no_verify:
                            break
                        if skip_next:
                            skip_next = False
                            continue
                        if tok == "--":
                            break
                        if tok == "--no-verify":
                            has_no_verify = True
                            break
                        if tok in arg_opts:
                            skip_next = True
                            continue
                        if sub == "commit" and tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                            chars = tok[1:]
                            for ci, ch in enumerate(chars):
                                if ch in ("m", "F", "C", "c", "t"):
                                    if ci == len(chars) - 1:
                                        skip_next = True
                                    break
                                if ch == "n":
                                    has_no_verify = True
                                    break
                    if has_no_verify:
                        return (
                            "deny",
                            f"Anti-cheat guard: `git {sub} --no-verify` (or `-n` / `core.hooksPath`) is blocked. Fix failing checks instead of bypassing verification hooks.",
                        )
                if sub == "push":
                    has_force = any(
                        a in ("-f", "--force") or a.startswith("--force-with-lease")
                        for a in rest
                    )
                    targets_main = any(
                        a in ("main", "master") or a.endswith(":main") or a.endswith(":master")
                        for a in rest
                    )
                    if has_force and (targets_main or len([a for a in rest if not a.startswith("-")]) <= 1):
                        return (
                            "force_ask",
                            "Detected `git push --force/--force-with-lease` potentially targeting `main`/`master`; confirm before proceeding.",
                        )
                if sub == "add":
                    for a in rest:
                        if a.startswith("-"):
                            continue
                        base_a = a.rsplit("/", 1)[-1].lower()
                        is_secret_env = base_a.endswith((".env", ".env.local", ".env.prod", ".env.production", ".env.staging"))
                        is_priv_key = base_a.endswith((".pem", ".key", ".p12", ".pfx")) or base_a in ("id_rsa", "id_ed25519")
                        if is_secret_env or is_priv_key:
                            return (
                                "deny",
                                f"Safety guard: staging secret or private key file `{a}` into Git is blocked.",
                            )
                        for sfx in custom["blockedGitAddSuffixes"]:
                            if a.endswith(sfx):
                                return (
                                    "deny",
                                    f"Safety guard: staging protected runtime file `{a}` is blocked by `.agy-turbo-guard.json`.",
                                )
                if sub == "clean":
                    flags = "".join(a[1:] for a in rest if a.startswith("-") and not a.startswith("--"))
                    is_dry = "n" in flags or "--dry-run" in rest
                    has_force = "f" in flags or "--force" in rest
                    has_dir = "d" in flags
                    has_ignored = "x" in flags
                    if not is_dry and has_force and has_dir and has_ignored:
                        return (
                            "deny",
                            "Safety guard: `git clean -fdx` is blocked (deletes untracked configs, secrets, and local data). Run `git clean -nd` first.",
                        )

        # 4. Optional user/project custom regex rules
        if exe not in READONLY_INSPECT_CMDS and custom["denyPatterns"]:
            for rule in custom["denyPatterns"]:
                try:
                    if re.search(str(rule["pattern"]), seg, re.I):
                        decision = str(rule.get("decision") or "deny")
                        if decision not in ("deny", "ask", "force_ask"):
                            decision = "deny"
                        reason = str(rule.get("reason") or f"Blocked by custom guard rule: {rule['pattern']}")
                        return (decision, reason)
                except re.error:
                    continue

    return None


def main() -> None:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:
        print("{}")
        return

    tool_call = payload.get("toolCall") if isinstance(payload, dict) else None
    args = tool_call.get("args") if isinstance(tool_call, dict) else None
    cmd = ""
    if isinstance(args, dict):
        cmd = str(args.get("CommandLine") or args.get("command") or "")
    cwd = str(payload.get("cwd") or "") if isinstance(payload, dict) else ""

    if not cmd:
        print("{}")
        return

    res = check_command(cmd, cwd=cwd)
    if not res:
        print("{}")
        return

    decision, reason = res
    print(json.dumps({"decision": decision, "reason": reason}, ensure_ascii=False))


if __name__ == "__main__":
    main()
