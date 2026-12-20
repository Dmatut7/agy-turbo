#!/usr/bin/env python3
"""Shared external Auto-Memory store for AGY Turbo (stored outside Git).

- Keeps per-repo persistent memory under ~/.gemini/config/memory/<slug>-<sha1[:8]>/MEMORY.md (<=200 lines / 10 KB).
- Keeps optional cross-project preferences under ~/.gemini/config/memory/_global/MEMORY.md (<=80 lines / 4 KB).
- Never pollutes project Git repositories or creates ad-hoc docs/XX-*.md sprawl.
- Tracks consolidation metadata (.meta.json) to trigger gentle periodic cleanup (>150L or >=24h, debounced 6h).
- Provides head+tail clipping (35% head + 65% newest tail) for large decision docs so newest decisions are never cut off.
"""

import hashlib
import json
import os
import re
import time

MEMORY_ROOT = os.environ.get("AGY_TURBO_MEMORY_DIR", "").strip() or os.path.expanduser("~/.gemini/config/memory")
GLOBAL_MEMORY_FILE = os.path.join(MEMORY_ROOT, "_global", "MEMORY.md")
GLOBAL_MAX_LINES = 80
GLOBAL_MAX_BYTES = 4000
MAX_MEMORY_LINES = 200
MAX_MEMORY_BYTES = 10000
CONSOLIDATE_LINE_THRESHOLD = 150
CONSOLIDATE_INTERVAL_SEC = 24 * 3600.0
CONSOLIDATE_NUDGE_COOLDOWN_SEC = 6 * 3600.0
CONSOLIDATE_MIN_LINES_FOR_TIME = 15


def workspace_roots_from_payload(payload: dict) -> list:
    home_abs = os.path.abspath(os.path.expanduser("~"))
    roots = []
    for key in ("workspacePaths", "workspaceRoots"):
        for p in payload.get(key) or []:
            if isinstance(p, str) and p and os.path.isdir(p) and p not in roots:
                if os.path.abspath(p) not in (home_abs, "/"):
                    roots.append(p)
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd and os.path.isdir(cwd) and cwd not in roots:
        if os.path.abspath(cwd) not in (home_abs, "/"):
            roots.append(cwd)
    return roots[:2]


def memory_dir_for(root: str) -> str:
    real = os.path.realpath(root)
    base = os.path.basename(os.path.normpath(real)) or "repo"
    safe = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", base).strip("_") or "repo"
    digest = hashlib.sha1(real.encode("utf-8", errors="ignore")).hexdigest()[:8]
    return os.path.join(MEMORY_ROOT, f"{safe[:40]}-{digest}")


def memory_file_for(root: str) -> str:
    return os.path.join(memory_dir_for(root), "MEMORY.md")


def _meta_path_for(root: str) -> str:
    return os.path.join(memory_dir_for(root), ".meta.json")


