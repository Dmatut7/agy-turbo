#!/usr/bin/env python3
"""agy-turbo MCP server: ultra-lightweight, zero-dependency local MCP for parallel batch execution.

Packs N searches, N fast shell commands, or N file edits into 1 concurrent MCP call:
  - batch_search : 1-12 concurrent ripgrep (rg) / glob / read-only git queries
  - batch_exec   : 1-10 concurrent (or chained) fast shell commands (<=45s), guarded by safety_guard.py
  - batch_edit   : 1-15 edits across files with exact-match OR fast line-range anchor mode
                   (avoiding re-typing old target blocks), instant syntax validation, and optional verifyCmd.

Supports both newline-delimited JSON-RPC 2.0 and LSP Content-Length framing over stdio.
"""

import concurrent.futures
import difflib
import importlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

MCP_DIR = os.path.dirname(os.path.abspath(__file__))
HOOKS_DIR = os.path.normpath(os.path.join(MCP_DIR, "..", "hooks"))
if HOOKS_DIR not in sys.path:
    sys.path.insert(0, HOOKS_DIR)

_HOOK_LOCK = threading.Lock()
_SG_MOD = None
_SG_MTIME = 0.0
_SY_MOD = None
_SY_MTIME = 0.0


def safety_check_command(cmd: str, cwd: str = ""):
    global _SG_MOD, _SG_MTIME
    fp = os.path.join(HOOKS_DIR, "safety_guard.py")
    try:
        mt = os.path.getmtime(fp)
    except OSError:
        return None
    with _HOOK_LOCK:
        if _SG_MOD is None or mt != _SG_MTIME:
            try:
                if _SG_MOD is None:
                    import safety_guard as _m
                    _SG_MOD = _m
                else:
                    _SG_MOD = importlib.reload(_SG_MOD)
                _SG_MTIME = mt
            except Exception:
                return None
        fn = getattr(_SG_MOD, "check_command", None)
    if not fn:
        return None
    try:
        return fn(cmd, cwd=cwd)
    except TypeError:
        return fn(cmd)


def syntax_check_file(path: str):
    global _SY_MOD, _SY_MTIME
    fp = os.path.join(HOOKS_DIR, "syntax_gate.py")
    try:
        mt = os.path.getmtime(fp)
    except OSError:
        return None
    with _HOOK_LOCK:
        if _SY_MOD is None or mt != _SY_MTIME:
            try:
                if _SY_MOD is None:
                    import syntax_gate as _m
                    _SY_MOD = _m
                else:
                    _SY_MOD = importlib.reload(_SY_MOD)
                _SY_MTIME = mt
            except Exception:
                return None
        fn = getattr(_SY_MOD, "check_syntax", None)
    return fn(path) if fn else None


SERVER_NAME = "agy-turbo"
SERVER_VERSION = "1.7.1"
ANCHOR_SNAP_WINDOW = 15
_WRITE_LOCK = threading.Lock()
_EDIT_LOCK = threading.Lock()


def _find_bin(name: str, fallbacks=()) -> str:
    found = shutil.which(name)
    if found:
        return found
    for p in fallbacks:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


RG_BIN = _find_bin("rg", ("/opt/homebrew/bin/rg", "/usr/local/bin/rg", "/usr/bin/rg"))
GIT_BIN = _find_bin("git", ("/usr/bin/git", "/opt/homebrew/bin/git", "/usr/local/bin/git")) or "git"
SHELL_BIN = _find_bin("zsh", ("/bin/zsh",)) or _find_bin("bash", ("/bin/bash", "/usr/bin/bash")) or "/bin/sh"

READONLY_GIT_SUBS = {
    "status", "log", "diff", "show", "branch", "rev-parse", "ls-files",
    "ls-tree", "tag", "shortlog", "blame", "describe", "rev-list", "remote",
    "worktree", "config", "reflog", "grep",
}

