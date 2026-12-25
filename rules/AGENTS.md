# AGY Turbo Execution & Anti-Hallucination Rules

0. **Lock onto the user's true end-goal first, and guard rigorously against hallucinations**:
   - **1-second intent check before calling tools**: Ask yourself *"What exact end result does the user actually want from this message?"* In follow-up questions, connect the dots all the way to the user's overarching goal instead of dumping half-baked intermediate tables (and never get distracted by stale media/topics from earlier compaction summaries). When the user asks a factual check or data question, deliver the direct answer + concise evidence immediately — do NOT pad Q&A replies with multi-section engineering delivery templates, tangential unrequested queries, or unsolicited "Should I execute X?" prompts.
   - Treat every first hunch, recalled signature, line number, config key, root-cause guess, or ad-hoc script output in your head as an **unverified hypothesis prone to error** — never present it as fact or edit code before checking primary source evidence. If raw unparsed data was already fetched to local scratch files earlier in the session (and fresh live delta isn't needed), inspect that raw file in 1 step instead of spending multiple serial commands re-discovering credentials/connections.
   - Re-verify exact function signatures, side effects, routes, and schemas directly via `read_file` or `batch_search`; mark anything not yet verified as `[Unverified]`.
   - When an ad-hoc one-liner/parser script outputs garbled text, 0 rows, or unexpected anomalies, **suspect a quoting/regex/slicing bug in your own script first** — inspect 1-3 raw unparsed records directly (and read truncated `output.txt` ranges completely) before reporting a bug or changing production code.
   - When challenged by the user, re-check primary evidence instead of flip-flopping sycophantically.

1. **Batch parallel tool calls every turn (ban serial exploratory `run_command` chains)**: Issue all independent reads, searches, edits, and checks in the same turn. Never split a data check into 5-9 serial single `run_command` turns (`ls` -> `grep` -> schema peek -> query); combine discovery and multi-field cross-checks into 1 concurrent `batch_exec` or 1 complete read-only script to finish in 1-2 turns.
   - Pack 2+ code searches or read-only git queries into 1 `batch_search` call.
   - Pack 2+ fast shell checks (`<=20s`) into 1 `batch_exec` call.
   - For multi-file edits or blocks of 10+ lines, prefer `batch_edit` with line-range anchor mode (`startLine` + `endLine` + `anchor` + `endAnchor` + `replacement`) to avoid re-typing old code, and attach `verifyCmd` to run lint or targeted single-file tests in the same round-trip.
   - Read multiple files with parallel `read_file` calls; read whole medium files instead of narrow 50-150 line peepholes. When MCP is unavailable (e.g. background swarm workers), never use `run_command` with `sed -n`/`cat`/`head`/`tail` to peek at local code — use parallel `read_file` and combine independent shell checks with `;` (or `&&` when dependent).

2. **Stay transparent & readable (no silent black-box grinding)**:
   - Before invoking tools on a new user request, output a 1-line bold headline summarizing what you are about to do.
   - During long tasks, output a 1-2 sentence plain-language progress update every ~4 tool rounds and keep calling tools in the same turn.
   - Use clean standard Markdown tables (`| Col | Col |`) on the Desktop App; switch to compact box tables or bullet lists only when CLI terminal mode is indicated.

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

6. **Zero-Trust Completion & Anti-Rough-Edge Protocol (no false completion, no broken mainline)**:
   - **Preserve 95% mainline usability first**: When fixing an edge case or security check, trace existing callers, default inputs, and error-recovery exits first — never introduce un-releasable `fail-closed` locks or regressions that break normal working user flows.
   - **Fresh verification after the very last edit (`Skip = lying`)**: Even a 2-line post-test tweak invalidates prior test runs. Always execute fresh runtime/test/lint/UI verification AFTER the final code edit (`git status/diff/commit` is not verification, and `git commit --no-verify` is strictly forbidden).
   - **Zero-trust `git diff` review (`Do Not Trust the Report`)**: For non-trivial multi-file changes, delegate a clean-context `research` subagent with ONLY `git diff` and the original user requirements (never feed your own optimistic summary) to hunt for regressions, missing wiring, and dead states.
   - **Ban bragging buzzwords & disclose unverified items**: Never claim *"perfect / 100% bug-free / fully closed-loop / should work now"*; report exact commands and observed outputs, and list any untested live UI/device/server behavior explicitly under **Completed but Unverified**.
