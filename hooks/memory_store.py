#!/usr/bin/env python3
"""Shared two-tier external Auto-Memory store for AGY Turbo (stored outside Git).

Two-tier unlimited-capacity architecture (inspired by Claude Code):
- `MEMORY.md` is a lightweight table-of-contents index (1 line per topic + filename + summary; <=200 lines).
- Detailed topic files (`<topic>.md` in the same directory) have NO cap on count or length.
- Automatically discovers unlisted `*.md` topic files so nothing is ever orphaned.
- Computes a <1ms stat-only fingerprint for zero-overhead cross-window & subagent hot-sync on turn start.
"""

import hashlib
import json
import os
import re
import time

MEMORY_ROOT = os.environ.get("AGY_TURBO_MEMORY_DIR", "").strip() or os.path.expanduser("~/.gemini/config/memory")
GLOBAL_MEMORY_DIR = os.path.join(MEMORY_ROOT, "_global")
GLOBAL_MEMORY_FILE = os.path.join(GLOBAL_MEMORY_DIR, "MEMORY.md")
GLOBAL_MAX_LINES = 80
GLOBAL_MAX_BYTES = 4000
MAX_MEMORY_LINES = 200
MAX_MEMORY_BYTES = 12000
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
    """Return (clipped_text, total_lines, was_truncated) for a memory index markdown file."""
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


