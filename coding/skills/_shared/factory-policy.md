# Factory policy

A repository opts in to the software factory (`coding:factory`) by adding a `## Factory` section to its `CLAUDE.md` or `AGENTS.md`. Without the section, or with `enabled: no`, the factory does nothing in that repository. When both files have the section, `CLAUDE.md` is used and the section in `AGENTS.md` is ignored; `parse --ref` names the file it read in its `source` key. `factory_policy.py` in this directory parses it; run `python3 -I <path>/factory_policy.py parse --file CLAUDE.md` to check a policy by hand.

## Where it is read

The factory reads the section only at `<upstream>/<main>` as fetched when its run starts, never from a pull request, a branch or the working copy. A change that touches `CLAUDE.md`, `CLAUDE.local.md`, any `AGENTS*.md` (such as `AGENTS.override.md`), `CODEOWNERS`, `.gitmodules`, `.gitattributes`, `.lfsconfig`, `.mcp.json`, `opencode.json`, `opencode.jsonc` or a `verify_*_fuzz_test.go` file in any directory, `**/.claude/**`, `**/.agents/**`, `**/.opencode/**`, `**/.codex/**`, `.github/**`, `.forgejo/**`, `.gitea/**`, `.woodpecker/**`, `.woodpecker.yml`, `.woodpecker.yaml`, `.drone.yml` or `verification/**` is always classified `pr`, whatever the policy says. So is a change that adds, removes or alters a submodule or a symbolic link. These paths are matched without regard to case. They cover the files this format knows to carry rules, hooks, CI and formal checks; they cannot cover what a repository wires up elsewhere. List in `protected-paths` every file the `## QA` commands run (the deploy steps above all), every file a rule file imports or links to, and give every class above `pr` the `unprotected` condition.

## Example

```
## Factory
- enabled: yes
- mode: shadow
- protected-paths: token/** store/** auth*.go localauth/** *crypt* go.mod
- docs-paths: docs/*.md README.md CHANGELOG.md
- class fix-small: item issue, max-lines 150, tested, unprotected -> merge
- class fix: item issue -> pr
- class plan: item plan -> pr
- default: pr
- caps: step-runs 2
- maintainers: @octo-cat
- budget: items-per-day 5, usd-per-step 20
```

## Lines

Each line is `- <key>: <value>`, and only a line feed or a carriage return ends a line. A line the parser does not understand is an error that names the line, and the factory does nothing until it is fixed. Put the `## Factory` section before any code fence, `$$` math block, HTML or comment in the file, and not in front matter; the parser refuses it otherwise, so what a reader sees rendered is exactly what it parses. A file that opens with a one-line banner such as `<!-- generated -->` needs the section moved above it. A heading that mentions `Factory` and is not exactly the line `## Factory` is an error too, wherever it is in the file, because a reader could take it for the section while the parser would not read it, and the factory would read `AGENTS.md` instead. A line counts as a heading when, past leading whitespace and any quote or list markers (`>`, `-`, `*`, `+`, `1.`, `1)`), it starts with `#`, when the next line is only `=` or `-` characters, or when it holds an HTML heading tag (`<h1>` to `<h6>` or a closing one). An underlined heading is the whole paragraph above the underline. The parser keeps only such a heading's letters, after stripping tags (quoted attributes and comments included) and link targets, decoding entities and NFKC normalisation, and refuses the line when they contain `factory` in any case, or a look-alike of it: each letter that looks like a Latin one (Cyrillic `а`, `с`, `о`, Greek `ο`, `α`, Latin `ƒ` and a few more) is read as that Latin letter first, so `## Fаctоry` and `## ƒасtоrу` are refused; so is a seven-letter run that mixes other letters with two or more ASCII letters all standing where `factory` has them, such as `## ꜰactory`; a heading wholly in another script, such as `## Установка`, is not. So every other heading that mentions the factory, such as `## Factory setup`, must be renamed: a false refusal accepted on purpose. So must a line that mentions the factory just above a line of only `-` or `=` characters, such as a list item above a rule or a front-matter line above its closing `---`. A prose line that mentions the factory is not a heading and is read as usual. A file with no `## Factory` line that holds an HTML heading tag anywhere is refused too, because a heading split over lines could read `Factory`. A refusal in a file without a `## Factory` line counts only when a later rule file has a section it could hide: `CLAUDE.md` is read first, so such a heading there stops the factory only when `AGENTS.md` has a section; with none, the repository has no policy and the factory is disabled. A renderer may still show a heading through syntax this rule does not recognise; both rule files are always protected, so changing them takes a person's merge, and the tick's report names the file and the line it read the section from.

