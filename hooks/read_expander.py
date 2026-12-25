#!/usr/bin/env python3
"""PreToolUse & PostToolUse hook for read_file:
- Physically widen narrow code reads up to 800 lines / 36 KB raw (<=800L files) or 500 lines / 24 KB (>800L files).
- 20-minute widen cooldown so spot-checks on recently widened files stay compact (with inverted StartLine>EndLine fix).
- Deduplicate & prevent overlapping ranges across parallel read_file calls in the same 10s batch (atomic flock).
- Deduplicate cross-turn unchanged re-reads strictly on large prose docs (.md/.txt >=180L, >=120L/16KB window;
  never blocks cross-turn code/config re-verification; auto-clears on file mtime/size change or CHECKPOINT).
- Queue one-shot full-file symbol outlines for >800-line files (shared symbol_index.py).
"""

import hashlib
import json
import os
import sys
import time

try:
    import fcntl
except ImportError:
    fcntl = None

HOOKS_DIR = os.path.dirname(os.path.abspath(__file__))
OUTLINE_EXTS = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".php", ".vue", ".html"}

CODE_EXTS = {
    ".py", ".go", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".php", ".vue", ".svelte", ".html", ".css", ".scss",
    ".rs", ".java", ".kt", ".c", ".cpp", ".h", ".hpp",
    ".sh", ".zsh", ".rb",
}
DOC_DEDUP_EXTS = {
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sql", ".xml",
}
PROSE_DOC_DEDUP_EXTS = {".md", ".txt"}
DEDUP_EXTS = CODE_EXTS | DOC_DEDUP_EXTS

MAX_LINES = 800
MAX_RAW_BYTES = 36000
LARGE_FILE_MAX_LINES = 500
LARGE_FILE_MAX_RAW_BYTES = 24000
LARGE_ALREADY_WIDE_LINES = 360
LARGE_ALREADY_WIDE_BYTES = 18000
MAX_FILE_BYTES_TO_SCAN = 4 * 1024 * 1024
MAX_OUTLINE_ENTRIES = 220
MAX_OUTLINE_CHARS = 11000
BATCH_WINDOW_SEC = 10.0
WIDEN_COOLDOWN_SEC = 1200.0
WIDEN_SIZE_RESET_DELTA = 4096
SESSION_DEDUP_TTL_SEC = 1800.0
CROSS_TURN_DOC_MIN_FILE_LINES = 180
CROSS_TURN_DEDUP_MIN_LINES = 120
CROSS_TURN_DEDUP_MIN_BYTES = 16384
CKPT_TAIL_SCAN_BYTES = 512 * 1024


def _safe_print_json(obj: dict) -> None:
    txt = json.dumps(obj, ensure_ascii=False)
    sys.stdout.write(txt.encode("utf-8", errors="replace").decode("utf-8") + "\n")


