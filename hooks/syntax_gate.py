#!/usr/bin/env python3
"""PostToolUse (edit_file|write_file) & Stop deterministic syntax + anti-premature-stop gate.

- Zero LLM calls, 0 tokens, <35ms typical latency.
- On PostToolUse: validates .py (in-process compile), .json (in-process json.loads),
  .sh (bash -n), .js/.mjs (node --check).
  - Clean edits -> prints `{}` (zero interference with tool output).
  - Broken edits -> records path in scratch/.agy_syntax_state.json AND returns immediate
    inline notice via `overwriteResult` so the agent fixes it on the very next step.
- On Stop: only triggers if `continuationActive` is false AND `terminationReason == "NO_TOOL_CALL"`:
  1. Syntax gate: blocks if a file edited in this session STILL fails live syntax validation.
  2. Premature-stop guard (ONLY when `fullyIdle` is true, so never interferes with bg waits):
     - `/goal` `<!-- GOAL_COMPLETE -->`: catches unfinished current-turn `update_steps`,
       dirty tracked git changes, or unchecked `- [ ]` items in an active checkbox doc named in prompt.
     - Unfinished current-turn `update_steps` (`in_progress`/`pending`) when not asking user / blocked.
  Guaranteed zero false positives on Q&A/bg-waits and zero infinite loops (`continuationActive` lock).
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

MAX_FILE_BYTES = 5 * 1024 * 1024
SUPPORTED_EXTS = {".py", ".json", ".sh", ".js", ".mjs", ".go"}
CODE_VERIFY_EXTS = {
    ".py", ".go", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".php", ".vue", ".svelte", ".html", ".css", ".scss",
    ".sh", ".zsh", ".sql", ".rs", ".java", ".kt", ".c", ".cpp", ".h", ".hpp", ".rb",
}
NON_VERIFY_HOUSEKEEPING_CMDS = {
    "git", "gh", "ls", "pwd", "cd", "mv", "cp", "rm", "mkdir", "rmdir", "touch", "chmod", "chown", "ln",
    "echo", "printf", "cat", "head", "tail", "sed", "true", "false", "sleep",
    "grep", "egrep", "fgrep", "rg", "ag", "awk", "wc", "sort", "uniq", "cut", "tr", "nl", "tee", "xargs",
    "less", "more", "find", "which", "whereis", "whoami", "id", "date", "uname", "hostname",
    "ps", "pgrep", "pkill", "killall", "kill", "lsof", "jobs", "wait",
    "diff", "cmp", "comm", "stat", "file", "du", "df", "realpath", "readlink", "basename", "dirname",
    "env", "printenv", "export", "unset", "type", "open", "pbcopy", "pbpaste",
    "tar", "zip", "unzip", "gzip", "shasum", "md5", "md5sum", "sha256sum",
}
TRANSCRIPT_TAIL_BYTES = 512 * 1024
STOP_DEDUP_TTL_SEC = 600.0

READONLY_USER_CUES = (
    "read-only review", "read-only audit", "only read", "don't edit", "do not edit", "just explain", "investigate only",
    "先聊聊", "只读审查", "只读排查", "先只读", "仅只读", "先不要改", "别改代码", "先给方案", "先讨论",
    "不改代码", "先别动", "别动手",
)
NO_COMMIT_CUES = (
    "don't commit", "do not commit", "no commit", "without committing",
    "不要提交", "别提交", "先不提交", "不提交",
)
WAIT_FOR_USER_CUES = (
    "please confirm", "would you like", "waiting for user", "need your input",
    "please log in", "please sign in", "manual action required", "cannot proceed",
    "blocked", "payment_required",
    "请确认", "请拍板", "等你拍板", "等你确认", "需要你", "扫码登录", "请登录",
    "需要人工", "请手动", "无法继续", "等待用户", "等待你", "请告知",
)
NEGATED_WAIT_CUES = (
    "不需要你", "无需你", "不用你", "无须你", "不需要人工", "无需人工", "不需要确认", "无需确认",
)
USER_REQ_TAG_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
MD_PATH_RE = re.compile(r"(?:[A-Za-z0-9_./\-\u4e00-\u9fff]+\.md)\b")
CHECKED_BOX_RE = re.compile(r"^\s*-\s*\[[xX]\]\s+(.+)$")
UNCHECKED_BOX_RE = re.compile(r"^\s*-\s*\[\s\]\s+(.+)$")


def find_bin(name: str, fallbacks=()) -> str:
    found = shutil.which(name)
    if found:
        return found
    for p in fallbacks:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def check_syntax(path: str):
    """Return error string if syntax is invalid, else None."""
    if not path or not os.path.isfile(path):
        return None
    try:
        if os.path.getsize(path) > MAX_FILE_BYTES:
            return None
    except OSError:
        return None

    _, ext = os.path.splitext(path.lower())
    if ext not in SUPPORTED_EXTS:
        return None

    if ext == ".py":
        try:
            with open(path, "r", encoding="utf-8") as f:
                src = f.read()
            compile(src, path, "exec")
            return None
        except SyntaxError as e:
            return f"Python SyntaxError at line {e.lineno}: {e.msg}"
        except Exception:
            return None

    if ext == ".json":
        try:
            with open(path, "r", encoding="utf-8") as f:
                json.load(f)
            return None
        except json.JSONDecodeError as e:
            return f"JSONDecodeError at line {e.lineno}, col {e.colno}: {e.msg}"
        except Exception:
            return None

    if ext == ".sh":
        bash = find_bin("bash", ("/bin/bash", "/usr/bin/bash"))
        if not bash:
            return None
        try:
            r = subprocess.run([bash, "-n", path], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip().splitlines()
                return "Bash syntax error: " + " | ".join(err[:3])
            return None
        except Exception:
            return None

    if ext in (".js", ".mjs"):
        node = find_bin("node", ("/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"))
        if not node:
            return None
        try:
            r = subprocess.run([node, "--check", path], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=4)
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip().splitlines()
                return "JS syntax error: " + " | ".join(err[:4])
            return None
        except Exception:
            return None

    if ext == ".go":
        gofmt = find_bin("gofmt", ("/opt/homebrew/bin/gofmt", "/usr/local/go/bin/gofmt", "/usr/bin/gofmt"))
        if not gofmt:
            return None
        try:
            r = subprocess.run(
                [gofmt, "-e", path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=4,
            )
            if r.returncode != 0:
                err = (r.stderr or "").strip().splitlines()
                return "Go syntax error: " + " | ".join(err[:4])
            return None
        except Exception:
            return None

    return None


def state_file_for(payload: dict) -> str:
    art = payload.get("artifactDirectoryPath")
    if isinstance(art, str) and art:
        d = os.path.join(art, "scratch")
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, ".agy_syntax_state.json")
    return ""


def load_state(sfile: str) -> dict:
    if not sfile or not os.path.isfile(sfile):
        return {}
    try:
        with open(sfile, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(sfile: str, data: dict) -> None:
    if not sfile:
        return
    try:
        if not data:
            if os.path.isfile(sfile):
                os.remove(sfile)
            return
        tmp = sfile + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, sfile)
    except OSError:
        pass


def handle_post_tool_use(payload: dict) -> None:
    if payload.get("error"):
        print("{}")
        return

    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    path = str(args.get("Path") or args.get("path") or args.get("TargetFile") or "")
    if not path:
        print("{}")
        return

    err = check_syntax(path)
    sfile = state_file_for(payload)
    state = load_state(sfile)

    if err:
        state[path] = err
        save_state(sfile, state)
        msg = (
            f"File updated ({path}), BUT PostToolUse syntax gate detected an error — fix before proceeding:\n"
            f"{err}"
        )
        print(json.dumps({"overwriteResult": msg}, ensure_ascii=False))
        return

    if path in state:
        del state[path]
        save_state(sfile, state)
    print("{}")


def read_transcript_tail(transcript_path: str) -> list:
    """Read tail of transcript_full.jsonl (fallback transcript.jsonl) in <10ms."""
    if not transcript_path or not isinstance(transcript_path, str):
        return []
    full_path = os.path.join(os.path.dirname(transcript_path), "transcript_full.jsonl")
    target = full_path if os.path.isfile(full_path) else transcript_path
    if not os.path.isfile(target):
        return []
    try:
        size = os.path.getsize(target)
        with open(target, "rb") as f:
            if size > TRANSCRIPT_TAIL_BYTES:
                f.seek(size - TRANSCRIPT_TAIL_BYTES)
                raw = f.read()
                nl = raw.find(b"\n")
                raw = raw[nl + 1 :] if nl != -1 else b""
            else:
                raw = f.read()
    except OSError:
        return []

    steps = []
    for line in raw.splitlines():
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                steps.append(obj)
        except Exception:
            continue
    return steps


def _extract_user_request_text(raw: str) -> str:
    s = str(raw or "")
    m = USER_REQ_TAG_RE.search(s)
    return m.group(1).strip() if m else s.strip()


def find_turn_start(steps: list) -> tuple:
    """Return (turn_start_idx, clean_user_text) supporting both USER_INPUT and subagent parent [Message]."""
    for i in range(len(steps) - 1, -1, -1):
        if steps[i].get("type") == "USER_INPUT":
            return i, _extract_user_request_text(str(steps[i].get("content") or ""))
    for i in range(len(steps) - 1, -1, -1):
        if steps[i].get("type") == "SYSTEM_MESSAGE":
            c = str(steps[i].get("content") or "")
            if "[Message]" in c and "sender=" in c and 'Task id "' not in c and not re.search(r"\[Message\][^\n]*\bsender=[^\s]+/task-", c):
                return i, _extract_user_request_text(c)
    return -1, ""


def extract_turn_state(steps: list, fallback_user_input: str) -> dict:
    """Extract current-turn start index, update_steps, last assistant reply, and last user text."""
    last_user_idx, extracted_user = find_turn_start(steps)
    last_user_text = _extract_user_request_text(fallback_user_input) if fallback_user_input else extracted_user

    last_reply = ""
    for i in range(len(steps) - 1, last_user_idx, -1):
        s = steps[i]
        if s.get("type") == "PLANNER_RESPONSE" and not s.get("tool_calls"):
            txt = str(s.get("content") or s.get("response") or "")
            if txt:
                last_reply = txt
                break

    current_steps = []
    for i in range(len(steps) - 1, last_user_idx, -1):
        s = steps[i]
        if s.get("type") != "PLANNER_RESPONSE":
            continue
        tcs = s.get("tool_calls") or []
        found = False
        for tc in reversed(tcs):
            if isinstance(tc, dict) and tc.get("name") == "update_steps":
                args = tc.get("args") or tc.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {}
                st = args.get("steps") if isinstance(args, dict) else None
                if isinstance(st, list):
                    current_steps = [x for x in st if isinstance(x, dict)]
                    found = True
                    break
        if found:
            break

    return {
        "last_user_idx": last_user_idx,
        "last_user_text": last_user_text,
        "last_reply": last_reply,
        "current_steps": current_steps,
    }


def _clean_path_str(val) -> str:
    s = str(val or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            s = str(json.loads(s))
        except Exception:
            s = s[1:-1]
    return s.strip()


def _real_norm_path(p: str) -> str:
    if not p:
        return ""
    norm = p.replace("\\", "/")
    if os.path.isabs(norm):
        try:
            norm = os.path.realpath(norm).replace("\\", "/")
        except OSError:
            pass
    return norm


def _is_verifiable_code_path(path: str, repo_root: str = "") -> bool:
    p = _clean_path_str(path)
    if not p:
        return False
    _, ext = os.path.splitext(p.lower())
    if ext not in CODE_VERIFY_EXTS:
        return False
    norm = _real_norm_path(p)
    always_excluded = (
        "/.gemini/config/memory/",
        "/antigravity/brain/",
    )
    if any(tok in norm for tok in always_excluded):
        return False
    if repo_root:
        nr = _real_norm_path(repo_root).rstrip("/")
        invalid_roots = ("/", "/tmp", "/private/tmp", "/var/folders", "/private/var/folders")
        if nr and nr not in invalid_roots and not any(tok in nr for tok in always_excluded):
            if norm.startswith(nr + "/"):
                return True
    tmp_excluded = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")
    if norm.startswith("/tmp/") or any(tok in norm for tok in tmp_excluded):
        return False
    return True


def _is_swarm_worker_steps(steps: list, transcript_path: str) -> bool:
    saw_board = False
    for s in steps[-30:]:
        for tc in s.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("name") in ("read_board", "post_message", "swarm_wait"):
                saw_board = True
                break
        if saw_board:
            break
    if not saw_board:
        return False
    if transcript_path and os.path.isfile(transcript_path):
        try:
            with open(transcript_path, "rb") as f:
                return b'"USER_EXPLICIT"' not in f.read(32768)
        except OSError:
            return False
    return not any(s.get("source") == "USER_EXPLICIT" for s in steps)


def _consume_balanced_parens(s: str, open_idx: int) -> tuple:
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


def _split_shell_segments(cmd: str, _depth: int = 0) -> list:
    """Split shell command on top-level ; | && || ( ) outside quotes while keeping outer cmd intact across $(...)/<(...)."""
    if _depth > 4:
        return [cmd.strip()] if cmd.strip() else []
    lines = cmd.splitlines()
    cleaned_lines = []
    delim = None
    for line in lines:
        if delim is not None:
            if line.strip() == delim:
                delim = None
            continue
        cleaned_lines.append(line)
        m = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
        if m:
            delim = m.group(1)
    s = "\n".join(cleaned_lines)
    segs, extra, buf = [], [], []
    in_s = in_d = esc = False
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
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
            if s[i : i + 3] == "$((":
                inner, next_i = _consume_balanced_parens(s, i + 1)
                buf.append("0")
                if "$(" in inner or "`" in inner:
                    extra.extend(_split_shell_segments(inner, _depth + 1))
                i = next_i
                continue
            if s[i : i + 2] == "$(":
                inner, next_i = _consume_balanced_parens(s, i + 1)
                buf.append("__SUB__")
                if inner.strip():
                    extra.extend(_split_shell_segments(inner, _depth + 1))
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
                    if s[j] == "\\":
                        b_esc = True
                        j += 1
                        continue
                    if s[j] == "`":
                        break
                    j += 1
                inner = s[i + 1 : j]
                buf.append("__SUB__")
                if inner.strip():
                    extra.extend(_split_shell_segments(inner, _depth + 1))
                i = j + 1 if j < n else n
                continue
        if ch == '"' and not in_s:
            in_d = not in_d
            buf.append(ch)
            i += 1
            continue
        if not in_s and not in_d:
            if s[i : i + 2] in ("<(", ">("):
                inner, next_i = _consume_balanced_parens(s, i + 1)
                buf.append("__SUB__")
                if inner.strip():
                    extra.extend(_split_shell_segments(inner, _depth + 1))
                i = next_i
                continue
            if s[i : i + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    segs.append(seg)
                buf = []
                i += 2
                continue
            if ch in (";", "\n", "|", "(", ")"):
                seg = "".join(buf).strip()
                if seg:
                    segs.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segs.append(tail)
    segs.extend(extra)
    return segs


def _cmd_has_real_verification(cmd_str: str) -> bool:
    """Return True if shell command executes real runtime/test/lint/build logic (not housekeeping/VCS/inspect)."""
    s = _clean_path_str(cmd_str)
    if not s:
        return False
    for seg in _split_shell_segments(s):
        try:
            parts = shlex.split(seg, comments=True)
        except ValueError:
            parts = seg.split()
        idx = 0
        while idx < len(parts):
            tok = parts[idx]
            if tok in ("{", "}", "!") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
                idx += 1
                continue
            base = tok.rsplit("/", 1)[-1]
            if base in ("sudo", "env", "nohup", "time", "command", "exec", "nice"):
                idx += 1
                continue
            if base and base not in NON_VERIFY_HOUSEKEEPING_CMDS:
                return True
            break
    return False


def collect_turn_edited_files(steps: list, last_user_idx: int) -> list:
    """Return existing file paths touched by edit_file/write_file/batch_edit in the current turn."""
    touched = []
    seen = set()
    for i in range(max(0, last_user_idx + 1), len(steps)):
        s = steps[i]
        if s.get("type") != "PLANNER_RESPONSE":
            continue
        for tc in s.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            nm = str(tc.get("name") or "")
            args = tc.get("args") or tc.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            if not isinstance(args, dict):
                continue
            if nm in ("edit_file", "write_file"):
                p = _clean_path_str(args.get("Path") or args.get("path") or args.get("TargetFile"))
                if p and p not in seen:
                    seen.add(p)
                    touched.append(p)
            elif nm.endswith("batch_edit"):
                edits_arg = args.get("edits")
                if isinstance(edits_arg, str):
                    try:
                        edits_arg = json.loads(edits_arg)
                    except Exception:
                        edits_arg = []
                if isinstance(edits_arg, list):
                    for item in edits_arg:
                        if isinstance(item, dict):
                            p = _clean_path_str(item.get("path"))
                            if p and p not in seen:
                                seen.add(p)
                                touched.append(p)
    return touched


def find_unverified_code_edits(steps: list, last_user_idx: int, repo_root: str = "") -> list:
    """Return code basenames edited in current turn that have NO successful fresh verification after the last edit."""
    unverified = {}  # path -> edit_step_idx
    pending_bg_verify = {}  # task_id -> launch_step_idx
    start_i = max(0, last_user_idx + 1)
    n = len(steps)

    for i in range(start_i, n):
        s = steps[i]
        stype = s.get("type")

        # Handle async background run_command completion delivered via SYSTEM_MESSAGE
        if stype == "SYSTEM_MESSAGE":
            if unverified and pending_bg_verify:
                content = str(s.get("content") or "")
                m_done = re.search(r'Task id "([^"]+)" finished with result:', content)
                if m_done:
                    tid = m_done.group(1)
                    launch_i = pending_bg_verify.pop(tid, None)
                    if launch_i is not None and launch_i > max(unverified.values()):
                        hdr = content.split("Command output:", 1)[0]
                        if re.search(r"Command exited with code 0\b", hdr):
                            unverified.clear()
            continue

        if stype != "PLANNER_RESPONSE":
            continue
        tcs = s.get("tool_calls") or []
        if not tcs:
            continue

        # Collect 1:1 ordered GENERIC step dicts belonging to this PLANNER_RESPONSE
        gen_steps = []
        for g in range(i + 1, n):
            gt = steps[g].get("type")
            if gt in ("PLANNER_RESPONSE", "USER_INPUT"):
                break
            if gt == "GENERIC":
                gen_steps.append(steps[g])
        exact_1to1 = len(gen_steps) == len(tcs)
        fallback_gen = "\n".join(str(x.get("content") or "") for x in gen_steps)

        def get_tc_gen(idx_tc: int) -> tuple:
            if exact_1to1:
                g_obj = gen_steps[idx_tc]
                return str(g_obj.get("status") or ""), str(g_obj.get("content") or "")
            return "", fallback_gen

        # 1. Check if a verification tool ran in step `i` AFTER all earlier unverified edits (`i > prev_max_edit`)
        prev_max_edit = max(unverified.values()) if unverified else -1
        verified_earlier = False
        for tc_idx, tc in enumerate(tcs):
            if not isinstance(tc, dict):
                continue
            nm = str(tc.get("name") or "")
            args = tc.get("args") or tc.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            if not isinstance(args, dict):
                args = {}
            g_status, g_content = get_tc_gen(tc_idx)

            if nm == "run_command":
                cmd_line = str(args.get("CommandLine") or args.get("command") or "")
                if _cmd_has_real_verification(cmd_line):
                    is_bg = g_status == "RUNNING" or "Tool is running as a background task with task id:" in g_content
                    if is_bg:
                        m_tid = re.search(r"Tool is running as a background task with task id:\s*(\S+)", g_content)
                        if m_tid and unverified and i > prev_max_edit:
                            pending_bg_verify[m_tid.group(1).strip()] = i
                    elif unverified and i > prev_max_edit and g_status != "ERROR":
                        hdr = g_content.split("Command output:", 1)[0]
                        if "Command exited with code" in hdr:
                            passed = bool(re.search(r"Command exited with code 0\b", hdr))
                        else:
                            passed = not bool(
                                re.search(r"Command exited with code [1-9]\d*|Encountered error in (?:tool|step) execution", hdr)
                            )
                        if passed:
                            verified_earlier = True

            elif nm.endswith("batch_exec"):
                cmds = args.get("commands")
                if isinstance(cmds, str):
                    try:
                        cmds = json.loads(cmds)
                    except Exception:
                        cmds = []
                has_real = isinstance(cmds, list) and any(
                    isinstance(c, dict) and _cmd_has_real_verification(str(c.get("command") or ""))
                    for c in cmds
                )
                if unverified and i > prev_max_edit and has_real and g_status != "ERROR":
                    m_be = re.search(r"\[batch_exec:\s*(\d+)/(\d+)\s+passed", g_content)
                    if m_be:
                        p_cnt, t_cnt = int(m_be.group(1)), int(m_be.group(2))
                        if p_cnt == t_cnt and p_cnt == len(cmds) and p_cnt > 0:
                            verified_earlier = True

            elif nm.endswith("batch_edit"):
                vcmd_str = _clean_path_str(args.get("verifyCmd"))
                if (
                    unverified
                    and i > prev_max_edit
                    and g_status != "ERROR"
                    and vcmd_str
                    and _cmd_has_real_verification(vcmd_str)
                    and "## [verify] (PASS," in g_content
                ):
                    verified_earlier = True

            elif (
                nm == "webview_browser"
                or "chrome-devtools" in nm
                or (nm == "call_mcp_tool" and "devtools" in str(args.get("ServerName") or "").lower())
                or (nm == "invoke_subagent" and str(args.get("TypeName") or "").lower() == "browser")
            ):
                if unverified and i > prev_max_edit and g_status != "ERROR" and "Encountered error in " not in g_content[:300]:
                    verified_earlier = True

        if verified_earlier:
            unverified.clear()

        # 2. Record any code edits performed in step `i`
        for tc_idx, tc in enumerate(tcs):
            if not isinstance(tc, dict):
                continue
            nm = str(tc.get("name") or "")
            args = tc.get("args") or tc.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            if not isinstance(args, dict):
                continue
            g_status, g_content = get_tc_gen(tc_idx)

            if nm in ("edit_file", "write_file"):
                p = _clean_path_str(args.get("Path") or args.get("path") or args.get("TargetFile"))
                if _is_verifiable_code_path(p, repo_root):
                    if exact_1to1:
                        this_failed = g_status == "ERROR" or (
                            ("Encountered error in tool execution:" in g_content or "Encountered error in step execution:" in g_content)
                            and not any(tok in g_content for tok in ("Made ", "Applied ", "Created file"))
                        )
                    else:
                        this_failed = False
                    if not this_failed:
                        unverified[p] = i

            elif nm.endswith("batch_edit"):
                edits_arg = args.get("edits")
                if isinstance(edits_arg, str):
                    try:
                        edits_arg = json.loads(edits_arg)
                    except Exception:
                        edits_arg = []
                if not isinstance(edits_arg, list):
                    continue
                vcmd_str = _clean_path_str(args.get("verifyCmd"))
                m_hdr = re.search(r"\[batch_edit:\s*(\d+)/(\d+)\s+files updated", g_content)
                if m_hdr:
                    ok_cnt, total_cnt = int(m_hdr.group(1)), int(m_hdr.group(2))
                    inline_ok = ("## [verify] (PASS," in g_content) and bool(
                        vcmd_str and _cmd_has_real_verification(vcmd_str)
                    )
                    if not inline_ok and ok_cnt > 0:
                        is_trunc = "<truncated" in g_content
                        for item in edits_arg:
                            if isinstance(item, dict):
                                p = _clean_path_str(item.get("path"))
                                if not _is_verifiable_code_path(p, repo_root):
                                    continue
                                if ok_cnt == total_cnt or f"OK {p} (" in g_content or (is_trunc and f"FAIL {p} " not in g_content):
                                    unverified[p] = i
                elif g_status != "ERROR" and "Encountered error" not in g_content:
                    has_vcmd = bool(vcmd_str and _cmd_has_real_verification(vcmd_str))
                    if not (has_vcmd and not g_content):
                        for item in edits_arg:
                            if isinstance(item, dict):
                                p = _clean_path_str(item.get("path"))
                                if _is_verifiable_code_path(p, repo_root):
                                    unverified[p] = i

    return [os.path.basename(p) or p for p in unverified.keys()]


def is_reply_asking_or_blocked(reply: str) -> bool:
    """Return True ONLY when the trailing lines of assistant reply genuinely ask user input or report a hard blocker."""
    lines = [ln.strip() for ln in (reply or "").splitlines() if ln.strip()]
    if not lines:
        return False
    for ln in lines[-2:]:
        cleaned = ln.rstrip("*_`\"'”’）) ")
        if cleaned.endswith("?") or cleaned.endswith("？"):
            return True
    tail_3 = "\n".join(lines[-3:]).lower()
    for neg in NEGATED_WAIT_CUES:
        tail_3 = tail_3.replace(neg, "")
    return any(cue in tail_3 for cue in WAIT_FOR_USER_CUES)


def is_waiting_for_user(reply: str, user_text: str) -> bool:
    """Return True if user explicitly asked for read-only/discussion OR reply asks/waits on user."""
    user_low = (user_text or "").lower()
    if any(cue in user_low for cue in READONLY_USER_CUES):
        return True
    return is_reply_asking_or_blocked(reply)


def pick_repo_root(payload: dict) -> str:
    ws = payload.get("workspacePaths")
    candidates = []
    if isinstance(ws, list):
        candidates.extend([p for p in ws if isinstance(p, str) and p])
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        candidates.append(cwd)
    for c in candidates:
        if os.path.isdir(c):
            return c
    return ""


def check_dirty_tracked_git(repo_root: str, user_text: str) -> list:
    """Return tracked modified/staged files if repo_root is a git repo and user didn't forbid commit."""
    if not repo_root or any(cue in (user_text or "").lower() for cue in NO_COMMIT_CUES):
        return []
    git_bin = find_bin("git", ("/usr/bin/git", "/opt/homebrew/bin/git", "/usr/local/bin/git"))
    if not git_bin:
        return []
    try:
        r = subprocess.run([git_bin, "-C", repo_root, "status", "--porcelain"], capture_output=True, text=True, timeout=2)
        if r.returncode != 0:
            return []
        dirty = []
        for ln in r.stdout.splitlines():
            if len(ln) >= 3 and ln[:2] != "??":
                dirty.append(ln.strip())
        return dirty[:10]
    except Exception:
        return []