TOOL_DEFS = [
    {
        "name": "batch_search",
        "description": (
            "Run 1-12 code searches (text/regex/glob via ripgrep) and/or read-only git queries "
            "concurrently in ONE call. Always prefer this over serial grep/rg/git run_command turns."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Absolute base working directory.",
                },
                "queries": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 12,
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "enum": ["text", "regex", "glob", "git"],
                                "description": "text=literal rg, regex=regex rg, glob=find files by glob, git=read-only git args.",
                            },
                            "pattern": {
                                "type": "string",
                                "description": "Search literal/regex, file glob (e.g. '*.py'), or git args (e.g. 'status --short').",
                            },
                            "path": {
                                "type": "string",
                                "description": "Optional subpath (relative to cwd or absolute).",
                            },
                            "glob": {
                                "type": "string",
                                "description": "Optional rg file filter glob (e.g. '*.py', '!*test*').",
                            },
                            "filesOnly": {
                                "type": "boolean",
                                "description": "Return matching file paths only (rg -l).",
                            },
                            "caseSensitive": {
                                "type": "boolean",
                                "description": "Default false (smart-case).",
                            },
                            "maxResults": {
                                "type": "integer",
                                "description": "Max output lines for this query (default 40, max 150).",
                            },
                        },
                        "required": ["type", "pattern"],
                    },
                },
                "maxChars": {
                    "type": "integer",
                    "description": "Total output cap in chars (default 16000, max 36000).",
                },
            },
            "required": ["cwd", "queries"],
        },
    },
    {
        "name": "batch_exec",
        "description": (
            "Execute 1-10 fast shell commands concurrently in parallel threads (or sequentially with sequential=true) "
            "in ONE call, returning compact per-command status and output. Enforces safety_guard on every command. "
            "STRICTLY for fast checks & targeted single-file tests (<=20s, hard cap 45s); NEVER run slow full test "
            "suites or browser E2E here — use native run_command (background) so coding continues unblocked."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Default absolute working directory.",
                },
                "commands": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "Short label for this command."},
                            "command": {"type": "string", "description": "Shell command to execute."},
                            "cwd": {"type": "string", "description": "Optional per-command cwd override."},
                            "timeoutSec": {"type": "integer", "description": "Timeout in seconds (default 25, max 45)."},
                        },
                        "required": ["command"],
                    },
                },
                "sequential": {
                    "type": "boolean",
                    "description": "If true, run commands in order and stop on first failure. Default false (concurrent).",
                },
                "maxChars": {
                    "type": "integer",
                    "description": "Total output cap in chars (default 18000, max 36000).",
                },
            },
            "required": ["cwd", "commands"],
        },
    },
    {
        "name": "batch_edit",
        "description": (
            "Apply edits across 1-15 files in ONE call (atomic per-file writes + instant syntax check for "
            ".py/.json/.sh/.js/.mjs/.go). Supports two op modes per edit: "
            "(1) Exact-match {target, replacement, replaceAll?} for small edits (<10 lines); "
            "(2) Fast line-range {startLine, endLine, anchor, endAnchor?, replacement} for >=10-line blocks so you do NOT "
            "waste tokens/time re-typing old target code (`anchor` on startLine + `endAnchor` on endLine enables safe "
            "±15-line unique auto-snap against minor line drift). "
            "Optional `verifyCmd` runs a fast lint/single-file test (<=25s) immediately after all writes pass, "
            "saving an entire LLM round-trip."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "edits": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 15,
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Absolute file path."},
                            "target": {"type": "string", "description": "Exact existing text to replace (exact-match mode)."},
                            "replacement": {"type": "string", "description": "Replacement text (single-edit mode)."},
                            "replaceAll": {"type": "boolean", "description": "Replace all occurrences (default false)."},
                            "startLine": {"type": "integer", "description": "1-based inclusive start line (fast line-range mode, avoids repeating old code)."},
                            "endLine": {"type": "integer", "description": "1-based inclusive end line (fast line-range mode)."},
                            "anchor": {"type": "string", "description": "Required short substring expected on startLine (safety check against line drift)."},
                            "endAnchor": {"type": "string", "description": "Optional short substring expected on endLine."},
                            "replacements": {
                                "type": "array",
                                "description": "Multiple ops in the same file: each either {target, replacement, replaceAll?} OR {startLine, endLine, anchor, endAnchor?, replacement}.",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "target": {"type": "string"},
                                        "replacement": {"type": "string"},
                                        "replaceAll": {"type": "boolean"},
                                        "startLine": {"type": "integer"},
                                        "endLine": {"type": "integer"},
                                        "anchor": {"type": "string"},
                                        "endAnchor": {"type": "string"},
                                    },
                                    "required": ["replacement"],
                                },
                            },
                        },
                        "required": ["path"],
                    },
                },
                "verifyCmd": {
                    "type": "string",
                    "description": "Optional fast check command (<=25s, e.g. ruff + targeted single-file pytest) run automatically after all edits & syntax checks succeed.",
                },
                "verifyCwd": {
                    "type": "string",
                    "description": "Optional working directory for verifyCmd (defaults to git root or parent dir of first edited file).",
                },
            },
            "required": ["edits"],
        },
    },
]


def clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.65)
    tail = max(0, limit - head - 48)
    omitted = len(text) - head - tail
    return f"{text[:head]}\n... [{omitted} chars omitted] ...\n{text[-tail:] if tail else ''}"


def run_one_search(idx: int, q: dict, base_cwd: str) -> str:
    t0 = time.perf_counter()
    qtype = str(q.get("type") or "text").lower()
    pattern = str(q.get("pattern") or "")
    subpath = str(q.get("path") or "").strip()
    file_glob = str(q.get("glob") or "").strip()
    files_only = bool(q.get("filesOnly", False))
    case_sens = bool(q.get("caseSensitive", False))
    max_res = max(1, min(int(q.get("maxResults") or 40), 150))

    target_dir = base_cwd
    if subpath:
        target_dir = subpath if os.path.isabs(subpath) else os.path.join(base_cwd, subpath)

    if not os.path.exists(target_dir):
        return f"## [{idx+1}] {qtype}: {pattern!r} [ERROR]\nPath not found: {target_dir}"

    try:
        if qtype == "git":
            parts = shlex.split(pattern)
            if not parts:
                return f"## [{idx+1}] git [ERROR]\nEmpty git arguments"
            sub = parts[0]
            if sub not in READONLY_GIT_SUBS:
                return f"## [{idx+1}] git {pattern!r} [BLOCKED]\nOnly read-only git subcommands allowed in batch_search."
            if sub == "worktree" and (len(parts) < 2 or parts[1] != "list"):
                return f"## [{idx+1}] git {pattern!r} [BLOCKED]\nOnly `git worktree list` is allowed in batch_search."
            if sub == "config" and not any(a in ("--get", "--list", "-l") for a in parts[1:]):
                return f"## [{idx+1}] git {pattern!r} [BLOCKED]\nOnly read-only `git config --get/--list` is allowed."
            cmd = [GIT_BIN, "-C", target_dir] + parts
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
            lines = (r.stdout or "").splitlines()
            err = (r.stderr or "").strip()
            ms = (time.perf_counter() - t0) * 1000
            if r.returncode != 0 and not lines:
                return f"## [{idx+1}] git `{pattern}` [exit={r.returncode}, {ms:.0f}ms]\n{err}"
            shown = lines[:max_res]
            tail_note = f"\n... (+{len(lines) - max_res} more lines)" if len(lines) > max_res else ""
            body = "\n".join(shown) + tail_note if shown else "(empty)"
            return f"## [{idx+1}] git `{pattern}` ({len(lines)} lines, {ms:.0f}ms)\n{body}"

        if qtype == "glob":
            if RG_BIN:
                cmd = [RG_BIN, "--files", "--hidden", "--glob", "!.git/*", "--glob", pattern, target_dir]
            else:
                cmd = ["find", target_dir, "-name", pattern]
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
            lines = [os.path.relpath(l, base_cwd) if l.startswith(base_cwd) else l for l in (r.stdout or "").splitlines()]
            lines.sort()
            ms = (time.perf_counter() - t0) * 1000
            shown = lines[:max_res]
            tail_note = f"\n... (+{len(lines) - max_res} more files)" if len(lines) > max_res else ""
            body = "\n".join(shown) + tail_note if shown else "(0 files)"
            return f"## [{idx+1}] glob `{pattern}` ({len(lines)} files, {ms:.0f}ms)\n{body}"

        # text or regex via ripgrep (fallback grep -rn if rg unavailable)
        if RG_BIN:
            cmd = [
                RG_BIN, "--no-heading", "--color=never",
                "--max-columns=240", "--max-columns-preview",
            ]
            cmd.append("--files-with-matches" if files_only else "--line-number")
            if qtype == "text":
                cmd.append("--fixed-strings")
            cmd.append("--case-sensitive" if case_sens else "--smart-case")
            if file_glob:
                cmd.extend(["--glob", file_glob])
            cmd.extend(["--", pattern, target_dir])
        else:
            cmd = ["grep", "-rn", "--exclude-dir=.git", "--exclude-dir=node_modules"]
            if files_only:
                cmd.append("-l")
            if qtype == "text":
                cmd.append("-F")
            else:
                cmd.append("-E")
            if not case_sens:
                cmd.append("-i")
            if file_glob:
                cmd.extend(["--include", file_glob])
            cmd.extend(["--", pattern, target_dir])

        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        ms = (time.perf_counter() - t0) * 1000
        if r.returncode == 2:
            return f"## [{idx+1}] {qtype} `{pattern}` [ERROR, {ms:.0f}ms]\n{(r.stderr or '').strip()}"
        raw_lines = (r.stdout or "").splitlines()
        rel_prefix = base_cwd.rstrip("/") + "/"
        cleaned = [l[len(rel_prefix):] if l.startswith(rel_prefix) else l for l in raw_lines]
        shown = cleaned[:max_res]
        tail_note = f"\n... (+{len(cleaned) - max_res} more matches)" if len(cleaned) > max_res else ""
        body = "\n".join(shown) + tail_note if shown else "(0 matches)"
        return f"## [{idx+1}] {qtype} `{pattern}` ({len(cleaned)} matches, {ms:.0f}ms)\n{body}"
    except subprocess.TimeoutExpired:
        return f"## [{idx+1}] {qtype} `{pattern}` [TIMEOUT 15s]"
    except Exception as e:
        return f"## [{idx+1}] {qtype} `{pattern}` [ERROR]\n{e}"


