# Running the factory on a host

The engine needs one persistent workspace per repository (it holds the lock, the item, label, head, merge, acceptance, rejection and deploy records, and the gitignored `plans/`), so it runs on a host the operator controls, from systemd timers. A GitHub-hosted runner or a cloud routine starts from an empty machine every time and cannot keep that workspace; a self-hosted Actions runner would run, as the engine's user, any workflow a pull request adds, and the factory's own steps open pull requests. A timer every five minutes is both the event path and the sweeper: an idle tick makes six forge calls (the repository, the factory's identity, the repository's labels, and one list per item kind), so twelve idle ticks an hour stay far inside GitHub's 5,000 requests an hour per token. A tick that steps or merges makes a few dozen more (labels, comments, pull request reads), and the step's own skills spend the step token's budget, not the engine's. GitHub's secondary limits also cap content creation (comments, labels, pull requests) per minute and per hour; one step per tick stays well under them, but several repositories sharing one factory account share those limits.

Everything below is per repository; `<repo>` is the workspace's directory name under `/srv/factory` (lowercase letters, digits and `-`).

## Identities

| User | Holds | Never reads |
|---|---|---|
| `factory` (the engine, one for all repositories) | the workspaces `/srv/factory/<repo>`, each repository's `FACTORY_MERGE_TOKEN`, and the engine account's token | a step's or a deploy's credentials |
| `factory-step-<repo>` | an Anthropic credential and the step account's token for `<repo>` | the workspaces, `/etc/factory`, the engine's processes, other repositories' exchange directories |
| `factory-deploy-<repo>` | an Anthropic credential and the staging deploy credentials `qa`'s `deploy-env` names | the same, and it holds no forge credential |

