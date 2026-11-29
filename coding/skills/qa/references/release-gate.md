# gate: is the default branch fit to release?

The Hard rules, project rules, app start and report format are in `SKILL.md`. Invocation:
`gate [deploy] [--file]`. The gate decides for one commit, on evidence from that commit.

## 1. Basis

- `git fetch <upstream> <main>`; on failure, STOPPED. Then `git fetch --tags <upstream>`.
- `<sha>` is `<upstream>/<main>` now. On the forge-failure fallback the gate is STOPPED.
- `<since-ref>` is the last released commit: the last annotated tag on the first-parent line
  (`git describe --abbrev=0 --first-parent <sha>^`, without `--tags`). It must exist upstream
  with the same object (`git ls-remote --tags <upstream> refs/tags/<tag>` matches
  `git rev-parse refs/tags/<tag>`).
- No `<since-ref>`: run nothing and HOLD ("no release tag").
- For `gate deploy`, `deploy-env` must be declared at `<since-ref>`; otherwise run nothing and
  HOLD ("deploy not run: missing `deploy-env`"), because the suites would run with deploy
  credentials set.

## 2. Rule check

Compare the `## QA` declarations at `<since-ref>` and at `<sha>`, in every rule source, and which
source wins at each. Any difference makes the gate HOLD, and the report lists it. Prose outside
`## QA` does not count.

## 3. Run main

Run `main --at <sha>` (`post-merge.md`) with every `deploy-env` variable named at `<since-ref>` or
`<sha>` unset, and `--file` passed on. Use only the verdict from this run, never an earlier one.

## 4. Decision

The first match wins:

1. `main` STOPPED: STOPPED.
2. Rules changed since `<since-ref>`: HOLD.
3. GREEN with `suite` among the suites that ran: GO.
4. FLAKY-ONLY, and every flaky test qualifies: GO.
5. Anything else: HOLD.

A flaky test qualifies when it is on `known-flaky` as declared at `<since-ref>`, or when 3
`test-one` runs at `<since-ref>` (in a worktree there, with its `setup`) give 1 or 2 passes. A
test absent at `<since-ref>` never qualifies: a test that just became flaky looks the same as a
race the new code brought in.

## 5. Deploy

Only for `gate deploy` that Hard rule 7 allows, and only after a GO.

- The deploy steps, `deploy-timeout` and `deploy-env` are read at `<since-ref>`, so the new code
  cannot redefine its own deploy. Each step gets its own argument first, then `<sha>` and the
  gate worktree's path.
- `staging-version`, `deploy-staging`, `health-check` or `rollback` missing: no deploy ("deploy
  not run: missing `<name>`"). Never deploy without a rollback.
- In this order: run `setup` in a worktree at `<sha>` (the gate worktree); then clean the
  since-ref worktree (`git reset --hard -q <since-ref SHA> && git clean -ffdxq`, no `setup`
  there). The deploy steps run from that clean since-ref tree. If either step fails, no deploy.
- The baseline is `staging-version`'s output, a 40-hex SHA, and `health-check <baseline>` must
  pass. Otherwise no deploy.
- Run `deploy-staging`, then poll `health-check <sha>` until it passes or `deploy-timeout` runs
  out, then `smoke-staging` if declared.
- Any failure from `deploy-staging` on: run `rollback <baseline>` in its own process group, with
  `deploy-timeout` as its limit, then poll `health-check <baseline>` for up to a fresh
  `deploy-timeout`. Healthy again: HOLD. Not healthy, or rollback failed: ROLLBACK-FAILED, and
  say plainly that staging is broken and a person must look.
- Every step passed: DEPLOYED.
- A deploy that was asked for and did not run: HOLD, with the reason.

Code from the new commit that `setup` or a suite ran can leave a process behind that acts during
the deploy. When that code has not been reviewed by a person, run the deploy from CI or as
another user instead.

## 6. Report

The SHA, `<since-ref>`, the decision and the `main` result it rests on, the suites that ran and
those not declared, each flaky test with its evidence, and for a deploy each command with its
exit code and redacted output. This mode never asks the forge about CI: say so. Remove every
worktree it created.
