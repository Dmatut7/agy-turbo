#!/usr/bin/env python3
"""SessionStart hook: fast (0-token, incremental cached) workspace context & cross-file symbol index.

1. Bridges CLAUDE.md and architecture/decision docs when a repo doesn't have AGENTS.md/GEMINI.md.
2. Detects CLI sessions (antigravity-cli) to recommend terminal-friendly compact tables.
3. Injects an incrementally cached cross-file module & public-symbol map (<=5.2 KB) so new sessions
   immediately see reusable helpers/services across the repository.
"""

import json
import os
import sys
import tempfile

HOOKS_DIR = os.path.dirname(os.path.abspath(__file__))
if HOOKS_DIR not in sys.path:
    sys.path.insert(0, HOOKS_DIR)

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

    # 1. Detect CLI sessions for terminal-friendly formatting
    transcript_path = str(payload.get("transcriptPath") or "")
    if "/antigravity-cli/" in transcript_path or "\\antigravity-cli\\" in transcript_path:
        notices.append(
            "CLI terminal mode: avoid wide multi-column Markdown tables; prefer compact Unicode box tables or bullet comparisons."
        )

    # 2. Collect unique existing workspace roots
    roots = []
    for p in payload.get("workspacePaths") or []:
        if isinstance(p, str) and p and os.path.isdir(p) and p not in roots:
            roots.append(p)
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd and os.path.isdir(cwd) and cwd not in roots:
        if os.path.abspath(cwd) != os.path.abspath(os.path.expanduser("~")):
            roots.append(cwd)

    repo_maps = []
    cache_dir = get_cache_dir()

    for root in roots[:2]:
        base = os.path.basename(os.path.normpath(root))

        has_agents = os.path.isfile(os.path.join(root, "AGENTS.md")) or os.path.isfile(
            os.path.join(root, "GEMINI.md")
        )
        claude_md = os.path.join(root, "CLAUDE.md")
        if not has_agents and os.path.isfile(claude_md):
            notices.append(
                f"Workspace `{base}` has `CLAUDE.md` (not auto-loaded by Antigravity) — read `{claude_md}` before editing."
            )

        key_docs = []
        for rel in ("docs/CODEBASE_MAP.md", "docs/ARCHITECTURE.md", "ARCHITECTURE.md", "DECISIONS.md"):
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

    if not notices and not repo_maps:
        print("{}")
        return

    sections = []
    if notices:
        sections.append("[AGY Turbo Context]\n" + "\n".join(f"- {n}" for n in notices))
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
