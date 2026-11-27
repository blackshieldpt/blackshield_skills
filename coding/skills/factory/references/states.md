# Factory states and labels

The engine (`scripts/factory.py`) keeps all of its state in labels on the item's issue. This file is the reference for those labels and for what each state runs. `tests/test_factory_docs.py` compares the tables below with the engine.

## Items

An item is an issue carrying exactly one kind label. A person adds it.

| Kind label | Item | Extra label it needs |
|---|---|---|
| `factory:issue` | the issue itself is the work | none |
| `factory:plan` | a tracking issue for one plan | `factory:plan:NNN`, the plan's number |
| `factory:prove` | a request for a formal proof about the issue | none |

`factory:proposed` items are ignored until a person changes the label to one of the three kinds. In this version a `factory:prove` item, and any item labelled into a `proving` state, escalates with `needs-decision` instead of running: `verify-formal` cannot yet take an issue or a plan as its target.

## States

An item without a `factory:state:<state>` label is in its kind's first state, and only an open issue starts. The engine runs the step of the item's state in a separate worktree at upstream main beside the workspace, or, when `FACTORY_STEP_RUNNER` is set, through that runner as the step identity in the step's own clone of upstream main (`runtime.md`), reads the step's result block, and moves the item on only when the verdict is listed here, the block's `escalate` is `none` and its `vetting` is `vetted`, or `n/a` for any step but `resolve-issue`.

| Kind | State | Step | Moves on when | To |
|---|---|---|---|---|
| issue | queued | none: triage | always | resolving |
| issue | proving | `/coding:verify-formal create issue <N>` | `FINDING` | resolving |
| issue | resolving | `/coding:resolve-issue <N>` | `PR-OPEN` | pr-open |
| issue | pr-open | none: the engine merges, or a person does | its pull request is merged | accepting |
| issue | accepting | `/coding:qa accept issue <N>`, or for a docs-only merge `/coding:qa main <parent> --at <merge>` | `ACCEPT`; `GREEN` from `qa main` | done |
| plan | todo | none: triage | always | reviewing |
| plan | proving | `/coding:verify-formal create plan <NNN>` | `FINDING` | reviewing |
| plan | reviewing | `/coding:review-plan <NNN>` | `READY` | executing |
| plan | executing | `/coding:execute-plan <NNN>` | `APPROVE` | pr-open |
| plan | pr-open | none: a person merges the pull request | its pull request is merged | reconciling |
| plan | reconciling | `/coding:reconcile-plans` | `RECONCILED` | accepting |
| plan | accepting | `/coding:qa accept plan <NNN>` | `ACCEPT` | done |
| prove | queued | none | never in this version | proving |
| prove | proving | `/coding:verify-formal create issue <N>` | `HOLDS`, `DOCUMENTED-LIMITATION` | pr-open |
| prove | pr-open | none: a person merges the pull request | its pull request is merged | done |

Docs-only acceptance: an issue item in `accepting` whose merged change touches only the policy's `docs-paths` is checked with `qa main` at its merge commit instead of `qa accept`, with the merge's first parent as the range's start, because a documentation change has no behaviour an app could show. The change counts as docs-only when the pull request is merged into the default branch, its merge commit is on the default branch, its head is the one the engine last fetched to `refs/factory/pr-<P>` while classifying the pull request (it classifies an open factory pull request on each tick that looks at it), it did not land as a fast-forward to that head (when the head is an ancestor of the merge commit, the merge commit must be a true merge whose second parent is the head), and every path changed by the merge commit against its first parent, and by that head against its merge base with the first parent, passes `factory_policy.docs_only` (a docs path that is also protected or always protected is not docs) with no symbolic link, submodule or mode change. When the merge commit's second parent is not that head (a squash or rebase landing), each commit of the pull request is also judged against its own parent, and a pull request with a merge commit of its own is not docs-only. Anything else, any policy without `docs-paths`, and a check that fails (a forge or git error other than a refused credential, which stops the tick) runs `qa accept`; the tick's report then says the docs-only check failed. `qa main` must report the merge commit as its `sha:`; another commit escalates with `needs-decision`.

