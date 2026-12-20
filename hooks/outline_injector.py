#!/usr/bin/env python3
"""PreInvocation hook: zero-overhead delivery of:
1. Post-compaction persistent memory recovery (_global/MEMORY.md + project MEMORY.md + head+tail decision docs, once per CHECKPOINT).
2. Queued big-file (>800L) symbol outlines (from read_expander.py).
3. Anti-black-box progress nudge every 4 silent consecutive tool rounds (human-readable inline status; skips background /swarm workers).
4. Periodic MEMORY.md consolidation nudge on turn start when >150 lines or >=24h stale (debounced 6h).
"""

import json
import os
import sys

HOOKS_DIR = os.path.dirname(os.path.abspath(__file__))
if HOOKS_DIR not in sys.path:
    sys.path.insert(0, HOOKS_DIR)

from memory_store import (
    GLOBAL_MEMORY_FILE,
    _load_json,
    _save_json,
    check_consolidation_nudge,
    collect_project_memory_text,
    read_global_memory,
    workspace_roots_from_payload,
)

MAX_TOTAL_CHARS = 18000
MAX_MEMORY_CHARS = 5200
TAIL_SCAN_BYTES = 512 * 1024
PROGRESS_INTERVAL_ROUNDS = 4
SILENT_LOOKBACK_ROUNDS = 4


def _read_tail_bytes(path: str, limit: int = TAIL_SCAN_BYTES) -> bytes:
    if not path or not os.path.isfile(path):
        return b""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > limit:
                f.seek(size - limit)
                raw = f.read()
                nl = raw.find(b"\n")
                return raw[nl + 1 :] if nl != -1 else b""
            return f.read()
    except OSError:
        return b""


def _latest_checkpoint_id(raw: bytes) -> str:
    if b'"CHECKPOINT"' not in raw:
        return ""
    last_id = ""
    for line in raw.splitlines():
        if b'"CHECKPOINT"' not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("type") == "CHECKPOINT":
            last_id = f"{obj.get('step_index', '')}|{obj.get('created_at', '')}"
    return last_id


