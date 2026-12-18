# AGY Turbo

[中文文档](./README.zh-CN.md)

**Zero-dependency performance & reliability plugin for Google Antigravity (Desktop App & `agy` CLI).**

Built with pure Python 3 standard library (`0` npm/pip dependencies). Solves the 4 biggest day-to-day bottlenecks in long agentic coding sessions:
1. **Serial tool calls & slow code rewrites** (`agy-turbo` eager parallel MCP)
2. **Narrow peephole reads & duplicate parallel file reads** (`read-wide-vision` hook)
3. **Silent syntax errors & premature stopping** (`syntax-gate` + 0-token `Stop` guard)
4. **Reinventing existing helpers & catastrophic shell mistakes** (`session-context` symbol map + `safety-guard`)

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
| `mcp/agy_batch_mcp.py` | Eager MCP (`agy-turbo`) | **`batch_search`** (1–12 concurrent `rg`/glob/read-only `git`), **`batch_exec`** (1–10 parallel fast commands, 45s cap, orphan process-group cleanup), **`batch_edit`** (exact-match OR line-range `startLine`+`endLine`+`anchor`/`endAnchor` with safe `±15`-line unique auto-snap & full-file line hints, atomic writes, live syntax check, optional inline `verifyCmd`). |
| `hooks/read_expander.py` + `outline_injector.py` | `PreToolUse` + `PostToolUse` (`read_file`) + `PreInvocation` | Widens `<=800`-line files to full-file 1-shot reads (`<=36 KB`), caps `>800`-line giant-file windows to `500` lines / `24 KB`, applies a 20-minute cooldown so spot-checks on recently widened files stay compact, deduplicates parallel reads in the same 10s batch (`fcntl.flock`), and queues one-shot symbol outlines for `>800`-line files. |
| `hooks/syntax_gate.py` | `PostToolUse` (`edit_file`/`write_file`) + `Stop` | Instant `.py`/`.json`/`.sh`/`.js`/`.mjs` syntax validation on edit; 0-token `<35ms` `Stop` guard catches unfinished current-turn `update_steps` or `/goal` `<!-- GOAL_COMPLETE -->` with dirty tracked git files / unchecked `- [ ]` checklist docs, with one-shot dedup per reason signature to prevent nagging loops across shared workspace docs. |
| `hooks/session_context.py` + `symbol_index.py` | `SessionStart` | Bridges `CLAUDE.md` & architecture docs; injects an incrementally cached, stack-balanced repository symbol map (`<=5.2 KB`). |
| `hooks/safety_guard.py` | `PreToolUse` (`run_command`) | Blocks `killall`/`pkill` and catastrophic `rm -rf` on critical roots; prompts on `git push --force` to `main`/`master`; extensible via `.agy-turbo-guard.json`. |
| `rules/AGENTS.md` | Plugin Rules | Concise execution guidelines for parallel batching, layered fast tests, pipelining behind background subagents, and context hygiene. |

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
