"""Content checks for the coding:factory skill: its rules, and its state table against the engine."""

from __future__ import annotations

import importlib.util
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CODING = REPO_ROOT / "coding" / "skills"
SKILL = CODING / "factory" / "SKILL.md"
STATES = CODING / "factory" / "references" / "states.md"
RUNTIME = CODING / "factory" / "references" / "runtime.md"
SHARED_POLICY = CODING / "_shared" / "factory-policy.md"
CONTRACT = CODING / "_shared" / "result-contract.md"
ENGINE = CODING / "factory" / "scripts" / "factory.py"

_SPEC = importlib.util.spec_from_file_location("factory_engine_docs", ENGINE)
factory = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(factory)

HARD_RULES = [
    "The engine decides and this skill relays. Run the engine once and print its standard output unchanged as your final message. Never run a coding skill yourself here, never change a label, comment, branch or file, and never add text after the engine's output.",
    "`tick` runs only in a factory workspace: a clone set up for the factory with `git config factory.workspace true` and no uncommitted changes. In any other checkout the engine stops before it touches the forge.",
    "The engine decides from its own records in the workspace's git directory, the policy at upstream main, the label events of the policy's maintainers on the forge and each step's result block, never from issue or pull request text, and of the labels it reads only the kind labels and `factory:plan:NNN`, to admit an issue, and the absence of `factory:needs-human`, to read an escalated issue's label events; the only file text it reads is the status cell of a plan item's own row in `plans/README.md`. Every step's prompt is a fixed template filled with numbers, commit SHAs the engine checked, and the default branch's name.",
    "The engine merges an issue's pull request itself, with its own merge credential, at the head it classified, after the pull request's checks pass, and only when the `## Factory` policy at upstream main grants that change `merge` or higher in `live` mode. Steps never merge, and the engine never merges a plan's or a proof's pull request. The factory never deploys: it stops at the merge, and when an item's acceptance check passes, the tick's report says that its merged change is ready for a person's `qa gate deploy`.",
    "Ticks must not overlap: the engine holds a lock on `factory.lock` in the workspace's git directory and stops when another tick holds it. The lock covers one workspace, so a repository has exactly one factory workspace and every tick, scheduled or manual, runs there. An item the workspace's record shows as claimed when a tick starts is a crashed tick: the engine escalates that item and does nothing else.",
]


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def flat(text: str) -> str:
    return " ".join(text.split())


def table(text: str, heading: str) -> list[list[str]]:
    section = text.split(heading, 1)[1].split("\n## ", 1)[0]
    rows = []
    for line in section.splitlines():
        if line.startswith("|") and not line.startswith("|---"):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
    return rows[1:]


def merged_by_a_person(kind: str) -> str:
    """The state the engine's poll moves a pr-open item of kind to when a person merged its pull request."""

    class Merged(factory.Env):
        def forge(self, *args, merge=False):
            return {"merged": True, "state": "merged", "head_sha": "a" * 40}

        def merge_intents(self, git_dir):
            return set()

    tick = factory.Tick(Merged())
    tick.ctx, tick.git_dir, moved = {"repo": "github.com/o/r", "main": "main"}, "", []
    tick.set_state = lambda item, state, also=(): moved.append(state)
    item = factory.Item({"number": 1, "state": "open",
                         "labels": ["factory:" + kind, "factory:state:pr-open", "factory:pr:7", "factory:plan:999"]})
    tick.poll(item)
    return moved[0]


