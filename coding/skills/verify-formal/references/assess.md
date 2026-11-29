# assess: is a model worth it here?

Read only (Hard rule 11): search and read files; run no build, test or script.

1. **Scope.** The path or area from the invocation, or the whole repository.
2. **Find candidate promises.** Look for state that more than one request, goroutine, instance or
   retry can touch: locks, Redis and SQL writes, check-then-act sequences, counters, status
   fields, single-use tokens, idempotency keys, queues. For each, find the promise the code makes
   about it (doc comments, docs, tests, changelog, history) and its `file:line`.
3. **Rate each one.**
   - **Model worth it**: the promise depends on the order of steps that can interleave, or on
     every input of a Go function, and no existing test reaches the case that breaks it. Name
     the tool, the harm in one sentence, and the tests that cover it today (`file:line`, or none).
   - **Out of scope**: a per-input promise outside Go, or a question no bound answers.
   - **A test is enough**, with the reason: single-threaded logic, a case a table test already
     covers, a promise nobody states.
4. **Existing coverage.** Look for verify skills under `.claude/skills/`, `.agents/skills/`,
   `.opencode/skills/` and `.codex/skills/`, and for `verification/*/`. A candidate one already
   covers is still rated, marked "covered by `<path>` (unverified)", with a suggestion to rerun
   `create` on it. Read those files; never run them.
5. **Report.** Lead with the answer: how many promises are worth a model, and the top one. Then
   the table `Promise | Code | Intent source | Rating | Reason | Covered by`, sorted by harm.
   With nothing worth a model, say so plainly: that is a valid result.
