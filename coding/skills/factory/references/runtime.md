# Running the factory on a host

**Read this first.** Steps run as the factory's user with an unattended permission mode, and
act on the issue's text and comments. Only a maintainer's `factory:fix` label admits an issue,
and any later edit, or a comment from anyone but a maintainer, stops it until a maintainer
clears the escalation (`SKILL.md`, Trust). Use the factory only where the people who can edit or
comment on such an issue are known.

## Setup, once per repository

1. A dedicated OS user (`factory`) and a forge account for it, with write access to the
   repository (push branches, open pull requests, comment, label). It must not be a maintainer
   in the policy. Log `gh` in as that account, or set the Forgejo/Gitea token.
2. Install Claude Code and the `coding` plugin for that user, and log in.
3. Clone the repository and mark it: `git clone <url> ~/factory/<repo>`, then
   `git -C ~/factory/<repo> config factory.workspace true`. Set a git identity there. Nothing
   else uses this clone.
4. Add the `## Factory` section (`policy.md`) to the repository's `CLAUDE.md` through a reviewed
   pull request, and protect `CLAUDE.md` and `AGENTS.md` so changing them needs a person's merge.
5. Check by hand: `cd ~/factory/<repo> && python3 -I <plugin>/skills/factory/scripts/factory.py status`.

## Environment

| Variable | Purpose |
|---|---|
| `FACTORY_CLAUDE_ARGS` | Extra `claude` arguments, for example `--permission-mode bypassPermissions --model opus` |
| `FACTORY_STEP_TIMEOUT` | Seconds before a step is abandoned (default 3600) |

## Timer

`~/.config/systemd/user/factory-<repo>.service`:

```ini
[Service]
Type=oneshot
WorkingDirectory=%h/factory/<repo>
Environment=FACTORY_CLAUDE_ARGS=--permission-mode bypassPermissions
ExecStart=/usr/bin/python3 -I <plugin>/skills/factory/scripts/factory.py tick
```

`~/.config/systemd/user/factory-<repo>.timer`:

```ini
[Timer]
OnBootSec=5min
OnUnitInactiveSec=5min

[Install]
WantedBy=timers.target
```

Enable with `systemctl --user enable --now factory-<repo>.timer` and
`loginctl enable-linger factory`. Read ticks with `journalctl --user -u factory-<repo>`. A tick
exits 0 when it ran or had nothing to do, 75 when another tick holds the lock, and 1 when it
stopped; the output says why.

## When it stops

- "uncommitted changes": a step left files in the workspace. Look, then `git stash` or
  `git checkout -- .`, and remove the `factory:needs-human` label on the item it names.
- "policy … is invalid": fix the `## Factory` section on main.
- "label … was deleted or replaced": someone changed a factory label. Find out who and why, then
  remove that label's entry under `labels` in the state file; the next tick pins it again, and
  only label events after that count.
- Item state lives in `.git/factory/state.json` in the workspace. Deleting an item's entry makes
  the factory treat the issue as new.
