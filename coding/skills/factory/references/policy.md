# The `## Factory` policy

A repository opts in by adding a `## Factory` section to its `CLAUDE.md` (or, when `CLAUDE.md`
has none, its `AGENTS.md`). The engine reads it only at `origin/<main>` after fetching, never
from a branch, a pull request or the working copy.

```
## Factory
- enabled: yes
- mode: shadow
- maintainers: @alice @bob
- budget: items-per-day 5, usd-per-step 20
- caps: step-runs 2
```

The section runs from the line that is exactly `## Factory` to the next heading. Each line is
`- <key>: <value>`. A line the engine does not understand stops the tick and names the line.

| Key | Value | Default |
|---|---|---|
| `enabled` | `yes` or `no`. Required | |
| `mode` | `shadow`, the only mode in this version: the factory opens pull requests and never merges | `shadow` |
| `maintainers` | One or more `@login`s. Required when enabled. Only their label events count, and escalations are assigned to them. Never list the factory's own account | |
| `budget` | `items-per-day <1-100>, usd-per-step <amount up to 500>`: new issues admitted per UTC day, and each step's spending cap | `5`, `20` |
| `caps` | `step-runs <1-5>`: runs of one step without a valid result before it escalates | `2` |

To check a policy by hand: `python3 -I -c 'import sys; sys.path.insert(0, "<skill>/scripts");
import factory; print(factory.parse_policy(open("CLAUDE.md").read()))'`.
