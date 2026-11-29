"""Tests for factory.py: a real git workspace, a fake forge and a fake step driver."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

import factory
from factory import Stop, Tick, parse_policy, PolicyError

POLICY = """# Project

## Factory
- enabled: yes
- mode: shadow
- maintainers: @maint
- budget: items-per-day 2, usd-per-step 7.5
- caps: step-runs 2

## Build
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def workspace(tmp: Path, claude_md: str = POLICY, mark: bool = True) -> Path:
    origin, ws = tmp / "origin.git", tmp / "ws"
    git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp, "clone", "-q", str(origin), str(ws))
    git(ws, "checkout", "-q", "-b", "main")
    (ws / "CLAUDE.md").write_text(claude_md)
    git(ws, "add", "CLAUDE.md")
    git(ws, "commit", "-qm", "init")
    git(ws, "push", "-q", "origin", "main")
    if mark:
        git(ws, "config", "factory.workspace", "true")
    return ws


class FakeForge:
    def __init__(self) -> None:
        self.issues: dict[int, dict] = {}
        self.events: dict[int, list] = {}
        self.prs: dict[int, dict] = {}
        self.comments: list[tuple[int, str]] = []
        self.edits: list[list[str]] = []
        self.label_ids: dict[str, str] = {"bug": "L_bug", **{k: f"L_{k}" for k in factory.LABELS}}

    def issue(self, n: int, labelled_by: str = "maint", at: str = "2999-01-01T00:00:00Z") -> None:
        self.issues[n] = {"number": n, "labels": [factory.KIND], "state": "open",
                          "title": f"issue {n}", "body": "do the thing"}
        self.events[n] = [{"event": "labeled", "label": factory.KIND, "label_id": self.label_ids.get(factory.KIND),
                           "actor": labelled_by, "created_at": at}]

    def unlabel(self, n: int, label: str, actor: str, at: str = "2999-01-02T00:00:00Z") -> None:
        self.issues[n]["labels"].remove(label)
        self.events[n].append({"event": "unlabeled", "label": label, "label_id": self.label_ids[label],
                               "actor": actor, "created_at": at})

    def comment(self, n: int, body: str) -> None:
        self.comments.append((n, body))

    def call(self, *args: str):
        if args[0] == "repo":
            return {"default_branch": "main", "fork": False}
        if args[0] == "viewer":
            return {"login": "bot"}
        if args[:2] == ("issue", "list"):
            return [i for i in self.issues.values() if factory.KIND in i["labels"]]
        if args[:2] == ("issue", "view"):
            return self.issues[int(args[2])]
        if args[:2] == ("issue", "events"):
            return self.events[int(args[2])]
        if args[:2] == ("issue", "edit"):
            self.edits.append(list(args))
            labels = self.issues[int(args[2])]["labels"]
            for flag, value in zip(args[3::2], args[4::2]):
                if flag == "--add-label" and value not in labels:
                    labels.append(value)
                if flag == "--remove-label" and value in labels:
                    labels.remove(value)
            return {}
        if args[:2] == ("label", "list"):
            return [{"name": k, "id": v} for k, v in self.label_ids.items()]
        if args[:2] == ("label", "create"):
            self.label_ids.setdefault(args[2], f"L_{args[2]}")
            return {}
        if args[:2] == ("pr", "view"):
            return self.prs[int(args[2])]
        raise AssertionError(f"unexpected forge call {args}")


class Driver:
    """Returns queued step results and records the prompts."""

    def __init__(self, *results) -> None:
        self.results = list(results)
        self.prompts: list[tuple[str, str, float]] = []
        self.dirty = False

    def __call__(self, prompt, state, usd, cwd):
        self.prompts.append((prompt, state, usd))
        if self.dirty:
            (cwd / "stray.txt").write_text("x")
        return self.results.pop(0), 1.25


def block(verdict: str, *artifacts: str, escalate: str = "none") -> dict:
    return {"verdict": verdict, "escalate": escalate, "artifacts": list(artifacts), "summary": "did it"}