The group `factory-x-<repo>` has three members: `factory`, `factory-step-<repo>` and `factory-deploy-<repo>`. `factory` is a system user whose home is `/var/lib/factory/home` (0700, for `gh`'s configuration); the step and deploy users have no home of their own (each run gets an empty one). The plugin is installed root-owned and read-only under `/opt/factory/plugin`, and every `claude` run loads it with `--plugin-dir`, so no step can change the skills a later step runs.

## Tokens

Three forge accounts act on each repository: the engine account (the factory's own, which the engine token belongs to), the step account, which every step and routine uses and which opens `resolve-issue`'s pull requests, and the operator's own account, whose token only merges. The engine and step accounts are two different accounts because both tokens can write labels: the engine admits an issue, and clears an escalation, only from label events of the policy's `maintainers`, and it refuses a policy that lists the engine or the step account there, so neither account's events can admit an issue or clear an escalation. Give both write access (they push branches) and triage rights (they label), and list neither as a maintainer. All forge tokens are fine-grained, scoped to the one repository, with an expiry date. None has the Workflows, Administration or Secrets permission: a token that can change a workflow can make the forge run code with the repository's secrets.

- Engine token (`GH_TOKEN` in `/etc/factory/<repo>.env`, the engine account): Contents read and write (it pushes the plan, revert and prove branches), Issues read and write (labels, comments, assignment), Pull requests read and write.
- Step token (`GH_TOKEN` in `/etc/factory/step-<repo>.env`, the step account, whose login is `FACTORY_STEP_LOGIN` in the engine's env file): Contents read and write (the steps push their branches), Pull requests read and write, Issues read and write (`resolve-issue` posts its claims and plan as an issue comment and closes duplicates). The routines run as the step identity; their prompts write no issues (`routine qa-main` runs `qa main` without `--file`), and `improve` writes plan files only.
- Merge token (`FACTORY_MERGE_TOKEN` in `/etc/factory/<repo>.env`, the operator's own account): Contents read and write and Pull requests read and write, nothing else. Only the engine's merge call receives it.
- The deploy identity holds no forge token. Its `origin` is the engine's bundle of the checked head, so `qa`'s forge adapter finds no forge there and `qa` takes `origin` and `origin/HEAD` (set by the runner) as upstream; a gate whose nested `main` would need the forge to attribute a failure holds anyway.

Git reaches the forge through a credential helper that answers from the environment's `GH_TOKEN`, never through a URL or a command line: both the engine's and the step's env files hold these three lines, the last in single quotes so systemd takes it literally:

```
GIT_CONFIG_COUNT=1
GIT_CONFIG_KEY_0=credential.https://github.com.helper
GIT_CONFIG_VALUE_0='!f() { test "$1" = get && echo username=x-access-token && echo "password=$GH_TOKEN"; }; f'
```

`origin` is an `https://` URL without a user name or token in it. The engine refuses an `origin` URL that carries one, because it passes that URL to the step.

## Files

- `/etc/factory/<repo>.env` (root, 0600): read by systemd for the engine's units only: the engine token, `FACTORY_MERGE_TOKEN`, the git credential variables above, and the variables below.
- `/etc/factory/step-<repo>.env`, `/etc/factory/deploy-<repo>.env` (root, 0600): read by systemd when it starts a step or a deploy, never by the engine. The step file holds the Anthropic credential, the step token, the git credential variables, `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME`, `GIT_COMMITTER_EMAIL` and a `PATH` with `claude`, the GitHub CLI and `git`; the deploy file holds the Anthropic credential, the deploy credentials and `PATH`.
- `/var/lib/factory/<repo>/exchange` (`factory:factory-x-<repo>`, 2711): `FACTORY_EXCHANGE_DIR`. The engine creates one directory per step in it (group-writable, removed after the step) and reads the step's output back from it; nothing else crosses between the users. Group members can enter a step directory whose name they know but can neither list nor create entries, so a step cannot read or leave anything for another.
- `/usr/local/libexec/factory-step-run` and `factory-deploy-run` (root, 0755), and one sudoers rule for `factory`. The scripts check their own arguments, because the rule cannot: `sudo-rs` refuses wildcards in a command's arguments.

```sh
#!/bin/sh
# factory-step-run <repo> <exchange dir>: run one factory step as factory-step-<repo>, in a fresh unit.
set -eu
repo=$1
case "$repo" in ''|-*|*[!a-z0-9-]*) exit 2 ;; esac
test -f "/etc/factory/step-$repo.env" || exit 2
remove=
if [ "${2-}" = --remove ]; then remove=1; shift; fi
root=/var/lib/factory/$repo/exchange
dir=$(realpath -e -- "$2")
case "$dir" in "$root"/factory-step-*/*) exit 2 ;; "$root"/factory-step-*) ;; *) exit 2 ;; esac
systemctl list-units --all --no-legend --quiet "factory-step-$repo.service" | grep -q . && exit 75
test -z "$remove" || exec rm -rf --one-file-system -- "$dir"
exec systemd-run --quiet --pipe --wait --collect --service-type=exec --unit="factory-step-$repo" \
  --uid="factory-step-$repo" --gid="factory-x-$repo" \
  -p EnvironmentFile="/etc/factory/step-$repo.env" \
  -p RuntimeMaxSec=5700 -p KillMode=control-group \
  -p PrivateTmp=yes -p ProtectSystem=strict -p ProtectHome=tmpfs \
  -p ReadWritePaths="$dir" -p InaccessiblePaths=/srv/factory -p InaccessiblePaths=/etc/factory \
  -p NoNewPrivileges=yes -p RestrictSUIDSGID=yes -p ProtectProc=invisible \
  -p PrivateDevices=yes -p PrivateIPC=yes -p TemporaryFileSystem=/dev/shm:mode=1777 \
  -p MemoryMax=8G -p TasksMax=512 \
  -p IPAddressDeny=169.254.169.254 \
  -E HOME=/tmp -- /usr/bin/python3 -I /opt/factory/plugin/skills/factory/scripts/step_runner.py "$dir"
```

```
factory ALL=(root) NOPASSWD: /usr/local/libexec/factory-step-run, /usr/local/libexec/factory-deploy-run
```

`factory-deploy-run` is the same script with `factory-deploy-<repo>` (as the user and the unit name) and `/etc/factory/deploy-<repo>.env`. Called as `<script> <repo> --remove <dir>`, the script removes that exchange directory as root once the unit is gone (it exits 75 while the unit is still loaded): the engine calls it after every step, probe, routine and deploy, so nothing a step leaves there, a directory it made unwritable included, survives for a later step; the engine then removes what is left itself and stops when the directory is still there. The fixed unit name means a second step of the same repository cannot start while one is still alive: the script exits 75 while the unit is still loaded (the deploy script checks `factory-deploy-<repo>.service` the same way), the engine's probe then fails, so a `live` tick stops with `not-run`, and in `shadow` mode, where the engine does not probe, a step the runner refuses with 75 stops the tick with `not-run` the same way, without counting a run against the item. `step_runner.py` exits 0, 1 or 124 (timeout), never 75, so a step's own exit status cannot look like a busy runner. A unit that is collected between the check and `systemd-run` still makes `systemd-run` refuse the name; that shows as a failed step, retried and counted. A deploy the runner refuses keeps its `failed` state, like any deploy that ends without a verdict. `RuntimeMaxSec` must exceed `FACTORY_STEP_TIMEOUT` (the runner stops the step at that timeout; systemd then ends anything left in the unit), and the engine waits 600 seconds longer than `FACTORY_STEP_TIMEOUT` before it gives up on the runner. `ProtectHome=tmpfs` and `PrivateTmp=yes` give each step an empty home and temporary directory, `ProtectSystem=strict` leaves only its exchange directory writable, and `ProtectProc=invisible` hides every process that is not its own, and `TemporaryFileSystem=/dev/shm` gives each step an empty `/dev/shm` (`PrivateDevices` keeps the host's, and `PrivateIPC` does not cover POSIX shared memory; browsers a step starts still need one), so nothing one step writes reaches the next and no step sees the engine's environment. `IPAddressDeny=169.254.169.254` keeps a step away from a cloud host's metadata service.

## Variables (engine env file)

| Variable | Value |
|---|---|
| `FACTORY_STEP_RUNNER` | `sudo -n /usr/local/libexec/factory-step-run <repo>` |
| `FACTORY_DEPLOY_RUNNER` | `sudo -n /usr/local/libexec/factory-deploy-run <repo>` |
| `FACTORY_EXCHANGE_DIR` | `/var/lib/factory/<repo>/exchange` |
| `FACTORY_STEP_ISOLATED` | `1`, only once the checks below passed on this host |
| `FACTORY_STEP_LOGIN` | the step account's login, never the engine account's |
| `FACTORY_PLUGIN_VERSION` | the version in `/opt/factory/plugin/.claude-plugin/plugin.json`; the engine stops with `not-run` when the installed plugin differs |
| `FACTORY_CLAUDE_ARGS` | `--permission-mode acceptEdits --plugin-dir /opt/factory/plugin --settings /opt/factory/step-settings.json` |
| `FACTORY_STEP_TIMEOUT` | `5400` |
| `FACTORY_MERGE_METHOD` | `squash` |
| `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_0`, `GIT_CONFIG_VALUE_0` | the credential helper above |
| `PATH` | `/usr/local/bin:/usr/bin:/bin`, with the GitHub CLI and `git` (2.46 or later) on it |

`/opt/factory/step-settings.json` (root, 0644) holds the tool allow rules the permission mode needs to run the skills' shell commands without a prompt. The engine checks for a runner that the host's `git` is 2.46 or later, the first that checks the objects of a fetched bundle under `fetch.fsckObjects`.

## Units

`factory-tick@.service` and the other services below share this shape; `%i` is `<repo>`.

```ini
[Unit]
Description=coding:factory tick for %i
OnFailure=factory-alert@%n.service

[Service]
Type=oneshot
User=factory
WorkingDirectory=/srv/factory/%i
EnvironmentFile=/etc/factory/%i.env
ExecStart=/usr/bin/python3 -I /opt/factory/plugin/skills/factory/scripts/factory.py tick
SuccessExitStatus=75
TimeoutStartSec=6600
KillSignal=SIGTERM
```

```ini
[Unit]
Description=coding:factory tick timer for %i

[Timer]
OnCalendar=*:0/5
Persistent=true

[Install]
WantedBy=timers.target
```

The tick runs every five minutes, so a busy tick simply waits for the next timer. The other services retry a busy run instead: they use `Type=exec` with `SuccessExitStatus=75`, `RestartForceExitStatus=75`, `RestartSec=300` and `RuntimeMaxSec=6600` in place of `Type=oneshot` and `TimeoutStartSec=6600`. (A `oneshot` service with both exit settings is not restarted, and one with `RestartForceExitStatus=75` alone fails its start job and starts the alert; measured on systemd 259.)

| Service | `ExecStart` arguments | Timer `OnCalendar` |
|---|---|---|
| `factory-tick@` | `tick` | `*:0/5` |
| `factory-deploy@` | `deploy` | `hourly` |
| `factory-qa-main@` | `routine qa-main` | `daily` |
| `factory-improve@` | `routine improve` | `weekly` |
| `factory-cleanup@` | `cleanup` | `weekly` |

`factory-alert@.service` runs the operator's notification command with `%i` (the failed unit's name). Every engine command exits 1 when it stopped (a `STOPPED` tick, `triage` or `status`, a report without a result block, a runtime command that did not finish, a crash), and a run that systemd ended exits 143 (`SIGTERM`) without a result block; each starts the alert. A run that finds another run holding the workspace's lock (a routine during a tick's timer, a tick during a long step) exits 75, which `SuccessExitStatus=75` counts as success, so a busy workspace does not alert. An escalated item does not start this unit: it notifies its maintainers through the forge (assignment and an @-mention), as the skill always has.

## Before `FACTORY_STEP_ISOLATED=1`

Set it only after these passed on this host, and re-run them after any change to `sudo`, systemd, the runner scripts or the users:

- the probe: as `factory`, `Env().runner_uid()` from the installed `factory.py` prints the id of `factory-step-<repo>`, not `factory`'s and not 0;
- the scripts refuse a path outside the exchange directory (`sudo -n /usr/local/libexec/factory-step-run <repo> /tmp` exits 2, and so does `sudo -n /usr/local/libexec/factory-step-run <repo> --remove /tmp`);
- removal: a step directory in which the step user left a mode-0500 directory holding a file is gone after `sudo -n /usr/local/libexec/factory-step-run <repo> --remove <that directory>` exits 0;
- the host's clock is synchronised (`timedatectl show -p NTPSynchronized --value` prints `yes`): an escalation clears only on a maintainer's label event that the forge dates after the escalation, which the engine dates with this clock;
- isolation: a step run through the runner, while a stand-in process holds the merge token in its environment the way the tick unit does, cannot read `/etc/factory`, the workspace or the stand-in's `/proc` entries, cannot write the plugin, cannot list the exchange directory, finds the merge token nowhere in any `/proc/*/cmdline`, any `/proc/*/environ` or its own environment, leaves no process behind, and leaves nothing in its home, `/tmp`, `/var/tmp` or `/dev/shm` that the next step sees;
- `git` refuses a bundle with a malformed commit under `fetch.fsckObjects`;
- `sysctl -n kernel.yama.ptrace_scope` prints 1 or more (otherwise set `kernel.yama.ptrace_scope=1` in `/etc/sysctl.d`): `step_runner.py` runs as the step's own user, so with 0 a step could trace its runner and rewrite its exit status to 75, which the engine reads as a busy runner and which stops the tick without counting a run.

## What the engine checks, and what it cannot

The engine refuses to run when: the checkout is not a factory workspace, another run holds the lock (exit 75), the workspace has uncommitted changes or no git identity, the installed plugin is not `FACTORY_PLUGIN_VERSION`, the repository is a fork, the forge names no identity, the policy does not parse, `claude` (or the runner) is missing, the runner's `git` is older than 2.46, the permission mode cannot run unattended, `origin`'s URL carries credentials, a merge has no `FACTORY_MERGE_TOKEN`, a runner is set without `FACTORY_STEP_LOGIN` or with the engine account's login in it, the policy lists the engine or the step account as a maintainer, and, for `live`, for any tick whose environment holds `FACTORY_MERGE_TOKEN`, and for the routines and the deploy, when there is no runner or the runner's probe reports the engine's own user id, 0 or nothing (a tick also needs `FACTORY_STEP_ISOLATED=1` then). It refuses a step's output directory that is a link; copies back only regular UTF-8 `*.md` plan files, at most 1 MiB each, 32 MiB and 1000 files in all, never through a link (a plan item's step only its own plan file and the index, `improve` only files that do not exist yet); fetches a step's branch only from a regular bundle file of at most 1 GiB, through its own copy, with `fetch.fsckObjects`; records an intent before each merge call and trusts a merge found after a crash only when its intent matches; stops when it cannot remove an exchange directory or a worktree; and treats only a held lock as busy (any other lock error stops). An item whose record of the merge disagrees with `factory-merges` does not stop the tick: that item escalates with `needs-decision` (`states.md`).

It cannot check: branch protection, who holds triage rights, issue templates, workflows or apps that add labels, the tokens' permissions, the forge's page size, whether a stale head is refused, what the forge reports after a head branch is deleted, the units' timeouts, the alert command, or whether the step's unit really keeps it away from the workspace. The operator measures each of these on a test repository before the first `live` tick.

## Runtime commands

These are run by the units above, not by the skill. Each prints a short report and exits 0, 1 (stopped) or 75 (busy):

- `routine qa-main` runs `/coding:qa main` as the step identity in its own clone, under the workspace lock. Both routines do nothing when the policy is disabled.
- `routine improve` runs `/coding:improve` the same way. When the default branch does not track `plans/` (the workspace must gitignore it, or the copied files would leave the workspace dirty and stop the next tick), the workspace's `plans/` is copied in and the new plan files it wrote are copied back (regular `*.md` files only, at the top level or under `archive/`, never over an existing file); when `plans/` is tracked, nothing is copied back and the routine's plans stay in its clone.
- `deploy` runs `/coding:qa gate deploy` as the deploy identity, only when every first-parent commit on the default branch since the last recorded staging deploy is a pull request the factory merged at `merge+staging` whose merge is in the workspace's `factory-accepted` record and whose issue is neither still `accepting` in its `factory-items` record nor in its `factory-rejected` record (the labels are not read), and only once per head. A batch whose issue is still being accepted waits without being held, and the next run checks again; an issue in `factory-rejected` holds the batch. It holds the workspace lock throughout, so no tick merges meanwhile, and the deploy's `origin` is a bundle of exactly the checked head and one annotated tag, `factory-staging-deployed`, at the last recorded staging deploy, and of no other tag, so `qa` deploys that head and takes the last deploy as its since-ref, whatever tags a step pushed. A batch it may not deploy, and a head `qa` answered `HOLD` for, is held until the default branch moves; held for 24 hours, every run exits 1. A run that ends without a `DEPLOYED` or `HOLD` verdict (a budget or time limit, `ROLLBACK-FAILED`, `STOPPED`, no result block) may have left staging half deployed: every later run stops with `needs-decision` until a person checks staging and records it with `deploy-record`. It records the SHA `qa` deployed only when the report names a full SHA and it is on the default branch, and exits 1 when that is not the commit it checked.
- `deploy-record <report>` records a staging deploy a person ran: `<report>` is a file holding that run's whole `qa gate deploy` report, ending in its result block and its `QA-VERDICT` line. It records only a `DEPLOYED` verdict for a SHA on the default branch, and clears a held or failed deploy. The first deploy is always a person's. Run it as the engine's user with the engine's env file, like the units.
- `release <N>` clears issue `N`'s escalation in the workspace's record and removes `factory:needs-human`, so the next tick runs its step again; it exits 1 when the item is not escalated. The operator runs it as the engine's user with the engine's env file, like `deploy-record`; a maintainer can do the same by removing the label on the forge.
- `cleanup` deletes `factory:day:<date>` labels older than seven days, and per-item labels (`pr`, `revert-pr`, `plan`, `h`, `runs`, `shadow-level`) that no unfinished item carries, at most 50 per run.
