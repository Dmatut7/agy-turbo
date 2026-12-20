#!/usr/bin/env python3
"""SessionStart hook: fast (0-token, incremental cached) workspace context, external Auto-Memory, and symbol index.

1. Injects cross-project _global/MEMORY.md and per-repo external MEMORY.md (or exact hashed paths when empty).
2. Triggers debounced periodic consolidation nudges when project MEMORY.md grows stale or exceeds 150 lines.
3. Bridges CLAUDE.md and architecture/decision docs (head+tail clipped) when a repo doesn't have AGENTS.md/GEMINI.md.
4. Detects CLI sessions (antigravity-cli) to recommend terminal-friendly compact tables.
5. Injects an incrementally cached cross-file module & public-symbol map (<=5.2 KB).
"""

import json
import os
import sys
import tempfile

HOOKS_DIR = os.path.dirname(os.path.abspath(__file__))
if HOOKS_DIR not in sys.path:
    sys.path.insert(0, HOOKS_DIR)

from memory_store import (
    GLOBAL_MAX_LINES,
    GLOBAL_MEMORY_FILE,
    check_consolidation_nudge,
    collect_project_memory_text,
    read_global_memory,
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

    # 1. Detect CLI sessions for terminal-friendly formatting
    transcript_path = str(payload.get("transcriptPath") or "")
    if "/antigravity-cli/" in transcript_path or "\\antigravity-cli\\" in transcript_path:
        notices.append(
            "CLI terminal mode: avoid wide multi-column Markdown tables; prefer compact Unicode box tables or bullet comparisons."
        )

    # 2. Cross-project global memory (or exact path hint when absent)
    g_txt, g_lines, g_trunc = read_global_memory()
    if g_txt:
        gnote = f"\n({g_lines} lines total, truncated; full file at `{GLOBAL_MEMORY_FILE}`)" if g_trunc else ""
        memory_blocks.append(f"=== [Global] Auto-Memory _global/MEMORY.md (`{GLOBAL_MEMORY_FILE}`) ===\n{g_txt}{gnote}")
    else:
        notices.append(
            f"Global cross-project memory path: `{GLOBAL_MEMORY_FILE}` (outside Git, <={GLOBAL_MAX_LINES} lines; record explicit cross-project user preferences here with YYYY-MM-DD dates)."
        )

    # 3. Per-workspace memory, decision docs, CLAUDE.md bridge, and repo symbol map
    roots = workspace_roots_from_payload(payload)
    repo_maps = []
    cache_dir = get_cache_dir()

    for root in roots:
        base = os.path.basename(os.path.normpath(root))

        mem_block = collect_project_memory_text(root, include_missing_hint=True, max_chars=4800)
        if mem_block:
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

    if not notices and not memory_blocks and not repo_maps:
        print("{}")
        return

    sections = []
    if notices:
        sections.append("[AGY Turbo Context]\n" + "\n".join(f"- {n}" for n in notices))
    if memory_blocks:
        sections.append("\n\n".join(memory_blocks))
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
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
