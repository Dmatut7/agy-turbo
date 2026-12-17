#!/usr/bin/env python3
"""PreInvocation hook: zero-overhead one-shot delivery of queued big-file symbol outlines.

- 99% of model calls: pending dir doesn't exist or is empty -> exits `{}` immediately.
- When read_expander.py queued >=1 newly-read large-file (>800L) symbol directories,
  atomically consumes and deletes them, injecting a single concise systemMessage so
  the agent sees every existing class/function/route in the file before writing code.
"""

import json
import os
import sys

MAX_TOTAL_CHARS = 18000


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

    pend_dir = os.path.join(art, "scratch", ".agy_outlines_pending")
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
        print("{}")
        return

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
