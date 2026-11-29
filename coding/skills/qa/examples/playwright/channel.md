# Channel `web` (Playwright)

The `channel-web-doc` for the sample channel in `channel.spec.ts`. `coding:qa accept`
writes step files using only the actions below, with the listed args. Selectors are
Playwright selectors, for example `role=button[name="Save"]`, `text=Saved` or
`#email`. Paths are relative to the app's `url`; a `goto` to any other origin is refused.
The app must serve every page, script, style, font, image, frame and API call from `url`'s
exact origin (scheme, host and port; `localhost` and `127.0.0.1` are different origins): a
request to any other origin, a CDN or another loopback port included, fails the step (it is
aborted, or for a later hop of a redirect, seen and reported), and so does a step that opens a
second page or ends on another origin. After the last step the spec waits one second and
checks again. A WebSocket to another host is seen and reported the same way; shared workers
and other non-HTTP traffic (preconnect, WebRTC) are not intercepted. Service workers are blocked, so an app that
needs one to work gives wrong observations: do not drive such an app with this channel.
Routing turns off the browser's HTTP cache.

| Action | Args | Marks | Observations printed |
|---|---|---|---|
| `goto` | `path` | read-only | final URL, HTTP status, page title |
| `click` | `selector` | | selector, URL after the click |
| `fill` | `selector`, `value` | | selector, the field's value afterwards |
| `press` | `selector`, `key` | | selector, URL after the key press |
| `text` | `selector` | read-only | inner text of every match |
| `visible` | `selector` | read-only | whether the first match is visible |
| `count` | `selector` | read-only | number of matches |
| `url` | | read-only | current URL |
| `wait` | `selector` | read-only | selector, whether the first match became visible within 5 seconds |

Actions without the `read-only` mark count as changing state: a criterion that uses
one needs `isolated: yes` in the project rules, or the user's yes during the run.

Each step prints one line, `{"step": <i>, "action": "<action>", "observed": {...}}`.
A selector that matches nothing makes `click`, `fill` and `press` time out, and one
that matches several elements fails them (Playwright's strict mode). Either fails the
run, and the skill then reports the criterion NOT RUN, never FAIL.

The whole criterion has 5 minutes, each action 10 seconds and each page load 30 seconds
(`playwright.config.ts`); running out fails the run.

`text`, `visible` and `count` read the page at once. After a `click` or `press` that
updates the page without loading a new one, put a `wait` step on an element the update
shows before reading it. A `wait` gives up after 5 seconds and prints `"visible": false`,
so an update that never appears is judged from the observations, not lost as a failed run.
Any other error in a `wait`, such as an invalid selector, still fails the run.