def _extract_topic_summary(fp: str) -> str:
    """Read YAML frontmatter `description:` or first heading/non-empty line from a topic file."""
    try:
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            head = f.read(1600)
    except OSError:
        return ""
    lines = head.splitlines()
    if lines and lines[0].strip() == "---":
        for ln in lines[1:25]:
            s = ln.strip()
            if s == "---":
                break
            if s.lower().startswith("description:"):
                val = s.split(":", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val[:96]
    in_fm = bool(lines and lines[0].strip() == "---")
    for ln in lines[1:] if in_fm else lines:
        s = ln.strip()
        if in_fm:
            if s == "---":
                in_fm = False
            continue
        if not s:
            continue
        s = s.lstrip("#").strip()
        if s:
            return s[:96]
    return ""


def list_topic_files(mem_dir: str) -> list:
    """Return sorted list of (rel_name, abs_path, summary) for topic *.md files (excluding MEMORY.md)."""
    if not mem_dir or not os.path.isdir(mem_dir):
        return []
    found = []
    scan_dirs = [(mem_dir, "")]
    topics_sub = os.path.join(mem_dir, "topics")
    if os.path.isdir(topics_sub):
        scan_dirs.append((topics_sub, "topics/"))
    for dpath, prefix in scan_dirs:
        try:
            names = sorted(os.listdir(dpath))
        except OSError:
            continue
        for fn in names:
            if not fn.endswith(".md") or fn.startswith("."):
                continue
            if not prefix and fn.upper() == "MEMORY.MD":
                continue
            fp = os.path.join(dpath, fn)
            if not os.path.isfile(fp):
                continue
            found.append((prefix + fn, fp, _extract_topic_summary(fp)))
    return found


def _format_memory_dir_block(title: str, mem_dir: str, max_lines: int, max_bytes: int, read_only: bool = False) -> str:
    """Format a two-tier memory directory (MEMORY.md index + any unlisted topic *.md files)."""
    if not mem_dir or not os.path.isdir(mem_dir):
        return ""
    idx_fp = os.path.join(mem_dir, "MEMORY.md")
    idx_txt, idx_lines, idx_trunc = _read_capped_memory(idx_fp, max_lines, max_bytes)
    topics = list_topic_files(mem_dir)
    if not idx_txt and not topics:
        return ""

    parts = []
    if idx_txt:
        parts.append(idx_txt)
        if idx_trunc:
            parts.append(f"(index has {idx_lines} lines total, truncated; full index at `{idx_fp}`)")

    unlisted = [
        (rel, fp, summ) for rel, fp, summ in topics
        if rel not in idx_txt and os.path.basename(rel) not in idx_txt
    ]
    if unlisted:
        ul_lines = ["[Unlisted Topic Files (auto-discovered, read_file on demand)]"]
        for rel, fp, summ in unlisted[:40]:
            ul_lines.append(f"- `{rel}` — {summ}" if summ else f"- `{rel}`")
        if len(unlisted) > 40:
            ul_lines.append(f"- ... ({len(unlisted) - 40} more files in `{mem_dir}`)")
        parts.append("\n".join(ul_lines))

    topic_note = f"{len(topics)} topic file(s)" if topics else "no split topic files yet"
    mode_tag = "read-only bridge" if read_only else "outside Git"
    footer = (
        f"(dir: `{mem_dir}` | {topic_note} | {mode_tag}; "
        "main & subagents: `read_file` relevant topic `.md` files whenever details are missing from context, and verify current source before editing)"
    )
    return f"=== {title} ===\n" + "\n\n".join(parts) + f"\n{footer}"


def memory_fingerprint(roots: list) -> str:
    """Fast (<1ms) stat-only fingerprint across _global and project memory dirs."""
    entries = []
    dirs = [GLOBAL_MEMORY_DIR]
    for root in roots:
        dirs.append(memory_dir_for(root))
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        scan = [d]
        tsub = os.path.join(d, "topics")
        if os.path.isdir(tsub):
            scan.append(tsub)
        for sd in scan:
            try:
                for fn in sorted(os.listdir(sd)):
                    if not fn.endswith(".md") or fn.startswith("."):
                        continue
                    fp = os.path.join(sd, fn)
                    try:
                        st = os.stat(fp)
                        entries.append(f"{fp}|{st.st_mtime_ns}|{st.st_size}")
                    except OSError:
                        continue
            except OSError:
                continue
    if not entries:
        return ""
    return hashlib.sha1("\n".join(entries).encode("utf-8", errors="ignore")).hexdigest()[:10]


def read_memory_index(root: str) -> tuple:
    """Return (clipped_text, total_lines, was_truncated) for external project MEMORY.md."""
    return _read_capped_memory(memory_file_for(root), MAX_MEMORY_LINES, MAX_MEMORY_BYTES)


def read_global_memory() -> tuple:
    """Return (clipped_text, total_lines, was_truncated) for cross-project _global/MEMORY.md."""
    return _read_capped_memory(GLOBAL_MEMORY_FILE, GLOBAL_MAX_LINES, GLOBAL_MAX_BYTES)


def check_consolidation_nudge(root: str, now: float = None) -> str:
    """Return a 1-line maintenance nudge if MEMORY.md index needs pruning/consolidation (debounced 6h)."""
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
        reason = f"index reached {line_count} lines (over {CONSOLIDATE_LINE_THRESHOLD}-line index target)"
    elif line_count >= CONSOLIDATE_MIN_LINES_FOR_TIME and now - last_cons >= CONSOLIDATE_INTERVAL_SEC:
        hours = int((now - last_cons) // 3600)
        reason = f"index not consolidated for {hours}h ({line_count} lines)"

    if not reason:
        return ""

    meta["last_nudge_ts"] = now
    meta["last_consolidated_ts"] = last_cons
    meta["lines"] = line_count
    _save_json(mp, meta)
    return (
        f"[Memory Consolidation] Project memory index `{fp}` {reason}. "
        f"Move long prose into sibling `<topic>.md` files (unlimited count/size), prune stale entries, "
        f"and keep `MEMORY.md` as a concise <= {CONSOLIDATE_LINE_THRESHOLD}-line index (outside Git)."
    )


def collect_global_memory_block(include_missing_hint: bool = False) -> str:
    block = _format_memory_dir_block(
        "[Global] Auto-Memory Directory _global",
        GLOBAL_MEMORY_DIR,
        GLOBAL_MAX_LINES,
        GLOBAL_MAX_BYTES,
        read_only=False,
    )
    if block:
        return block
    if include_missing_hint:
        return (
            f"- Global cross-project memory directory: `{GLOBAL_MEMORY_DIR}` "
            f"(index `{GLOBAL_MEMORY_FILE}` <={GLOBAL_MAX_LINES} lines; put long topics in sibling `.md` files with no length cap)."
        )
    return ""


def collect_project_memory_text(
    root: str,
    include_missing_hint: bool = False,
    include_decision_docs: bool = True,
    max_chars: int = 5600,
) -> str:
    """Collect two-tier external memory (MEMORY.md index + unlisted topics + read-only Claude bridge) + decision docs."""
    base = os.path.basename(os.path.normpath(root)) or root
    mem_dir = memory_dir_for(root)
    mem_fp = memory_file_for(root)
    chunks = []
    used = 0

    proj_block = _format_memory_dir_block(
        f"[{base}] Two-Tier Auto-Memory Directory",
        mem_dir,
        MAX_MEMORY_LINES,
        MAX_MEMORY_BYTES,
        read_only=False,
    )
    if proj_block:
        clipped, _ = clip_doc(proj_block, min(3600, max_chars), head_and_tail=True)
        chunks.append(clipped)
        used += len(clipped) + 2
    elif include_missing_hint:
        hint = (
            f"- Project `{base}` two-tier memory directory: `{mem_dir}` "
            f"(keep `{mem_fp}` as a concise <= {MAX_MEMORY_LINES}-line index; store detailed decisions/gotchas in sibling `<topic>.md` files with no count/size cap, outside Git)."
        )
        chunks.append(hint)
        used += len(hint) + 2

    if not include_decision_docs:
        return "\n\n".join(chunks)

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