class FactoryDocsTest(unittest.TestCase):
    def test_frontmatter(self):
        text = read(SKILL)
        self.assertRegex(text, r"(?m)^name: factory$")
        description = re.search(r'(?m)^description: "(.*)"$', text).group(1)
        self.assertLessEqual(len(description), 1024)
        self.assertIn("`## Factory` section", description)
        self.assertIn("Not for fixing one issue by hand (coding:resolve-issue)", description)

    def test_readme_describes_the_factory(self):
        readme = " ".join(read(REPO_ROOT / "README.md").split())
        for sentence in (
            "A deterministic engine decides only from its own records in the workspace, the policy at upstream "
            "main, the label events of the policy's maintainers and each step's result block, never from issue "
            "or pull request text.",
            "the repository must restrict merges into its default branch to that credential's identity and the "
            "maintainers who merge the work the policy leaves at `pr`.",
            "Proving steps are not part of it, and the factory never deploys: it stops at the merge, and the tick's "
            "report says when an accepted change is ready for a person's `qa gate deploy`.",
            "which `live` mode, or any tick whose environment holds `FACTORY_MERGE_TOKEN`, refuses to start "
            "without; a `shadow` tick without that token may run its steps as the engine's own user, so it is for "
            "trusted issue text only.",
        ):
            with self.subTest(sentence=sentence[:40]):
                self.assertIn(sentence, readme)
        for stale in ("only from labels on the item's issue", "Deploys and proving steps are not part of it"):
            self.assertNotIn(stale, readme)

    def test_hard_rules_pinned(self):
        body = flat(read(SKILL))
        for number, rule in enumerate(HARD_RULES, 1):
            with self.subTest(rule=number):
                self.assertIn(f"{number}. {rule}", body)

    def test_engine_is_run_isolated(self):
        body = flat(read(SKILL))
        self.assertIn("`$E` is `scripts/factory.py` under this skill's base directory", body)
        for mode in ("tick", "triage <N>", "status"):
            with self.subTest(mode=mode):
                self.assertIn(f'`python3 -I "$E" {mode}`', body)
        self.assertEqual(body.count('"$E"'), body.count('`python3 -I "$E" '))

    def test_docs_only_acceptance_is_documented(self):
        item = factory.Item({"number": 4242, "state": "open", "labels": ["factory:issue", "factory:state:accepting"]})
        prompt = factory.step_for(item, "main", ("<parent>", "<merge>"))[2]
        row = {(r[0], r[1]): r for r in table(read(STATES), "## States")}[("issue", "accepting")]
        self.assertIn(f"`{prompt}`", row[2])
        self.assertIn("- `docs-paths`: space-separated patterns", read(SHARED_POLICY))
        self.assertIn("- `docs`: every changed path is a docs path", read(SHARED_POLICY))
        self.assertIn("needs `FACTORY_MERGE_METHOD` `squash` (the default) or `merge`", read(SHARED_POLICY))
        self.assertIn("accepted with `qa main` at its merge commit instead of `qa accept`", read(SKILL))

    def test_state_table_matches_engine(self):
        rows = table(read(STATES), "## States")
        documented = {(r[0], r[1]): r for r in rows}
        expected = set()
        for kind, states in factory.STATES.items():
            for state in states:
                if state != "done":
                    expected.add((kind, state))
        self.assertEqual(set(documented), expected)
        for (kind, state), row in documented.items():
            with self.subTest(kind=kind, state=state):
                if row[2].startswith("`/coding:"):
                    labels = ["factory:" + kind, "factory:plan:999", "factory:state:" + state, "factory:pr:777"]
                    item = factory.Item({"number": 4242, "state": "open", "labels": labels})
                    prompt = factory.step_for(item, "main")[2]
                    prompt = prompt.replace("4242", "<N>").replace("999", "<NNN>").replace("777", "<P>")
                    self.assertTrue(row[2].startswith(f"`{prompt}`"), (row[2], prompt))
                    verdicts = re.findall(r"`([A-Z-]+)`", row[3])
                    advance = sorted(v for (k, s, v), _ in factory.ADVANCE.items() if (k, s) == (kind, state))
                    self.assertEqual(sorted(verdicts), advance)
                    for verdict in verdicts:
                        self.assertEqual(factory.ADVANCE[(kind, state, verdict)], row[4])
                else:
                    self.assertTrue(row[2].startswith("none"))
                    if row[2] == "none: triage":
                        item = factory.Item({"number": 1, "state": "open", "labels": ["factory:" + kind]})
                        self.assertEqual(row[4], factory.first_state(item))
                    elif state == "pr-open":
                        self.assertEqual(row[4], merged_by_a_person(kind))
                    else:
                        self.assertEqual((kind, state, row[2], row[3]), ("prove", "queued", "none", "never in this version"))

    def test_labels_documented(self):
        labels = " ".join(row[0] for row in table(read(STATES), "## Labels"))
        for name in ("factory:claimed", "factory:needs-human", "factory:runs:<n>", "factory:pr:<P>",
                     "factory:h:<40 hex>", "factory:shadow-level:<level>", "factory:merging", "factory:waiting", "factory:rebase",
                     "factory:merge-refused", "factory:merged-by-factory", "factory:accept-failed",
                     "factory:revert-pr:<P>", "factory:day:<YYYY-MM-DD>", "factory:plan:NNN"):
            with self.subTest(label=name):
                self.assertIn(f"`{name}`", labels)
        for name in sorted(factory.FLAG_LABELS | factory.KIND_LABELS):
            with self.subTest(label=name):
                self.assertIn(f"`{name}`", labels)

    def test_runtime_reference_matches_the_engine(self):
        text = RUNTIME.read_text(encoding="utf-8")
        for name in ("\n| `factory-tick@` | `tick` |", "\n| `factory-cleanup@` | `cleanup` |", "\n- `cleanup` deletes",
                     *(f"\n| `factory-{n}@` | `routine {n}` |" for n in factory.ROUTINES),
                     *(f"\n- `routine {n}` runs `{factory.ROUTINES[n][2]}`" for n in factory.ROUTINES),
                     *(f"\n| `{v}` |" for v in ("FACTORY_STEP_RUNNER", "FACTORY_EXCHANGE_DIR", "FACTORY_STEP_ISOLATED",
                                                 "FACTORY_PLUGIN_VERSION", "FACTORY_CLAUDE_ARGS")),
                     '/usr/bin/python3 -I /opt/factory/plugin/skills/factory/scripts/step_runner.py "$dir"', "OnFailure=",
                     "| `FACTORY_CLAUDE_ARGS` | `--permission-mode acceptEdits --plugin-dir /opt/factory/plugin --settings",
                     f"\nSuccessExitStatus={factory.BUSY}\n", f"`SuccessExitStatus={factory.BUSY}`, `RestartForceExitStatus={factory.BUSY}`, `RestartSec=300`", f"{factory.RUNNER_GRACE} seconds longer",
                     "-p TemporaryFileSystem=/dev/shm:mode=1777", '--unit="factory-step-$repo"',
                     'systemctl list-units --all --no-legend --quiet "factory-step-$repo.service" | grep -q . && exit 75',
                     "`sysctl -n kernel.yama.ptrace_scope` prints 1 or more", "| `FACTORY_STEP_LOGIN` |",
                     'if [ "${2-}" = --remove ]; then remove=1; shift; fi',
                     'test -z "$remove" || exec rm -rf --one-file-system -- "$dir"', "- `release <N>` clears",
                     "when the forge refuses to remove the label the release still holds: it exits 0 and says to remove the label by hand"):
            self.assertIn(name, text)
        self.assertIn("`references/runtime.md`", SKILL.read_text(encoding="utf-8"))
        self.assertNotIn("claude -p '/coding:qa gate deploy'", text)
        for path in (RUNTIME, STATES, SKILL, SHARED_POLICY, REPO_ROOT / "README.md"):
            for gone in ("deploy-record", "FACTORY_DEPLOY_RUNNER", "factory-deploy", "factory-accepted", "factory-rejected",
                         "factory-staging-deployed", "- `merge+staging`:", "`merge+staging` and `qa` accepted"):
                with self.subTest(path=path.name, gone=gone):
                    self.assertNotIn(gone, read(path))
        self.assertIn("it holds the lock, the item, label, head and merge records, and the gitignored `plans/`", flat(text))
        policy_doc = flat(read(SHARED_POLICY))
        for sentence in ("The level is `pr` or `merge`. The level `merge+staging`, which earlier versions accepted, is an error "
                         "that says so: the factory no longer deploys.",
                         "The factory never deploys. When an item's acceptance check passes, the tick's report says that its "
                         "merged change is ready for a person's `qa gate deploy`."):
            self.assertIn(sentence, policy_doc)
        self.assertIn("run the deploy steps as a separate user or from CI)",
                      read(CODING / "qa" / "references" / "release-gate.md"))
        self.assertNotIn("see Maintenance notes", read(CODING / "qa" / "references" / "release-gate.md"))

    def test_records_and_accounts_are_documented(self):
        states, runtime, skill = flat(read(STATES)), flat(read(RUNTIME)), flat(read(SKILL))
        for sentence in (
                "Labels on the issue display that record and are never read as state",
                "the latest event on each kind label and `factory:plan:NNN` label on it is that label's addition by an account the policy lists in `maintainers`",
                "a factory label anyone else added last, or a maintainer added before the workspace first saw the label, is removed instead",
                "Each label whose events it reads is pinned in `factory-labels` there to the forge's id for it",
                "and its events count by that id, never by name",
                "has its factory labels removed and is not admitted; it must be filed again as a new issue",
                "is escalated by its number instead (`needs-decision`), never resumed from what the record holds",
                "A new `factory:plan:NNN` label is therefore created first, and added to an issue only after the next tick has listed it",
                "or cannot show a recorded issue, only that issue waits",
                "A pinned label renamed, recreated or deleted is pinned afresh under its current id, with a note in the tick's report, so its earlier events no longer count.",
                "An issue whose record is `done` is never admitted again",
                "the absence of `factory:needs-human`, which makes it read an escalated issue's label events",
                "a label whose latest event is no addition (a removal, or none at all, which a forge that lists events late can show) is kept",
                "When the forge cannot list an issue's label events",
                "The escalation clears only when the forge's timeline shows that a maintainer removed `factory:needs-human` after the escalation, after the label's latest addition in that timeline and later than the escalation's time in the record and than the label's pin, or when the operator runs `factory.py release <N>`",
                "A `factory:needs-human` label anyone else removed is added back.",
                "the pull request recorded for the item in `factory-heads` (never one a label names)",
                "that merge commit must be the item's latest line in `factory-merges`",
                "Likewise `qa accept` must report the item's latest line in `factory-merges` as its `sha:` when there is one",
                "the engine writes the record before it changes a label or posts an escalation comment, so a refused label never "
                "changes the item's state, and an item whose escalation the forge refuses is escalated in the record all the same",
                "When 1000 issues or more carry one kind label, the tick reads the first 1000 the forge lists and says so",
                "A claim is the exception: when the forge refuses `factory:claimed` (or a merge's `factory:merging`), nothing has "
                "run yet, so the claim leaves the record again, the report says so and the tick goes on to the next item; the next "
                "tick tries it again.",
                "drops the flag, goes back to `pr-open` when it has a pull request, and escalates the same way",
                "the tick's report asks a person to rebase the pull request and merge it",
                "the tick's report says that the item's merged change is ready for a person's `qa gate deploy`"):
            with self.subTest(sentence=sentence[:40]):
                self.assertIn(sentence, states)
        for sentence in (
                "The engine and step accounts are two different accounts",
                "No identity holds a deploy credential: the factory stops at the merge and never deploys.",
                "so nothing a step leaves there, a directory it made unwritable included, survives for a later step",
                "for any tick whose environment holds `FACTORY_MERGE_TOKEN`"):
            with self.subTest(sentence=sentence[:40]):
                self.assertIn(sentence, runtime)
        self.assertIn("and any tick whose environment holds `FACTORY_MERGE_TOKEN`, also needs `FACTORY_STEP_RUNNER`", skill)
        self.assertIn("Only their label events count", flat(read(SHARED_POLICY)))
        for sentence in ("A heading that mentions `Factory` and is not exactly the line `## Factory` is an error too",
                         "past leading whitespace and any quote or list markers",
                         "An underlined heading is the whole paragraph above the underline.",
                         "after stripping tags (quoted attributes and comments included) and link targets, decoding entities and NFKC "
                         "normalisation",
                         "such as `## Factory setup`, must be renamed: a false refusal accepted on purpose",
                         "such as a list item above a rule or a front-matter line above its closing `---`",
                         "A file with no `## Factory` line that holds an HTML heading tag anywhere is refused too",
                         "A refusal in a file without a `## Factory` line counts only when a later rule file has a section it could "
                         "hide",
                         "is read as that Latin letter first, so `## Fаctоry` and `## ƒасtоrу` are refused; so is a seven-letter run "
                         "that mixes other letters with two or more ASCII letters all standing where `factory` has them, such as "
                         "`## ꜰactory`; "
                         "a heading wholly in another script, such as `## Установка`, is not",
                         "the tick's report names the file and the line it read the section from"):
            self.assertIn(sentence, flat(read(SHARED_POLICY)))
        self.assertNotIn("`resolve-issue` rebases next", flat(read(STATES)))

    def test_comments_reverts_and_deploys_are_documented(self):
        states, runtime = flat(read(STATES)), flat(read(RUNTIME))
        for sentence in (
                "the item gets one comment that says it needs a person and mentions the maintainers, and nothing about why",
                "that says the factory will not merge it (why is in the tick's report only)",
                "but opens no revert pull request and escalates with `needs-decision`",
                "A `qa accept` `REJECT` of an issue item adds `factory:accept-failed`; a plan item's `REJECT` adds no label "
                "and opens no revert pull request, because the factory never merges a plan's pull request.",
                "or `n/a` for the steps whose row in the result contract allows it (`qa main`, `review-plan`, `reconcile-plans`)",
                "keeps its line in `factory-merge-intents` while the pull request is open at that head",
                "or while the engine's intent to merge it at that head is still recorded",
                "unless that merge commit is already recorded there (a record is never overwritten)",
                "The delivery of a proving step that ran through `FACTORY_STEP_RUNNER` is refused with `not-run`"):
            with self.subTest(sentence=sentence[:40]):
                self.assertIn(sentence, states)
        labels = {r[0]: r[1] for r in table(read(STATES), "## Labels")}
        self.assertEqual(labels["`factory:accept-failed`"], "`qa accept` rejected an issue item after its merge")
        self.assertIn("An item whose record of the merge disagrees with `factory-merges` does not stop the tick", runtime)
        self.assertNotIn("record of the merge disagrees with `factory-merges`, a runner", runtime)
        row = next(l for l in read(CONTRACT).splitlines() if l.startswith("| factory |"))
        for reason in ("a docs-only acceptance whose `qa main` checked another merge or found the default branch red",
                       "a proving step's delivery under a step runner",
                       "`live` mode or a tick holding `FACTORY_MERGE_TOKEN` without isolated steps",
                       "a policy that names the engine's or the steps' account as a maintainer",
                       "a runner that is missing, lacks `FACTORY_EXCHANGE_DIR`, has a `git` older than 2.46 or runs its probe as the engine's user or root "
                       "(in `live` mode or with `FACTORY_MERGE_TOKEN`)"):
            with self.subTest(reason=reason[:40]):
                self.assertIn(reason, row)

    def test_trust_limits_are_documented(self):
        states, runtime = flat(read(STATES)), flat(read(RUNTIME))
        for sentence in (
                "(or `needs-decision` on `reconcile-plans`' `RECONCILED`, below)",
                "the factory does not compare the plan with the version a maintainer reviewed"):
            with self.subTest(sentence=sentence[:40]):
                self.assertIn(sentence, states)
        for sentence in (
                "must also restrict who can dismiss a pull request review to the maintainers",
                "Gitea and Forgejo have no Workflows permission",
                "`plans/README.md` comes back only when the workspace had none"):
            with self.subTest(sentence=sentence[:40]):
                self.assertIn(sentence, runtime)
        skill = flat(read(SKILL))
        for sentence in ('A `shadow` tick whose environment holds no `FACTORY_MERGE_TOKEN` may run its steps without the '
                         "runner: as the engine's own OS user, with the unattended permission mode, the engine's forge token "
                         'and write access to the workspace records; what it changes as that user outlasts the tick.',
                         'So a `shadow` policy without a runner is for trusted issue text only, and unsafe on public or '
                         'attacker-written issues. For those, set `FACTORY_STEP_RUNNER` and check by hand that it runs each '
                         'step as another, unprivileged user: a `shadow` tick without `FACTORY_MERGE_TOKEN` neither reads '
                         "`FACTORY_STEP_ISOLATED` nor runs the runner's probe, so nothing stops it when the runner runs a step"
                         " as the engine's user or root."):
            with self.subTest(sentence=sentence[:40]):
                self.assertIn(sentence, runtime)
                self.assertIn(sentence, skill)

    def test_triage_never_proves(self):
        triage = flat(read(STATES)).split("## Triage", 1)[1].split("## Retries", 1)[0]
        self.assertIn("always answers no-prove", triage)


if __name__ == "__main__":
    unittest.main()
