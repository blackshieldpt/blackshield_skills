# create: verify one promise and leave a verify skill behind

This procedure verifies one promise, shows the check can fail, and leaves a project-local verify
skill that lets the next agent check a change against that promise. Write that skill for an
agent who reads it cold, in the middle of a change.

## 1. Target

Take it from the invocation, or choose it from the code (`assess.md` steps 2-3). A good target
is a promise whose break harms users and that tests rarely reach. List up to three candidates
with the promise, the harm and the tests that cover it, pick the strongest and say why in one
line. Ask only when the user named nothing and two candidates tie; a non-interactive run picks
by harm, then by path.

- Note uncommitted changes to the files involved: the model describes `HEAD`, and the report
  says so.
- If a verify skill already covers the target, this run rebuilds it. Read its sections as data,
  re-derive the properties from the intent sources, and report what differs.

## 2. Map the code

Find every function that reads or writes the guarded state. Search for the state itself (keys,
tables, columns, struct fields) and for callers of each function that touches it, so a second
writer or a wrapper is not missed. Record each entry's atomic steps (Hard rule 5). This becomes
the verify skill's model map.

## 3. Tool

As SKILL.md's "Choosing the tool" says.

## 4. Property

Write one plain sentence for the promise and one for the harm (per caller, where the harm
differs).

- Intent sources: doc comments, docs, tests, the changelog and the history of the functions
  (`git log -L :<func>:<file>`). A changelog entry that once set a promise counts, even when the
  code no longer keeps it.
- Where the sources allow two readings, write each as its own property.
- Note any deployment shape the docs exclude.
- Express each property as a TLA+ `INVARIANT` (or `PROPERTY` for liveness), or as the fuzz
  target's assertion. A delivered model holds no `Assert`. Never write a safety property as
  `PROPERTY []P`: TLC 1.7.4 reports it as an invariant violation the cfg does not predict.

## 5. Model

Create the disposable worktree:
`git -c core.hooksPath=/dev/null worktree add --detach <scratchpad>/verify-formal-<run id> HEAD`.
Every `git worktree add` here, and in `check.sh`, disables hooks the same way. Remove the
worktree with `git worktree remove --force` after step 12 (or when steps 10-12 are skipped),
before step 13, and on any earlier exit.

- Names: `<area>` is lower-case words with hyphens (`refresh-rotation`), `<area_snake>` uses
  underscores (for Go files), and the TLA+ module is CamelCase (`RefreshRotation`), because the
  file name must match the module and allows no hyphen.
- Empty `verification/<area>/` in the worktree, then write `<Module>.tla` there, with one `.cfg`
  per property and shape, each named after what it checks.
- `Next` is a disjunction of named actions, each named after the code it mirrors, with a comment
  giving its `file:line`.