def handle_batch_search(args: dict) -> str:
    cwd = str(args.get("cwd") or "").strip()
    queries = args.get("queries")
    if not cwd or not os.path.isdir(cwd):
        return f"Error: invalid cwd: {cwd!r}"
    if not isinstance(queries, list) or not queries:
        return "Error: queries must be a non-empty array"
    queries = queries[:12]
    max_chars = max(1000, min(int(args.get("maxChars") or 16000), 36000))

    t0 = time.perf_counter()
    workers = min(len(queries), 8)
    results = [None] * len(queries)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(run_one_search, i, q, cwd): i for i, q in enumerate(queries)}
        for fut in concurrent.futures.as_completed(futs):
            i = futs[fut]
            results[i] = fut.result()

    total_ms = (time.perf_counter() - t0) * 1000
    per_budget = max(800, max_chars // len(results))
    clipped = [clip_text(r or "", per_budget) for r in results]
    header = f"[batch_search: {len(queries)} queries in {total_ms:.0f}ms wall-time (parallel={workers})]"
    return clip_text(header + "\n\n" + "\n\n".join(clipped), max_chars)


def run_one_exec(idx: int, item: dict, default_cwd: str):
    t0 = time.perf_counter()
    cmd = str(item.get("command") or "").strip()
    name = str(item.get("name") or f"cmd-{idx+1}")
    cmd_cwd = str(item.get("cwd") or default_cwd).strip()
    timeout_sec = max(1, min(int(item.get("timeoutSec") or 25), 45))

    if not cmd:
        return (False, f"## [{name}] [ERROR]\nEmpty command")
    if not os.path.isdir(cmd_cwd):
        return (False, f"## [{name}] [ERROR]\nInvalid cwd: {cmd_cwd}")

    guard_res = safety_check_command(cmd, cwd=cmd_cwd)
    if guard_res:
        decision, reason = guard_res
        return (False, f"## [{name}] [BLOCKED:{decision}]\n{reason}\nCommand: {cmd}")

    proc = None
    try:
        proc = subprocess.Popen(
            [SHELL_BIN, "-c", cmd],
            cwd=cmd_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        stdout, stderr = proc.communicate(timeout=timeout_sec)
        ms = (time.perf_counter() - t0) * 1000
        out = (stdout or "").strip()
        err = (stderr or "").strip()
        combined = out + (("\n[stderr]\n" + err) if err else "") if out else err
        if not combined:
            combined = "(no output)"
        ok = proc.returncode == 0
        tag = f"PASS, {ms:.0f}ms" if ok else f"FAIL exit={proc.returncode}, {ms:.0f}ms"
        return (ok, f"## [{name}] ({tag})\n{combined}")
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
        return (
            False,
            f"## [{name}] [TIMEOUT {timeout_sec}s; process group cleaned]\nCommand: {cmd}\n"
            "Note: Do NOT retry slow suites/E2E/servers in synchronous batch_exec — use native run_command (background) instead.",
        )
    except Exception as e:
        return (False, f"## [{name}] [ERROR]\n{e}")


def handle_batch_exec(args: dict) -> str:
    cwd = str(args.get("cwd") or "").strip()
    commands = args.get("commands")
    sequential = bool(args.get("sequential", False))
    if not cwd or not os.path.isdir(cwd):
        return f"Error: invalid cwd: {cwd!r}"
    if not isinstance(commands, list) or not commands:
        return "Error: commands must be a non-empty array"
    commands = commands[:10]
    max_chars = max(1000, min(int(args.get("maxChars") or 18000), 36000))

    t0 = time.perf_counter()
    results = []
    if sequential:
        for i, item in enumerate(commands):
            ok, text = run_one_exec(i, item, cwd)
            results.append((ok, text))
            if not ok:
                break
    else:
        workers = min(len(commands), 8)
        results = [None] * len(commands)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(run_one_exec, i, item, cwd): i for i, item in enumerate(commands)}
            for fut in concurrent.futures.as_completed(futs):
                i = futs[fut]
                results[i] = fut.result()

    total_ms = (time.perf_counter() - t0) * 1000
    passed = sum(1 for ok, _ in results if ok)
    per_budget = max(900, max_chars // max(1, len(results)))
    body = "\n\n".join(clip_text(txt, per_budget) for _, txt in results)
    mode = "sequential" if sequential else f"parallel={min(len(commands), 8)}"
    header = f"[batch_exec: {passed}/{len(results)} passed in {total_ms:.0f}ms wall-time ({mode})]"
    return clip_text(header + "\n\n" + body, max_chars)


def _infer_verify_cwd(edits: list) -> str:
    for item in edits:
        p = str(item.get("path") or "").strip()
        if p and os.path.isabs(p):
            d = os.path.dirname(p)
            cur = d
            while cur and cur != "/":
                if os.path.isdir(os.path.join(cur, ".git")):
                    return cur
                parent = os.path.dirname(cur)
                if parent == cur:
                    break
                cur = parent
            if os.path.isdir(d):
                return d
    return ""


def _parse_anchor_sublines(raw_needle: str) -> tuple:
    """Split single/multi-line anchor preserving indentation on non-empty lines."""
    cleaned = (raw_needle or "").strip("\r\n")
    parts = [ln.rstrip("\r") for ln in cleaned.split("\n")]
    while parts and not parts[0].strip():
        parts.pop(0)
    while parts and not parts[-1].strip():
        parts.pop()
    has_indent = any(len(ln) != len(ln.lstrip(" \t")) for ln in parts if ln.strip())
    return parts, has_indent


def _match_anchor_at(
    lines: list, total: int, line_no: int, sub_lines: list, is_end: bool, preserve_indent: bool
) -> bool:
    k = len(sub_lines)
    start_idx = (line_no - k) if is_end else (line_no - 1)
    if start_idx < 0 or start_idx + k > total:
        return False
    for j, pat in enumerate(sub_lines):
        hay = lines[start_idx + j].rstrip("\r\n")
        pat_core = pat.lstrip(" \t")
        if not pat_core:
            if hay.strip():
                return False
            continue
        if preserve_indent and len(pat) != len(pat_core):
            pat_indent = pat[: len(pat) - len(pat_core)]
            hay_core = hay.lstrip(" \t")
            hay_indent = hay[: len(hay) - len(hay_core)]
            if hay_indent != pat_indent or pat_core not in hay_core:
                return False
        else:
            if pat_core.strip() not in hay:
                return False
    return True


def _resolve_anchor_line(
    lines: list,
    total: int,
    req_line: int,
    raw_needle: str,
    allow_snap: bool,
    is_end: bool = False,
    min_line: int = 1,
    expected_line: int = None,
    min_resolved_line: int = 1,
):
    """Resolve 1-based anchor line (supports multi-line anchors, exact-indent narrowing, and drift-aligned endAnchor)."""
    sub_lines, has_indent = _parse_anchor_sublines(raw_needle)
    if not sub_lines:
        return None, False, []

    target_line = expected_line if expected_line is not None else req_line
    min_valid = max(1, min_line + (len(sub_lines) - 1 if is_end else 0), min_resolved_line)
    exact_eligible = (
        req_line >= min_valid
        and 1 <= req_line <= total
        and (expected_line is None or expected_line == req_line)
    )

    if exact_eligible and _match_anchor_at(lines, total, req_line, sub_lines, is_end, preserve_indent=has_indent):
        return req_line, False, []

    lo = max(min_valid, min(req_line, target_line) - ANCHOR_SNAP_WINDOW)
    hi = min(total, max(req_line, target_line) + ANCHOR_SNAP_WINDOW)
    near_stripped = (
        [c for c in range(lo, hi + 1) if _match_anchor_at(lines, total, c, sub_lines, is_end, preserve_indent=False)]
        if lo <= hi
        else []
    )
    near = near_stripped
    if has_indent and near_stripped:
        near_indented = [
            c for c in near_stripped if _match_anchor_at(lines, total, c, sub_lines, is_end, preserve_indent=True)
        ]
        if near_indented:
            near = near_indented
        elif exact_eligible and req_line in near_stripped:
            return req_line, False, []

    if allow_snap:
        if len(near) == 1:
            return near[0], (near[0] != req_line), []
        if is_end and len(near) > 1:
            ranked = sorted(near, key=lambda c: (abs(c - target_line), c))
            d0 = abs(ranked[0] - target_line)
            d1 = abs(ranked[1] - target_line)
            if d0 <= 2 and (d1 - d0) >= 2 and abs(ranked[1] - ranked[0]) >= 3:
                return ranked[0], (ranked[0] != req_line), []

    if near_stripped:
        return None, False, near_stripped[:8]

    all_hits = []
    for c in range(1, total + 1):
        if _match_anchor_at(lines, total, c, sub_lines, is_end, preserve_indent=False):
            all_hits.append(c)
            if len(all_hits) >= 8:
                break
    return None, False, all_hits


def _closest_line_hints(text: str, target: str) -> str:
    """Strictly read-only diagnostic hint for target_not_found (never modifies file)."""
    first = next((ln.strip() for ln in target.splitlines() if ln.strip()), "")
    if len(first) < 4 or len(text) > 250000:
        return ""
    lines = text.splitlines()
    if len(lines) > 4000:
        return ""
    scored = []
    for lno, raw in enumerate(lines, 1):
        cand = raw.strip()
        if not cand:
            continue
        if first in cand:
            scored.append((1.0, lno, cand))
            continue
        if abs(len(cand) - len(first)) > max(40, len(first)):
            continue
        ratio = difflib.SequenceMatcher(None, first, cand).ratio()
        if ratio >= 0.58:
            scored.append((ratio, lno, cand))
    if not scored:
        return ""
    scored.sort(key=lambda x: (-x[0], x[1]))
    top = ", ".join(f"L{lno} {cand[:70]!r}" for _, lno, cand in scored[:2])
    return f" (closest: {top})"


def _apply_file_ops(orig: str, ops: list):
    """Apply line-range anchor ops (reverse order) and/or exact-match ops atomically.
    Returns (new_text, applied_count, errors_list, snap_notes).
    """
    range_ops = []
    text_ops = []
    errors = []
    snap_notes = []

    for op_i, op in enumerate(ops, 1):
        if not isinstance(op, dict):
            errors.append(f"op#{op_i}: op must be an object")
            continue
        rep = op.get("replacement")
        if not isinstance(rep, str):
            errors.append(f"op#{op_i}: replacement must be a string")
            continue
        if "startLine" in op or "endLine" in op:
            s_ln = op.get("startLine")
            e_ln = op.get("endLine")
            anchor = op.get("anchor")
            end_anchor = op.get("endAnchor")
            if not isinstance(s_ln, int) or not isinstance(e_ln, int) or s_ln < 1 or e_ln < s_ln:
                errors.append(f"op#{op_i}: invalid startLine/endLine ({s_ln}, {e_ln})")
                continue
            if not isinstance(anchor, str) or not anchor.strip():
                errors.append(f"op#{op_i}: line-range edit requires non-empty `anchor` substring on startLine")
                continue
            range_ops.append((op_i, s_ln, e_ln, anchor, end_anchor, rep))
        else:
            tgt = op.get("target")
            if not isinstance(tgt, str) or not tgt:
                errors.append(f"op#{op_i}: provide target OR startLine+endLine+anchor")
                continue
            text_ops.append((op_i, tgt, rep, bool(op.get("replaceAll", False))))

    if errors:
        return orig, 0, errors, snap_notes

    new_text = orig
    applied = 0

    if range_ops:
        lines = orig.splitlines(keepends=True)
        total = len(lines)
        resolved_ops = []
        for op_i, s_ln, e_ln, anchor, end_anchor, rep in range_ops:
            s_sublines, _ = _parse_anchor_sublines(anchor)
            k_s = max(1, len(s_sublines))
            has_end_anchor = isinstance(end_anchor, str) and bool(end_anchor.strip())
            is_single_line = (s_ln == e_ln) and (k_s == 1)
            can_snap_start = has_end_anchor or is_single_line

            if not has_end_anchor and (e_ln - s_ln + 1) < k_s:
                errors.append(
                    f"op#{op_i}: multi-line anchor spans {k_s} lines, exceeding startLine..endLine ({s_ln}..{e_ln})"
                )
                continue
            if not has_end_anchor and e_ln > total:
                errors.append(f"op#{op_i}: endLine {e_ln} exceeds file length ({total} lines)")
                continue
            if s_ln > total and not can_snap_start:
                errors.append(f"op#{op_i}: startLine {s_ln} exceeds file length ({total} lines)")
                continue

            res_s, snapped_s, hint_s = _resolve_anchor_line(
                lines, total, s_ln, anchor, allow_snap=can_snap_start, is_end=False, min_line=1
            )
            if res_s is None:
                actual_s = lines[s_ln - 1].rstrip("\r\n") if 1 <= s_ln <= total else "<EOF>"
                hint = f" (found at line(s) {hint_s})" if hint_s else ""
                errors.append(
                    f"op#{op_i}: anchor {anchor!r} not on line {s_ln} (actual: {actual_s[:90]!r}){hint}"
                )
                continue

            if has_end_anchor:
                expected_e = e_ln + (res_s - s_ln)
                res_e, snapped_e, hint_e = _resolve_anchor_line(
                    lines,
                    total,
                    e_ln,
                    end_anchor,
                    allow_snap=True,
                    is_end=True,
                    min_line=res_s,
                    expected_line=expected_e,
                    min_resolved_line=res_s + k_s - 1,
                )
                if res_e is None:
                    actual_e = lines[e_ln - 1].rstrip("\r\n") if 1 <= e_ln <= total else "<EOF>"
                    hint = f" (found at line(s) {hint_e})" if hint_e else ""
                    errors.append(
                        f"op#{op_i}: endAnchor {end_anchor!r} not on line {e_ln} (actual: {actual_e[:90]!r}){hint}"
                    )
                    continue
                if res_e < res_s:
                    errors.append(f"op#{op_i}: resolved endLine {res_e} < startLine {res_s} after anchor alignment")
                    continue
                if snapped_s:
                    snap_notes.append(f"L{s_ln}->{res_s}")
                if snapped_e:
                    snap_notes.append(f"L{e_ln}->{res_e}")
            elif is_single_line:
                res_e = res_s
                if snapped_s:
                    snap_notes.append(f"L{s_ln}->{res_s}")
            else:
                res_e = e_ln

            resolved_ops.append((op_i, res_s, res_e, anchor, end_anchor, rep))

        ordered = sorted(resolved_ops, key=lambda x: (x[1], x[2]))
        for a, b in zip(ordered, ordered[1:]):
            if a[2] >= b[1]:
                errors.append(f"op#{a[0]} ({a[1]}-{a[2]}) overlaps op#{b[0]} ({b[1]}-{b[2]})")

        if errors:
            return orig, 0, errors, []

        for _, s_ln, e_ln, _, _, rep in reversed(ordered):
            orig_slice = "".join(lines[s_ln - 1 : e_ln])
            if rep and not rep.endswith(("\n", "\r")) and orig_slice.endswith("\n"):
                rep = rep + "\n"
            lines[s_ln - 1 : e_ln] = [rep] if rep else []
            applied += 1
        new_text = "".join(lines)

    for op_i, tgt, rep, rep_all in text_ops:
        cnt = new_text.count(tgt)
        if cnt == 0:
            errors.append(f"op#{op_i}: target not found{_closest_line_hints(new_text, tgt)}")
            continue
        if cnt > 1 and not rep_all:
            match_lines = []
            pos = 0
            while len(match_lines) < 8:
                idx_pos = new_text.find(tgt, pos)
                if idx_pos == -1:
                    break
                match_lines.append(new_text.count("\n", 0, idx_pos) + 1)
                pos = idx_pos + max(1, len(tgt))
            errors.append(
                f"op#{op_i}: target matched {cnt} times at lines {match_lines} (add surrounding context or set replaceAll=true)"
            )
            continue
        new_text = new_text.replace(tgt, rep) if rep_all else new_text.replace(tgt, rep, 1)
        applied += cnt if rep_all else 1

    return new_text, applied, errors, snap_notes


def handle_batch_edit(args: dict) -> str:
    edits = args.get("edits")
    if not isinstance(edits, list) or not edits:
        return "Error: edits must be a non-empty array"
    edits = edits[:15]

    t0 = time.perf_counter()
    reports = []
    ok_count = 0
    syn_errors = 0

    with _EDIT_LOCK:
        for idx, item in enumerate(edits, 1):
            path = str(item.get("path") or "").strip()
            if not path or not os.path.isabs(path):
                reports.append(f"[{idx}] FAIL {path!r}: path must be absolute")
                continue
            if not os.path.isfile(path):
                reports.append(f"[{idx}] FAIL {path}: file does not exist")
                continue

            ops = item.get("replacements")
            if not isinstance(ops, list) or not ops:
                if "replacement" not in item or ("target" not in item and "startLine" not in item):
                    reports.append(f"[{idx}] FAIL {path}: provide target+replacement, startLine+endLine+anchor+replacement, or replacements[]")
                    continue
                single = {"replacement": item["replacement"]}
                for k in ("target", "replaceAll", "startLine", "endLine", "anchor", "endAnchor"):
                    if k in item:
                        single[k] = item[k]
                ops = [single]

            try:
                orig_mode = os.stat(path).st_mode
                with open(path, "r", encoding="utf-8") as f:
                    orig = f.read()
            except Exception as e:
                reports.append(f"[{idx}] FAIL {path}: read error: {e}")
                continue

            new_text, applied, errors, snap_notes = _apply_file_ops(orig, ops)
            if errors:
                reports.append(f"[{idx}] FAIL {path} (0 changes applied): " + "; ".join(errors))
                continue

            try:
                tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.agy_turbo.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(new_text)
                try:
                    os.chmod(tmp, orig_mode)
                except OSError:
                    pass
                os.replace(tmp, path)
            except Exception as e:
                reports.append(f"[{idx}] FAIL {path}: write error: {e}")
                continue

            ok_count += 1
            delta_lines = new_text.count("\n") - orig.count("\n")
            syn_err = syntax_check_file(path)
            if syn_err:
                syn_errors += 1
            syn_note = f" | SYNTAX ERROR: {syn_err}" if syn_err else " | syntax OK"
            snap_tag = f" [snapped {','.join(snap_notes[:4])}]" if snap_notes else ""
            reports.append(f"[{idx}] OK {path} ({applied} edit(s), lines {delta_lines:+d}){snap_tag}{syn_note}")

    ms = (time.perf_counter() - t0) * 1000
    header = f"[batch_edit: {ok_count}/{len(edits)} files updated in {ms:.0f}ms]"
    out = header + "\n" + "\n".join(reports)

    verify_cmd = str(args.get("verifyCmd") or "").strip()
    if verify_cmd:
        if ok_count != len(edits) or syn_errors > 0:
            out += "\n\n[verifyCmd skipped: fix edit/syntax errors above first]"
        else:
            vcwd = str(args.get("verifyCwd") or "").strip() or _infer_verify_cwd(edits)
            _, vtxt = run_one_exec(0, {"name": "verify", "command": verify_cmd, "timeoutSec": 25}, vcwd)
            out += "\n\n" + clip_text(vtxt, 10000)

    return out


# --------------------------------------------------------------------------
# Minimal Dual-Framing JSON-RPC 2.0 Stdio Loop (Content-Length & NDJSON)
# --------------------------------------------------------------------------

def write_message(msg: dict, use_content_length: bool) -> None:
    raw = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="replace")
    out = sys.stdout.buffer
    with _WRITE_LOCK:
        try:
            if use_content_length:
                header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
                out.write(header + raw)
            else:
                out.write(raw + b"\n")
            out.flush()
        except (BrokenPipeError, OSError):
            pass


def read_message(buf_in):
    """Return (parsed_dict, use_content_length) or (None, False) on EOF."""
    while True:
        try:
            line = buf_in.readline()
        except OSError:
            return None, False
        if not line:
            return None, False
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                h = buf_in.readline()
                if not h or h in (b"\r\n", b"\n"):
                    break
            body = buf_in.read(length)
            if not body:
                return None, True
            return json.loads(body.decode("utf-8", errors="replace")), True
        return json.loads(stripped.decode("utf-8", errors="replace")), False


def dispatch(req: dict):
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "initialize":
        proto = params.get("protocolVersion") or "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFS}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}
    if method == "tools/call":
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except Exception:
                arguments = {}
        try:
            if name == "batch_search":
                text = handle_batch_search(arguments)
            elif name == "batch_exec":
                text = handle_batch_exec(arguments)
            elif name == "batch_edit":
                text = handle_batch_edit(arguments)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}]},
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Tool error: {e}"}], "isError": True},
            }

    if req_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    return None


def _handle_and_reply(req: dict, use_cl: bool) -> None:
    try:
        resp = dispatch(req)
        if resp is not None:
            write_message(resp, use_cl)
    except Exception as e:
        req_id = req.get("id")
        if req_id is not None:
            write_message(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Internal error: {e}"}},
                use_cl,
            )


def main() -> None:
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    buf_in = sys.stdin.buffer
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        while True:
            try:
                req, use_cl = read_message(buf_in)
            except Exception:
                continue
            if req is None:
                break
            if req.get("method") == "tools/call":
                pool.submit(_handle_and_reply, req, use_cl)
            else:
                _handle_and_reply(req, use_cl)


if __name__ == "__main__":
    main()
