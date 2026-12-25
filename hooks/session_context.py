#!/usr/bin/env python3
"""SessionStart hook: fast (0-token, incremental cached) workspace context, two-tier Auto-Memory, and symbol index.

1. Injects two-tier external memory (_global + per-repo MEMORY.md index + unlisted topic auto-discovery).
2. Stamps [mem-ver:<fp>] + writes .agy_mem_sync.json so PreInvocation skips duplicate turn-0 sync while
   subagents and already-open windows auto-sync whenever memories change.
3. Bridges CLAUDE.md and architecture/decision docs, detects CLI terminal mode, and injects an incrementally cached symbol map.
"""

import json
import os
import sys
import tempfile

HOOKS_DIR = os.path.dirname(os.path.abspath(__file__))
if HOOKS_DIR not in sys.path:
    sys.path.insert(0, HOOKS_DIR)

from memory_store import (
    _save_json,
    check_consolidation_nudge,
    collect_global_memory_block,
    collect_project_memory_text,
    memory_fingerprint,
    workspace_roots_from_payload,
)
from symbol_index import build_repo_index


def get_cache_dir() -> str:
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return os.path.join(plugin_data, "repo_cache")
    return os.path.join(tempfile.gettempdir(), "agy-turbo-cache")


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

    notices = []
    memory_blocks = []

    transcript_path = str(payload.get("transcriptPath") or "")
    if "/antigravity-cli/" in transcript_path or "\\antigravity-cli\\" in transcript_path:
        notices.append(
            "CLI terminal mode: avoid wide multi-column Markdown tables; prefer compact Unicode box tables or bullet comparisons."
        )

    roots = workspace_roots_from_payload(payload)
    fp = memory_fingerprint(roots)

    g_block = collect_global_memory_block(include_missing_hint=True)
    if g_block:
        if g_block.startswith("- "):
            notices.append(g_block[2:])
        else:
            memory_blocks.append(g_block)

    repo_maps = []
    cache_dir = get_cache_dir()

    for root in roots:
        base = os.path.basename(os.path.normpath(root))

        mem_block = collect_project_memory_text(
            root,
            include_missing_hint=True,
            include_decision_docs=True,
            max_chars=5200,
        )
        if mem_block:
            if mem_block.startswith("- ") and "===" not in mem_block:
                notices.append(mem_block[2:])
            else:
                memory_blocks.append(mem_block)

        nudge = check_consolidation_nudge(root)
        if nudge:
            notices.append(nudge)

        has_agents = os.path.isfile(os.path.join(root, "AGENTS.md")) or os.path.isfile(
            os.path.join(root, "GEMINI.md")
        )
        claude_md = os.path.join(root, "CLAUDE.md")
        if not has_agents and os.path.isfile(claude_md):
            notices.append(
                f"Workspace `{base}` has `CLAUDE.md` (not auto-loaded by Antigravity) — read `{claude_md}` before editing."
            )

        key_docs = []
        for rel in ("docs/CODEBASE_MAP.md", "docs/ARCHITECTURE.md", "ARCHITECTURE.md", "DECISIONS.md", "docs/DECISIONS.md"):
            full = os.path.join(root, rel)
            if os.path.isfile(full):
                key_docs.append(rel)
        if key_docs:
            notices.append(
                f"Workspace `{base}` contains key architecture/decision docs to review first: {', '.join(key_docs)}."
            )

        try:
            idx_txt = build_repo_index(root, cache_dir=cache_dir, max_chars=5200, max_files_shown=45)
            if idx_txt:
                repo_maps.append(idx_txt)
        except Exception:
            pass

    art = payload.get("artifactDirectoryPath")
    if fp and isinstance(art, str) and art:
        _save_json(os.path.join(art, "scratch", ".agy_mem_sync.json"), {"fp": fp})

    if not notices and not memory_blocks and not repo_maps:
        print("{}")
        return

    sections = []
    if notices:
        sections.append("[AGY Turbo Context]\n" + "\n".join(f"- {n}" for n in notices))
    if memory_blocks:
        ver_tag = f" [mem-ver:{fp}]" if fp else ""
        sections.append(f"[Two-Tier Auto-Memory Index{ver_tag}]\n\n" + "\n\n".join(memory_blocks))
    if repo_maps:
        sections.append("\n\n".join(repo_maps))

    out = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n\n".join(sections),
                }
            }
        ]
    }
    txt = json.dumps(out, ensure_ascii=False)
    sys.stdout.write(txt.encode("utf-8", errors="replace").decode("utf-8") + "\n")


if __name__ == "__main__":
    main()