class PolicyTest(unittest.TestCase):
    def test_reads_every_key(self):
        policy = parse_policy(POLICY)
        self.assertEqual(policy["maintainers"], ["maint"])
        self.assertEqual((policy["items-per-day"], policy["usd-per-step"], policy["step-runs"]), (2, 7.5, 2))

    def test_no_section_is_no_policy(self):
        self.assertIsNone(parse_policy("# Project\n\n## Factory setup\n"))

    def test_errors_name_the_line(self):
        for text, message in [
            ("## Factory\n- enabled: yes\n- maintainers: @m\n- colour: blue\n", "line 4: unknown key"),
            ("## Factory\n- enabled: yes\n- maintainers: @m\n- mode: live\n", "line 4: this version runs"),
            ("## Factory\nenabled yes\n", "line 2: expected"),
            ("## Factory\n- enabled: yes\n", "`maintainers` is required"),
            ("## Factory\n- maintainers: @m\n", "`enabled` is required"),
            ("## Factory\n- enabled: yes\n- maintainers: m\n", "line 3: maintainers"),
            ("## Factory\n- enabled: yes\n- maintainers: @m\n- caps: step-runs 9\n", "line 4: `caps"),
        ]:
            with self.subTest(text=text), self.assertRaises(PolicyError) as caught:
                parse_policy(text)
            self.assertIn(message, str(caught.exception))


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = workspace(Path(self.tmp.name))
        self.forge = FakeForge()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def tick(self, driver: Driver, today: str = "2026-11-29") -> Tick:
        tick = Tick(self.ws, self.forge, driver, today=today)
        tick.tick()
        return tick

    def item(self, n: int) -> dict:
        return Tick(self.ws, self.forge).state["items"][str(n)]


class TickTest(Base):
    def test_full_path_to_done(self):
        self.forge.issue(7)
        self.forge.prs[12] = {"state": "open", "author": "bot", "closing_issues": [7], "merged": False}
        driver = Driver(block("PR-OPEN", "pr:12"), block("ACCEPT"))
        self.tick(driver)
        self.assertEqual(driver.prompts, [("/coding:resolve-issue 7", "resolving", 7.5)])
        self.assertEqual((self.item(7)["state"], self.item(7)["pr"]), ("pr-open", 12))
        self.assertIn(factory.PR_OPEN, self.forge.issues[7]["labels"])
        self.tick(driver)
        self.assertEqual(len(driver.prompts), 1, "nothing runs while the PR waits for a person")
        self.forge.prs[12].update(merged=True, state="closed")
        self.tick(driver)
        self.assertEqual(driver.prompts[-1], ("/coding:qa accept PR 12", "accepting", 7.5))
        self.assertEqual(self.item(7)["state"], "done")
        self.assertEqual(self.forge.issues[7]["labels"], [factory.KIND, factory.DONE])

    def test_only_a_maintainer_label_admits(self):
        self.forge.issue(3, labelled_by="stranger")
        driver = Driver()
        tick = self.tick(driver)
        self.assertEqual(driver.prompts, [])
        self.assertIn("Nothing to do.", tick.notes)

    def test_items_per_day_budget(self):
        for n in (1, 2, 3):
            self.forge.issue(n)
        driver = Driver(*[block("FAILED", escalate="cap-reached")] * 3)
        for _ in range(3):
            self.tick(driver)
        self.assertEqual([p[0] for p in driver.prompts], ["/coding:resolve-issue 1", "/coding:resolve-issue 2"])
        self.tick(driver, today="2026-11-30")
        self.assertEqual(driver.prompts[-1][0], "/coding:resolve-issue 3")

    def test_a_pr_that_does_not_close_the_issue_escalates(self):
        self.forge.issue(7)
        self.forge.prs[12] = {"state": "open", "author": "bot", "closing_issues": [8], "merged": False}
        self.tick(Driver(block("PR-OPEN", "pr:12")))
        self.assertEqual(self.item(7)["state"], "escalated")
        self.assertIn("named none that closes this issue", self.forge.comments[-1][1])

    def test_no_result_retries_then_escalates_at_the_cap(self):
        self.forge.issue(7)
        driver = Driver(None, None)
        self.tick(driver)
        self.assertEqual(self.item(7)["state"], "resolving")
        self.tick(driver)
        self.assertEqual((self.item(7)["state"], self.item(7)["resume"]), ("escalated", "resolving"))
        self.assertIn("not-run", self.forge.comments[-1][1])
        self.assertIn(["--add-assignee", "maint"], [e[-2:] for e in self.forge.edits])

    def test_escalation_clears_only_on_a_later_maintainer_removal(self):
        self.forge.issue(7)
        driver = Driver(block("STOPPED", escalate="auth"), block("FAILED", escalate="cap-reached"))
        self.tick(driver)
        self.assertEqual(self.item(7)["state"], "escalated")
        self.forge.unlabel(7, factory.NEEDS_HUMAN, "stranger")
        self.tick(driver)
        self.assertIn(factory.NEEDS_HUMAN, self.forge.issues[7]["labels"], "put back")
        self.assertEqual(len(driver.prompts), 1)
        self.forge.unlabel(7, factory.NEEDS_HUMAN, "maint", at="2000-01-01T00:00:00Z")
        self.tick(driver)
        self.assertEqual(len(driver.prompts), 1, "an event older than the escalation does not count")
        self.forge.unlabel(7, factory.NEEDS_HUMAN, "maint")
        self.tick(driver)
        self.assertEqual(driver.prompts[-1][0], "/coding:resolve-issue 7")

    def test_a_closed_pr_escalates(self):
        self.forge.issue(7)
        self.forge.prs[12] = {"state": "open", "author": "bot", "closing_issues": [7], "merged": False}
        self.tick(Driver(block("PR-OPEN", "pr:12")))
        self.forge.prs[12]["state"] = "closed"
        self.tick(Driver())
        self.assertEqual((self.item(7)["state"], self.item(7)["resume"]), ("escalated", "pr-open"))

    def test_a_step_that_dirties_the_workspace_stops(self):
        self.forge.issue(7)
        driver = Driver(block("PR-OPEN", "pr:12"))
        driver.dirty = True
        with self.assertRaises(Stop):
            self.tick(driver)
        self.assertEqual(self.item(7)["state"], "escalated")

    def test_a_rejected_acceptance_escalates(self):
        self.forge.issue(7)
        self.forge.prs[12] = {"state": "closed", "author": "bot", "closing_issues": [7], "merged": True}
        tick = Tick(self.ws, self.forge, Driver(block("REJECT", escalate="none")))
        tick.state["items"]["7"] = {"state": "accepting", "runs": 0, "pr": 12,
                                    "text": tick.fingerprint(self.forge.issues[7])}
        tick.save()
        tick.tick()
        self.assertEqual(self.item(7)["state"], "escalated")
        self.assertIn("ended with REJECT", self.forge.comments[-1][1])


