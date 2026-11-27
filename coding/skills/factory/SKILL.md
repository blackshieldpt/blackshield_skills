---
name: factory
description: "This skill should be used when the user or a scheduled routine asks to \"run the factory tick\", \"advance the software factory\", \"show the factory status\", \"what is the factory working on\", or \"would the factory prove issue N first\" in a repository whose CLAUDE.md or AGENTS.md has a `## Factory` section. `tick` takes one labelled work item (an issue or a plan) one step through the existing coding skills, deciding only from their result blocks and the repository's policy, merges an issue's pull request itself only when that policy grants it, and escalates to a maintainer on anything else; `triage` and `status` only read. Not for fixing one issue by hand (coding:resolve-issue), executing one plan (coding:execute-plan), checking a merged change (coding:qa), or a repository without a `## Factory` section."
version: 0.2.0
argument-hint: "tick | triage <issue-number> | status"
---

# Software factory: one step per tick

The invocation text (Claude Code: `$ARGUMENTS`) is `tick`, `triage <issue-number>` or `status`. When it is empty, `status` is meant. Anything else: say which modes exist and stop.

`$E` is `scripts/factory.py` under this skill's base directory (the directory holding this `SKILL.md`), resolved to an absolute path once. `${CLAUDE_PLUGIN_ROOT}/skills/factory/scripts/factory.py` is a Claude-only fallback when the base directory cannot be found. Run it as `python3 -I "$E" tick`, `python3 -I "$E" triage <N>` or `python3 -I "$E" status`, from the repository's root.

## Hard rules

1. The engine decides and this skill relays. Run the engine once and print its standard output unchanged as your final message. Never run a coding skill yourself here, never change a label, comment, branch or file, and never add text after the engine's output.
2. `tick` runs only in a factory workspace: a clone set up for the factory with `git config factory.workspace true` and no uncommitted changes. In any other checkout the engine stops before it touches the forge.
3. The engine decides from labels, the policy at upstream main and each step's result block, never from issue or pull request text; the only file text it reads is the status cell of a plan item's own row in `plans/README.md`. Every step's prompt is a fixed template filled with numbers and the default branch's name.
4. The engine merges an issue's pull request itself, with its own merge credential, at the head it classified, after the pull request's checks pass, and only when the `## Factory` policy at upstream main grants that change `merge` or higher in `live` mode. Steps never merge. A tick never deploys, and the engine never merges a plan's or a proof's pull request; the staging deploy is the separate `deploy` routine, which runs `qa gate deploy` as its own identity (`references/runtime.md`).
5. Ticks must not overlap: the engine holds a lock on `factory.lock` in the workspace's git directory and stops when another tick holds it. The lock covers one workspace, so a repository has exactly one factory workspace and every tick, scheduled or manual, runs there. A `factory:claimed` label found when a tick starts is a crashed tick: the engine escalates that item and does nothing else.

## Modes

- `tick` runs at most one step of one item, the first in this order: an item in a working state, then a merge of an issue's pull request that the policy lets the factory merge, then the oldest new item while today's `items-per-day` budget lasts. Each step runs as its own `claude -p` process in a separate worktree beside the workspace, or through `FACTORY_STEP_RUNNER` as another user in its own clone, never in the workspace itself. A step can run for as long as `FACTORY_STEP_TIMEOUT` seconds (5400 by default), longer than most hosts let one command run: run the engine in the background where the host supports it and wait for it to finish, or run it directly from a shell. Scheduled routines run it directly.
- `triage <N>` shows whether item `N` would get a proving step before its normal work. In this version the answer is always no. It writes nothing on the forge; it fetches upstream main to read the policy.
- `status` lists every factory item with its kind, state and flags. It writes nothing on the forge; it fetches upstream main to read the policy.

The engine needs the `claude` command for `tick`: each step runs as `claude -p` with the policy's `usd-per-step` as `--max-budget-usd`, and `FACTORY_CLAUDE_ARGS` must name a permission mode that runs unattended (`acceptEdits`, `auto` or `bypassPermissions`). A merge needs `FACTORY_MERGE_TOKEN`, which the engine never passes to a step. Keeping the variable out of a step's environment prevents accidental use only, so a `live` policy also needs `FACTORY_STEP_RUNNER`, a runner that runs each step as a different OS user, and `FACTORY_STEP_ISOLATED=1`; without them, or when the runner's probe reports the engine's own user id or root's, a `live` tick stops before it does anything. The host setup, and the `routine`, `deploy`, `deploy-record` and `cleanup` commands its timers run (not modes of this skill), are in `references/runtime.md`. `triage` and `status` need only the forge. The states, the labels and what each step runs are in `references/states.md`; the policy format is `../_shared/factory-policy.md`.

## Result block

Read `<base directory>/../_shared/result-contract.md` before writing any final report, a stop included; the final report carries the result block it defines, placed as its rule 1 says. `${CLAUDE_PLUGIN_ROOT}/skills/_shared/result-contract.md` is a Claude-only fallback. A run that ends on a question for which this skill's row in that file names no verdict prints `STOPPED` with `escalate: needs-decision`. Its `mode` is one of `tick`, `triage`, `status`. For `tick`, its `verdict` is one of `STEPPED`, `IDLE`, `ESCALATED`, `DISABLED`, `STOPPED`. For `triage`, its `verdict` is one of `PROVE`, `NO-PROVE`, `STOPPED`. For `status`, its `verdict` is one of `REPORTED`, `STOPPED`. Its `artifacts` use `issue:`, `pr:`, `plan:`. Its `kind` is `-`. Its `severity` is `-`. Its `escalate` follows this skill's row in that file. The engine prints the result block as the last lines of its output, so printing that output unchanged satisfies this; a step's own report and result block never appear in it.