- `enabled`: `yes` or `no`. Required.
- `mode`: `shadow` (the default) or `live`. In `shadow` the factory treats every change as `pr` and records the level a `live` policy would have granted.
- `protected-paths`: space-separated patterns. `**` matches across directories, `*` and `?` do not, and a pattern without a `/` matches the file name in any directory. A pattern also matches everything under a directory of that name, and matching ignores case. A pattern ending in `/` is an error; write `dir/**`. Protected paths take effect through the `unprotected` condition, so when `protected-paths` is set, a class whose level is above `pr` without `unprotected` is an error: it would let a change to a protected path be merged unattended. The always-protected paths above apply to every class.
- `docs-paths`: space-separated patterns, matched as `protected-paths` are, except that a docs pattern does not match files under a directory of that name: `docs/*.md` names Markdown files, and `docs/a.md/run.sh` is not a docs path. List documentation files only; a pattern such as `**` or `*.go` would make code changes count as documentation. On its own it changes no level (the `docs` condition below uses it). When every path an issue item's merged change touches is a docs path, and the change landed as a squash, a rebase or a true merge of the pull request's head (not a fast-forward to it), the factory accepts the change with `qa main` at its merge commit instead of `qa accept` (`coding:factory`, `references/states.md`), because a change to documentation alone has no behaviour an app could show. A path that also matches `protected-paths` or the always-protected paths is not a docs path, whatever this list says.
- `class <name>: <conditions> -> <level>`: conditions are comma-separated, from `item issue`, `item plan`, `item prove`, `max-lines <n>`, `tested`, `unprotected`, `docs`; `item` is required. The level is `pr` or `merge`. The level `merge+staging`, which earlier versions accepted, is an error that says so: the factory no longer deploys. Classes are tried in file order and the first whose conditions all hold wins.
- `default: pr`: optional. A change that matches no class is always `pr`.
- `caps: step-runs <1-5>`: how many times one step may run on an item without the item moving on before the factory asks a person. Default 2.
- `maintainers`: one or more distinct `@logins` (letters, digits, `-`, `_` and `.`). Required when `enabled: yes`. Escalations are assigned to them and mention them. Only their label events count: the factory admits an issue only when a maintainer added its kind label, and an escalation clears only when a maintainer removes `factory:needs-human`. The factory's engine and step accounts must not be listed (a tick stops when they are).
- `budget: items-per-day <1-100>, usd-per-step <amount>`: how many new items may start per UTC day, and the dollar ceiling passed to each step's run, above 0 and at most 500 with up to two decimals. Defaults 5 and 20.

## Conditions

- `item issue|plan|prove`: the work item's kind.
- `max-lines <n>`: added plus deleted lines (lines, not bytes: one long line counts once) are at most `n`, and no changed file is binary.
- `tested`: the change came from `resolve-issue`, which writes one regression test per claim, and its review was vetted.
- `unprotected`: no changed path matches `protected-paths` or the always-protected paths. A renamed file counts under both its old and its new path.
- `docs`: every changed path is a docs path (`docs-paths`, and neither protected nor always protected). Like `unprotected`, it judges the pull request's net change, which is what a squash or a merge commit lands; a rebase merge replays each commit, so a policy using `docs` or `unprotected` above `pr` needs `FACTORY_MERGE_METHOD` `squash` (the default) or `merge`.

## Levels

- `pr`: the factory opens or keeps the pull request; a person merges it.
- `merge`: the factory merges it itself, at the head it classified, once its checks pass.

The factory never deploys. When an item's acceptance check passes, the tick's report says that its merged change is ready for a person's `qa gate deploy`.

Only issue items can be merged unattended in this version: plan items and prove deliveries are always `pr`.