def parse_int(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    if isinstance(val, str):
        s = val.strip().strip('"').strip("'")
        if s.isdigit():
            return int(s)
    return None


def latest_checkpoint_id(transcript_path: str) -> str:
    """Fast tail scan for latest CHECKPOINT ID (only invoked on potential cross-turn repeat)."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return ""
    try:
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as f:
            if size > CKPT_TAIL_SCAN_BYTES:
                f.seek(size - CKPT_TAIL_SCAN_BYTES)
                raw = f.read()
                nl = raw.find(b"\n")
                raw = raw[nl + 1 :] if nl != -1 else b""
            else:
                raw = f.read()
    except OSError:
        return ""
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


def compute_widened_range(line_bytes, orig_start, orig_end, min_line=1, max_line=None):
    """Expand [orig_start, orig_end] (1-based inclusive) within [min_line, max_line] up to MAX_LINES and MAX_RAW_BYTES."""
    total = len(line_bytes)
    if total == 0 or orig_start < 1 or orig_start > total:
        return None

    low_bound = max(1, min_line)
    high_bound = min(total, max_line) if max_line is not None else total
    if low_bound > high_bound:
        return None

    orig_start = max(low_bound, min(orig_start, high_bound))
    end_clamped = min(orig_end, high_bound) if orig_end >= orig_start else orig_start
    cur_span = end_clamped - orig_start + 1
    cur_bytes = sum(line_bytes[orig_start - 1 : end_clamped])

    bound_lines = high_bound - low_bound + 1
    bound_bytes = sum(line_bytes[low_bound - 1 : high_bound])
    if bound_lines <= MAX_LINES and bound_bytes <= MAX_RAW_BYTES:
        if orig_start == low_bound and end_clamped >= high_bound:
            return None
        return (low_bound, high_bound)

    if cur_span >= LARGE_ALREADY_WIDE_LINES or cur_bytes >= LARGE_ALREADY_WIDE_BYTES:
        return None
    if cur_span >= LARGE_FILE_MAX_LINES or cur_bytes >= LARGE_FILE_MAX_RAW_BYTES:
        return None

    s = orig_start
    e = end_clamped
    used_bytes = cur_bytes
    used_lines = cur_span

    step = 0
    while used_lines < LARGE_FILE_MAX_LINES and used_bytes < LARGE_FILE_MAX_RAW_BYTES:
        can_up = s > low_bound and (used_bytes + line_bytes[s - 2] <= LARGE_FILE_MAX_RAW_BYTES)
        can_down = e < high_bound and (used_bytes + line_bytes[e] <= LARGE_FILE_MAX_RAW_BYTES)
        if not can_up and not can_down:
            break
        prefer_down = (step % 9) in (0, 2, 4, 6, 8)
        if prefer_down and can_down:
            e += 1
            used_bytes += line_bytes[e - 1]
            used_lines += 1
        elif can_up:
            s -= 1
            used_bytes += line_bytes[s - 1]
            used_lines += 1
        elif can_down:
            e += 1
            used_bytes += line_bytes[e - 1]
            used_lines += 1
        step += 1

    if s == orig_start and e == end_clamped:
        return None
    return (s, e)


def merge_ranges(ranges):
    """Merge overlapping/adjacent [start, end] inclusive intervals."""
    if not ranges:
        return []
    ordered = sorted((int(a), int(b)) for a, b in ranges if a <= b)
    merged = [list(ordered[0])]
    for a, b in ordered[1:]:
        if a <= merged[-1][1] + 1:
            if b > merged[-1][1]:
                merged[-1][1] = b
        else:
            merged.append([a, b])
    return merged


def batch_paths_for(payload: dict):
    art = payload.get("artifactDirectoryPath")
    if not isinstance(art, str) or not art:
        return "", ""
    scratch = os.path.join(art, "scratch")
    try:
        os.makedirs(scratch, exist_ok=True)
    except OSError:
        return "", ""
    return (
        os.path.join(scratch, ".agy_read_batch.json"),
        os.path.join(scratch, ".agy_read_batch.lock"),
    )


def load_batch_state(cache_path: str, now: float) -> dict:
    data = {"files": {}, "dedup": {}, "widened": {}, "session_reads": {}, "last_ckpt": ""}
    if not os.path.isfile(cache_path):
        return data
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            files = raw.get("files") if isinstance(raw.get("files"), dict) else {}
            dedup = raw.get("dedup") if isinstance(raw.get("dedup"), dict) else {}
            widened = raw.get("widened") if isinstance(raw.get("widened"), dict) else {}
            sreads = raw.get("session_reads") if isinstance(raw.get("session_reads"), dict) else {}
            data["files"] = {
                k: v for k, v in files.items()
                if isinstance(v, dict) and now - float(v.get("ts", 0)) <= BATCH_WINDOW_SEC
            }
            data["dedup"] = {
                k: v for k, v in dedup.items()
                if isinstance(v, dict) and now - float(v.get("ts", 0)) <= BATCH_WINDOW_SEC * 3
            }
            data["widened"] = {
                k: v for k, v in widened.items()
                if isinstance(v, dict) and now - float(v.get("ts", 0)) <= WIDEN_COOLDOWN_SEC
            }
            data["session_reads"] = {
                k: v for k, v in sreads.items()
                if isinstance(v, dict) and now - float(v.get("ts", 0)) <= SESSION_DEDUP_TTL_SEC
            }
            data["last_ckpt"] = str(raw.get("last_ckpt") or "")
    except Exception:
        pass
    return data


def save_batch_state(cache_path: str, data: dict) -> None:
    try:
        tmp = f"{cache_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, cache_path)
    except OSError:
        pass


def _lock(fd):
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock(fd):
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def handle_post_tool_use(payload: dict) -> None:
    if payload.get("error"):
        print("{}")
        return
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_id = str(tool_call.get("id") or "")
    if not tool_id:
        print("{}")
        return
    cache_path, lock_path = batch_paths_for(payload)
    if not cache_path or not os.path.isfile(cache_path):
        print("{}")
        return

    now = time.time()
    entry = None
    try:
        with open(lock_path, "w") as lf:
            _lock(lf.fileno())
            try:
                data = load_batch_state(cache_path, now)
                entry = data["dedup"].pop(tool_id, None)
                if entry is not None:
                    save_batch_state(cache_path, data)
            finally:
                _unlock(lf.fileno())
    except OSError:
        print("{}")
        return

    if not isinstance(entry, dict):
        print("{}")
        return

    fname = entry.get("name") or "file"
    req_s, req_e = entry.get("req", [1, 1])
    cov_s, cov_e = entry.get("cov", [1, 1])
    kind = entry.get("kind") or "batch"
    if kind == "session":
        msg = (
            f"[read-dedup] Unchanged large doc re-read skipped: {fname} lines {req_s}-{req_e} "
            f"(file mtime/size unchanged; already covered in lines {cov_s}-{cov_e} earlier in this non-compacted session). "
            "Reuse the copy already in context, or request a narrow <120-line window if you need exact section verification."
        )
    else:
        msg = (
            f"[read-dedup] Duplicate same-batch read skipped: {fname} lines {req_s}-{req_e} "
            f"are already included in lines {cov_s}-{cov_e} returned by your parallel read_file call in this turn."
        )
    _safe_print_json({"overwriteResult": msg})


def maybe_queue_outline(path: str, ext: str, src: str, total_lines: int, payload: dict) -> None:
    if total_lines <= MAX_LINES or ext not in OUTLINE_EXTS:
        return
    art = payload.get("artifactDirectoryPath")
    if not isinstance(art, str) or not art:
        return

    try:
        mtime_ns = os.stat(path).st_mtime_ns
    except OSError:
        return

    key = hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]
    scratch = os.path.join(art, "scratch")
    seen_dir = os.path.join(scratch, ".agy_outlines_seen")
    pend_dir = os.path.join(scratch, ".agy_outlines_pending")
    os.makedirs(seen_dir, exist_ok=True)
    os.makedirs(pend_dir, exist_ok=True)

    seen_marker = os.path.join(seen_dir, f"{key}_{mtime_ns}")
    if os.path.exists(seen_marker):
        return

    if HOOKS_DIR not in sys.path:
        sys.path.insert(0, HOOKS_DIR)
    from symbol_index import extract_symbols

    entries = extract_symbols(src, ext, detailed=True)
    if not entries:
        return

    total_syms = len(entries)
    clipped = entries[:MAX_OUTLINE_ENTRIES]
    body_lines = [f"=== {path} ({total_lines} lines, {total_syms} symbols) ==="]
    used = len(body_lines[0])
    shown = 0
    for item in clipped:
        if used + len(item) + 1 > MAX_OUTLINE_CHARS:
            break
        body_lines.append(item)
        used += len(item) + 1
        shown += 1
    if total_syms > shown:
        body_lines.append(f"... ({total_syms - shown} more symbols omitted; use batch_search as needed)")

    try:
        with open(seen_marker, "w", encoding="utf-8") as f:
            f.write("")
        pend_path = os.path.join(pend_dir, f"{key}.txt")
        tmp_path = pend_path + f".{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write("\n".join(body_lines))
        os.replace(tmp_path, pend_path)
    except OSError:
        pass


def handle_pre_tool_use(payload: dict) -> None:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_id = str(tool_call.get("id") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    path = str(args.get("Path") or args.get("path") or "")
    if not path or not os.path.isfile(path):
        print("{}")
        return

    _, ext = os.path.splitext(path.lower())
    if ext not in DEDUP_EXTS:
        print("{}")
        return
    is_code = ext in CODE_EXTS

    try:
        st = os.stat(path)
        if st.st_size > MAX_FILE_BYTES_TO_SCAN:
            print("{}")
            return
        with open(path, "rb") as f:
            raw_bytes = f.read()
    except OSError:
        print("{}")
        return

    if b"\x00" in raw_bytes[:4096]:
        print("{}")
        return

    lines_b = raw_bytes.splitlines(keepends=True)
    line_bytes = [len(lb) for lb in lines_b]
    total_lines = len(line_bytes)
    if total_lines == 0:
        print("{}")
        return

    if is_code and total_lines > MAX_LINES and ext in OUTLINE_EXTS:
        try:
            src_text = raw_bytes.decode("utf-8", errors="replace")
            maybe_queue_outline(path, ext, src_text, total_lines, payload)
        except Exception:
            pass

    byte_offset = parse_int(args.get("ByteOffset") or args.get("byteOffset"))
    if byte_offset and byte_offset > 0:
        print("{}")
        return

    orig_start = parse_int(args.get("StartLine") or args.get("startLine"))
    orig_end = parse_int(args.get("EndLine") or args.get("endLine"))
    swapped_range = False
    if orig_start is not None and orig_end is not None and orig_start > orig_end:
        orig_start, orig_end = orig_end, orig_start
        swapped_range = True
    has_explicit_range = not (orig_start is None and orig_end is None)

    req_start = max(1, min(orig_start or 1, total_lines))
    if has_explicit_range:
        req_end = min(total_lines, orig_end if orig_end is not None else total_lines)
        if req_end < req_start:
            req_end = req_start
    else:
        req_end = req_start
        acc = 0
        for idx in range(req_start - 1, min(total_lines, req_start - 1 + MAX_LINES)):
            if acc + line_bytes[idx] > 40000 and idx > req_start - 1:
                break
            acc += line_bytes[idx]
            req_end = idx + 1

    req_span = req_end - req_start + 1
    req_bytes = sum(line_bytes[req_start - 1 : req_end])
    start_key = "startLine" if "startLine" in args and "StartLine" not in args else "StartLine"
    end_key = "endLine" if "endLine" in args and "EndLine" not in args else "EndLine"

    real_path = os.path.realpath(path)
    file_key = f"{real_path}|{st.st_mtime_ns}|{st.st_size}"
    cache_path, lock_path = batch_paths_for(payload)
    tp = str(payload.get("transcriptPath") or "")

    def plan_with_existing(existing_ranges, skip_widen=False):
        for a, b in existing_ranges:
            if a <= req_start and req_end <= b:
                return ("dedup", (a, b), (req_start, req_start))

        eff_start, eff_end = req_start, req_end
        for a, b in existing_ranges:
            if a <= eff_start <= b < eff_end:
                eff_start = b + 1
            elif eff_start < a <= eff_end <= b:
                eff_end = a - 1

        min_bound = max([1] + [b + 1 for a, b in existing_ranges if b < eff_start])
        max_bound = min([total_lines] + [a - 1 for a, b in existing_ranges if a > eff_end])

        if not is_code or not has_explicit_range or skip_widen:
            if swapped_range or eff_start != req_start or eff_end != req_end:
                return ("overwrite", (eff_start, eff_end), (eff_start, eff_end))
            return ("keep", (req_start, req_end), None)

        widened = compute_widened_range(line_bytes, eff_start, eff_end, min_line=min_bound, max_line=max_bound)
        if widened:
            return ("overwrite", widened, widened)
        if swapped_range or eff_start != req_start or eff_end != req_end:
            return ("overwrite", (eff_start, eff_end), (eff_start, eff_end))
        return ("keep", (req_start, req_end), None)

    action = "keep"
    cov_or_range = (req_start, req_end)
    out_range = None

    if cache_path and lock_path:
        now = time.time()
        try:
            with open(lock_path, "w") as lf:
                _lock(lf.fileno())
                try:
                    data = load_batch_state(cache_path, now)
                    fentry = data["files"].get(file_key) or {"ts": now, "ranges": []}
                    existing = merge_ranges(fentry.get("ranges") or [])

                    allow_cross_turn_dedup = (
                        ext in PROSE_DOC_DEDUP_EXTS
                        and total_lines >= CROSS_TURN_DOC_MIN_FILE_LINES
                        and (req_span >= CROSS_TURN_DEDUP_MIN_LINES or req_bytes >= CROSS_TURN_DEDUP_MIN_BYTES)
                    )
                    sentry = data["session_reads"].get(file_key) if allow_cross_turn_dedup else None
                    session_hit = None
                    if isinstance(sentry, dict) and not existing:
                        ckpt_id = latest_checkpoint_id(tp)
                        if ckpt_id and ckpt_id != data.get("last_ckpt", ""):
                            data["session_reads"] = {}
                            data["last_ckpt"] = ckpt_id
                        else:
                            if ckpt_id and not data.get("last_ckpt"):
                                data["last_ckpt"] = ckpt_id
                            for a, b in merge_ranges(sentry.get("ranges") or []):
                                if a <= req_start and req_end <= b:
                                    session_hit = (a, b)
                                    break

                    if session_hit is not None:
                        action = "dedup"
                        cov_or_range = session_hit
                        out_range = (req_start, req_start)
                        if tool_id:
                            data["dedup"][tool_id] = {
                                "ts": now,
                                "kind": "session",
                                "name": os.path.basename(path),
                                "req": [req_start, req_end],
                                "cov": [session_hit[0], session_hit[1]],
                            }
                    else:
                        w_prev = data["widened"].get(real_path)
                        skip_widen = False
                        if isinstance(w_prev, dict):
                            age = now - float(w_prev.get("ts", 0))
                            prev_size = int(w_prev.get("size", st.st_size))
                            if BATCH_WINDOW_SEC < age <= WIDEN_COOLDOWN_SEC and abs(st.st_size - prev_size) <= WIDEN_SIZE_RESET_DELTA:
                                skip_widen = True

                        action, cov_or_range, out_range = plan_with_existing(existing, skip_widen=skip_widen)
                        if action == "dedup":
                            if tool_id:
                                data["dedup"][tool_id] = {
                                    "ts": now,
                                    "kind": "batch",
                                    "name": os.path.basename(path),
                                    "req": [req_start, req_end],
                                    "cov": [cov_or_range[0], cov_or_range[1]],
                                }
                        else:
                            existing.append([cov_or_range[0], cov_or_range[1]])
                            data["files"][file_key] = {
                                "ts": now,
                                "ranges": merge_ranges(existing),
                            }
                            if ext in PROSE_DOC_DEDUP_EXTS and total_lines >= CROSS_TURN_DOC_MIN_FILE_LINES:
                                s_ranges = list((data["session_reads"].get(file_key) or {}).get("ranges") or [])
                                s_ranges.append([cov_or_range[0], cov_or_range[1]])
                                data["session_reads"][file_key] = {
                                    "ts": now,
                                    "ranges": merge_ranges(s_ranges),
                                }
                            if is_code and not skip_widen and (action == "overwrite" or not has_explicit_range):
                                data["widened"][real_path] = {"ts": now, "size": st.st_size}
                    save_batch_state(cache_path, data)
                finally:
                    _unlock(lf.fileno())
        except OSError:
            action, cov_or_range, out_range = plan_with_existing([])
    else:
        action, cov_or_range, out_range = plan_with_existing([])

    if action in ("dedup", "overwrite") and out_range:
        _safe_print_json(
            {
                "decision": "allow",
                "overwrite": {
                    start_key: out_range[0],
                    end_key: out_range[1],
                },
            }
        )
        return

    print("{}")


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

    if str(payload.get("hookEventName") or "") == "PostToolUse":
        handle_post_tool_use(payload)
    else:
        handle_pre_tool_use(payload)


if __name__ == "__main__":
    main()