Entering `pr-open`:
- from `resolving`, the engine checks the one pull request the step reported exists, is open, targets the default branch, closes this issue, was opened by the factory's own forge identity and has a head branch named `<word>/<N>-…`, then records it and its full head commit in `factory-heads` in the workspace's git directory and shows them as `factory:pr:<P>` and `factory:h:<40 hex>`; anything else escalates with `needs-decision`;
- from `executing`, it checks the step reported exactly one branch, `advisor/<NNN>-…`, pushes it and opens a pull request for a person to merge; anything else escalates;
- for a plan item's steps, a `plans/` or `advisor-plans/` directory that the workspace has and upstream main lacks (it is gitignored) is linked into the step's worktree, after `/plans` and `/advisor-plans` are added to the repository's `info/exclude` so the link does not show as an untracked file; through a runner it is copied into the step's clone instead, and afterwards only regular `*.md` files at its top level or under `archive/`, and of those only the item's own plan file (`<NNN>-…`) and `README.md`, are copied back (the index's other rows are not checked);
- from `executing` through a runner, the reported branch is fetched from the bundle the runner wrote, never from the step's clone itself;
- leaving an issue item's `accepting` for `done`, it appends the issue number to `factory-accepted` in the workspace's git directory; the staging deploy reads that record, not the labels;
- from a prove item's `proving`, it commits only the delivered paths (under `verification/`, a `verify-` project skill, or a `verify_*_fuzz_test.go` file) to `factory/prove-<N>` and opens a pull request for a person to merge.

An issue item in `pr-open` is merged by the engine only when all of these hold: the pull request is still open, into the default branch, opened by the factory's own identity, closes this issue and has a head branch named `<word>/<N>-…`; the policy's effective level for its change is `merge` or higher; its pull request and head are the ones the workspace recorded from `resolve-issue`'s report (the labels only display them, and labels that disagree with the record escalate with `needs-decision`); its checks passed (no checks means no merge); and the forge reports no review state that blocks it (`changes_requested`, or `review_required`, which on GitHub means a required review is still missing). The engine marks `factory:merging`, merges with `--head-sha` set to the head it classified, reads the pull request back, and moves the item to `accepting` only when it is merged at that head. A merge the forge reports at any other head escalates: an old Gitea or Forgejo that ignores `head_commit_id` would otherwise merge an unclassified head silently. When the forge refuses the merge, the engine reads the pull request first: merged at the classified head counts as merged; a conflict refusal, or a head that moved, sends the item back to `resolving` with `factory:rebase`, and `resolve-issue` is asked to rebase the pull request and push it, after which it is classified again; any other refusal, and a second refusal of either kind, escalates. A merge call that returns with the pull request not merged removes its line from `factory-merge-intents` again.

An issue pull request the factory will not merge gets `factory:waiting` and one comment saying why, mentioning the maintainers, the first time it waits; pending checks do not count. An item whose issue is closed while it is in a working state other than `accepting`, or in `pr-open` before its pull request merges, escalates with `needs-decision` instead of running its step or being merged. A tick that finds `factory:claimed` together with `factory:merging` crashed during a merge: the item escalates with `needs-decision` and keeps `factory:merging`, so after a person removes `factory:needs-human` the poll still checks the merged head before the item moves on. A `live` policy also needs `FACTORY_STEP_ISOLATED=1` and `FACTORY_STEP_RUNNER` in the tick's environment, and the runner's probe must report a user id other than the engine's and other than 0, or the tick stops before it touches any item. Every pull request the engine merges is recorded with its effective level in `factory-merges` in the workspace's git directory, which the `deploy` routine reads (`runtime.md`); that record, not `factory:merged-by-factory`, decides whether the factory merged a pull request, and a label that disagrees with it escalates with `needs-decision` instead of opening a revert.

A `pr-open` item whose pull request a person merged moves on without a step: an issue item to `accepting`, a plan item to `reconciling`, a prove item to `done`. A pull request closed without a merge escalates. One found merged while the item still carries `factory:merging` (a tick crashed during the merge) gets `factory:merged-by-factory`: merged at the recorded head, and with the engine's intent to merge that pull request at that head in `factory-merge-intents` (written before every merge call), it moves to `accepting` and is added to `factory-merges` at level `merge` (its classified level is not known after the crash, so a staging deploy that includes it waits for a person), and without that intent, or at any other head, it escalates with `needs-decision`.

