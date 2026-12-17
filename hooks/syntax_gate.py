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
import shutil
import subprocess
import sys
import time

MAX_FILE_BYTES = 5 * 1024 * 1024
SUPPORTED_EXTS = {".py", ".json", ".sh", ".js", ".mjs"}
TRANSCRIPT_TAIL_BYTES = 512 * 1024
STOP_DEDUP_TTL_SEC = 600.0

READONLY_USER_CUES = (
    "read-only", "read only", "don't edit", "do not edit", "just explain", "investigate only",
    "先聊聊", "只读", "先不要改", "别改代码", "先给方案", "先讨论",
    "不改代码", "调查一下", "研究一下", "研究哦", "先别动", "别动手",
)
NO_COMMIT_CUES = (
    "don't commit", "do not commit", "no commit", "without committing",
    "不要提交", "别提交", "先不提交", "不提交",
)
WAIT_FOR_USER_CUES = (
    "please confirm", "would you like", "let me know", "waiting for user", "need your input",
    "please log in", "please sign in", "manual action required", "cannot proceed",
    "BLOCKED", "PAYMENT_REQUIRED",
    "请确认", "请拍板", "等你拍板", "等你确认", "确认要", "要不要",
    "是否需要", "需要你", "请先", "扫码登录", "请登录", "需要人工",
    "手动完成", "无法继续", "等待用户", "等待你", "确认是否", "请告知",
)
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
            r = subprocess.run([bash, "-n", path], capture_output=True, text=True, timeout=3)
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
            r = subprocess.run([node, "--check", path], capture_output=True, text=True, timeout=4)
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip().splitlines()
                return "JS syntax error: " + " | ".join(err[:4])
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


def extract_turn_state(steps: list, fallback_user_input: str) -> dict:
    """Extract current-turn update_steps, last assistant reply, and last user text."""
    last_user_idx = -1
    last_user_text = fallback_user_input or ""
    for i in range(len(steps) - 1, -1, -1):
        if steps[i].get("type") == "USER_INPUT":
            last_user_idx = i
            if not last_user_text:
                last_user_text = str(steps[i].get("content") or "")
            break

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
        "last_user_text": last_user_text,
        "last_reply": last_reply,
        "current_steps": current_steps,
        "last_user_idx": last_user_idx,
    }


def _stringify_output_value(val) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, (dict, list)):
        try:
            return json.dumps(val, ensure_ascii=False)
        except Exception:
            return str(val)
    return str(val)


def _extract_output_blobs(step: dict) -> list:
    blobs = []
    for key in ("content", "output", "response", "result"):
        if key in step:
            blob = _stringify_output_value(step.get(key))
            if blob:
                blobs.append(blob)
    return blobs


def _flag_is_true(blob: str, key: str) -> bool:
    return re.search(rf'(?<![\w])["\']?{re.escape(key)}["\']?\s*[:=]\s*true\b', blob, re.IGNORECASE) is not None


def _flag_is_zero(blob: str, key: str) -> bool:
    return re.search(rf'(?<![\w])["\']?{re.escape(key)}["\']?\s*[:=]\s*0\b(?!\.\d)', blob, re.IGNORECASE) is not None


def _status_is_completed(blob: str) -> bool:
    return re.search(r'(?<![\w])["\']?status["\']?\s*[:=]\s*["\']?completed\b', blob, re.IGNORECASE) is not None


def _try_parse_json_dict(blob: str):
    s = blob.strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass
    return None


def _blob_has_pending_wake(blob: str) -> bool:
    obj = _try_parse_json_dict(blob)
    if obj is not None:
        if obj.get("wakeArmed") is not True:
            return False
        if obj.get("ready") is True:
            return False
        if obj.get("pendingCount") == 0:
            return False
        if str(obj.get("status") or "").lower() == "completed":
            return False
        return True
    if not _flag_is_true(blob, "wakeArmed"):
        return False
    if _flag_is_true(blob, "ready"):
        return False
    if _flag_is_zero(blob, "pendingCount"):
        return False
    if _status_is_completed(blob):
        return False
    return True


