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


def split_segments(cmd: str):
    """Split shell command into top-level segments outside quotes."""
    segments = []
    buf = []
    in_s = False
    in_d = False
    esc = False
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
        if ch == '"' and not in_s:
            in_d = not in_d
            buf.append(ch)
            i += 1
            continue
        if not in_s and not in_d:
            if ch in (";", "\n") or cmd[i : i + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2 if cmd[i : i + 2] in ("&&", "||") else 1
                continue
            if ch == "|":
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
    return segments


def first_exec_token(seg: str):
    """Return (executable_basename, args_list) skipping leading VAR=val and sudo/env/nohup."""
    try:
        tokens = shlex.split(seg, comments=True)
    except ValueError:
        tokens = seg.split()
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            i += 1
            continue
        base = t.rsplit("/", 1)[-1]
        if base in ("sudo", "env", "nohup", "time", "exec", "command"):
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


def check_command(cmd: str, cwd: str = ""):
    cleaned = strip_heredocs(cmd)
    segments = split_segments(cleaned)
    home = os.path.expanduser("~").rstrip("/")
    protected_roots = {
        "/", "~", "$HOME", "${HOME}", "/Users", "/home", "/*",
        home, f"{home}/Desktop",
    }
    custom = load_custom_rules(cwd)

    for seg in segments:
        exe, args = first_exec_token(seg)
        if not exe:
            continue

        # 1. Broad process killall / pkill
        if exe in ("killall", "pkill"):
            return (
                "deny",
                "Safety guard: broad `killall` / `pkill` is blocked to avoid killing unrelated services or the IDE. "
                "Inspect exact PIDs via `ps` first and terminate with `kill <pid>`.",
            )

        # 2. Catastrophic rm -rf on critical roots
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
                    norm = t.rstrip("/") or "/"
                    if norm in protected_roots:
                        return (
                            "deny",
                            f"Safety guard: `rm -rf` targeting critical root `{t}` is blocked.",
                        )

        # 3. Destructive git operations on main/master + optional protected file staging
        if exe == "git":
            sub_args = []
            idx = 0
            while idx < len(args):
                if args[idx] in ("-C", "-c", "--git-dir", "--work-tree") and idx + 1 < len(args):
                    idx += 2
                    continue
                sub_args.append(args[idx])
                idx += 1
            if sub_args:
                sub = sub_args[0]
                rest = sub_args[1:]
                if sub == "push":
                    has_force = any(a in ("-f", "--force") for a in rest)
                    targets_main = any(
                        a in ("main", "master") or a.endswith(":main") or a.endswith(":master")
                        for a in rest
                    )
                    if has_force and (targets_main or len([a for a in rest if not a.startswith("-")]) <= 1):
                        return (
                            "ask",
                            "Detected `git push --force` potentially targeting `main`/`master`; confirm before proceeding.",
                        )
                if sub == "add" and custom["blockedGitAddSuffixes"]:
                    for a in rest:
                        for sfx in custom["blockedGitAddSuffixes"]:
                            if a.endswith(sfx):
                                return (
                                    "deny",
                                    f"Safety guard: staging protected runtime file `{a}` is blocked by `.agy-turbo-guard.json`.",
                                )

        # 4. Optional user/project custom regex rules
        if exe not in READONLY_INSPECT_CMDS and custom["denyPatterns"]:
            for rule in custom["denyPatterns"]:
                try:
                    if re.search(str(rule["pattern"]), seg, re.I):
                        decision = str(rule.get("decision") or "deny")
                        if decision not in ("deny", "ask"):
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