def check_active_checkbox_doc(user_text: str, repo_root: str):
    """If /goal prompt references an active markdown checklist (>=1 `[x]` and >=1 `[ ]`), return it."""
    if not user_text:
        return "", []
    seen = set()
    for m in MD_PATH_RE.findall(user_text):
        cand = m if os.path.isabs(m) else (os.path.join(repo_root, m) if repo_root else "")
        if not cand or cand in seen or not os.path.isfile(cand):
            continue
        seen.add(cand)
        try:
            if os.path.getsize(cand) > 512 * 1024:
                continue
            with open(cand, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except OSError:
            continue
        checked = 0
        unchecked = []
        for ln in lines:
            if CHECKED_BOX_RE.match(ln):
                checked += 1
            else:
                um = UNCHECKED_BOX_RE.match(ln)
                if um:
                    unchecked.append(um.group(1).strip()[:100])
        if checked >= 1 and unchecked:
            return cand, unchecked[:5]
    return "", []


def stop_dedup_file_for(payload: dict) -> str:
    art = payload.get("artifactDirectoryPath")
    if isinstance(art, str) and art:
        d = os.path.join(art, "scratch")
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, ".agy_stop_dedup.json")
    return ""


def check_and_record_stop_sig(payload: dict, sig_text: str) -> bool:
    """Return True if this exact stop reason was already blocked recently (allow on repeat)."""
    sfile = stop_dedup_file_for(payload)
    if not sfile:
        return False
    now = time.time()
    sig = hashlib.sha1(sig_text.encode("utf-8", errors="ignore")).hexdigest()[:16]
    raw = load_state(sfile)
    fresh = {k: v for k, v in raw.items() if isinstance(v, (int, float)) and now - float(v) <= STOP_DEDUP_TTL_SEC}
    if sig in fresh:
        del fresh[sig]
        save_state(sfile, fresh)
        return True
    fresh[sig] = now
    save_state(sfile, fresh)
    return False