def _load_json(path: str) -> dict:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json(path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def clip_doc(text: str, limit: int, head_and_tail: bool = False) -> tuple:
    """Return (clipped_text, was_truncated). head_and_tail keeps 35% head + 65% newest tail."""
    if len(text) <= limit:
        return text, False
    if head_and_tail:
        head = int(limit * 0.35)
        tail = max(0, limit - head - 32)
        return text[:head].rstrip() + "\n...(middle history omitted)...\n" + text[-tail:].lstrip(), True
    return text[:limit].rstrip() + "\n...(truncated)...", True


def _read_capped_memory(fp: str, max_lines: int, max_bytes: int) -> tuple:
    """Return (clipped_text, total_lines, was_truncated) for a memory markdown file."""
    if not os.path.isfile(fp):
        return "", 0, False
    try:
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return "", 0, False
    total_lines = len(lines)
    if total_lines == 0:
        return "", 0, False
    txt = "".join(lines[:max_lines]).strip()
    trunc = total_lines > max_lines
    raw_b = txt.encode("utf-8", errors="ignore")
    if len(raw_b) > max_bytes:
        txt = raw_b[:max_bytes].decode("utf-8", errors="ignore").rstrip()
        trunc = True
    return txt, total_lines, trunc


def read_memory_index(root: str) -> tuple:
    """Return (clipped_text, total_lines, was_truncated) for external project MEMORY.md."""
    return _read_capped_memory(memory_file_for(root), MAX_MEMORY_LINES, MAX_MEMORY_BYTES)


def read_global_memory() -> tuple:
    """Return (clipped_text, total_lines, was_truncated) for cross-project _global/MEMORY.md."""
    return _read_capped_memory(GLOBAL_MEMORY_FILE, GLOBAL_MAX_LINES, GLOBAL_MAX_BYTES)


def check_consolidation_nudge(root: str, now: float = None) -> str:
    """Return a 1-line maintenance nudge if MEMORY.md needs pruning/consolidation (debounced 6h)."""
    fp = memory_file_for(root)
    if not os.path.isfile(fp):
        return ""
    now = time.time() if now is None else now
    try:
        mtime = os.path.getmtime(fp)
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            line_count = sum(1 for _ in f)
    except OSError:
        return ""
    if line_count == 0:
        return ""

    mp = _meta_path_for(root)
    meta = _load_json(mp)
    last_cons = float(meta.get("last_consolidated_ts") or mtime)
    last_nudge = float(meta.get("last_nudge_ts") or 0)

    if last_nudge > 0 and mtime > last_nudge and line_count <= CONSOLIDATE_LINE_THRESHOLD:
        meta["last_consolidated_ts"] = mtime
        meta["last_nudge_ts"] = 0
        meta["lines"] = line_count
        _save_json(mp, meta)
        return ""

    if now - last_nudge < CONSOLIDATE_NUDGE_COOLDOWN_SEC:
        return ""

    reason = ""
    if line_count > CONSOLIDATE_LINE_THRESHOLD:
        reason = f"reached {line_count} lines (over {CONSOLIDATE_LINE_THRESHOLD}-line budget)"
    elif line_count >= CONSOLIDATE_MIN_LINES_FOR_TIME and now - last_cons >= CONSOLIDATE_INTERVAL_SEC:
        hours = int((now - last_cons) // 3600)
        reason = f"not consolidated for {hours}h ({line_count} lines)"

    if not reason:
        return ""

    meta["last_nudge_ts"] = now
    meta["last_consolidated_ts"] = last_cons
    meta["lines"] = line_count
    _save_json(mp, meta)
    return (
        f"[Memory Consolidation] Project memory `{fp}` {reason}. "
        f"Before wrapping up, merge duplicates, prune stale entries for removed files, "
        f"convert relative dates to absolute YYYY-MM-DD dates, and keep it <={CONSOLIDATE_LINE_THRESHOLD} lines (outside Git)."
    )


def collect_project_memory_text(root: str, include_missing_hint: bool = False, max_chars: int = 5200) -> str:
    """Collect external MEMORY.md + key project decision docs (head+tail clipped) for one workspace."""
    base = os.path.basename(os.path.normpath(root)) or root
    mem_fp = memory_file_for(root)
    chunks = []
    used = 0

    mem_txt, mem_lines, mem_trunc = read_memory_index(root)
    if mem_txt:
        clipped, _ = clip_doc(mem_txt, min(3200, max_chars), head_and_tail=True)
        note = (
            f"\n({mem_lines} lines total, truncated; full file at `{mem_fp}`; treat memory as hints and verify current code before editing)"
            if mem_trunc
            else "\n(treat memory as hints and verify current code before editing)"
        )
        block = f"=== [{base}] Auto-Memory MEMORY.md (outside Git) ===\n{clipped}{note}"
        chunks.append(block)
        used += len(block) + 2
    elif include_missing_hint:
        chunks.append(
            f"- Project `{base}` external memory path: `{mem_fp}` (outside Git, keep <={MAX_MEMORY_LINES} lines; "
            f"record user preferences, corrections, and confirmed decisions here with YYYY-MM-DD dates instead of creating ad-hoc docs)."
        )
        used += len(chunks[-1]) + 2

    candidates = [
        (".agy-memory.md", 2600, True),
        ("docs/DECISIONS.md", 2200, True),
        ("DECISIONS.md", 2200, True),
        ("docs/00-决定文档.md", 2200, True),
        ("决定记录.md", 2200, True),
    ]
    core_dir = os.path.join(root, "docs", "core")
    if os.path.isdir(core_dir):
        try:
            for fn in sorted(os.listdir(core_dir)):
                if fn.endswith(".md") and any(k in fn for k in ("DECISION", "决定", "红线", "记忆")):
                    candidates.append((os.path.join("docs", "core", fn), 2200, True))
                    break
        except OSError:
            pass
    has_agents = os.path.isfile(os.path.join(root, "AGENTS.md")) or os.path.isfile(
        os.path.join(root, "GEMINI.md")
    )
    if not has_agents:
        candidates.append(("CLAUDE.md", 1800, False))

    for rel, cap, ht in candidates:
        fp = os.path.join(root, rel)
        if not os.path.isfile(fp):
            continue
        rem = max_chars - used
        if rem < 250:
            break
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                raw_txt = f.read(160000).strip()
        except OSError:
            continue
        if not raw_txt:
            continue
        clipped, trunc = clip_doc(raw_txt, min(cap, rem), head_and_tail=ht)
        note = f"\n(full file at `{fp}`; read exact sections before relying on truncated history)" if trunc else ""
        block = f"=== [{base}] {rel} ===\n{clipped}{note}"
        chunks.append(block)
        used += len(block) + 2

    return "\n\n".join(chunks)