`reconcile-plans` may answer `needs-decision` about any plan in the backlog. The item moves on when its own plan's row in `plans/README.md` reads `DONE` and `merged` after the step, and escalates otherwise.

`done` removes the item's kind label and working labels and closes the issue if it is still open.

## Triage

Triage runs once, when an issue or plan item leaves its first state. In this version it always answers no-prove: the item goes straight to `resolving` or `reviewing`. `/coding:factory triage <N>` shows that decision.

## Retries, caps and escalation

- A step that printed no valid result block for the skill and mode it ran, or whose block says `escalate: not-run`, runs again on the next tick. `review-plan`'s `REVISE` also runs again. Each such run adds one to `factory:runs:<n>`; when the policy's `step-runs` cap is reached the item escalates with `cap-reached`. A step whose `claude -p` run failed, ran out of budget or timed out counts as printing no block.
- Any other outcome escalates: the item gets `factory:needs-human`, then one comment naming the step, the result block's fields written as prose (never the block itself) and what would unblock it, then, if the forge allows it, the policy's maintainers as assignees. Removing `factory:needs-human` lets the factory run the step again.
- A `qa accept` `REJECT` adds `factory:accept-failed`. When the factory merged that pull request itself (`factory:merged-by-factory`), it also opens a pull request that reverts it (`factory:revert-pr:<P>`) for a person to merge, unless the forge did not report the merge commit or the merge has a shape the factory does not revert (neither a merge commit nor a single-parent commit from a squash merge or a one-commit pull request); the escalation comment and the tick's report then say no revert was opened.
- In a docs-only acceptance, `qa main`'s `FLAKY-ONLY` runs again like `review-plan`'s `REVISE`, its `NOT-RUN` (`escalate: not-run`) like any not-run step, and its `RED` is handled as `qa accept`'s `REJECT`: `factory:accept-failed`, and the revert pull request when the factory merged the change and `qa main` reported the merge commit (a `RED` at another commit opens none). `qa main`'s result block names no culprit, so a `RED` already present at the first parent is reverted the same way; the person who decides on the revert sees `qa main`'s report.
- A tick that stops (`STOPPED`) leaves every item as it was; whoever runs the ticks must alert on it.

## Labels

| Label | Meaning |
|---|---|
| `factory:issue`, `factory:plan`, `factory:prove`, `factory:proposed` | the item's kind |
| `factory:plan:NNN` | the plan a plan item tracks |
| `factory:state:<state>` | the item's state |
| `factory:claimed` | a tick is running this item's step; one found when a tick starts means a tick crashed, and the item escalates |
| `factory:needs-human` | escalated; the factory skips the item until a person removes the label |
| `factory:runs:<n>` | runs of the current state's step that did not move the item on |
| `factory:pr:<P>`, `factory:h:<40 hex>` | the item's pull request and the full head commit `resolve-issue` reported (`h`, not `head`, keeps the label within GitHub's 50-character limit) |
| `factory:shadow-level:<level>` | the level the policy grants the pull request, recorded in shadow and live mode |
| `factory:merging` | the engine is merging the item's pull request |
| `factory:waiting` | the factory said once, in a comment, why it will not merge the item's pull request |
| `factory:rebase`, `factory:merge-refused` | the forge refused the engine's merge; `resolve-issue` rebases next, and a second refusal escalates |
| `factory:merged-by-factory` | the factory merged the item's pull request |
| `factory:accept-failed` | `qa accept` rejected the item after its merge |
| `factory:revert-pr:<P>` | the revert pull request the factory opened |
| `factory:day:<YYYY-MM-DD>` | the UTC day the item started, counted against `items-per-day` together with the workspace's own record of its starts (`factory-starts` in the git directory), whichever is larger, because the forge's label search can lag |

Labels such as `factory:day:<YYYY-MM-DD>`, `factory:pr:<P>`, `factory:plan:NNN` and `factory:h:<40 hex>` accumulate on the repository over time; done items keep only the first three, `factory:state:done` and the outcome labels. On Gitea and Forgejo the adapter reads at most 1000 repository labels, so unused label names must be deleted before a repository reaches that many; the `cleanup` runtime command does that (`runtime.md`).