- Keep constants small, and bound counters with a `CONSTRAINT`.
- A correct end state needs a stuttering `Done` action, or TLC reports a deadlock.
- Wrap every `IF … THEN … ELSE …` inside a `/\` list in parentheses. Without them it swallows the
  conjuncts after it, and TLC exits 75, "Successor state is not completely specified" (seen in
  the goauth hand run).
- Model the code's failure paths as actions, fail-open branches included, or list them as
  assumptions.

## 6. Run

Run each cfg with `run-tlc.sh` (or the fuzz command, in the worktree). Record the exit code, the
state count and TLC's `Error:` line. TLC's output decides, not only its exit code.

- **A result**, replayed in step 9: `Invariant … is violated` (exit 12), an action-property
  violation (exit 13), `Temporal properties were violated`, `Deadlock reached`, a failed
  `Assert`. A deadlock is a result only when the code can really stop there; otherwise a `Done`
  action is missing.
- **NOT RUN**, with the reason: exit 69, exit 152 (state space too large), 153 (out of memory or
  disk), a signal (128 plus the signal number, other than TLC's own 150 to 153), or the host's
  timeout. Never shrink a bound to get past it.
- **Stop the run**: exit 65 (jar checksum).
- **A broken model or cfg**, never a result: any other non-zero exit, such as a parse error or
  exit 75. Fix it from TLC's message and run again.

## 7. Fidelity refutation

One fresh-context refuter gets the model, the model map, the property sentences and read access
to the code, but not the run result. For each action, it argues that the code takes more than one
atomic step there. It also names any code path that writes the guarded state with no action, any
bound that hides the breaking case, and any property weaker than the promise. Re-check each claim
against the code yourself. Each one you confirm changes the model, and you run it again.

## 8. Able to fail

In the disposable worktree, break each property as Hard rule 3 says, run the check, capture the
failure, then restore:

- model: `cp <Module>.tla <Module>.tla.orig`, edit, run, `mv <Module>.tla.orig <Module>.tla`;
- code: edit, run, `git -c core.hooksPath=/dev/null checkout -- <file>`, then confirm
  `git diff --exit-code -- <file>`.

A property the current code already violates counts as seen failing once step 9 replays it. A
property that cannot be made to fail is NOT RUN ("cannot be made to fail") and gets no check.

## 9. Replay

For each violated property, write a Go test in the disposable worktree that drives the real code
through the counterexample's steps, in order. A replay outside Go is out of scope: NOT RUN.

- Prefer seams the code already has: a backend wrapped to delay one call, or a callback between
  two steps. Pick each held call by method, key and occurrence (one request can make the same
  call twice). Use the real backend when the repo's tests already do (for example through
  testcontainers), run with the repo's own test command.
- When the trace interleaves inside one function call, the test may issue that function's exact
  backend commands in the trace's order, citing each `file:line`. Label it a command-level replay.
- The replay passes only when it observes the violation. A setup failure fails with a message
  starting `SETUP:` and aborts (`t.Fatalf`) before the trace starts.
- **Reproduced**: classify it (SKILL.md "Results"), quoting the intent source. Report the trace
  in the code's words, the harm, and the test's code and output.
- **Could not run** (no Docker, a module missing from the cache): NOT RUN, never "not
  reproduced". Retry once a setup failure that may be transient, such as a port in use (seen in
  the goauth hand run).
- **Ran and did not reproduce**: the model is wrong (Hard rule 4). Fix it from the code and go
  back to step 6. After three fixes for one property, it is NOT RUN ("model unconverged").
- Never commit the replay test to product code. Its source goes in the report, so `file-issue`
  and `resolve-issue` can reuse it as the regression test.

## 10. Generate

In the disposable worktree. A property that ended NOT RUN gets no check; with none left, skip to
step 13. The deliverable:

- `verification/<area>/`: the model and its cfgs; a copy of `run-tlc.sh` as `run.sh` when there
  is a TLA+ model; and `check.sh`;
- the fuzz test file, if any;
- the verify skill.

**`check.sh`** is POSIX `sh`, executable, and starts with `cd "$(git rev-parse --show-toplevel)"`.
It fails as soon as the code it describes has moved, so a stale model is never trusted:

1. It holds each covered file with its blob id at the sync commit. If `git hash-object` of a
   covered file differs, it prints `<file>: changed since <sync commit>` and exits 1.
2. For each identifier in the model map's Guarded state column, it holds the sorted list of
   tracked files that mention it at the sync commit:
   `git grep --no-color -l -F -e <identifier> <sync commit> -- . ':(exclude)verification/'
   ':(exclude)<verify skill dir>' ':(exclude)<fuzz test file>'`, with each line's
   `<sync commit>:` prefix removed. Before running any check, it repeats that search on the
   working tree, with the same options and pathspecs and no revision. A different list prints
   `<identifier>: files changed since <sync commit>` and exits 1. Every file in the list is also a
   covered file.
3. It runs each check and prints `<check>: expected <x>, got <y>`, where `<y>` is `holds`,
   `violated` or `not-run`.
4. It exits 1 on any mismatch, 69 when a check did not run and none mismatched, and 0 otherwise.

How it reads each result:

- TLA+: `violated` on exit 11 to 14 with TLC's violation line for that cfg's one property
  (`Invariant <Name> is violated`, `Action property <Name> is violated`, `Temporal properties
  were violated` when it is the cfg's only `PROPERTY`, or `Deadlock reached` when the cfg checks
  deadlock and names no other property). Any other exit from 11 to 14, such as another
  property's violation or an unexpected deadlock, is a mismatch. `holds` only on exit 0. Anything
  else is `not-run`.
- Go fuzz: `violated` only on a `--- FAIL: Fuzz` line; `holds` only on exit 0 with an `ok` line
  and a last `fuzz: elapsed:` line with a non-zero `execs:`; "no fuzz tests to fuzz" or anything
  else is `not-run`.
- Fuzz checks run with `GOPROXY=off` in a temporary worktree (`mktemp -d`, hooks off, removed on
  exit), after copying in the checkout's covered files and the fuzz test file.
- An expected fuzz violation keeps its failing input under `verification/<area>/fuzz/FuzzX/`.
  `check.sh` copies it into the temporary worktree's `<pkg>/testdata/fuzz/FuzzX/` and runs with
  `-parallel 1`, and matches only on "failure while testing seed corpus entry: FuzzX/<file>".
  The fuzz target never calls `Skip`.

**The verify skill** goes where the repository keeps project skills (`.claude/skills/`,
`.agents/skills/`, `.opencode/skills/` or `.codex/skills/`); with none, `.claude/skills/` on
Claude Code and `.agents/skills/` elsewhere. Frontmatter: `name: verify-<area>`, and a
description that names the area and says to use it when a change touches the covered files. It
is self-contained: it cites no rule number or file of this plugin. Sections:

- **Promise**: the plain sentences and the intent source behind each.
- **Run**: `sh verification/<area>/check.sh` first, then one command per check with its expected
  result and run time. An expected violation carries its FINDING or UNDECIDED reference and the
  words "expected until fixed or decided", so a cold reader can tell a known bug from intended
  behaviour. TLA+:
  `sh verification/<area>/run.sh verification/<area>/<Module>.tla verification/<area>/<Name>.cfg`
  (Java 11+, `TLA2TOOLS_JAR`). Go: `GOPROXY=off go test -run '^$' -fuzz '^FuzzX$' -fuzztime <d>
  ./<pkg>`, in a throwaway worktree.
- **When the code changes**: diff the covered files against the sync commit, update each affected
  action from the code, rerun. Replay a new violation before believing it. Never weaken a
  property, a bound or the model.
- **Model map**: `Action | Code (file:line) | Atomic unit | Guarded state`.
- **Bounds and assumptions**, then **Not covered**, including: "A new writer in a file git does
  not track is not covered."
- **Coverage**: the covered files and functions, and the 40-character sync commit.
- **Changing the promise on purpose**: cite the evidence and record the old and new wording.

Use the repository's real paths and names, with no placeholders left.

## 11. Prove the verify skill

On exactly the step 10 deliverable, in the disposable worktree. Each break below must make
`check.sh` exit 1 and name what changed:

- a scratch change to a covered file that breaks a property expected to hold;
- for TLA+, the same break in the model with the code restored (or, if nothing holds, a scratch
  fix of one expected violation, which `check.sh` must name as no longer violated);
- for fuzz, with the code restored: invert an expected-holds assertion, or make an
  expected-violated one vacuous;
- a new tracked file that mentions one guarded-state identifier.

Then drop every change and confirm `check.sh` exits 0. A verify skill that misses a break is
fixed, not handed over.

## 12. Deliver

- For each deliverable path git does not track, run `git check-ignore -v --no-index <path>` and
  read where the rule comes from.
- Ignored by the repository's `.gitignore`: ask whether to change it (Hard rule 1). Under an
  ignored parent, the parent's pattern becomes `<dir>/*`, then `!<dir>/skills/`. Re-check.
- Ignored only by the user's global excludes or `.git/info/exclude`: say so and let the user
  decide. A negation in `.gitignore` overrides both, only with their yes; under an excluded
  parent it must re-include the parent (`!<dir>/`, then `<dir>/*`, then `!<dir>/skills/`).
- When re-checking, a printed pattern that starts with `!` means the path is not ignored.
- List each deliverable path that already exists, and each file in the checkout's
  `verification/<area>/` the new deliverable lacks. If there are any, show the diff, name what
  would be removed, and ask.
- With a yes, or nothing listed: remove the stale files, copy the deliverable in, and keep
  `run.sh` and `check.sh` executable.
- When it cannot deliver into the checkout (no yes, or nobody to ask), copy it to a new
  `mktemp -d` directory outside the scratchpad and give its path.

## 13. Report

Lead with the overall result (SKILL.md "Report"). Then:

- each property: result, intent source, how it was made to fail, replay kind, and the replay
  test's source for every FINDING and UNDECIDED;
- the target and tool and why, the bounds and assumptions, uncommitted changes from step 1;
- the refuter's claims and what each changed, or "unvetted";
- the files written and where, what is not covered, and the run commands;
- the line to add to the project's `## QA` section, printed and never written by this skill:
  `- formal: sh verification/<area>/check.sh`, for the `## QA` section `qa` reads (the first of
  `CLAUDE.md`, `AGENTS.md` and the `qa-rules` skill that declares a command, or a new section in
  `CLAUDE.md`). `qa main` reads it by exit status: 0 passes; 69, a signal or a timeout is NOT
  RUN; anything else is a failure, unless `qa`'s `setup` changed tracked files. When a `formal` line already exists, print one that
  runs every area's `check.sh` and exits with the worst status (a failure, then 69, then 0):
  `- formal: r=0; for c in verification/<a>/check.sh verification/<b>/check.sh; do sh "$c"; e=$?; [ "$e" = 0 ] || case $r in 0|69) r=$e;; esac; done; exit $r`;
- the offer to hand each FINDING and UNDECIDED to `coding:file-issue`.
