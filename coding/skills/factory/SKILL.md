---
name: factory
description: "This skill should be used when the user or a scheduled routine asks to \"run the factory tick\", \"advance the software factory\", \"show the factory status\", or \"what is the factory working on\" in a repository whose CLAUDE.md or AGENTS.md has a `## Factory` section. `tick` takes one maintainer-labelled issue one step through resolve-issue and qa accept, opens pull requests and never merges; `status` only reads. Not for fixing one issue by hand (coding:resolve-issue), executing a plan (coding:execute-plan), checking a merged change (coding:qa), or a repository without a `## Factory` section."
version: 0.7.0
argument-hint: "tick | status"
---

# Software factory: one issue, one step per tick

The factory works through issues a maintainer labelled `factory:fix`. For each one it runs
`coding:resolve-issue` until a pull request is open, waits for a person to merge it, then runs
`coding:qa accept` on the merged change. It never merges and never deploys. Anything it cannot
decide goes back to a maintainer.

## Running it

`$E` is `scripts/factory.py` under this skill's base directory, as an absolute path. Run it from
the factory workspace (`references/runtime.md`):

- `python3 -I "$E" status`: list the items and their states. Reads only.
- `python3 -I "$E" tick`: one tick. Normally a host timer runs this; run it by hand only when
  the user asks.

With no argument, run `status`. Print the engine's output as it is: it is already written for a
person. Never run a coding skill, change a label or comment yourself from this skill.

## What a tick does

1. Checks the workspace (a clone marked `git config factory.workspace true`, no uncommitted
   changes) and reads the `## Factory` policy at upstream main (`references/policy.md`).
   Without an enabled policy it does nothing.
2. Clears an escalation when a maintainer removed `factory:needs-human` after it was added.
3. Notices pull requests a person merged (acceptance comes next) or closed (escalates).
4. Runs at most one step: an item already working, or else the oldest open issue whose
   `factory:fix` label a maintainer added, within today's `items-per-day` budget.

| State | Step | Next |
|---|---|---|
| `resolving` | `/coding:resolve-issue N` | PR open: `pr-open`. Anything else: escalated |
| `pr-open` | none; a person reviews and merges | merged: `accepting`. Closed: escalated |
| `accepting` | `/coding:qa accept PR M` | ACCEPT: `done`. Anything else: escalated |

Each step runs as `claude -p --json-schema`, with `usd-per-step` as its budget. An unattended
run ends at its first reply with no tool call, so a step that returns STOPPED is resumed once
in the same session (`--resume`) with whatever budget it has left. The engine
decides only from that structured result, the forge's labels and label events, and the policy,
never from issue or pull request text. A step with no valid result runs again on the next tick,
up to `step-runs` times, then escalates.

**Escalation** adds `factory:needs-human`, assigns the maintainers and comments with the step,
its verdict and its summary. Removing the label retries the step. To answer a question a step
asked, reply in an issue comment first: maintainer comments are not part of the fingerprint.

**Plan approval.** When `resolve-issue` needs its plan approved (a feature, a new mechanism, a
change to storage or a public interface, or many files), the unattended step posts the claims
and plan as a comment whose first line is `Plan awaiting approval` and stops with
`plan-approval`. The engine records that comment's digest and escalates. A maintainer removing
the label approves the comment as it stands then, and the next step runs as
`/coding:resolve-issue N plan-approved`. If the comment changes before the clearing or before
the step, or a newer one appears, the engine escalates again instead; a step whose plan departs
from the approved one posts a new plan and asks again.

## Trust

Steps run as the engine's own user with an unattended permission mode, so they act on whatever
the issue says. The engine therefore guards who approved which text:

- On its first tick it pins the ids of its four labels. Only label events on those ids, made by
  a maintainer after the pin, count. A label renamed or recreated into a factory name stops the
  tick.
- It admits an issue only if nothing changed it after the maintainer's label (its last update
  is no later than the label, and an issue without an update time counts as changed). Otherwise
  it escalates, and a maintainer clearing that escalation approves the text as it stood when they
  cleared it; a change after that escalates again.
- It fingerprints the title, the body, and every comment not written by a maintainer or by the
  factory. Before each step, and again before it accepts a step's pull request, the issue must
  still have `factory:fix`, still be open (for `resolve-issue`), and match the fingerprint.
  Otherwise it escalates. Clearing an escalation about something else never approves new text.

What it cannot see: text a step reads that changes and changes back while the step runs. Use the
factory only on repositories where the people who can edit or comment on a maintainer-labelled
issue are known.
