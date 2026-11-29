# Starting the app

Used by every mode. The project rules are in `SKILL.md`.

- No declared `run` and `ready`: the app is NOT RUN.
- Use the full SHA (`git rev-parse --verify <ref>^{commit}`) and check the worktree's HEAD is it.
- Run `setup` once, with the host's longest command timeout.
- Run `ready` before `run`. If it already succeeds, something else is answering: NOT RUN
  ("ready answered before start"). In `accept`, also probe `url` with
  `curl -sS -o /dev/null --noproxy '*' --max-time 5 <url>`: any exit but 7 is the same failure.
- Start `run` in its own process group, output to a log, and record the group id. `<run id>` is
  unique per run (the SHA's first 12 characters plus the shell's PID):

  `env -u <VAR> … python3 -I -c 'import os,sys;os.setsid();os.execvp("sh",["sh","-c",sys.argv[1]])' "$RUN" >"<scratchpad>/qa-<run id>.log" 2>&1 </dev/null & echo $! >"<scratchpad>/qa-<run id>.pgid"`

- Poll `ready` in tool calls of 60 seconds or less, until it succeeds while the recorded process
  is still alive, or `ready-timeout` passes. A `run` that daemonizes fails this check.
- With `version` declared, run it after `ready`. It must ask the running app which build it
  serves, and its output must hold the SHA's first 7 characters, or the app is NOT RUN ("serving
  another build"). A `version` that reads git or the worktree, or runs a file in the worktree,
  does not count. Without a `version` that counts, no run can be ACCEPT or GREEN ("artifact
  provenance unverified").
- On every exit path after `run` started: run `stop`, then `kill -TERM -- -<pgid>`, wait 10
  seconds, then `kill -KILL -- -<pgid>`.
