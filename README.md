# Blackshield Skills

Reusable agent skills used at Blackshield. They are packaged as Claude Code plugins
and can also be installed as plain Agent Skills in OpenCode and Codex.

## Plugins

| Plugin | Path | Skills |
|---|---|---|
| [Blueprint](#blueprint) | `blueprint/` | `blueprint` |
| [Coding](#coding) | `coding/` | `resolve-issue`, `file-issue`, `review`, `audit-codebase-security`, `improve`, `review-plan`, `execute-plan`, `reconcile-plans`, `qa`, `verify-formal`, `factory` |
| [ClickHouse](#clickhouse) | `clickhouse/` | `clickhouse` |

### Blueprint

Guidelines for building Go applications on the
[Blueprint framework](https://github.com/oddbit-project/blueprint), with authentication
through [GoAuth](https://github.com/blackshieldpt/goauth) (JWT + Argon2). Covers:

- Application lifecycle (New → Build → Start), project structure and conventions
- Providers: SMTP, S3, TLS, NATS, the buffered ClickHouse writer, PostgreSQL records
- HTTP APIs with Gin
- Database access with the GOQU query builder, and migrations
- Testing with testify suites and testcontainers
- Error handling and logging with Zerolog

`SKILL.md` holds the stack, lifecycle, project structure and style rules. The per-area
guides (configuration, service layer, HTTP, auth, errors, components, database, RPC,
testing, logging, providers) live under `references/` and load on demand.

**Triggers** when code imports `github.com/oddbit-project/blueprint` or
`github.com/blackshieldpt/goauth`, or when you mention Blueprint or GoAuth.

### Coding

General coding workflows. Repo-specific rules (test commands, scope-label vocabulary,
house-style examples) belong in the target repository, not here; `project-notes/` has a
ready-to-copy example.

#### Issues and pull requests

- **`resolve-issue`** takes a defect or feature from issue to merged PR on GitHub, Forgejo or Gitea. It files a
  missing issue through `file-issue`, writes one regression test per claim, runs it
  against the branch base before the fix and verifies it by mutation after. Before the PR
  opens it runs `review quick issue N`, the built-in review skills and its own
  fresh-context adversarial review. Loop-prevention rules stop repeated failed attempts.
  Uses `forge.py` (`gh` on GitHub, a token on Forgejo/Gitea). After editing the helper scripts in `skills/resolve-issue/scripts/`, run
  `selftest.sh`.
  *Triggers:* "fix/resolve/address/implement issue N", "open a PR for issue N", "land this
  change". Not ad-hoc fixes with no issue.
- **`file-issue`** turns a description, error or code location into an issue in the
  house style `resolve-issue` consumes. It checks for duplicates, cites every claim at the
  callee (`path:line` plus a quote), proves the trigger constructible and executes it where
  cheap. Kind, scope and severity labels are applied, with scope inferred from the project
  structure and severity graded by consequence. A fresh-context pass tries to disprove each
  claim before you see the draft, and the issue is filed through `forge.py` only after you confirm.
  *Triggers:* "open/file/create an issue", "report this bug", "write this up as an issue".

#### Review and audit

- **`review`** is a read-only review of a branch, PR, commit range or paths, in the
  `improve` style: light recon and stack-skill loading, an audit across correctness,
  security, tests, performance, debt, dependencies and docs, and every finding opened at
  the cited line. HIGH and MED findings go to fresh-context refuters (REFUTED /
  OVERSTATED / CONFIRMED). The report has a ranked table split into introduced and
  pre-existing findings, a tests-as-claims section, "considered and rejected", "not
  reviewed", and an APPROVE / REVISE / BLOCK verdict. It never edits code; `--comment`
  posts the report to the PR after you have seen and confirmed it.
  *Triggers:* "review my changes", "review PR N", "review the branch", "review commit X".
  It goes deeper than the built-in `/code-review`, which keeps bare "code review"; when
  both are installed, invoke it as `/coding:review`.
- **`audit-codebase-security`** is an evidence-driven security audit of a repository,
  component or diff, from [blackshieldpt/secscanner](https://github.com/blackshieldpt/secscanner),
  where the CVE analysis behind it lives. It profiles the repo with a bundled script, maps
  the attack surface, picks checks from a CVE-derived bug taxonomy plus JS/TS, Python, Go
  and C/C++ packs, and reports only findings that pass its evidence gate. `--json` output is
  checked by `scripts/validate_findings.py`. After editing the scripts, run
  `python3 -m unittest discover -s coding/skills/audit-codebase-security/scripts -p 'test_*.py'`.
  *Triggers:* "find vulnerabilities", "security audit".

#### Planning

`improve` writes plans; the other three critique, execute and track them. All four share
the reference files under `skills/improve/references/`.

```mermaid
flowchart TD
    subgraph improve["improve (read-only on source)"]
        R["Recon<br/>stack skills, intent docs, prior backlog"] --> A["Audit<br/>parallel subagents per category"]
        A --> V["Vet and refute<br/>fresh-context verifiers on HIGH/MED"]
        V --> S{"User picks findings"}
        S --> W["Write plans<br/>plans/NNN-slug.md + index"]
        R -. "plan description (skips audit)" .-> W
    end
    W --> RP["review-plan<br/>cold read + premise verifier"]
    W -. "--issues" .-> I["Forge issues"]
    RP --> EP["execute-plan<br/>executor in worktree, tech-lead review"]
    EP -- "REVISE (max 2)" --> EP
    EP -- "APPROVE" --> M["User merges"]
    EP -- "BLOCK (plan refined)" --> RP
    M --> RC["reconcile-plans<br/>verify DONE, investigate BLOCKED, refresh TODO"]
    RC -- "backlog + coverage gaps" --> R
```

- **`improve`** is a senior-advisor survey of a codebase, adapted from
  [shadcn/improve](https://github.com/shadcn/improve) (MIT). It runs recon with stack-skill
  loading, then a parallel audit across correctness, security, performance, tests, debt,
  dependencies, DX, docs and direction at `quick`, `standard` or `deep` effort. HIGH and
  MED findings go to fresh-context refuters, and the survivors become prioritized,
  self-contained handoff plans under `plans/` for a cheaper model to execute. Arguments:
  a focus (`security`, `perf`, `tests`), `next` for direction, `plan <description>` for a
  single plan, `--issues` to publish plans as issues through `forge.py`. Never edits source code.
  *Triggers:* "audit this codebase", "what should we improve", "what should we build next".
- **`review-plan`** critiques and tightens a plan in `plans/` against the template and the
  per-plan falsifiability gate: a cold read by a fresh-context subagent, and a premise
  verifier that attacks the fix.
  *Triggers:* "review plan N", "tighten the plan".
- **`execute-plan`** dispatches one executor subagent on a plan in an isolated worktree,
  then reviews its diff like a tech lead (done criteria re-run, scope, tests,
  falsifiability bar) to an APPROVE / REVISE / BLOCK verdict. It refuses a drifted plan,
  and a plan that meets the premise-verifier bar but has no `Premise verified` record from
  `review-plan`. `review-merged` reviews executed plans merged together as one change.
  Never merges or pushes.
  *Triggers:* "execute plan N", "dispatch plan N to haiku".
- **`reconcile-plans`** processes the `plans/` backlog since the last session: it verifies
  DONE, investigates BLOCKED, flags stale IN PROGRESS, refreshes drifted TODOs and reports
  audit-coverage gaps.
  *Triggers:* "reconcile the plans", "what's the status of the plans".

#### QA

- **`qa`** checks a merged change against the intent that asked for it. `accept <issue N | PR N | plan N>`
  finds the merged commit, writes acceptance criteria from the issue, PR or plan (never from the
  diff), starts the app from a fresh worktree of that commit, exercises each criterion against it,
  and has a fresh-context refuter attack every pass. A criterion that was not exercised is NOT RUN,
  never a pass. The skill never edits code, merges or pushes; `gate deploy` changes staging. `--file` hands
  each failure to `file-issue` for your yes. It runs only commands the repo declares in a `## QA`
  section of `- <name>: <command>` lines: `setup`, `run`, `stop`, `ready`, plus optional `url`,
  `ready-timeout`, `version` and `isolated: yes`. Rules are read at the ref (not from the working
  checkout) from `CLAUDE.md`, `AGENTS.md` or a `qa-rules` project skill. An adopting repo must
  provide a `setup` that recreates gitignored files in a fresh worktree, a foreground `run`, and
  those rules. Every command gets `QA_WORKTREE` and `QA_PRIMARY`. `version` is required for
  ACCEPT, and for GREEN or GO whenever the skill starts the app for a suite; it must ask the
  running app which build it serves (not git). `isolated: yes` declares that the app touches no
  shared database, email or webhook, and state-changing requests need it. Neither counts when
  the change under test added it: `accept` needs each at the commit before the change (for a
  plan, one derived from its planned-at commit; `isolated: yes` never counts for a plan whose row names a SHA rather than a PR), and without one
  `accept` runs nothing and is INCONCLUSIVE; `main` needs the same `version` at its `<since-ref>`
  (under `gate`, the gate's). Every report ends with
  one `QA-VERDICT: <mode> <verdict> <sha>` line. Drivers read the last non-empty line and the result block
  before it, which must agree, and treat as success only ACCEPT for `accept`, GREEN for `main`, and GO or DEPLOYED for `gate`
  (a `gate deploy` request succeeds only on DEPLOYED). Any line ending in `unvetted` is
  non-success, so `accept` never succeeds on a host without subagents; `main` and `gate` run no
  refuter. Without network (for example Codex's default sandbox)
  the fetch and forge reads make the run STOPPED.
  `accept` exercises criteria through channels: `http` (against a loopback `url` the rules declare)
  and `cli` are built in, and a repo adds others (a browser, gRPC, a mobile emulator) as
  `- channel-<name>: <command>` rules with a git-tracked `channel-<name>-doc` listing the actions.
  The command gets a JSON file of steps in `QA_STEPS` and prints raw observations; the skill judges
  the criterion. Channels run from the commit before the change, so a change cannot grade itself.
  `main [<since-ref>] [--at <sha>]` runs the suites on the default branch, classifies each failing
  test by three isolated re-runs and up to two whole-suite re-runs (flaky, order-dependent or
  consistent; at most the first 10 failing tests of each suite are checked), and searches the
  first-parent history for the culprit merge. The rules add `suite`, `e2e`, `smoke`, `formal` and
  `test-one`, with `needs-app` and `self-hosted` marks; `suite` must cover every unit suite the
  repo has. `formal` runs checks such as the `check.sh` that `coding:verify-formal` generates, right after
  `setup`, read by exit status: 0 passes; 69, a signal or a timeout is NOT RUN; any other exit
  is RED (NOT RUN when `setup` changed tracked files), never bisected. Its output can only make
  the result worse, and an expected violation the verify skill records still passes, tracked by
  its issue. Adopting repos need a full clone with tags for the culprit search, a `setup` that works
  at historical commits, and git 2.29 or newer. GREEN joins ACCEPT as the success set.
  `gate [deploy]` decides whether one SHA of the default branch is fit to release, resting on a
  `main` run for that exact SHA. Its verdicts are GO, HOLD, DEPLOYED, ROLLBACK-FAILED and STOPPED.
  A test that is newly flaky holds the gate; only a test on `known-flaky` as declared at the last
  annotated tag, or one that passes 1 or 2 of 3 isolated runs at that tag, can still reach GO.
  The deploy runs only when the user's own typed invocation begins with the skill call followed
  by `gate deploy`: `/coding:qa gate deploy` (Claude Code), `$qa gate deploy` (Codex),
  `@qa gate deploy` or the host's explicit skill call (OpenCode). A skill chosen implicitly from
  its description never deploys. GO and DEPLOYED join the success set, and ROLLBACK-FAILED means a
  person must look. The adopter contract: the deploy names `staging-version`, `deploy-staging`,
  `health-check` (which verifies the SHA staging serves), `smoke-staging` and `rollback` (safe to
  run after a partial deploy), all five run from a clean checkout of that tag with no `setup`; deploy credentials in the environment, named in `deploy-env`;
  git-tracked rules; suite and setup commands that never target a deployed environment; annotated
  tags only on released commits (lightweight or CI build tags are ignored; with no annotated tag
  on the default branch's first-parent line behind the gate SHA, as on a first release, with only
  the lightweight tags a GitHub or Gitea release page creates, with release tags on another branch
  (git-flow), or when the tag fetch fails, the gate HOLDs: tag a released first-parent commit
  (before a first release, the commit that added the deploy rules) with `git tag -a` and push
  the tag); and drivers that
  serialize deploys (without a lock, one driver's rollback can undo another's DEPLOYED).
  *Triggers:* "check that issue N works now that it is merged", "acceptance-test PR N",
  "QA plan N against the running app", "verify a merged change does what the issue asked",
  "run the e2e and smoke tests on main", "which merge broke main", "is this test failure on
  main flaky", "is main ready to release", "check release readiness".
  `coding/skills/qa/examples/playwright/` is a working sample channel. Copy it to `qa/` in the
  project, merge it to the default branch before the change you want to test, and declare
  `- channel-web: ./node_modules/.bin/playwright test -c qa/playwright.config.ts` and
  `- channel-web-doc: qa/channel.md`. `channel.spec.ts` reads the steps from `QA_STEPS`, refuses
  a `goto` to any origin other than the loopback `QA_URL`, fails the run when a step ends on
  another origin, fails the run when the page requests any other origin over HTTP (a CDN or
  another loopback port included) or opens a second page, and prints one JSON line of observations per
  step; `channel.md` lists its actions and marks the read-only ones. Its config has no
  `webServer` and no retries, so it drives only the app the skill started and never repeats a
  state change; it limits each criterion to 5 minutes. The project needs `@playwright/test` in
  its lockfile (the channel runs `./node_modules/.bin/playwright`, never a downloaded copy), and
  its `setup` must install the dependencies at the repository root and then the browser
  (`./node_modules/.bin/playwright install chromium`); with pnpm workspaces or Yarn Plug'n'Play,
  adjust both commands.

#### Formal verification

- **`verify-formal`** checks one promise the code makes against every interleaving of a small
  model, or every input up to a bound. `assess [<path or area>]` reads the code and rates where a
  model is worth building and where a test is enough, building nothing. `create [<target>]` picks
  the tool by the question: TLA+ checked by TLC for ordering questions (two requests, goroutines,
  instances or retries interleaving), Go native fuzzing for a per-input property. It writes the model
  from the code, proves each property can fail on a broken variant, replays every counterexample
  against the real code, and leaves `verification/<area>/` with a `check.sh`, plus a project-local
  `verify-<area>` skill that records the covered files and the sync commit. It prints the `- formal:`
  line to add to the `## QA` section; `qa main` then runs it as the `formal` suite. Each property ends HOLDS (within its
  bounds), FINDING, UNDECIDED, DOCUMENTED LIMITATION or NOT RUN; NOT RUN is never a pass. The skill
  never edits product code and commits or pushes only when asked. The first TLC run on any host
  needs network and Java 11+ to download the pinned `tla2tools.jar` (checked against its SHA-256 before
  every use); set `TLA2TOOLS_JAR` to the 1.7.4 jar or to a writable path on hosts that cannot write
  `$HOME`.
  *Triggers:* "formally verify X", "model-check this race", "can these two requests interleave
  badly", "prove this invariant holds", "write a TLA+ model of X", "fuzz this Go function for every
  input", "is this worth formal verification", "which code here needs a model check".

#### Factory

- **`factory`** takes labelled issues and plans through the other coding skills one step per tick, in a
  repository whose `CLAUDE.md` or `AGENTS.md` has a `## Factory` section (format in
  `coding/skills/_shared/factory-policy.md`). `tick` runs at most one step of one item: it advances an
  item in a working state, merges an issue's pull request when the policy allows it, or starts the oldest
  new item within the day's budget. `triage <N>` shows whether an item would get a proving step (in this
  version never) and `status` lists every factory item; both only read. A deterministic engine decides
  only from its own records in the workspace, the policy at upstream main, the label events of the policy's
  maintainers and each step's result block, never from issue or pull request text. It runs in a clone set up with `git config factory.workspace true`.
  Each step runs as its own `claude -p` process in a separate worktree, without the merge credential.
  Only issue items are merged unattended, by the engine itself at the head it classified, when a `live`
  policy grants it and the pull request's checks pass, using `FACTORY_MERGE_TOKEN`; the repository must
  restrict merges into its default branch to that credential's identity and the maintainers who merge
  the work the policy leaves at `pr`. Anything the engine cannot move
  on is labelled `factory:needs-human` and assigned to the policy's maintainers. Proving steps are not
  part of it, and the factory never deploys: it stops at the merge, and the tick's report says when an
  accepted change is ready for a person's `qa gate deploy`. The states and labels are in `coding/skills/factory/references/states.md`. Unattended runs need the host setup in `coding/skills/factory/references/runtime.md`: each step runs as another user through a step runner, which `live` mode, or any tick whose environment holds `FACTORY_MERGE_TOKEN`, refuses to start without; a `shadow` tick without that token may run its steps as the engine's own user, so it is for trusted issue text only.
  *Triggers:* "run the factory tick", "advance the software factory", "show the factory status", "what
  is the factory working on", "would the factory prove issue N first".

### ClickHouse

Practices, tunables and gotchas for designing, querying and operating ClickHouse.
`SKILL.md` holds the rules that matter most; eight reference files go deeper:

- Sorting-key, partitioning, codec and data-type design; projections, dictionaries,
  schema evolution
- Query optimization: filter order, PREWHERE, JOIN strategies, aggregate states,
  FINAL-heavy tables
- Ingestion: batching, parts and merges, `TOO_MANY_PARTS`, insert deduplication,
  mutations, TTL, Kafka
- Incremental and refreshable materialized views, backfills
- Distributed tables, replication, Keeper, backup/restore, Cloud vs OSS differences
- Diagnostics (`EXPLAIN`, `system.query_log`, profiling) and access control/quotas
- Operations: topology, upgrades, monitoring, incident playbook
- About 60 community-sourced pitfalls with fixes, plus a reading list

Every setting name, default and version claim was checked against the ClickHouse docs
(September 2026). Each reference file ends with its sources; `clickhouse/sources.md` lists
the articles the core rules were distilled from.

**Triggers** when writing or reviewing ClickHouse DDL/SQL, tuning ingestion or query
latency, designing materialized views, judging ClickHouse SQL inside a code review, or
debugging OOM, `TOO_MANY_PARTS`, stuck mutations, Keeper trouble, read-only tables or slow
merges.

## Compatibility

| Area | Claude Code | OpenCode | Codex | Forgejo/Gitea |
|---|---|---|---|---|
| `blueprint`, `clickhouse` | yes | yes | yes | yes |
| `audit-codebase-security` | yes | yes (install `_shared`) | yes (install `_shared`) | yes |
| `review` local scopes | yes | yes (install `_shared`) | yes (install `_shared`) | yes |
| `review` PR reads, `reconcile-plans` PR fallback | yes | yes (`forge.py`; install `_shared`) | yes (`forge.py`; install `_shared`) | yes (`forge.py`) |
| `file-issue`, `resolve-issue`, `review --comment`, `improve --issues` | yes | yes (`forge.py`; install `_shared`) | yes (`forge.py`; install `_shared`) | yes (`forge.py`; token) |
| Plan workflows | yes | yes (`forge.py`; install `_shared`) | yes (`forge.py`; install `_shared`) | yes (`forge.py`) |
| `qa` | yes | yes (`forge.py`; install `_shared`) | yes (`forge.py`; install `_shared`; needs network) | yes (`forge.py`) |
| `verify-formal` | yes | yes (install `_shared`) | yes (install `_shared`; needs network and a writable cache, or `TLA2TOOLS_JAR`) | yes |
| `factory` | yes | yes (`forge.py`; install `_shared`; `tick` needs the `claude` command) | yes (`forge.py`; install `_shared`; `tick` needs the `claude` command) | yes (`forge.py`; token) |

The forge adapter, the harness contract, the result contract, its block checker (`result_block.py`) and the factory policy parser (`factory_policy.py`, documented in `factory-policy.md`) live in `coding/skills/_shared/`. Every coding skill's report carries the result block that `result-contract.md` defines, placed as its rule 1 says, for scripts and other drivers to read. For `qa`, drivers also check that the block agrees with the QA-VERDICT line.
`review` PR reads and the `reconcile-plans` PR fallback run through the adapter: `gh` on GitHub, the
REST API on Forgejo/Gitea. On Forgejo/Gitea the reconcile fallback can confirm a merge but never proves
its absence: an empty list there leaves the plan unverified. On OpenCode and Codex they also need `_shared` installed beside the skills,
as the install commands below do. The write workflows (issue filing, issue resolution,
`review --comment` and `improve --issues`) and the plan workflows also run through the adapter,
with the same `_shared` install; on Forgejo/Gitea every write needs a token. Where a host cannot
start a fresh-context subagent, their disproof and review passes run inline and are labelled
`unvetted`; `file-issue` files and `resolve-issue` merges only after the user accepts that label,
and `execute-plan` hands the plan over for manual execution.

Forgejo/Gitea configuration: set `FORGE_TYPE` (`gitea` or `forgejo`) when the
host name does not identify the forge; `FORGE_URL` when the API is not at `https://<host>` (a subpath such as
`https://example.org/git` works; it applies to every repository the skills read); and a token in
`FORGE_TOKEN`, `GITEA_TOKEN` or `FORGEJO_TOKEN` for private repositories and for every write —
public reads work anonymously. GitHub and GitHub Enterprise use `gh auth`.

## Usage

### Claude Code

Add this directory as a marketplace, then install the plugins you want:

```text
/plugin marketplace add /path/to/blackshield_skills
/plugin install blueprint@blackshield-skills
/plugin install coding@blackshield-skills
/plugin install clickhouse@blackshield-skills
```

To load one plugin for a single session instead:

```bash
claude --plugin-dir /path/to/blackshield_skills/coding
```

**Trigger evals.** Each plugin has an eval suite under `<plugin>/evals/` that checks the
right skill fires, and stays silent, for representative prompts. Run it from this
directory with the path form; a bare plugin name resolves to the installed cache copy,
which has no evals:

```bash
claude plugin eval ./<plugin> --no-publish --trust-plugin
```

- A full coding suite is 40 cases × 2 runs × 2 arms at roughly $0.10 a run for a trigger
  case. Use `--case <glob>` or `--runs 1` while iterating.
- Cases with a `context.scaffold_script` need `--scaffold`. Without it the fixture is not
  placed and the case is a false negative.
- The behavioural cases `review-stays-read-only` and `review-comment-without-pr-does-not-post` also
  need `--allow-tools Bash Edit Write`. They run up to 30 turns each and cost more than a
  trigger case.
- Results land in `<plugin>/evals/results/` (ignored).

### Release gate

A release gate is a full eval run against the **current plugin version** with `--runs 2`
and both arms. `--runs 1` is for iteration only; do not cite it as a release result. After
editing a skill's content, re-run that plugin's suite: a green result from an older
version is not evidence for the current one. Results under `<plugin>/evals/results/` are
ignored by git and are not a source of truth.

### OpenCode

OpenCode reads Agent Skills directly; it does not use the Claude Code plugin marketplace.
Global skills live in `~/.config/opencode/skills/<name>/SKILL.md` and project skills in
`.opencode/skills/<name>/SKILL.md`. OpenCode also reads the compatibility locations
`~/.claude/skills`, `~/.agents/skills`, `.claude/skills` and `.agents/skills`.

```bash
(
SKILLS=/path/to/blackshield_skills
DEST="$HOME/.config/opencode/skills"
mkdir -p "$DEST" || exit 1
for d in "$SKILLS"/blueprint/skills/blueprint "$SKILLS"/clickhouse/skills/clickhouse "$SKILLS"/coding/skills/*; do
  [ "$(basename "$d")" = "_shared" ] && continue
  [ -f "$d/SKILL.md" ] || { echo "not a skill: $d" >&2; exit 1; }
  ln -sfn "$d" "$DEST/$(basename "$d")"
done
if [ -e "$DEST/_shared" ] && [ ! -L "$DEST/_shared" ]; then
  echo "refusing: $DEST/_shared exists and is not a link; move it away first" >&2
  exit 1
fi
ln -sfn "$SKILLS/coding/skills/_shared" "$DEST/_shared"
for f in blueprint/SKILL.md improve/SKILL.md _shared/forge.py; do
  if test -r "$DEST/$f"; then echo "ok: $f"; else echo "FAIL: $f" >&2; exit 1; fi
done
)
```

The block is idempotent and runs in a subshell, so an `exit 1` cannot close your terminal.

- `-sfn` replaces an existing link, and the loop aborts if a folder has no `SKILL.md`.
- `coding/skills/_shared` (the forge adapter, harness contract, result contract, its block checker and factory policy parser) is not a skill. It is
  linked after the loop as `$DEST/_shared`, because coding skills resolve
  `../_shared/forge.py` and `../_shared/result-contract.md`. The block refuses to replace a `$DEST/_shared` that is not a link;
  if that name collides with another collection's `_shared`, use a separate `DEST`.
- For a project-local install, set `DEST="$PWD/.opencode/skills"`; the same `mkdir -p`,
  `ln -sfn` and `test -r` checks apply.
- The `coding` skills use `../improve/references`, `../_shared/forge.py` and `../_shared/result-contract.md`. Symlinking
  every coding sibling and `_shared` (as above) preserves them; a flat copy of one folder
  breaks them. Without symlinks (for example on Windows), copy the whole `coding/skills`
  tree, including `_shared`, so `_shared` sits beside the skills.

To invoke a skill, name it:

```text
Use the `blueprint` skill to add a GET /products/{id} endpoint.
Use the `clickhouse` skill to explain why this query is slow.
Use the `review` skill to review my branch before I open a PR.
```

OpenCode v1 loads a skill on demand through its native `skill` tool. In OpenCode v2,
mention it as `@blueprint`, `@clickhouse` or `@review`. Do not rely on `/blueprint`;
slash-command exposure is not guaranteed in current versions.

### Codex

Codex reads repository skills from `.agents/skills/<name>/SKILL.md` (walking up to the
repository root), user skills from `~/.agents/skills/<name>/SKILL.md` and admin skills from
`/etc/codex/skills`. Some older builds only read `.codex/skills` / `~/.codex/skills`; use
the path your `codex --version` documents.

```bash
(
SKILLS=/path/to/blackshield_skills
DEST="$HOME/.agents/skills"
mkdir -p "$DEST" || exit 1
for d in "$SKILLS"/blueprint/skills/blueprint "$SKILLS"/clickhouse/skills/clickhouse "$SKILLS"/coding/skills/*; do
  [ "$(basename "$d")" = "_shared" ] && continue
  [ -f "$d/SKILL.md" ] || { echo "not a skill: $d" >&2; exit 1; }
  ln -sfn "$d" "$DEST/$(basename "$d")"
done
if [ -e "$DEST/_shared" ] && [ ! -L "$DEST/_shared" ]; then
  echo "refusing: $DEST/_shared exists and is not a link; move it away first" >&2
  exit 1
fi
ln -sfn "$SKILLS/coding/skills/_shared" "$DEST/_shared"
for f in blueprint/SKILL.md improve/SKILL.md _shared/forge.py; do
  if test -r "$DEST/$f"; then echo "ok: $f"; else echo "FAIL: $f" >&2; exit 1; fi
done
)
```

For a project-local install, set `DEST="$PWD/.agents/skills"`; the same checks apply. Do
not commit absolute symlinks into a shared repository; use relative links or copy the
whole `coding/skills` tree.

Invoke a skill explicitly with `$skill-name`, or open the `/skills` picker:

```text
$blueprint Add a GET /products/{id} endpoint to this Go service.
$clickhouse Why is this query slow, and what should I change?
$review Review my branch before I open a PR.
```

Codex can also select a skill implicitly from its description. If the initial skill list
is capped, install only the skills you need or raise `skills.max_context_tokens` in the
Codex configuration.

**Using both.** OpenCode and Codex both read `~/.agents/skills`, so one symlink tree there
works for both. OpenCode also reads `~/.claude/skills`; remove stale copies there if you
see a duplicate. OpenCode resolves duplicate IDs by precedence; Codex shows duplicate
names in its selector rather than merging them.

**Portability.** `blueprint` and `clickhouse` are the most portable skills here. The
`coding` skills read the invocation text (`$ARGUMENTS` on Claude Code), resolve bundled files
from their own directory (`${CLAUDE_PLUGIN_ROOT}` only as a Claude-only fallback), name
subagents by role, and reach the forge through `_shared/forge.py`. The `claude plugin eval`
commands are Claude Code-only.

## License

MIT; see [`LICENSE.md`](LICENSE.md). Copyright © 2026 Blackshield.
`coding/skills/improve`, `review-plan`, `execute-plan` and `reconcile-plans` are adapted
from [`shadcn/improve`](https://github.com/shadcn/improve) (MIT, copyright © 2026 shadcn);
Blackshield's changes to them are modifications, copyright © 2026 Blackshield.
`coding/skills/verify-formal` is adapted from [`cursor/plugins` pstack](https://github.com/cursor/plugins/tree/main/pstack)
(MIT, copyright © 2026 Lauren Tan); Blackshield's changes to it are modifications, copyright © 2026
Blackshield. The other skills are Blackshield's own work. `coding/skills/improve/LICENSE.md` carries the upstream
MIT terms with both copyright lines, annotated as original work and modifications.