def _clean_arg_str(val) -> str:
    s = str(val or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            s = str(json.loads(s))
        except Exception:
            s = s[1:-1]
    return " ".join(s.split())


def _is_swarm_worker(transcript_path: str, tail_raw: bytes) -> bool:
    """Detect background /swarm workers (report to board, never directly to user chat pane)."""
    if not tail_raw:
        return False
    if (
        b'"read_board"' not in tail_raw
        and b'"post_message"' not in tail_raw
        and b'"swarm_wait"' not in tail_raw
    ):
        return False
    if not transcript_path or not os.path.isfile(transcript_path):
        return False
    try:
        with open(transcript_path, "rb") as f:
            head = f.read(32768)
        return b'"USER_EXPLICIT"' not in head
    except OSError:
        return False


def _silent_progress_summary(raw: bytes) -> tuple:
    """If last SILENT_LOOKBACK_ROUNDS PLANNER_RESPONSE steps had no visible text,
    return (is_silent, human_readable_user_line). Never emit raw internal tool names.
    """
    if not raw:
        return False, ""
    lines = raw.splitlines()
    checked = 0
    focus = ""
    active_step = ""
    summaries = []
    files = []

    for line in reversed(lines):
        if b'"USER_INPUT"' in line:
            try:
                if json.loads(line).get("type") == "USER_INPUT":
                    break
            except Exception:
                pass
        if b'"PLANNER_RESPONSE"' not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        txt = str(obj.get("content") or obj.get("response") or "").strip()
        if txt:
            return False, ""
        checked += 1
        for tc in obj.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            name = str(tc.get("name") or "")
            args = tc.get("args") or {}
            if not isinstance(args, dict):
                continue
            if name == "update_focus" and not focus:
                f_txt = _clean_arg_str(args.get("focus"))
                if f_txt:
                    focus = f_txt[:48]
            elif name == "update_steps" and not active_step:
                st = args.get("steps")
                if isinstance(st, str):
                    try:
                        st = json.loads(st)
                    except Exception:
                        st = []
                if isinstance(st, list):
                    for item in st:
                        if isinstance(item, dict) and item.get("status") == "in_progress":
                            t_txt = _clean_arg_str(item.get("title"))
                            if t_txt:
                                active_step = t_txt[:48]
                                break
            tsum = _clean_arg_str(args.get("toolSummary"))
            if tsum and tsum not in summaries and len(summaries) < 2:
                summaries.append(tsum[:36])
            for pk in ("Path", "path", "TargetFile"):
                pv = _clean_arg_str(args.get(pk))
                if pv:
                    bn = os.path.basename(pv)
                    if bn and bn not in files and len(files) < 3:
                        files.append(bn)
        if checked >= SILENT_LOOKBACK_ROUNDS:
            break

    if checked < SILENT_LOOKBACK_ROUNDS:
        return False, ""

    parts = []
    headline = focus or active_step
    if headline:
        parts.append(headline)
    elif summaries:
        parts.append(" / ".join(summaries))
    if files:
        parts.append(f"files: {', '.join(files)}")
    if not parts:
        return True, ""
    return True, " · ".join(parts)


def _collect_memory_block(payload: dict, tail_raw: bytes) -> str:
    art = payload.get("artifactDirectoryPath")
    if not isinstance(art, str) or not art or not tail_raw:
        return ""
    ckpt_id = _latest_checkpoint_id(tail_raw)
    if not ckpt_id:
        return ""

    scratch = os.path.join(art, "scratch")
    state_path = os.path.join(scratch, ".agy_compact_mem.json")
    state = _load_json(state_path)
    if state.get("last_ckpt") == ckpt_id:
        return ""

    try:
        os.makedirs(scratch, exist_ok=True)
    except OSError:
        return ""
    _save_json(state_path, {"last_ckpt": ckpt_id})

    roots = workspace_roots_from_payload(payload)
    chunks = []
    used = 0
    g_txt, g_lines, g_trunc = read_global_memory()
    if g_txt:
        gnote = f"\n({g_lines} lines total, truncated; full file at `{GLOBAL_MEMORY_FILE}`)" if g_trunc else ""
        gblock = f"=== [Global] Auto-Memory _global/MEMORY.md ===\n{g_txt}{gnote}"
        chunks.append(gblock)
        used += len(gblock) + 2

    for root in roots:
        rem = MAX_MEMORY_CHARS - used
        if rem < 250:
            break
        block = collect_project_memory_text(root, include_missing_hint=False, max_chars=rem)
        if block:
            chunks.append(block)
            used += len(block) + 2

    if not chunks:
        return ""

    return (
        "[Post-Compaction Memory Recovery]\n"
        "Context compaction just completed. Persistent auto-memory and latest decision docs have been restored below "
        "(treat memory as hints and verify current code before editing):\n\n"
        + "\n\n".join(chunks)
    )


def _collect_consolidation_nudge(payload: dict) -> str:
    if payload.get("invocationNum") != 0:
        return ""
    nudges = []
    for root in workspace_roots_from_payload(payload):
        n = check_consolidation_nudge(root)
        if n:
            nudges.append(n)
    return "\n".join(nudges)


def _collect_progress_nudge(payload: dict, tail_raw: bytes, transcript_path: str = "") -> tuple:
    """Return (model_system_msg, human_readable_user_md) when silently running >=4 tool rounds."""
    inv = payload.get("invocationNum")
    if not isinstance(inv, int) or inv < PROGRESS_INTERVAL_ROUNDS or inv % PROGRESS_INTERVAL_ROUNDS != 0:
        return "", ""
    if _is_swarm_worker(transcript_path, tail_raw):
        return "", ""
    is_silent, human_line = _silent_progress_summary(tail_raw)
    if not is_silent:
        return "", ""
    model_msg = (
        f"[Progress Visibility] You have run {inv} consecutive silent tool rounds without updating the user. "
        "Output 1 concise plain-language sentence summarizing what you just finished/found and what is next "
        "(never dump raw tool names), then continue your tool calls in the same turn."
    )
    user_md = f"> Working on: {human_line}" if human_line else ""
    return model_msg, user_md


def _collect_outline_block(payload: dict) -> str:
    art = payload.get("artifactDirectoryPath")
    if not isinstance(art, str) or not art:
        return ""
    pend_dir = os.path.join(art, "scratch", ".agy_outlines_pending")
    if not os.path.isdir(pend_dir):
        return ""
    try:
        names = sorted(n for n in os.listdir(pend_dir) if n.endswith(".txt"))
    except OSError:
        return ""
    if not names:
        return ""

    blocks = []
    used = 0
    for name in names:
        fp = os.path.join(pend_dir, name)
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read().strip()
            os.remove(fp)
        except OSError:
            continue
        if not txt:
            continue
        if used + len(txt) > MAX_TOTAL_CHARS and blocks:
            continue
        blocks.append(txt)
        used += len(txt)

    if not blocks:
        return ""

    header = (
        "[Large-File Symbol Directory]\n"
        "The following newly-read files exceed 800 lines. Review existing classes/functions/routes "
        "(with line numbers) before writing new code to avoid reinventing existing helpers:\n\n"
    )
    return header + "\n\n".join(blocks)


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

    tp = str(payload.get("transcriptPath") or "")
    tail_raw = _read_tail_bytes(tp) if tp else b""

    prog_msg, prog_user_md = _collect_progress_nudge(payload, tail_raw, tp)
    parts = []
    for block in (
        _collect_memory_block(payload, tail_raw),
        _collect_outline_block(payload),
        prog_msg,
        _collect_consolidation_nudge(payload),
    ):
        if block:
            parts.append(block)

    if not parts and not prog_user_md:
        print("{}")
        return

    sm = {"systemMessage": "\n\n".join(parts)}
    if prog_user_md:
        sm["metadata"] = {"user_markdown": prog_user_md}
    out = {
        "injectSteps": [{"systemMessage": sm}],
        "terminationBehavior": "",
    }
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