def has_pending_external_wake(steps: list, last_user_idx: int) -> bool:
    """Return True if this turn's latest tool outputs explicitly await an external push wake.

    Looks at the last PLANNER_RESPONSE with tool_calls after `last_user_idx`, then inspects
    tool output/result records after it. Each blob is judged independently (preferring
    top-level JSON fields so a partially-completed batch with `results[0].status == "completed"`
    does not cancel a still-pending top-level `wakeArmed: true`).
    """
    if not isinstance(steps, list) or not steps:
        return False

    last_tc_idx = -1
    for i in range(len(steps) - 1, last_user_idx, -1):
        s = steps[i]
        if not isinstance(s, dict):
            continue
        if s.get("type") == "PLANNER_RESPONSE" and s.get("tool_calls"):
            last_tc_idx = i
            break
    if last_tc_idx < 0:
        return False

    blobs = []
    for i in range(last_tc_idx + 1, len(steps)):
        s = steps[i]
        if not isinstance(s, dict):
            continue
        if s.get("type") in ("PLANNER_RESPONSE", "USER_INPUT"):
            continue
        blobs.extend(_extract_output_blobs(s))
    if not blobs:
        return False

    return any(_blob_has_pending_wake(blob) for blob in blobs)


def is_waiting_for_user(reply: str, user_text: str) -> bool:
    """Return True if user asked for discussion/read-only OR reply explicitly asks/waits on user."""
    user_low = (user_text or "").lower()
    if any(cue in user_low for cue in READONLY_USER_CUES):
        return True
    tail = (reply or "").strip()[-600:]
    if not tail:
        return False
    tail_lower = tail.lower()
    for cue in WAIT_FOR_USER_CUES:
        if cue.lower() in tail_lower:
            return True
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    for ln in lines[-2:]:
        cleaned = ln.rstrip("*_`\"'”’）) ")
        if cleaned.endswith("?") or cleaned.endswith("？"):
            return True
    return False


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

    # 1. Syntax gate: always enforce live syntax validity for files edited in this session
    sfile = state_file_for(payload)
    state = load_state(sfile)
    if state:
        still_broken = {}
        for p in list(state.keys()):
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
    if payload.get("fullyIdle") is False:
        print(json.dumps({"decision": "allow"}))
        return

    steps = read_transcript_tail(str(payload.get("transcriptPath") or ""))
    if not steps:
        print(json.dumps({"decision": "allow"}))
        return

    turn = extract_turn_state(steps, str(payload.get("lastUserInput") or ""))
    last_reply = turn["last_reply"]
    last_user = turn["last_user_text"]
    current_steps = turn["current_steps"]
    last_user_idx = turn.get("last_user_idx", -1)
    unfinished = [
        f"- [{x.get('status')}] {x.get('title', '').strip()}"
        for x in current_steps
        if x.get("status") in ("in_progress", "pending")
    ]

    # 2A. /goal premature GOAL_COMPLETE check
    if "<!-- GOAL_COMPLETE -->" in last_reply and "<!-- GOAL_CANCELLED -->" not in last_reply:
        issues = []
        if unfinished:
            issues.append("Unfinished steps remain in your checklist:\n" + "\n".join(unfinished[:6]))
        repo_root = pick_repo_root(payload)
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
                        "reason": "Detected `/goal` completion marker with unfinished items — verify and wrap up before closing:\n" + reason_body,
                    },
                    ensure_ascii=False,
                )
            )
            return

    # 2B. Unfinished current-turn update_steps while fully idle & not asking user / blocked
    #     (also allow when tool outputs explicitly await an external async push wake)
    if (
        unfinished
        and not is_waiting_for_user(last_reply, last_user)
        and not has_pending_external_wake(steps, last_user_idx)
    ):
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
