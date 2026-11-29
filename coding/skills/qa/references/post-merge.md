# main: is the default branch healthy, and which merge broke it?

The Hard rules, project rules, app start and report format are in `SKILL.md`. Invocation:
`main [<since-ref>] [--at <sha>] [--file]`.

`$F` is `_shared/forge.py` next to this skill's directory: `<base
directory>/../_shared/forge.py`, where the base directory holds this skill's `SKILL.md` (for a
reference file, the skill that loaded it). Resolve it to an absolute path once. Always run it
with `python3 -I`: `-I` ignores `PYTHON*` variables and user site-packages, so a module planted
in the repository being worked on, or reached through `PYTHONPATH`, is not imported.
`${CLAUDE_PLUGIN_ROOT}/skills/_shared/forge.py` is a Claude-only fallback. Subagents do not see
this paragraph; pass them the absolute path. On a non-zero exit, print stderr and follow this
skill's stop rule: 2 = usage, unsupported forge or missing configuration; 3 = authentication; 4
= not found; 5 = conflict; 1 = other failure. Exit 2 alone does not prove the forge is
unsupported.

## 1. Commit and range

- `git fetch <upstream> <main>`; on failure, STOPPED. Then `git fetch --tags <upstream>`; a
  failure there only costs the default range, so report it and go on.
- `<sha>` is the full SHA of `<upstream>/<main>`, or of `--at` (`gate` passes one), which must be
  an ancestor of `<upstream>/<main>`. Never use the literal `HEAD` below.
- `<since-ref>` is the argument, or by default the last tag on the first-parent line
  (`git describe --tags --abbrev=0 --first-parent <sha>^`). If there is none, or it is fewer than
  10 first-parent commits back, use the 50th first-parent ancestor
  (`git rev-list --first-parent -n 51 <sha> | tail -1`). Report which one you used.
- `<since-ref>` must be on the first-parent line
  (`git rev-list --first-parent <sha> | grep -qx "$(git rev-parse <since-ref>^{commit})"`),
  otherwise no culprit search ("since-ref not on main's first-parent history").
- Unset the `deploy-env` variables named at `<sha>` and at `<since-ref>` for every command.
- Unless `gate` started this run, list any `## QA` declaration that differs between
  `<since-ref>` and `<sha>`.
- `git version` below 2.29: no culprit search ("git < 2.29").
- Create `git worktree add --detach <scratchpad>/qa-main-<run id> <sha>`; remove it with `--force`
  on every exit path.

## 2. Suites

Run `setup` once, then `formal`, `suite`, `e2e` and `smoke`, one after another unless the rules
allow parallel runs.

- Start the app (`starting-the-app.md`) before a `[needs-app]` suite, and before `e2e` and `smoke` unless they are
  `[self-hosted]`. Stop it after each suite.
- Before a self-hosted suite, `ready` must fail (another server would be tested in place of this
  build). With no `ready` declared, the self-hosted suite is NOT RUN.
- A suite passes only when it exits 0 and its output names no failing test. Record each command,
  exit code and failing test name.
- A non-zero exit that names no test and shows no build or crash error (a coverage threshold) is
  UNCLASSIFIED.
- A compile error, a build failure or a panic before any test, from the repo's own code, is a
  build/crash failure. A missing tool, runtime or container is NOT RUN, never build/crash.
- A suite that cannot start, skips as a whole, or fails only on one shared setup cause (Docker
  missing) is NOT RUN. An `e2e` or `smoke` that never reaches the app is NOT RUN.
- An undeclared `e2e`, `smoke` or `formal` is "not declared". An undeclared `suite` is NOT RUN.
- A test command the project rules name somewhere but no QA command runs is "uncovered", and
  makes GREEN impossible.
- `version` counts in `main` only when `<since-ref>` declares the same command. Without one that
  counts, a suite you started the app for cannot give GREEN ("artifact provenance unverified").

**`formal`** runs first and alone. Its exit status decides: 0 holds, 69 or a signal or a timeout
is NOT RUN ("formal checks could not run"), anything else is a formal failure. If `setup`
changed tracked files (`git status --porcelain --untracked-files=no`), a formal failure is NOT
RUN ("setup changed tracked files"). A formal failure gets no flaky check and no culprit search.

## 3. Flaky check

For each failing test (at most the first 10 per suite), run it alone 3 times with `test-one`,
starting the app around each run when its suite needs it.

- 0 passes: CONSISTENT. 1 or 2 passes: FLAKY, unless the next rule says otherwise.
- When a test passed alone at least once, re-run its whole suite up to twice (shared by every
  test in that suite). A test that fails in every whole-suite run is ORDER-DEPENDENT, which counts
  as RED. A test that passed all 3 times alone and once in a whole-suite run is FLAKY.
- No `test-one`, past the cap, or output that does not show the test ran: UNCLASSIFIED (RED).

## 4. Culprit

Search only for CONSISTENT and build/crash failures. Group failures by suite and error
signature, and search for one test per group, at most 5 groups.

- Write a script in the scratchpad, outside the worktree. It `cd`s into the worktree, checks
  `git rev-parse --show-toplevel` is that worktree, unsets `deploy-env`, sets a trap that stops
  the app it started, then runs `git reset --hard -q && git clean -ffdxq`, `setup`, starts the
  app if needed, and runs `test-one <name>` (or `setup` and the suite, for a build/crash failure).
- It exits from the output, never from the runner's status alone: 1 when the test ran and failed
  (or the same build error recurred), 0 when it ran and passed, 125 for everything else.
- It must exit 1 at `<sha>` and 0 at `<since-ref>`. Exit 1 at `<since-ref>`: "pre-existing". The
  test absent at `<since-ref>`: start from the first commit where it runs.
- Bisect one step per tool call: `git bisect start --first-parent <sha> <since-ref SHA>`, then
  `good`, `bad` or `skip` from the script. Always finish with `git bisect reset`.
- Confirm the culprit C: the script exits 1 at C and 0 at `C^1`, 3 times each. Otherwise name no
  culprit and say it was not confirmed.

## 5. Attribution and CI

- Find the PR: a number in C's message (`(#N)`, `Merge pull request #N`), confirmed by `pr view`
  having `merge_commit` C; else C matching a `merge_commit` in `pr list --state merged
  --limit 200`; else report the bare commit. `--file` never files against a bare commit.
- `python3 -I "$F" pr checks N --repo "$REPO"`: `success` is "PR CI green (may not include
  `<test>`)", `failure` is "merged with failing CI", anything else is "no CI signal".
- Say "integration-only: green alone, red after merge" only when C is a true merge
  (`git rev-list --parents -n1 C` prints three SHAs) and the script exits 0 at `C^2` three times.

## 6. Verdict

The first match wins:

1. RED: a CONSISTENT, ORDER-DEPENDENT, UNCLASSIFIED, build/crash or formal failure. Name the
   culprit, or why there is none ("pre-existing", "not confirmed", "not searched", "shallow clone").
2. NOT RUN, with the reasons.
3. FLAKY-ONLY: every failure is FLAKY.
4. GREEN: `suite` and every other declared suite ran and passed.

Report `<sha>`, the range, the suites that ran, those not declared and those uncovered, and the
rule differences from §1. Known limits: a test renamed inside the range blames the rename, and a
direct push with a vague message can be attributed wrongly. Remove the worktree.
