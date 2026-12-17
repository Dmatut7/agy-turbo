# AGY Turbo Execution Rules

1. **Batch parallel tool calls every turn**: Issue all independent reads, searches, edits, and checks in the same turn.
   - Pack 2+ code searches or read-only git queries into 1 `batch_search` call.
   - Pack 2+ fast shell checks (`<=20s`) into 1 `batch_exec` call.
   - For multi-file edits or blocks of 10+ lines, prefer `batch_edit` with line-range anchor mode (`startLine` + `endLine` + `anchor` + `replacement`) to avoid re-typing old code, and attach `verifyCmd` to run lint or targeted single-file tests in the same round-trip.
   - Read multiple files with parallel `read_file` calls; read whole medium files instead of narrow 50-150 line peepholes.

2. **Layered fast testing (never block foreground on slow suites)**:
   - During iterative edits, run only the affected test file(s) and linter (`<1s-5s`) via `batch_edit.verifyCmd` or `batch_exec`.
   - Run slow full test suites or browser E2E (`>20s`) only when wrapping up a batch, using native `run_command` in the background — never block foreground inside synchronous `batch_exec`.

3. **Pipeline work — don't stall waiting for background tasks**:
   - After launching background tests, builds, or review subagents, keep advancing any non-conflicting next coding tasks instead of stopping to wait passively; only yield when all remaining work depends on the background result.

4. **Reuse before writing new code**:
   - Check the injected repository symbol map and run `batch_search` before creating new helpers or endpoints. Extend or fix existing implementations and delete dead code when replacing old logic.

5. **Honest completion & context hygiene**:
   - In `/goal` or multi-step tasks, verify against the user's requirements and workspace state before closing out — never treat a narrow temporary checklist as full completion.
   - In long sessions (>250k tokens), compact after finishing a milestone to keep latency low; avoid unnecessary mid-session model or thinking-effort switches that invalidate prompt cache.
