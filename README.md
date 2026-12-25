# AGY Turbo

[中文文档](./README.zh-CN.md)

**Zero-dependency performance & reliability plugin for Google Antigravity (Desktop App & `agy` CLI).**

Built with pure Python 3 standard library (`0` npm/pip dependencies). Solves the 5 biggest day-to-day bottlenecks in long agentic coding sessions:
1. **Serial tool calls, cross-window MCP blocking & slow rewrites** (`agy-turbo` multi-threaded eager MCP)
2. **Narrow peephole reads & duplicate parallel file reads** (`read-wide-vision` hook)
3. **Post-compaction amnesia & silent black-box grinding** (external `MEMORY.md` + `CHECKPOINT` auto-recovery + 4-round human-readable progress visibility)
4. **Silent syntax errors & premature stopping** (`syntax-gate` + 0-token `Stop` guard)
5. **Reinventing existing helpers & catastrophic shell mistakes** (`session-context` symbol map + hardened `safety-guard`)

---

## Measured Benchmarks (Real Live Sessions)

- **Parallel Refactoring A/B Benchmark** (same 3-function refactor + test task, same model):
  - Native `edit_file` + `run_command`: `71.7s` wall time, `6` LLM turns, `2,045` non-thinking output tokens
  - **`agy-turbo` line-range `batch_edit` + `verifyCmd`**: **`47.7s`** (**-33.5%**), **`4` LLM turns (-33%)**, **`1,270` output tokens (-38%)**
- **Parallel File Read Deduplication** (8 overlapping parallel `read_file` calls on an 8,000-line file):
  - Without dedup: `6,400` lines injected (heavy overlap)
  - **With `agy-turbo`**: **`2,400` contiguous lines, `0` overlap (-62.5% tokens)**
- **Hook Overhead**: `~30–45ms` per hook, **0 extra LLM tokens** (no slow LLM-as-a-judge loops).

---

## What's Inside

| Component | Type | What It Does |
| :--- | :--- | :--- |
| `mcp/agy_batch_mcp.py` | Eager MCP (`agy-turbo` v1.7.1) | **Concurrent multi-threaded JSON-RPC dispatch** (`ThreadPoolExecutor` + write/edit locks + `stdin=DEVNULL` / `SIGPIPE` stdio isolation against unexpected disconnects): **`batch_search`** (1–12 concurrent `rg`/glob/read-only `git`), **`batch_exec`** (1–10 parallel fast commands, 45s cap, orphan process-group cleanup, anti-retry background guidance), **`batch_edit`** (exact-match with closest-line hints OR line-range `startLine`+`endLine`+`anchor`/`endAnchor` supporting **multi-line anchors, indentation-preserving narrowing, and drift-compensated `endAnchor` resolution**, mode-preserving atomic writes, live `.py`/`.json`/`.sh`/`.js`/`.mjs`/`.go` syntax check, optional inline `verifyCmd`). |
| `hooks/memory_store.py` + `session_context.py` + `symbol_index.py` | `SessionStart` | **Two-Tier Unlimited Auto-Memory** outside Git (`MEMORY.md` concise `<=200L` table-of-contents index + **unlimited** sibling `<topic>.md` files with auto-discovery of unlisted topics, cross-project `_global/`, debounced index consolidation nudges, `head+tail` decision doc clipping, `CLAUDE.md` bridging, and an incrementally cached repository symbol map `<=5.2 KB`). |
| `hooks/read_expander.py` + `outline_injector.py` | `PreToolUse` + `PostToolUse` (`read_file`) + `PreInvocation` | Widens `<=800L` code files to full 1-shot reads (`<=36 KB`), caps `>800L` windows to `500L/24 KB`, 20-minute cooldown (with inverted-range swap fix), atomic `fcntl.flock` same-batch parallel dedup **+ 30-minute cross-turn unchanged re-read dedup scoped strictly to large prose docs (`>=180L` `.md`/`.txt`, never blocking source-code re-verification)**, one-shot `>800L` symbol outlines, **post-compaction memory recovery & anti-hallucination guard** (including directory hints for long-running sessions), **turn-start cross-window & subagent memory hot-sync**, and **4-round anti-black-box progress visibility** (auto-skips all headless subagents & `/swarm` workers). |
| `hooks/syntax_gate.py` | `PostToolUse` (`edit_file`/`write_file`) + `Stop` | Instant `.py`/`.json`/`.sh`/`.js`/`.mjs`/`.go` syntax validation on edit; 0-token `<35ms` `Stop` guard catches **unverified trailing code edits (`Verification-Before-Completion`: code modified without fresh runtime/test/lint verification after the final edit; pure `git status/diff/commit` or `rg` does not count)**, unfinished current-turn `update_steps`, or `/goal` `<!-- GOAL_COMPLETE -->` with dirty tracked git files / unchecked `- [ ]` checklist docs, with one-shot dedup per turn signature (zero overhead on Q&A or already-verified turns). |
| `hooks/safety_guard.py` | `PreToolUse` (`run_command`) | Blocks `killall`/`pkill` (including inside `sh`/`bash`/`zsh -c "..."`), catastrophic `rm -rf` on critical roots (expanding `~`/`$HOME` and trailing `/*`), **`git commit/push/merge --no-verify` (and `git commit -n` anti-cheat hook bypasses)**, `git add` of `.env`/private keys, and `git clean -fdx`; gates `git push --force`/`--force-with-lease` on `main`/`master` with `force_ask`; extensible via `.agy-turbo-guard.json`. |
| `rules/AGENTS.md` | Plugin Rules | Anti-hallucination primary-source verification discipline, **Zero-Trust Completion & Anti-Rough-Edge protocol** (preserve mainline usability & error-recovery exits, mandatory fresh verification after the final edit, zero-trust `git diff`-only subagent review, ban overconfident bragging words & require honest `Completed but Unverified` disclosure), parallel batching, transparent progress updates, and external Auto-Memory. |

---

## Requirements

- **Python 3.9+** (`python3` in `PATH`)
- **Recommended**: [`ripgrep` (`rg`)](https://github.com/BurntSushi/ripgrep) for fast `batch_search` (automatically falls back to `grep` if unavailable)
- **OS**: macOS and Linux

---

## Installation

### Option 1: Install via `agy` CLI (Recommended)

```bash
agy plugin install https://github.com/Dmatut7/agy-turbo
```

Or from a local checkout:

```bash
agy plugin install /path/to/agy-turbo
```

### Option 2: Manual Plugin Directory Install

Copy or clone this directory into your global Antigravity plugins folder:

```bash
git clone https://github.com/Dmatut7/agy-turbo.git ~/.gemini/config/plugins/agy-turbo
```

> **Note**: If Antigravity Desktop is already open, refresh MCP servers / restart once so the eager `agy-turbo` MCP tool schema registers in active windows.

---

## Optional Custom Safety Rules (`.agy-turbo-guard.json`)

Add a project-local `.agy-turbo-guard.json` or global `~/.gemini/config/agy-turbo-guard.json` to block custom production ports, commands, or sensitive files without forking:

```json
{
  "blockedGitAddSuffixes": [
    "config/prod_secrets.json",
    "data/runtime_state.json"
  ],
  "denyPatterns": [
    {
      "pattern": "(?:127\\.0\\.0\\.1|localhost):3306\\b",
      "decision": "deny",
      "reason": "Do not point local test commands at production MySQL :3306."
    }
  ]
}
```

---

## Verification & Testing

Run the zero-dependency test suite and official Antigravity strict plugin validator:

```bash
python3 -m unittest discover -s tests -v
agy plugin validate . --strict
```

---

## License

[MIT](./LICENSE)
