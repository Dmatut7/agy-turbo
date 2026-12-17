#!/usr/bin/env python3
"""PreInvocation hook: zero-overhead one-shot delivery of queued big-file symbol outlines.

- 99% of model calls: pending dir doesn't exist or is empty -> exits `{}` immediately.
- When read_expander.py queued >=1 newly-read large-file (>800L) symbol directories,
  atomically consumes and deletes them, injecting a single concise systemMessage so
  the agent sees every existing class/function/route in the file before writing code.
- Cross-turn dedup: delivered outline hashes are remembered in
  `scratch/.agy_outlines_sent.json` so the same large outline is never re-injected
  across turns (pending file is still consumed/deleted).
"""

import hashlib
import json
import os
import sys

MAX_TOTAL_CHARS = 18000
MAX_SENT_HASHES = 200


def outline_hash(txt: str) -> str:
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]


def load_sent_hashes(sent_file: str):
    """Return (hashes_list, corrupted_flag). Fail-open to [] on any read/parse error."""
    if not sent_file or not os.path.isfile(sent_file):
        return [], False
    try:
        with open(sent_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return [], True
    if not isinstance(data, list):
        return [], True
    out = []
    seen = set()
    for item in data:
        if isinstance(item, str) and item and item not in seen:
            seen.add(item)
            out.append(item)
    return out, False


def save_sent_hashes(sent_file: str, hashes_list: list) -> None:
    if not sent_file:
        return
    tmp = f"{sent_file}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(sent_file), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(hashes_list[-MAX_SENT_HASHES:], f, ensure_ascii=False)
        os.replace(tmp, sent_file)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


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

    art = payload.get("artifactDirectoryPath")
    if not isinstance(art, str) or not art:
        print("{}")
        return

    scratch_dir = os.path.join(art, "scratch")
    pend_dir = os.path.join(scratch_dir, ".agy_outlines_pending")
    sent_file = os.path.join(scratch_dir, ".agy_outlines_sent.json")
    if not os.path.isdir(pend_dir):
        print("{}")
        return

    try:
        names = sorted(n for n in os.listdir(pend_dir) if n.endswith(".txt"))
    except OSError:
        print("{}")
        return

    if not names:
        print("{}")
        return

    sent_list, sent_corrupt = load_sent_hashes(sent_file)
    sent_set = set(sent_list)
    new_hashes = []
    new_hash_set = set()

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
        h = outline_hash(txt)
        if h in sent_set or h in new_hash_set:
            # Already delivered in this session (or earlier in this batch): consume & skip.
            continue
        if used + len(txt) > MAX_TOTAL_CHARS and blocks:
            continue
        blocks.append(txt)
        new_hashes.append(h)
        new_hash_set.add(h)
        used += len(txt)

    if not blocks:
        print("{}")
        return

    if new_hashes and not sent_corrupt:
        merged = []
        seen = set()
        for h in sent_list + new_hashes:
            if h not in seen:
                seen.add(h)
                merged.append(h)
        save_sent_hashes(sent_file, merged[-MAX_SENT_HASHES:])

    header = (
        "[Large-File Symbol Outline · Reuse Check]\n"
        "The code file(s) just read exceed 800 lines. Here is the full-file symbol index (with line numbers) "
        "so you can reuse existing functions/classes instead of duplicating code:\n\n"
    )
    out = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": header + "\n\n".join(blocks),
                }
            }
        ]
    }
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
