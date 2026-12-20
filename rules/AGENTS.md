# AGY Turbo Execution Rules

1. **Batch parallel tool calls every turn**: Issue all independent reads, searches, edits, and checks in the same turn.
   - Pack 2+ code searches or read-only git queries into 1 `batch_search` call.
   - Pack 2+ fast shell checks (`<=20s`) into 1 `batch_exec` call.
   - For multi-file edits or blocks of 10+ lines, prefer `batch_edit` with line-range anchor mode (`startLine` + `endLine` + `anchor` + `replacement`) to avoid re-typing old code, and attach `verifyCmd` to run lint or targeted single-file tests in the same round-trip.
   - Read multiple files with parallel `read_file` calls; read whole medium files instead of narrow 50-150 line peepholes. When MCP is unavailable (e.g. background swarm workers), never use `run_command` with `sed -n`/`cat`/`head`/`tail` to peek at local code — use parallel `read_file` and combine independent shell checks with `;` (or `&&` when dependent).

2. **Stay transparent (no silent black-box grinding)**:
   - Before invoking tools on a new user request, output a 1-line bold headline summarizing what you are about to do.
   - During long tasks, output a 1-2 sentence plain-language progress update every ~4 tool rounds and keep calling tools in the same turn.

3. **Layered fast testing & pipelining**:
   - During iterative edits, run only the affected test file(s) and linter (`<1s-5s`) via `batch_edit.verifyCmd` or `batch_exec`.
   - Run slow full test suites or browser E2E (`>20s`) only when wrapping up a batch, using native `run_command` in the background — never block foreground inside synchronous `batch_exec`.
   - After launching background tests, builds, or review subagents, keep advancing any non-conflicting next coding tasks instead of stalling passively.

4. **Reuse before writing new code**:
   - Check the injected repository symbol map and run `batch_search` before creating new helpers or endpoints. Extend or fix existing implementations and delete dead code when replacing old logic.

5. **Two-Tier Unlimited Auto-Memory (main & subagents) & honest completion**:
   - Keep `MEMORY.md` as a concise table-of-contents index (`<=200` lines, 1 line per topic with filename + summary, outside Git; cross-project preferences in `_global/MEMORY.md` `<=80` lines). Store detailed decisions, gotchas, `Why`, and `How to apply` in unlimited sibling `<topic>.md` files (with YAML `description` and absolute `YYYY-MM-DD` dates).
   - **Mandatory read for main & subagents**: Before editing (or whenever details are missing from context), inspect the injected memory index and `read_file` all relevant `<topic>.md` files; pass relevant topic paths when delegating to subagents. Always verify current source files before acting.
   - In `/goal` or multi-step tasks, verify against the user's requirements and workspace state before closing out — never treat a narrow temporary checklist as full completion. Avoid unnecessary mid-session model or thinking-effort switches that invalidate prompt cache.