def handle_stop(payload: dict) -> None:
    if payload.get("continuationActive"):
        print(json.dumps({"decision": "allow"}))
        return
    if payload.get("terminationReason") not in ("NO_TOOL_CALL", "", None):
        print(json.dumps({"decision": "allow"}))
        return

    tp_str = str(payload.get("transcriptPath") or "")
    steps = read_transcript_tail(tp_str)
    turn = extract_turn_state(steps, str(payload.get("lastUserInput") or "")) if steps else {
        "last_user_idx": -1, "last_user_text": "", "last_reply": "", "current_steps": [],
    }
    last_user_idx = turn["last_user_idx"]

    # 1. Syntax gate: always enforce live syntax validity for files edited in this session (including batch_edit)
    sfile = state_file_for(payload)
    state = load_state(sfile)
    candidates = list(state.keys())
    if steps:
        for p in collect_turn_edited_files(steps, last_user_idx):
            if p not in state:
                candidates.append(p)
    if candidates:
        still_broken = {}
        for p in candidates:
            err = check_syntax(p)
            if err:
                still_broken[p] = err
        save_state(sfile, still_broken)
        if still_broken:
            details = "\n".join(f"- {p}: {e}" for p, e in still_broken.items())
            print(
                json.dumps(
                    {
                        "decision": "continue",
                        "reason": f"Files edited in this session still have syntax errors — fix and re-verify before stopping:\n{details}",
                    },
                    ensure_ascii=False,
                )
            )
            return

    # 2. Premature-stop guard: ONLY when fullyIdle is true (never interfere with background waits)
    if payload.get("fullyIdle") is False or not steps:
        print(json.dumps({"decision": "allow"}))
        return

    if _is_swarm_worker_steps(steps, tp_str):
        print(json.dumps({"decision": "allow"}))
        return

    last_reply = turn["last_reply"]
    last_user = turn["last_user_text"]
    current_steps = turn["current_steps"]
    unfinished = [
        f"- [{x.get('status')}] {x.get('title', '').strip()}"
        for x in current_steps
        if x.get("status") in ("in_progress", "pending")
    ]
    repo_root = pick_repo_root(payload)

    # 2A. /goal premature GOAL_COMPLETE check
    if "<!-- GOAL_COMPLETE -->" in last_reply and "<!-- GOAL_CANCELLED -->" not in last_reply:
        issues = []
        if unfinished:
            issues.append("Unfinished steps remain in your checklist:\n" + "\n".join(unfinished[:6]))
        unver = find_unverified_code_edits(steps, last_user_idx, repo_root)
        if unver:
            issues.append("Code modified without fresh verification after the final edit: " + ", ".join(unver[:6]))
        dirty = check_dirty_tracked_git(repo_root, last_user)
        if dirty:
            issues.append("Tracked uncommitted changes remain in workspace (wrap up or explain):\n" + "\n".join(f"- {d}" for d in dirty[:6]))
        doc_path, unchecked = check_active_checkbox_doc(last_user, repo_root)
        if unchecked:
            issues.append(
                f"Active checklist doc {os.path.basename(doc_path)} still has unchecked items:\n"
                + "\n".join(f"- [ ] {u}" for u in unchecked)
            )
        if issues:
            reason_body = "\n\n".join(issues)
            if check_and_record_stop_sig(payload, "goal|" + reason_body):
                print(json.dumps({"decision": "allow"}))
                return
            print(
                json.dumps(
                    {
                        "decision": "continue",
                        "reason": "Detected `/goal` completion marker with unfinished or unverified items — verify and wrap up before closing:\n" + reason_body,
                    },
                    ensure_ascii=False,
                )
            )
            return

    # 2B. Unfinished current-turn update_steps while fully idle & not asking user / blocked
    if unfinished and not is_waiting_for_user(last_reply, last_user):
        if check_and_record_stop_sig(payload, "steps|" + "\n".join(unfinished[:6])):
            print(json.dumps({"decision": "allow"}))
            return
        print(
            json.dumps(
                {
                    "decision": "continue",
                    "reason": (
                        "Unfinished steps remain in your current-turn checklist while no background tasks are running. "
                        "Continue executing them (or explicitly report any blocker / question for the user):\n"
                        + "\n".join(unfinished[:6])
                    ),
                },
                ensure_ascii=False,
            )
        )
        return

    # 2C. Verification-Before-Completion Gate: block unverified trailing code edits
    if not is_reply_asking_or_blocked(last_reply):
        unver_files = find_unverified_code_edits(steps, last_user_idx, repo_root)
        if unver_files:
            u_step = steps[last_user_idx] if 0 <= last_user_idx < len(steps) else {}
            turn_tag = str(
                u_step.get("step_index")
                or u_step.get("created_at")
                or hashlib.sha1((last_user or "").encode("utf-8", errors="ignore")).hexdigest()[:12]
            )
            sig_key = f"unver|{turn_tag}|" + ",".join(sorted(unver_files)[:8])
            if not check_and_record_stop_sig(payload, sig_key):
                shown = ", ".join(unver_files[:6])
                print(
                    json.dumps(
                        {
                            "decision": "continue",
                            "reason": (
                                f"[Verification-Before-Completion] Code files were modified ({shown}), "
                                "but NO fresh runtime/test/lint verification ran AFTER the final edit (`git status/diff/commit` does not count). "
                                "(1) Run fresh verification now and confirm existing mainline user flows & error-recovery paths still work; "
                                "(2) If live verification is genuinely blocked in this environment, disclose it explicitly under 'Completed but Unverified' without overconfident claims."
                            ),
                        },
                        ensure_ascii=False,
                    )
                )
                return

    print(json.dumps({"decision": "allow"}))


def main() -> None:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:
        print("{}")
        return

    if not isinstance(payload, dict):
        print("{}")
        return

    event = str(payload.get("hookEventName") or "")
    if event == "Stop" or "terminationReason" in payload:
        handle_stop(payload)
    else:
        handle_post_tool_use(payload)


if __name__ == "__main__":
    main()