class TrustTest(Base):
    def test_old_events_on_a_renamed_label_do_not_admit(self):
        self.forge.issue(4, at="2020-01-01T00:00:00Z")
        driver = Driver()
        self.tick(driver)
        self.assertEqual(driver.prompts, [], "a maintainer event older than the pin never counts")

    def test_a_replaced_label_stops_the_tick(self):
        self.tick(Driver())
        self.forge.label_ids[factory.KIND] = "L_other"
        with self.assertRaises(Stop) as caught:
            self.tick(Driver())
        self.assertIn("deleted or replaced", str(caught.exception))

    def test_an_edited_issue_does_not_run_again(self):
        self.forge.issue(7)
        driver = Driver(None, block("PR-OPEN", "pr:12"))
        self.tick(driver)
        self.forge.issues[7]["body"] = "now do something else"
        self.tick(driver)
        self.assertEqual(len(driver.prompts), 1)
        self.assertEqual(self.item(7)["state"], "escalated")
        self.assertIn("title or body changed", self.forge.comments[-1][1])

    def test_a_removed_kind_label_stops_the_item(self):
        self.forge.issue(7)
        driver = Driver(None)
        self.tick(driver)
        self.forge.unlabel(7, factory.KIND, "maint")
        self.tick(driver)
        self.assertEqual(self.item(7)["state"], "escalated")


class GuardTest(unittest.TestCase):
    def test_refusals(self):
        cases = [
            (dict(mark=False), "not a factory workspace"),
            (dict(claude_md=POLICY.replace("@maint", "@maint @bot")), "own account"),
            (dict(claude_md="## Factory\n- enabled: maybe\n"), "is invalid"),
        ]
        for kwargs, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as tmp:
                ws = workspace(Path(tmp), **kwargs)
                with self.assertRaises(Stop) as caught:
                    Tick(ws, FakeForge(), Driver()).tick()
                self.assertIn(message, str(caught.exception))

    def test_disabled_without_a_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = workspace(Path(tmp), claude_md="# Project\n")
            driver = Driver()
            self.assertEqual(Tick(ws, FakeForge(), driver).tick(), 0)
            self.assertEqual(driver.prompts, [])

    def test_a_dirty_workspace_stops_before_the_forge(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = workspace(Path(tmp))
            (ws / "CLAUDE.md").write_text("changed")
            with self.assertRaises(Stop) as caught:
                Tick(ws, FakeForge(), Driver()).tick()
            self.assertIn("uncommitted changes", str(caught.exception))

    def test_schema_limits_the_verdict(self):
        self.assertTrue(factory.valid(block("PR-OPEN"), "resolving"))
        self.assertFalse(factory.valid(block("ACCEPT"), "resolving"))
        self.assertFalse(factory.valid({**block("PR-OPEN"), "artifacts": [3]}, "resolving"))
        self.assertEqual(factory.schema_for("accepting")["properties"]["verdict"]["enum"],
                         ["ACCEPT", "REJECT", "INCONCLUSIVE", "STOPPED"])


if __name__ == "__main__":
    unittest.main()
