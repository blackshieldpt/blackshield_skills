"""Tests for loop.py: real git (bare origin, clone, linked worktree, symlink) and a fake step driver."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional

import loop as L
from loop import Loop, Options, Stop

sys.path.insert(0, str(L.FORGE.parent))
import forge as forge_adapter  # noqa: E402  (the real adapter's parser checks every call the engine makes)

TODAY = "2026-12-01"
PREM_OK = "2026-11-30, by coding:review-plan"
LOOP_PY = Path(L.__file__).resolve()
UNEXPECTED = {"verdict": "STOPPED", "escalate": "none", "artifacts": [], "summary": "fake: unexpected prompt"}
SHA_A = "a" * 40


def g(cwd: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          cwd=cwd, check=check, capture_output=True, text=True)
    return proc.stdout.strip()


def blk(verdict: str, *artifacts: str, escalate: str = "none", summary: str = "did it") -> dict:
    return {"verdict": verdict, "escalate": escalate, "artifacts": list(artifacts), "summary": summary}


def approve(n: str = "001", sha: str = SHA_A) -> dict:
    return blk("APPROVE", f"branch:advisor/{n}-x", f"sha:{sha}")


class FakeDriver:
    """Returns queued results, records (prompt, kind, cwd), and imitates what the plan skills write."""

    def __init__(self, queues: dict[str, list]) -> None:
        self.queues = {k: list(v) for k, v in queues.items()}
        self.calls: list[tuple[str, str, Path]] = []

    @property
    def kinds(self) -> list[str]:
        return [c[1] for c in self.calls]

    @property
    def prompts(self) -> list[str]:
        return [c[0] for c in self.calls]

    def __call__(self, prompt, kind, usd, cwd):
        self.calls.append((prompt, kind, cwd))
        for prefix in sorted(self.queues, key=len, reverse=True):
            if prompt.startswith(prefix) and self.queues[prefix]:
                item = tuple(self.queues[prefix].pop(0))
                break
        else:
            return dict(UNEXPECTED), 0.0
        block, cost, effect, replace = (*item, None, None, False)[:4] if len(item) < 4 else item
        if not replace and block is not None:
            self.defaults(kind, block, cwd, prompt)
        if effect:
            effect(cwd, prompt)
        return block, cost

    def defaults(self, kind: str, block: dict, cwd: Path, prompt: str) -> None:
        match = re.search(r"(\S+)/((\d{3})-\S+\.md)", prompt)
        if kind == "improve" and block["verdict"] == "PLANS-WRITTEN":
            plans = cwd / "plans"
            text = (plans / "README.md").read_text().split("\n")
            last = max((i for i, line in enumerate(text) if line.startswith("|---")), default=0)
            last = max([last, *(i for i, line in enumerate(text) if re.match(r"\| \d{3} ", line))])
            nums = [int(m[1]) for line in text if (m := re.match(r"\| (\d{3}) ", line))]
            num = f"{max(nums, default=0) + 1:03d}"
            text.insert(last + 1, f"| {num} | t | P1 | S | — | TODO | — |")
            (plans / "README.md").write_text("\n".join(text))
            head = g(cwd, "rev-parse", "origin/main")
            (plans / f"{num}-x.md").write_text(plan_text(num, head, head, "pending"))
            return
        if not match:
            return
        path = cwd / match[0]
        plans_dir = path.parent
        if kind == "review-plan" and block["verdict"] == "READY":
            path.write_text(re.sub(r"(\*\*Premise verified\*\*:).*", rf"\1 {TODAY}, by coding:review-plan",
                                   path.read_text()))
        elif kind == "execute" and block["verdict"] == "APPROVE":
            arts = {a.split(":", 1)[0]: a.split(":", 1)[1] for a in block["artifacts"]}
            L.set_status(plans_dir, match[3], "IN PROGRESS")
            L.set_status(plans_dir, match[3], f"DONE — `{arts['branch']}` @ `{arts['sha'][:7]}`, not merged")
        elif kind == "execute" and block["verdict"] == "BLOCK":
            L.set_status(plans_dir, match[3], "IN PROGRESS")
            L.set_status(plans_dir, match[3], f"BLOCKED — {block['summary']}")
            path.write_text(re.sub(r"(\*\*Premise verified\*\*:).*", r"\1 pending", path.read_text()))


def plan_text(num: str, drift: str, planned: str, premise: str, paths: str = 'src/ "my dir/"') -> str:
    return (f"# Plan {num}: t\n\n"
            f"> **Drift check (run first)**: `git diff --stat {drift}..HEAD -- {paths}` must be empty.\n\n"
            f"- **Planned at**: commit `{planned}`, 2026-11-30\n- **Premise verified**: {premise}\n"
            f"- Branch: `advisor/{num}-x`\n")


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


class FakeForge:
    """A stateful stand-in for the forge adapter: one PR, a repo, a queue of check results, call hooks."""

    def __init__(self, clock: FakeClock | None = None) -> None:
        self.clock = clock
        self.repo = {"fork": False, "default_branch": "main"}
        self.pr: dict | None = None
        self.open_prs: list[dict] = []
        self.checks: list = ["success"]
        self.calls: list[tuple[str, ...]] = []
        self.counts: dict[str, int] = {}
        self.hooks: dict = {}
        self.fail: dict[str, bool] = {}
        self.created: list[tuple[str, str]] = []
        self.create_overrides: dict = {}
        self.merge_result: dict | None = None
        self.sha = "0" * 40
        self.waits: list[int] = []

    def set_pr(self, sha: str, **kw) -> None:
        self.pr = {"number": 7, "state": "open", "merged": False, "base": "main", "head": "plan-loop/001",
                   "head_sha": sha, "review_decision": None, "closing_issues": [], "closing_issues_external": []}
        self.pr.update(kw)

    def count(self, prefix: str) -> int:
        return sum(1 for c in self.calls if " ".join(c).startswith(prefix))

    def call(self, *args: str):
        self.calls.append(tuple(args))
        key = " ".join(args[:2]) if args[0] == "pr" else args[0]
        self.counts[key] = self.counts.get(key, 0) + 1
        hook = self.hooks.get((key, self.counts[key]))
        if hook:
            hook(self)
        if self.fail.get(key):
            raise Stop(f"forge `{key}` exited 1: fake failure")
        if key == "repo":
            return dict(self.repo)
        if key == "pr view":
            pr = dict(self.pr)
            if "--reviews" not in args:
                pr.pop("review_decision", None)
            return pr
        if key == "pr list":
            return [dict(p) for p in self.open_prs]
        if key == "pr create":
            opt = dict(zip(args[2::2], args[3::2]))
            self.created.append((opt["--title"], Path(opt["--body-file"]).read_text()))
            self.set_pr(self.sha, base=opt["--base"], head=opt["--head"])
            self.pr.update(self.create_overrides)
            return dict(self.pr)
        if key == "pr checks":
            if self.counts[key] > 20:
                raise AssertionError("more than 20 `pr checks` calls: the deadline is not working")
            item = self.checks.pop(0) if len(self.checks) > 1 else self.checks[0]
            result = dict(item) if isinstance(item, dict) else {"state": item, "statuses": []}
            if "--wait" in args:
                wait = int(args[args.index("--wait") + 1])
                self.waits.append(wait)
                if result["state"] == "pending" and self.clock is not None:
                    self.clock.t += wait
            return result
        if key == "pr merge":
            result = self.merge_result or {"number": int(args[2]), "merged": True, "merge_commit": "m" * 40}
            if result.get("merged"):
                self.pr.update(merged=True, state="merged")
            return dict(result)
        raise AssertionError(f"FakeForge does not model `{key}`")


def check_calls(calls) -> None:
    """Every call the engine made must parse with the real adapter's parser (it exits on a bad flag)."""
    parser = forge_adapter.build_parser()
    for call in calls:
        parser.parse_args(list(call))


class Base(unittest.TestCase):
    exclude_plans = True

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.forges: list[FakeForge] = []
        self.saved = {k: os.environ.get(k) for k in ("HOME", "XDG_STATE_HOME", "PLAN_LOOP_CLAUDE_ARGS")}
        os.environ["HOME"] = str(self.tmp / "home")
        os.environ["XDG_STATE_HOME"] = str(self.tmp / "state")
        os.environ.pop("PLAN_LOOP_CLAUDE_ARGS", None)
        self.addCleanup(self.restore)
        origin, self.co = self.tmp / "origin.git", self.tmp / "co"
        g(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        g(self.tmp, "clone", "-q", str(origin), str(self.co))
        g(self.co, "checkout", "-q", "-b", "main")
        (self.co / "src").mkdir()
        (self.co / "src" / "a.txt").write_text("a")
        g(self.co, "add", "-A")
        g(self.co, "commit", "-qm", "init")
        g(self.co, "push", "-q", "origin", "main")
        g(self.co, "remote", "set-head", "origin", "main")
        self.head = g(self.co, "rev-parse", "HEAD")
        self.common = self.co / ".git"
        if self.exclude_plans:
            with open(self.common / "info" / "exclude", "a") as f:
                f.write("plans/\nadvisor-plans/\n")
        self.plans = self.co / "plans"
        self.plans.mkdir()
        self.rows: list[tuple[str, str, str]] = []
        self.write_index()

    def restore(self) -> None:
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # -- fixtures
    def write_index(self, plans: Path | None = None) -> None:
        plans = plans or self.plans
        lines = ["# Plans", "", "## Execution order & status", "",
                 "| Plan | Title | Priority | Effort | Depends on | Status | Issue |",
                 "|---|---|---|---|---|---|---|"]
        lines += [f"| {n} | t | P1 | S | {d} | {s} | — |" for n, d, s in self.rows]
        (plans / "README.md").write_text("\n".join(lines) + "\n")

    def add_plan(self, num: str, status: str = "TODO", depends: str = "—", premise: str = PREM_OK,
                 drift: str | None = None, planned: str | None = None, plans: Path | None = None,
                 text: str | None = None) -> None:
        plans = plans or self.plans
        self.rows.append((num, depends, status))
        self.write_index(plans)
        if num.endswith("(old)"):
            return
        (plans / f"{num}-x.md").write_text(text if text is not None else plan_text(
            num, drift or self.head, planned or self.head, premise))

    def origin_commit(self, name: str = "src/b.txt") -> str:
        other = self.tmp / "other"
        if not other.exists():
            g(self.tmp, "clone", "-q", str(self.tmp / "origin.git"), str(other))
        (other / name).parent.mkdir(exist_ok=True)
        (other / name).write_text(os.urandom(4).hex())
        g(other, "add", "-A")
        g(other, "commit", "-qm", "more")
        g(other, "push", "-q", "origin", "main")
        return g(other, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        for fake in self.forges:
            check_calls(fake.calls)

    def mk(self, queues: dict | None = None, forge: "FakeForge | None" = None, clock=None, sleep=None,
           **opts) -> tuple[Loop, FakeDriver]:
        opts.setdefault("improve_rounds", 0)
        fd = FakeDriver(queues or {})
        forge = forge or FakeForge()
        self.forges.append(forge)
        extra = {k: v for k, v in (("clock", clock), ("sleep", sleep)) if v is not None}
        return Loop(self.co, Options(**opts), fd, today=TODAY, forge=forge, **extra), fd

    def row(self, num: str) -> L.Row:
        return next(r for r in L.parse_index((self.plans / "README.md").read_text()) if r.plan == num and not r.old)

    def stops(self, loop: Loop, text: str, fd: FakeDriver | None = None, kinds: list[str] | None = None) -> str:
        with self.assertRaises(Stop) as cm:
            loop.run()
        self.assertIn(text, str(cm.exception))
        if kinds is not None:
            self.assertEqual(fd.kinds, kinds)
        return str(cm.exception)

    def once(self, loop: Loop) -> Optional[str]:
        loop.load()
        return loop.iterate()

    def merges(self, loop: Loop) -> list:
        calls: list = []
        loop.merge = lambda row, branch, sha: calls.append((row.plan, branch, sha))
        return calls

    def branches(self) -> list[str]:
        return g(self.co, "branch", "--list", "advisor/*", "--format=%(refname:short)").split()

    def state(self, loop: Loop) -> dict:
        return json.loads(loop.state_file.read_text())


class ParserTest(unittest.TestCase):
    INDEX = """# Plans

## Execution order & status

| Plan | Title | Priority | Effort | Depends on | Status | Issue |
|---|---|---|---|---|---|---|
| 031 | a | P1 | M | 030 | DONE — `advisor/031-qa-rule-fixes` @ `e0a0dc8`, not merged | — |
| 034 | b | P2 | S | 033 | SUPERSEDED — by the hand run ... | — |
| 014 (old) | c | P1 | M | 013 | SUPERSEDED — by 014 and 015–019; archived as ... | — |
| 044 | d | P1 | M | N/A | IN PROGRESS | — |
| 045 | e | P1 | M | 030–032, 040, 041 | TODO | — |
| 046 | f | P1 | M | none | BLOCKED — x | — |
| 047 | g | P1 | M | — | REJECTED — x | — |

## Notes

| 099 | not | a | row | — | TODO | — |
"""

    def test_example_rows_and_order(self):
        rows = L.parse_index(self.INDEX)
        self.assertEqual([r.plan for r in rows], ["031", "034", "014", "044", "045", "046", "047"])
        self.assertEqual([r.status for r in rows], ["DONE", "SUPERSEDED", "SUPERSEDED", "IN PROGRESS",
                                                     "TODO", "BLOCKED", "REJECTED"])
        self.assertEqual([r.old for r in rows], [False, False, True, False, False, False, False])
        self.assertEqual(rows[0].depends, ["030"])
        self.assertEqual(rows[0].cell, "DONE — `advisor/031-qa-rule-fixes` @ `e0a0dc8`, not merged")
        self.assertEqual(rows[0].line, 7)

    def test_depends_forms(self):
        rows = L.parse_index(self.INDEX)
        self.assertEqual(rows[4].depends, ["030", "031", "032", "040", "041"])
        self.assertEqual(rows[5].depends, [])
        self.assertEqual(rows[6].depends, [])
        self.assertEqual(L.parse_depends("30-31"), ["030", "031"])

    def test_unknown_status_names_the_line(self):
        text = self.INDEX.replace("| BLOCKED — x |", "| WAITING — x |").replace("| 046 | f | P1 | M | none | BLOCKED — x",
                                                                                   "| 046 | f | P1 | M | none | WAITING")
        with self.assertRaises(Stop) as cm:
            L.parse_index(text)
        self.assertIn("plans index line 12: unknown status", str(cm.exception))

    def test_commit_and_merged_token(self):
        self.assertEqual(L.done_commit("DONE — `b` @ `e0a0dc8`, not merged"), "e0a0dc8")
        self.assertIsNone(L.done_commit("TODO"))
        self.assertTrue(L.merged_token("DONE — `b` @ `e0a0dc8`, verified 2026-11-01, merged #3"))
        self.assertTrue(L.merged_token("DONE — `b` @ `e0a0dc8`, merged `abcdef1`"))
        self.assertFalse(L.merged_token("DONE — `b` @ `e0a0dc8`, not merged"))

    def test_set_status_changes_one_cell(self):
        with tempfile.TemporaryDirectory() as d:
            plans = Path(d)
            (plans / "README.md").write_text(self.INDEX)
            L.set_status(plans, "044", "DONE — x | y\nz")
            new = (plans / "README.md").read_text()
            self.assertEqual(new, self.INDEX.replace("| N/A | IN PROGRESS |", "| N/A | DONE — x / y z |"))
            self.assertEqual(L.parse_index(new)[3].cell, "DONE — x / y z")

    def test_set_status_missing_or_duplicate_row(self):
        with tempfile.TemporaryDirectory() as d:
            plans = Path(d)
            (plans / "README.md").write_text(self.INDEX + "\n")
            with self.assertRaises(Stop) as cm:
                L.set_status(plans, "999", "TODO")
            self.assertIn("found 0", str(cm.exception))
            (plans / "README.md").write_text(self.INDEX.replace("| 034 |", "| 031 |"))
            before = (plans / "README.md").read_text()
            with self.assertRaises(Stop) as cm:
                L.set_status(plans, "031", "TODO")
            self.assertIn("found 2", str(cm.exception))
            self.assertEqual((plans / "README.md").read_text(), before)

    def test_plan_file(self):
        with tempfile.TemporaryDirectory() as d:
            plans = Path(d)
            with self.assertRaises(Stop) as cm:
                L.plan_file(plans, "043")
            self.assertIn("found 0", str(cm.exception))
            (plans / "043-a.md").write_text("")
            self.assertEqual(L.plan_file(plans, "043").name, "043-a.md")
            (plans / "043-b.md").write_text("")
            with self.assertRaises(Stop) as cm:
                L.plan_file(plans, "043")
            self.assertIn("found 2", str(cm.exception))

    def test_premise_forms(self):
        for value, ok in [("2026-11-30, by coding:review-plan", True), ("`2026-11-30, by coding:review-plan`", True),
                          ("`n/a — below the bar`", True), ("n/a — below the bar", True), ("skipped at quick", True),
                          ("pending", False), ("pending (see x)", False), ("2026-11-30, by hand", False)]:
            self.assertEqual(L.premise_ok(f"- **Premise verified**: {value}\n"), ok, value)
        self.assertFalse(L.premise_ok("no such line\n"))

    def test_drift_line(self):
        text = '> **Drift check (run first)**: `git diff --stat 9a59d6f..HEAD -- a/b.py "my dir/" c` must be empty.'
        self.assertEqual(L.drift_line(text), ("9a59d6f", ["a/b.py", "my dir/", "c"]))
        self.assertIsNone(L.drift_line("> **Drift check**: run the thing"))


class CliTest(Base):
    def env(self) -> dict:
        shims = self.tmp / "shims"
        shims.mkdir(exist_ok=True)
        if not (shims / "git").exists():
            (shims / "git").symlink_to(shutil.which("git"))
        entries = [e for e in os.environ["PATH"].split(os.pathsep) if e and not (Path(e) / "claude").exists()]
        return {**os.environ, "PATH": os.pathsep.join([str(shims), *entries])}

    def cli(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", str(LOOP_PY), *args], cwd=self.co, env=env or self.env(),
                              capture_output=True, text=True)

    def test_usage_errors_exit_64(self):
        for args in [(), ("run", "--bogus"), ("run", "--usd-total", "abc"), ("forget", "12"), ("nothing",)]:
            proc = self.cli(*args)
            self.assertEqual(proc.returncode, 64, args)
            self.assertIn("usage", proc.stderr)

    def test_refusal_without_claude_args(self):
        proc = self.cli("run")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("PLAN_LOOP_CLAUDE_ARGS", proc.stderr)
        self.assertFalse((self.tmp / "state").exists())
        env = {**self.env(), "PLAN_LOOP_CLAUDE_ARGS": ""}
        self.assertEqual(self.cli("run", env=env).returncode, 2)

    def test_busy_lock_exits_75(self):
        loop, _ = self.mk()
        with open(loop.dir / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc = self.cli("run", env={**self.env(), "PLAN_LOOP_CLAUDE_ARGS": "--x"})
        self.assertEqual(proc.returncode, 75, proc.stderr)
        self.assertIn("Another plan-loop is running", proc.stdout)

    def test_status_prints_stopped_reason_and_forget_clears(self):
        loop, _ = self.mk()
        loop.state_file.write_text(json.dumps({"plans": {"001": {"blocks": 1}, "002": {"revises": 1}},
                                               "executing": "001",
                                               "stopped": {"reason": "needs a person", "at": "t"}}))
        out = self.cli("status").stdout
        self.assertIn("needs a person", out)
        self.assertIn("001: revises 0, blocks 1", out)
        self.assertEqual(self.cli("forget", "001").returncode, 0)
        state = json.loads(loop.state_file.read_text())
        self.assertNotIn("001", state["plans"])
        self.assertIn("002", state["plans"])
        self.assertNotIn("executing", state)

    def test_run_stops_with_exit_1_and_reason(self):
        (self.plans / "README.md").write_text("nothing here")
        proc = self.cli("run", env={**self.env(), "PLAN_LOOP_CLAUDE_ARGS": "--x"})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Stopped: no plans index", proc.stdout)

    def test_corrupt_state_stops_and_is_left_alone(self):
        loop, fd = self.mk()
        loop.state_file.write_text("{not json")
        self.stops(loop, "cannot read", fd, [])
        self.assertEqual(loop.state_file.read_text(), "{not json")
        loop.state_file.write_text("[1]")
        self.stops(loop, "does not hold an object", fd, [])
        self.assertEqual(loop.state_file.read_text(), "[1]")

    def test_no_plans_index_stops_without_writing_state(self):
        (self.plans / "README.md").write_text("# not an index")
        loop, fd = self.mk()
        self.stops(loop, "no plans index", fd, [])
        self.assertFalse(loop.state_file.exists())

    def test_advisor_plans_chosen_when_plans_is_unrelated(self):
        (self.plans / "README.md").write_text("# something else\n")
        adv = self.co / "advisor-plans"
        adv.mkdir()
        self.add_plan("001", plans=adv)
        loop, fd = self.mk({"/coding:execute-plan": [(approve(), 1.0)]})
        self.assertEqual(loop.plans_dir, adv)
        calls = self.merges(loop)
        self.assertEqual(self.once(loop), None)
        self.assertEqual(fd.prompts[0].split("\n")[0], "/coding:execute-plan advisor-plans/001-x.md")
        self.assertEqual(len(calls), 1)
        self.assertTrue((loop.work / "advisor-plans").is_symlink())


class WorktreeTest(Base):
    def test_created_at_origin_outside_common_dir(self):
        loop, fd = self.mk()
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual(g(loop.work, "rev-parse", "HEAD"), self.head)
        self.assertEqual(g(loop.work, "symbolic-ref", "-q", "HEAD", check=False), "")
        self.assertNotIn(self.common.resolve(), loop.work.resolve().parents)
        self.assertEqual(loop.work.parent.parent, self.tmp / "state" / "plan-loop")
        self.assertIn(str(loop.work.resolve()), g(self.co, "worktree", "list", "--porcelain"))
        self.assertEqual(g(self.co, "rev-parse", "HEAD"), self.head)

    def test_plans_symlink_points_at_checkout(self):
        loop, _ = self.mk()
        loop.run()
        link = loop.work / "plans"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), self.plans.resolve())

    def test_moved_forward_after_new_origin_commit(self):
        loop, _ = self.mk()
        loop.run()
        new = self.origin_commit()
        loop.run()
        self.assertEqual(g(loop.work, "rev-parse", "HEAD"), new)
        self.assertEqual(g(self.co, "rev-parse", "HEAD"), self.head)

    def test_change_inside_stops(self):
        loop, fd = self.mk()
        loop.run()
        (loop.work / "stray.txt").write_text("x")
        self.stops(loop, "has changes", fd, [])

    def test_symlink_to_another_plans_dir_stops(self):
        loop, fd = self.mk()
        loop.run()
        (loop.work / "plans").unlink()
        other = self.tmp / "other-plans"
        other.mkdir()
        (loop.work / "plans").symlink_to(other)
        self.stops(loop, "belongs to another checkout", fd, [])

    def test_directory_deleted_by_hand_is_recreated(self):
        loop, _ = self.mk()
        loop.run()
        shutil.rmtree(loop.work)
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual(g(loop.work, "rev-parse", "HEAD"), self.head)

    def test_leftover_unregistered_directory_stops(self):
        loop, fd = self.mk()
        loop.work.mkdir(parents=True)
        self.stops(loop, "is left over from an old run", fd, [])

    def test_plans_tracked_upstream_stops(self):
        other = self.tmp / "other"
        g(self.tmp, "clone", "-q", str(self.tmp / "origin.git"), str(other))
        (other / "plans").mkdir()
        (other / "plans" / "x.md").write_text("x")
        g(other, "add", "-A")
        g(other, "commit", "-qm", "plans")
        g(other, "push", "-q", "origin", "main")
        loop, fd = self.mk()
        self.stops(loop, "needs the plans directory untracked", fd, [])

    def test_origin_head_unset_stops(self):
        g(self.co, "config", "remote.origin.followRemoteHEAD", "never")
        g(self.co, "remote", "set-head", "origin", "-d")
        loop, fd = self.mk()
        self.stops(loop, "origin/HEAD is unset", fd, [])

    def test_fetch_failure_stops(self):
        g(self.co, "remote", "set-url", "origin", str(self.tmp / "gone.git"))
        loop, fd = self.mk()
        self.stops(loop, "`git fetch -q origin` failed", fd, [])

    def test_steps_run_in_the_worktree(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("READY"), 1.0)]})
        self.once(loop)
        self.assertEqual(fd.calls[0][2].resolve(), loop.work.resolve())

    def test_planted_hook_never_runs(self):
        hook = self.common / "hooks" / "post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch {self.tmp}/hook-ran\n")
        hook.chmod(0o755)
        loop, _ = self.mk()
        loop.run()
        loop.run()
        self.assertFalse((self.tmp / "hook-ran").exists())

    def test_hidden_index_flag_stops(self):
        loop, fd = self.mk()
        loop.run()
        g(loop.work, "update-index", "--assume-unchanged", "src/a.txt")
        self.stops(loop, "hidden index flags", fd, [])

    def test_ignored_file_is_removed_before_next_iteration(self):
        with open(self.common / "info" / "exclude", "a") as f:
            f.write(".claude/settings.local.json\n")
        loop, _ = self.mk()
        loop.run()
        (loop.work / ".claude").mkdir()
        (loop.work / ".claude" / "settings.local.json").write_text("{}")
        loop.run()
        self.assertFalse((loop.work / ".claude" / "settings.local.json").exists())


class GuardTest(Base):
    def case(self, effect, text: str | None = None, **kw) -> tuple[Loop, FakeDriver]:
        """Run one review-plan step whose fake performs `effect`; expect a Stop with `text`, or none."""
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("REVISE"), 1.0, effect, True)]}, **kw)
        loop.load()
        if text is None:
            self.assertIsNone(loop.iterate())
        else:
            with self.assertRaises(Stop) as cm:
                loop.iterate()
            self.assertIn(text, str(cm.exception))
        self.assertEqual(fd.kinds, ["review-plan"])
        return loop, fd

    def test_config_change_stops(self):
        self.case(lambda cwd, p: g(self.co, "config", "x.y", "z"), "git config or hooks")

    def test_hook_added_stops(self):
        self.case(lambda cwd, p: (self.common / "hooks" / "pre-commit").write_text("x"), "git config or hooks")

    def test_checkout_write_stops_naming_it(self):
        self.case(lambda cwd, p: (self.co / "stray.txt").write_text("x"), "stray.txt")

    def test_worktree_write_stops_with_the_step_message(self):
        self.case(lambda cwd, p: (cwd / "stray.txt").write_text("x"), "a step changed files outside the plans directory")

    def test_prefix_lookalike_directory_stops(self):
        def effect(cwd, p):
            (cwd / "plans-old").mkdir()
            (cwd / "plans-old" / "x").write_text("x")
        self.case(effect, "plans-old/x")

    def test_executor_worktree_dir_is_not_a_change(self):
        def effect(cwd, p):
            (cwd / ".claude" / "worktrees" / "agent-x").mkdir(parents=True)
            (cwd / ".claude" / "worktrees" / "agent-x" / "f").write_text("x")
        self.case(effect)

    def test_plans_directory_writes_are_not_a_change(self):
        self.case(lambda cwd, p: (cwd / "plans" / "new.md").write_text("x"))

    def test_gc_and_branch_config_are_not_a_change(self):
        def effect(cwd, p):
            g(cwd, "gc", "-q")
            g(self.co, "config", "branch.main.merge", "refs/heads/main")
        self.case(effect)

    def test_checkout_commit_stops(self):
        self.case(lambda cwd, p: g(self.co, "commit", "-q", "--allow-empty", "-m", "x"), "committed or switched branches")

    def test_worktree_commit_stops(self):
        self.case(lambda cwd, p: g(cwd, "commit", "-q", "--allow-empty", "-m", "x"), "committed or switched branches")

    def test_checkout_branch_switch_at_same_sha_stops(self):
        self.case(lambda cwd, p: g(self.co, "checkout", "-q", "-b", "other"), "committed or switched branches")

    def test_per_worktree_config_stops(self):
        def effect(cwd, p):
            admin = next((self.common / "worktrees").iterdir())
            (admin / "config.worktree").write_text("[x]\n\ty = 1\n")
        self.case(effect, "git config or hooks")

    def test_checkout_config_worktree_stops(self):
        self.case(lambda cwd, p: (self.common / "config.worktree").write_text("[x]\n\ty = 1\n"), "git config or hooks")

    def test_worktree_admin_files_stop(self):
        def commondir(cwd, p):
            admin = next((self.common / "worktrees").iterdir())
            (admin / "commondir").write_text("../../\n")
        self.case(commondir, "git config or hooks")

    def test_worktree_gitfile_stops(self):
        def effect(cwd, p):
            (cwd / ".git").write_text((cwd / ".git").read_text() + "\n")
        self.case(effect, "git config or hooks")

    def test_info_attributes_and_exclude_stop(self):
        self.case(lambda cwd, p: (self.common / "info" / "attributes").write_text("* -diff\n"), "git config or hooks")

    def test_info_exclude_stops(self):
        with open(self.common / "info" / "exclude", "a") as f:
            f.write("\n")
        self.case(lambda cwd, p: (self.common / "info" / "exclude").write_text("x\n"), "git config or hooks")

    def test_improve_writing_plans_dir_in_worktree_stops(self):
        adv = self.co / "advisor-plans"
        adv.mkdir()
        shutil.rmtree(self.plans)
        self.rows = []
        self.add_plan("001", status="DONE — `b` @ `abcdef1`, merged #1", plans=adv)

        def effect(cwd, p):
            (cwd / "plans").mkdir()
            (cwd / "plans" / "x.md").write_text("x")
        loop, fd = self.mk({"/coding:improve": [(blk("PLANS-WRITTEN"), 1.0, effect, True)]}, improve_rounds=1)
        self.stops(loop, "improve wrote plans to plans/ in the engine worktree", fd, ["improve"])


class NonAsciiPlanTest(Base):
    exclude_plans = False

    def test_plan_file_with_non_ascii_name_is_not_a_change(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("REVISE"), 1.0,
                                                    lambda cwd, p: (cwd / "plans" / "055 café.md").write_text("x"), True)]})
        self.assertIsNone(self.once(loop))
        self.assertEqual(fd.kinds, ["review-plan"])


class SelectionTest(Base):
    def first_prompt(self, loop: Loop, fd: FakeDriver) -> str:
        self.once(loop)
        return fd.prompts[0].split("\n")[0]

    def test_table_order_not_numeric(self):
        self.add_plan("044")
        self.add_plan("043")
        loop, fd = self.mk({"/coding:execute-plan": [(approve("044"), 1.0)]})
        self.merges(loop)
        self.assertEqual(self.first_prompt(loop, fd), "/coding:execute-plan plans/044-x.md")

    def test_dependency_met_by_merged_token(self):
        self.add_plan("001", status="DONE — `b` @ `abcdef1`, verified 2026-11-01, merged #3")
        self.add_plan("002", depends="001")
        loop, fd = self.mk({"/coding:execute-plan": [(approve("002"), 1.0)]})
        self.merges(loop)
        self.assertEqual(self.first_prompt(loop, fd), "/coding:execute-plan plans/002-x.md")

    def test_later_runnable_row_runs_when_first_waits(self):
        self.add_plan("009", status="BLOCKED — x")
        self.add_plan("001", depends="009")
        self.add_plan("002")
        loop, fd = self.mk({"/coding:execute-plan": [(approve("002"), 1.0)]})
        self.merges(loop)
        self.assertEqual(self.first_prompt(loop, fd), "/coding:execute-plan plans/002-x.md")

    def test_blocked_dependency_stops_with_no_step(self):
        self.add_plan("009", status="BLOCKED — x")
        self.add_plan("001", depends="009")
        loop, fd = self.mk()
        self.stops(loop, "no runnable plan: 001 waits on 009 (BLOCKED)", fd, [])

    def test_done_not_merged_dependency_reconciles_once_then_stops(self):
        self.add_plan("009", status="DONE — `b` @ `abcdef1`, not merged")
        self.add_plan("001", depends="009")
        loop, fd = self.mk({"/coding:reconcile-plans": [(blk("DONE"), 1.0)]})
        self.stops(loop, "009, which is DONE but not recorded as merged", fd, ["reconcile"])
        self.assertTrue(fd.prompts[0].endswith("\n\nDriver: coding:plan-loop. Next plan: 001."))
        self.assertTrue(any("reconcile: did it" in n for n in loop.notes))

    def test_dependency_without_row_stops(self):
        self.add_plan("001", depends="008")
        loop, fd = self.mk()
        self.stops(loop, "plan 001 depends on 008, which has no index row", fd, [])

    def test_in_progress_row_stops_with_no_step(self):
        self.add_plan("001", status="IN PROGRESS")
        self.add_plan("002")
        loop, fd = self.mk()
        self.stops(loop, "plan 001 is IN PROGRESS", fd, [])

    def test_old_rows_are_never_selected(self):
        self.add_plan("001 (old)")
        loop, fd = self.mk()
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual(fd.kinds, [])


class DriftTest(Base):
    def test_drift_reconciles_then_reviews_then_executes(self):
        old = self.head
        new = self.origin_commit()
        self.add_plan("001", drift=old, planned=old)

        def refresh(cwd, p):
            path = cwd / "plans" / "001-x.md"
            path.write_text(path.read_text().replace(old, new[:7]))
        loop, fd = self.mk({"/coding:reconcile-plans": [(blk("DONE"), 1.0, refresh)],
                            "/coding:review-plan": [(blk("READY"), 1.0)],
                            "/coding:execute-plan": [(approve(), 1.0)]})
        calls = self.merges(loop)
        loop.run()
        self.assertEqual(fd.kinds, ["reconcile", "review-plan", "execute"])
        self.assertTrue(fd.prompts[0].endswith("Next plan: 001."))
        self.assertEqual(len(calls), 1)

    def test_drift_sha_is_used_not_planned_at(self):
        old = self.head
        new = self.origin_commit()
        self.add_plan("001", drift=new, planned=old)
        loop, fd = self.mk({"/coding:reconcile-plans": [(blk("DONE"), 1.0)],
                            "/coding:execute-plan": [(approve(), 1.0)]})
        self.merges(loop)
        self.once(loop)
        self.assertEqual(fd.kinds, ["execute"])

    def test_missing_drift_line_stops_before_any_step(self):
        self.add_plan("001", text="# Plan 001\n\n- **Premise verified**: " + PREM_OK + "\n")
        loop, fd = self.mk()
        self.stops(loop, "plan 001 has no drift-check line", fd, [])

    def test_unknown_drift_sha_stops(self):
        self.add_plan("001", drift="1234567")
        loop, fd = self.mk()
        self.stops(loop, "drift sha 1234567 is not in this repository", fd, [])

    def test_still_drifted_after_reconcile_stops(self):
        old = self.head
        self.origin_commit()
        self.add_plan("001", drift=old)
        loop, fd = self.mk({"/coding:reconcile-plans": [(blk("DONE"), 1.0)]})
        self.stops(loop, "reconcile-plans did not refresh plan 001", fd, ["reconcile"])


class PremiseTest(Base):
    def test_pending_premise_runs_review_plan_then_execute(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("READY"), 1.0)],
                            "/coding:execute-plan": [(approve(), 1.0)]})
        self.merges(loop)
        loop.run()
        self.assertEqual(fd.kinds, ["review-plan", "execute"])
        self.assertEqual(fd.prompts[0], "/coding:review-plan plans/001-x.md")

    def test_ready_without_stamp_stops(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("READY"), 1.0, None, True)]})
        self.stops(loop, "returned READY but did not stamp plan 001", fd, ["review-plan"])

    def test_revise_then_ready_resets_the_count(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("REVISE"), 1.0), (blk("READY"), 1.0)],
                            "/coding:execute-plan": [(approve(), 1.0)]})
        self.merges(loop)
        loop.run()
        self.assertEqual(fd.kinds, ["review-plan", "review-plan", "execute"])
        self.assertEqual(self.state(loop)["plans"]["001"]["revises"], 0)
        self.assertFalse(self.state(loop)["plans"]["001"]["needs_review"])

    def test_revise_that_stamps_reviews_again_not_executes(self):
        self.add_plan("001", premise="pending")
        stamp = lambda cwd, p: fd.defaults("review-plan", blk("READY"), cwd, p)  # noqa: E731
        loop, fd = self.mk({"/coding:review-plan": [(blk("REVISE"), 1.0, stamp), (blk("READY"), 1.0)],
                            "/coding:execute-plan": [(approve(), 1.0)]})
        self.merges(loop)
        self.once(loop)
        self.assertTrue(L.premise_ok((self.plans / "001-x.md").read_text()))
        self.once(loop)
        self.assertEqual(fd.kinds, ["review-plan", "review-plan"])

    def test_revise_twice_stops(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("REVISE", summary="fix x"), 1.0)] * 2})
        self.stops(loop, "asked to revise plan 001 twice: fix x", fd, ["review-plan", "review-plan"])

    def test_reject_marks_row_and_moves_on(self):
        self.add_plan("001", premise="pending")
        self.add_plan("002")
        loop, fd = self.mk({"/coding:review-plan": [(blk("REJECT", summary="Wrong premise. More text."), 1.0)],
                            "/coding:execute-plan": [(approve("002"), 1.0)]})
        self.merges(loop)
        loop.run()
        self.assertEqual(self.row("001").cell, f"REJECTED — Wrong premise (plan-loop {TODAY})")
        self.assertEqual(fd.kinds, ["review-plan", "execute"])
        self.assertIn("plans/002-x.md", fd.prompts[1])

    def test_reject_with_stop_reject_stops_and_leaves_index(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("REJECT", summary="no"), 1.0)]}, stop_reject=True)
        self.stops(loop, "review-plan rejected plan 001: no", fd, ["review-plan"])
        self.assertEqual(self.row("001").status, "TODO")


class ExecuteTest(Base):
    def test_prompt_carries_the_base_commit(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(approve(), 1.0)]})
        self.merges(loop)
        loop.run()
        self.assertTrue(fd.prompts[0].startswith("/coding:execute-plan plans/001-x.md\n\n"))
        self.assertTrue(fd.prompts[0].endswith(f"Driver: coding:plan-loop. Base commit: {self.head}."))

    def test_approve_merges_and_records_done(self):
        """Patches merge(): this tests iterate()'s calling rule, not the gate."""
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(approve(), 1.0)]})
        calls = self.merges(loop)
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual(calls, [("001", "advisor/001-x", SHA_A)])
        self.assertEqual(self.state(loop)["done"], ["001"])
        self.assertNotIn("approved", self.state(loop)["plans"]["001"])
        self.assertNotIn("executing", self.state(loop))
        self.assertTrue(any("execute: did it" in n for n in loop.notes))

    def test_max_plans_ends_the_run(self):
        self.add_plan("001")
        self.add_plan("002")
        loop, fd = self.mk({"/coding:execute-plan": [(approve(), 1.0), (approve("002"), 1.0)]}, max_plans=1)
        self.merges(loop)
        self.assertEqual(loop.run(), "max plans reached")
        self.assertEqual(fd.kinds, ["execute"])

    def test_gate_stop_keeps_the_approval(self):
        self.add_plan("001")
        broken = FakeForge()
        broken.fail["repo"] = True
        loop, fd = self.mk({"/coding:execute-plan": [(approve(), 1.0)]}, forge=broken)
        self.stops(loop, "forge `repo` exited 1", fd, ["execute"])
        state = self.state(loop)
        self.assertEqual(state["plans"]["001"]["approved"]["sha"], SHA_A)
        self.assertIn("forge `repo` exited 1", state["stopped"]["reason"])
        self.assertEqual(broken.calls, [("repo",)])

    def test_disagreement_between_result_and_index_stops(self):
        self.add_plan("001")

        def effect(cwd, p):
            L.set_status(cwd / "plans", "001", "DONE — `advisor/001-x` @ `bbbbbbb`, not merged")
        loop, fd = self.mk({"/coding:execute-plan": [(approve(), 1.0, effect, True)]})
        calls = self.merges(loop)
        self.stops(loop, "its result and the index disagree", fd, ["execute"])
        self.assertEqual(calls, [])

    def test_block_once_resets_row_then_reviews_then_executes(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK"), 1.0), (approve(), 1.0)],
                            "/coding:review-plan": [(blk("READY"), 1.0)]})
        self.merges(loop)
        loop.run()
        self.assertEqual(fd.kinds, ["execute", "review-plan", "execute"])
        self.assertEqual(self.state(loop)["plans"]["001"]["blocks"], 0)

    def test_block_that_leaves_premise_alone_still_reviews(self):
        self.add_plan("001")

        def effect(cwd, p):
            L.set_status(cwd / "plans", "001", "BLOCKED — x")
        loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK"), 1.0, effect, True), (approve(), 1.0)],
                            "/coding:review-plan": [(blk("READY"), 1.0)]})
        self.merges(loop)
        loop.run()
        self.assertEqual(fd.kinds, ["execute", "review-plan", "execute"])

    def worktree_effect(self, dirty: bool = False, where=None, branch: str = "advisor/001-x", name: str = "agent-x"):
        def effect(cwd, p):
            wt = (where or cwd) / ".claude" / "worktrees" / name
            g(cwd, "worktree", "add", "-q", "-b", branch, str(wt))
            if dirty:
                (wt / "f").write_text("x")
        return effect

    def test_block_removes_executor_worktree_in_the_checkout(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK"), 1.0, self.worktree_effect(where=self.co))]})
        self.once(loop)
        self.assertFalse((self.co / ".claude" / "worktrees" / "agent-x").exists())
        self.assertEqual(self.branches(), ["advisor/001-x-blocked-1"])
        self.assertEqual(self.row("001").status, "TODO")

    def test_block_leaves_another_sessions_worktree(self):
        self.add_plan("001")
        mine = self.worktree_effect(where=self.co)
        other = self.worktree_effect(where=self.co, branch="other-session", name="agent-other")

        def effect(cwd, p):
            mine(cwd, p)
            other(cwd, p)
        loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK"), 1.0, effect)]})
        self.once(loop)
        self.assertTrue((self.co / ".claude" / "worktrees" / "agent-other").exists())
        self.assertEqual(g(self.co, "branch", "--list", "other-session", "--format=%(refname:short)").split(), ["other-session"])
        self.assertTrue(any("is not this plan's" in n for n in loop.notes))

    def test_block_removes_clean_executor_worktree_and_renames_branch(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK"), 1.0, self.worktree_effect())]})
        self.once(loop)
        self.assertFalse((loop.work / ".claude" / "worktrees" / "agent-x").exists())
        self.assertEqual(self.branches(), ["advisor/001-x-blocked-1"])
        self.assertTrue(any("advisor/001-x-blocked-1" in n for n in loop.notes))
        self.assertEqual(self.row("001").status, "TODO")

    def test_block_keeps_dirty_executor_worktree_with_a_note(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK"), 1.0, self.worktree_effect(True))]})
        self.once(loop)
        self.assertTrue((loop.work / ".claude" / "worktrees" / "agent-x" / "f").exists())
        self.assertTrue(any("has changes; left in place" in n for n in loop.notes))
        self.assertEqual(self.branches(), ["advisor/001-x"])

    def test_block_retry_renames_to_the_next_free_number(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK"), 1.0, self.worktree_effect())] * 2,
                            "/coding:review-plan": [(blk("READY"), 1.0)]})
        self.once(loop)
        loop.forget("001")
        self.once(loop)
        self.once(loop)
        self.assertEqual(sorted(self.branches()),
                         ["advisor/001-x-blocked-1", "advisor/001-x-blocked-2"])

    def test_block_twice_stops(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK", summary="nope"), 1.0)] * 2,
                            "/coding:review-plan": [(blk("READY"), 1.0)]})
        self.stops(loop, "execute-plan blocked plan 001 twice: nope", fd, ["execute", "review-plan", "execute"])

    def test_block_needing_a_person_stops_without_retry(self):
        for escalate in ("needs-decision", "stop-condition"):
            with self.subTest(escalate):
                self.tearDown_state()
                self.add_plan("001")
                loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK", escalate=escalate), 1.0)]})
                self.stops(loop, "execute-plan blocked plan 001 and needs a person", fd, ["execute"])
                self.assertNotIn("executing", self.state(loop))

    def tearDown_state(self) -> None:
        self.rows = []
        for key in ("state",):
            shutil.rmtree(self.tmp / key, True)
        shutil.rmtree(self.common / "plan-loop", True)
        g(self.co, "worktree", "prune")

    def test_approved_entry_is_merged_before_any_other_step(self):
        """Patches merge(): this tests iterate()'s calling rule, not the gate."""
        self.add_plan("001", status="DONE — `advisor/001-x` @ `aaaaaaa`, not merged")
        self.add_plan("002")
        loop, fd = self.mk({"/coding:execute-plan": [(approve("002"), 1.0)]})
        loop.state_file.write_text(json.dumps({"plans": {"001": {"approved": {"branch": "advisor/001-x",
                                                                             "sha": SHA_A, "summary": "s"}}}}))
        calls = self.merges(loop)
        self.assertIsNone(self.once(loop))
        self.assertEqual(calls, [("001", "advisor/001-x", SHA_A)])
        self.assertEqual(fd.kinds, [])
        self.assertEqual(loop.state["done"], ["001"])
        self.assertNotIn("approved", loop.state["plans"]["001"])

    def stale(self, status: str) -> tuple[Loop, FakeDriver, list]:
        self.add_plan("001", status=status)
        loop, fd = self.mk({"/coding:execute-plan": [(approve(), 1.0)]})
        loop.state_file.write_text(json.dumps({"plans": {"001": {"approved": {
            "branch": "advisor/001-old", "sha": "c" * 40, "summary": "s"}}}}))
        return loop, fd, self.merges(loop)

    def test_approved_entry_for_a_merged_row_is_dropped(self):
        loop, fd, calls = self.stale("DONE — `advisor/001-old` @ `ccccccc`, merged #4")
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual((calls, fd.kinds), ([], []))
        self.assertNotIn("approved", self.state(loop)["plans"].get("001", {}))

    def test_approved_entry_for_a_row_a_person_reset_is_dropped(self):
        loop, fd, calls = self.stale("TODO")
        loop.run()
        self.assertEqual(calls, [("001", "advisor/001-x", SHA_A)])
        self.assertEqual(fd.kinds, ["execute"])

    def test_approved_entry_with_a_different_commit_is_dropped_with_a_note(self):
        loop, fd, calls = self.stale("DONE — `advisor/001-x` @ `bbbbbbb`, not merged")
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual((calls, fd.kinds), ([], []))
        self.assertTrue(any("changed by a person" in n for n in loop.notes))

    def test_escalated_approve_leaves_executing_and_next_run_stops_on_it(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(dict(approve(), escalate="needs-decision"), 1.0)]})
        self.stops(loop, "execute step: needs-decision", fd, ["execute"])
        self.assertEqual(self.state(loop)["executing"], "001")
        self.stops(loop, "plan 001's execute step ended without a recorded result", fd, ["execute"])
        loop.forget("001")
        self.assertNotIn("executing", self.state(loop))

    def test_stopped_execute_with_row_todo_is_cleared_and_rerun(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(blk("STOPPED", summary="precondition"), 1.0),
                                                      (approve(), 1.0)]})
        self.stops(loop, "execute step stopped: precondition", fd, ["execute"])
        self.assertEqual(self.state(loop)["executing"], "001")
        calls = self.merges(loop)
        loop.run()
        self.assertEqual(fd.kinds, ["execute", "execute"])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("executing", self.state(loop))

    def test_budget_stop_on_execute_leaves_no_marker(self):
        self.add_plan("001")
        loop, fd = self.mk(usd_total=5.0, usd_per_step=10.0)
        self.stops(loop, "budget: spent 0.00 of 5.00 USD", fd, [])
        self.assertNotIn("executing", self.state(loop))


class StepResultTest(Base):
    def test_budget_stops_before_the_step_that_would_exceed_it(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("READY"), 10.0)],
                            "/coding:execute-plan": [(approve(), 1.0)]}, usd_total=15.0, usd_per_step=10.0)
        self.stops(loop, "budget: spent 10.00 of 15.00 USD", fd, ["review-plan"])

    def test_missing_cost_counts_as_the_step_limit(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("REVISE"), None)]}, usd_per_step=7.0)
        self.once(loop)
        self.assertEqual(self.state(loop)["spent"], 7.0)

    def test_no_result_stops_and_does_not_rerun(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(None, None)]})
        self.stops(loop, "the review-plan step gave no valid result", fd, ["review-plan"])

    def test_stopped_verdict_stops_with_its_summary(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("STOPPED", summary="why"), 1.0)]})
        self.stops(loop, "review-plan step stopped: why", fd, ["review-plan"])

    def test_needs_decision_on_ready_stops(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("READY", escalate="needs-decision"), 1.0)]})
        self.stops(loop, "review-plan step: needs-decision", fd, ["review-plan"])

    def test_injection_on_reject_stops(self):
        self.add_plan("001", premise="pending")
        loop, fd = self.mk({"/coding:review-plan": [(blk("REJECT", escalate="injection"), 1.0)]})
        self.stops(loop, "review-plan step: injection", fd, ["review-plan"])
        self.assertEqual(self.row("001").status, "TODO")

    def test_auth_on_block_stops(self):
        self.add_plan("001")
        loop, fd = self.mk({"/coding:execute-plan": [(blk("BLOCK", escalate="auth"), 1.0)]})
        self.stops(loop, "execute step: auth", fd, ["execute"])


class ImproveTest(Base):
    def test_empty_backlog_runs_improve_then_the_new_plan(self):
        loop, fd = self.mk({"/coding:improve": [(blk("PLANS-WRITTEN"), 1.0)],
                            "/coding:review-plan": [(blk("READY"), 1.0)],
                            "/coding:execute-plan": [(approve("001"), 1.0)]}, improve_rounds=1)
        self.merges(loop)
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual(fd.kinds, ["improve", "review-plan", "execute"])
        self.assertEqual(fd.prompts[0], "/coding:improve")

    def test_effort_keyword_is_passed(self):
        loop, fd = self.mk({"/coding:improve": [(blk("NOTHING"), 1.0)]}, improve_rounds=1, effort="deep")
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual(fd.prompts, ["/coding:improve deep"])

    def test_nothing_ends_the_run(self):
        loop, fd = self.mk({"/coding:improve": [(blk("NOTHING"), 1.0)]}, improve_rounds=2)
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual(fd.kinds, ["improve"])

    def test_rounds_exhausted_runs_no_improve_step(self):
        loop, fd = self.mk(improve_rounds=0)
        self.assertEqual(loop.run(), "backlog done")
        self.assertEqual(fd.kinds, [])


class PolicyTest(unittest.TestCase):
    def prot(self, path: str) -> bool:
        return L.protected(path, L.PROTECTED_CORE)

    def test_core_paths_are_protected(self):
        for path in [".github/workflows/ci.yml", ".gitlab-ci.yml", "Jenkinsfile", "CLAUDE.md", ".mcp.json",
                     ".claude/settings.json", ".gitattributes", ".husky/pre-commit", "package.json", "go.sum",
                     "requirements-dev.txt", "coding/skills/factory/scripts/factory.py",
                     "coding/skills/plan-loop/SKILL.md", "docs/CLAUDE.md", "web/package.json",
                     "web/.claude/settings.json", "docs/claude.md", "Package.json", ".claude", "./CLAUDE.md",
                     "docs/my dir/CLAUDE.md", ".aider.conf.yml", ".woodpecker.yaml", "opencode.jsonc", "lefthook.toml",
                     ".lefthook.yml", ".cargo/config", "npm-shrinkwrap.json", "AGENTS.override.md"]:
            self.assertTrue(self.prot(path), path)
        for path in ["src/a.txt", "README.md", "Makefile", "tests/test_x.py", "docs/claude.md.txt",
                     "coding/skills/other/x.py", "src/.claudex/y"]:
            self.assertFalse(self.prot(path), path)

    def test_directory_agent_config_is_protected(self):
        for path in [".clinerules/x.md", ".roo/rules.md", ".clinerules", "sub/.kiro/steering.md"]:
            self.assertTrue(self.prot(path), path)

    def test_extra_protect_patterns_add(self):
        policy = L.parse_policy("# P\n\n## Plan loop\n- protect: docs/gen/* Makefile\n- merge-method: squash\n\n## Next\n")
        patterns = L.effective_patterns(policy, "plans")
        self.assertEqual(policy["merge-method"], "squash")
        for path in ["docs/gen/x.md", "Makefile", "sub/Makefile", "plans/001-x.md"]:
            self.assertTrue(L.protected(path, patterns), path)
        self.assertFalse(L.protected("src/a.txt", patterns))

    def test_policy_cannot_remove_a_core_pattern(self):
        policy = L.parse_policy("## Plan loop\n- protect: docs/x\n")
        patterns = L.effective_patterns(policy, "plans")
        for core in L.PROTECTED_CORE:
            self.assertIn(core, patterns)
        self.assertTrue(L.protected(".github/workflows/ci.yml", patterns))
        with self.assertRaises(Stop) as cm:
            L.parse_policy("## Plan loop\n- unprotect: CLAUDE.md\n")
        self.assertIn("unknown key 'unprotect'", str(cm.exception))

    def test_unknown_policy_key_stops(self):
        with self.assertRaises(Stop) as cm:
            L.parse_policy("## Plan loop\n- protect: a\n- skip-review: yes\n")
        self.assertIn("line 3", str(cm.exception))
        self.assertIn("unknown key 'skip-review'", str(cm.exception))

    def test_malformed_policy_line_stops(self):
        with self.assertRaises(Stop) as cm:
            L.parse_policy("## Plan loop\nprotect docs\n")
        self.assertIn("line 2", str(cm.exception))
        self.assertIn("expected", str(cm.exception))

    def test_bad_merge_method_stops(self):
        with self.assertRaises(Stop) as cm:
            L.parse_policy("## Plan loop\n- merge-method: fast-forward\n")
        self.assertIn("'fast-forward'", str(cm.exception))

    def test_leading_slash_pattern_stops(self):
        for value in ("/docs/x", "./docs/x"):
            with self.assertRaises(Stop) as cm:
                L.parse_policy(f"## Plan loop\n- protect: {value}\n")
            self.assertIn(repr(value), str(cm.exception))

    def test_trailing_slash_pattern_stops(self):
        with self.assertRaises(Stop) as cm:
            L.parse_policy("## Plan loop\n- protect: docs/gen/\n")
        self.assertIn("write `dir/*`", str(cm.exception))

    def test_no_section_gives_the_defaults(self):
        self.assertEqual(L.parse_policy("# Project\n"), {"protect": [], "merge-method": "merge"})

    def test_pr_text_pieces(self):
        self.assertEqual(L.pr_title("001", "no heading\n", "001-x.md"), "plan 001: 001-x.md")
        title = L.pr_title("001", "# Plan 001: fix #12 and @bob in /issues/4\n", "001-x.md")
        self.assertNotIn("#", title)
        self.assertNotIn("@", title)
        self.assertNotIn("/issues/", title)

    def test_pr_title_has_no_hash(self):
        title = L.pr_title("001", "# Plan 001: Fixes #12, cc @bob\n", "001-x.md")
        self.assertEqual(title, "plan 001: Fixes 12, cc bob")

    def test_long_title_is_cut(self):
        self.assertEqual(len(L.pr_title("001", "# Plan 001: " + "x" * 500 + "\n", "001-x.md")), 200)

    def test_pr_body_fences_plan_text(self):
        why = "Fixes #12\nask @someone\n```\ncode\n```\n"
        plan = f"# Plan 001: t\n\n## Why this matters\n\n{why}\n## Current state\n\nnot this\n"
        body = L.pr_body("001", "plans/001-x.md", plan, "see #3 and @me")
        self.assertIn("````\nFixes #​12\nask @​someone\n```\ncode\n```\n````", body)
        self.assertNotIn("not this", body)
        self.assertIn("see #​3 and @​me", body)
        self.assertNotIn("#12", body)
        self.assertNotIn("@someone", body)
        plain = L.pr_body("001", "plans/001-x.md", "## Why this matters\n\nno ticks\n", "ok")
        self.assertIn("```\nno ticks\n```", plain)
        self.assertIn("```\nok\n```", plain)

    def test_plan_without_h1_or_why_section(self):
        body = L.pr_body("001", "plans/001-x.md", "just text\n", "summary")
        self.assertIn('(no "Why this matters" section)', body)
        self.assertIn("plans/001-x.md, not tracked in the repository", body)

    def test_fake_forge_rejects_a_bad_flag(self):
        check_calls([("pr", "merge", "7", "--method", "merge", "--head-sha", "x")])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            check_calls([("pr", "merge", "7", "--method", "merge", "--head_sha", "x")])


class GateBase(Base):
    """Calls merge() directly against a real checkout and bare origin and a stateful FakeForge."""

    def setUp(self) -> None:
        super().setUp()
        self.clock = FakeClock()
        self.forge = FakeForge(self.clock)

    # -- repository fixtures
    @staticmethod
    def apply(root: Path, files: dict) -> None:
        for path, content in files.items():
            full = root / path
            if content is None:
                g(root, "rm", "-q", "--", path)
                continue
            full.parent.mkdir(parents=True, exist_ok=True)
            if full.is_symlink() or full.exists():
                full.unlink()
            if isinstance(content, tuple):
                os.symlink(content[1], full)
            else:
                full.write_text(content)

    def origin_change(self, files: dict, gitlinks: dict | None = None, message: str = "more") -> str:
        other = self.tmp / "other"
        if not other.exists():
            g(self.tmp, "clone", "-q", str(self.tmp / "origin.git"), str(other))
        g(other, "pull", "-q", "--ff-only", "origin", "main")
        self.apply(other, files)
        g(other, "add", "-A")
        for path, sha in (gitlinks or {}).items():
            g(other, "update-index", "--add", "--cacheinfo", f"160000,{sha},{path}")
        g(other, "commit", "-qm", message)
        g(other, "push", "-q", "origin", "main")
        return g(other, "rev-parse", "HEAD")

    def branch_commit(self, files: dict, branch: str = "advisor/001-x", message: str = "plan work",
                      gitlinks: dict | None = None) -> tuple[str, str]:
        g(self.co, "fetch", "-q", "origin")
        g(self.co, "checkout", "-q", "-b", branch, "origin/main")
        self.apply(self.co, files)
        g(self.co, "add", "-A")
        for path, content in files.items():
            if content is not None:
                g(self.co, "add", "-f", "--", path)
        for path, sha in (gitlinks or {}).items():
            g(self.co, "update-index", "--add", "--cacheinfo", f"160000,{sha},{path}")
        g(self.co, "commit", "-qm", message)
        sha = g(self.co, "rev-parse", "HEAD")
        g(self.co, "checkout", "-q", "main")
        return branch, sha

    def prep(self, files: dict | None = None, queues: dict | None = None, plan_text_: str | None = None,
             message: str = "plan work", gitlinks: dict | None = None, use: tuple[str, str] | None = None,
             **opts) -> None:
        if use:
            self.branch, self.sha = use
        else:
            self.branch, self.sha = self.branch_commit({"src/feature.py": "x\n"} if files is None else files,
                                                       message=message, gitlinks=gitlinks)
        self.add_plan("001", status=f"DONE — `{self.branch}` @ `{self.sha[:7]}`, not merged", text=plan_text_)
        if queues is None:
            queues = {"/coding:review PR ": [(blk("APPROVE", summary="clean"), 1.0)]}
        self.loop, self.fd = self.mk(queues, forge=self.forge, clock=self.clock, sleep=self.clock.sleep, **opts)
        self.loop.load()
        self.loop.prepare()
        self.loop.state["plans"]["001"] = {"approved": {"branch": self.branch, "sha": self.sha,
                                                         "summary": "approved ok"}}
        self.forge.sha = self.sha

    def go(self) -> None:
        self.loop.merge(self.row("001"), self.branch, self.sha)

    def halts(self, text: str) -> str:
        with self.assertRaises(Stop) as cm:
            self.go()
        self.assertIn(text, str(cm.exception))
        return str(cm.exception)

    def gate(self) -> dict:
        return self.loop.state["plans"]["001"].get("gate", {})

    def no_call(self, *prefixes: str) -> None:
        for prefix in prefixes:
            self.assertEqual(self.forge.count(prefix), 0, f"{prefix!r} was called: {self.forge.calls}")

    def remote(self, ref: str) -> str:
        return g(self.co, "ls-remote", "origin", ref)

    def merged(self) -> None:
        self.go()
        self.assertTrue(L.merged_token(self.row("001").cell), self.row("001").cell)

    def hook(self, key: str, n: int, **changes) -> None:
        self.forge.hooks[(key, n)] = lambda f: f.pr.update(changes)


class PathGateTest(GateBase):
    def test_protected_change_stops_before_any_push(self):
        self.prep({".github/workflows/ci.yml": "name: x\n"})
        self.halts("plan 001 changes protected paths: '.github/workflows/ci.yml'")
        self.assertEqual(self.remote("refs/heads/plan-loop/001"), "")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_non_ascii_protected_path_stops(self):
        self.prep({".github/workflows/é.yml": "name: x\n", "dé/CLAUDE.md": "x\n"})
        message = self.halts("changes protected paths")
        self.assertIn(".github/workflows/é.yml", message)
        self.assertIn("dé/CLAUDE.md", message)
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_rename_out_of_protected_path_stops(self):
        self.origin_change({".github/workflows/ci.yml": "name: ci\n"})
        self.prep({".github/workflows/ci.yml": None, "docs/ci.yml": "name: ci\n"})
        self.assertIn("'.github/workflows/ci.yml'", self.halts("changes protected paths"))
        self.assertEqual(self.forge.calls, [("repo",)])
        branch, sha = self.branch_commit({".github/workflows/ci.yml": None, ".github/workflows/ci2.yml": "name: ci\n"},
                                         branch="advisor/001-both")
        with self.assertRaises(Stop) as cm:
            self.loop.merge(self.row("001"), branch, sha)
        for path in (".github/workflows/ci.yml", ".github/workflows/ci2.yml"):
            self.assertIn(repr(path), str(cm.exception))

    def test_deleted_protected_file_stops(self):
        self.origin_change({"go.mod": "module x\n"})
        self.prep({"go.mod": None})
        self.halts("'go.mod'")

    def test_branch_moved_since_approval_stops(self):
        self.prep()
        g(self.co, "branch", "-f", self.branch, "origin/main")
        self.halts("is no longer at the approved commit")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_replace_ref_does_not_hide_a_protected_change(self):
        self.prep({".github/workflows/x.yml": "name: x\n"})
        branch, other = self.branch_commit({"src/feature.py": "x\n"}, branch="advisor/decoy")
        g(self.co, "replace", self.sha, other)
        self.halts("changes protected paths")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_unprotected_symlink_stops(self):
        self.prep({"docs/link": ("link", "../src")})
        self.halts("adds or changes a symlink or submodule: 'docs/link'")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_symlinked_protected_dir_stops(self):
        self.prep({".claude": ("link", "docs/agentcfg")})
        message = self.halts("adds or changes a symlink or submodule: '.claude'")
        self.assertNotIn("protected paths", message)

    def test_submodule_pointer_stops(self):
        self.prep({"src/f.txt": "1\n"}, gitlinks={"sub": "a" * 40})
        self.halts("adds or changes a symlink or submodule: 'sub'")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_submodule_bump_hidden_by_gitmodules_ignore_stops(self):
        self.origin_change({".gitmodules": '[submodule "sub"]\n\tpath = sub\n\turl = ../nowhere.git\n\tignore = all\n'},
                           gitlinks={"sub": "1" * 40})
        g(self.co, "pull", "-q", "--ff-only", "origin", "main")  # the checkout reads .gitmodules from its working tree
        self.prep({"src/f.txt": "1\n"}, gitlinks={"sub": "2" * 40})
        self.halts("adds or changes a symlink or submodule: 'sub'")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_edit_behind_existing_protected_symlink_stops(self):
        self.origin_change({"docs/agentcfg.md": "a\n", "AGENTS.md": ("link", "docs/agentcfg.md")})
        self.prep({"docs/agentcfg.md": "changed\n"})
        self.halts("plan 001 changes 'docs/agentcfg.md', which the protected symlink 'AGENTS.md' points at")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_imported_instruction_file_change_stops(self):
        self.origin_change({"CLAUDE.md": "# P\n@docs/rules.md\n", "docs/rules.md": "r\n"})
        self.prep({"docs/rules.md": "changed\n"})
        self.halts("plan 001 changes 'docs/rules.md', which 'CLAUDE.md' imports")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_plans_dir_change_stops(self):
        self.prep({"plans/002-new.md": "x\n"})
        self.halts("'plans/002-new.md'")

    def test_closing_keyword_forms_stop(self):
        messages = ["Fixes:#12", "closes #3", "resolves https://host/o/r/issues/4"]
        self.prep(message=messages[0])
        self.halts("would close issues on merge: 'Fixes:#12'")
        for i, text in enumerate(messages[1:], 1):
            with self.subTest(text):
                branch, sha = self.branch_commit({"src/feature.py": "x\n"}, branch=f"advisor/001-{i}", message=text)
                with self.assertRaises(Stop) as cm:
                    self.loop.merge(self.row("001"), branch, sha)
                self.assertIn("would close issues on merge", str(cm.exception))
        self.assertEqual(self.forge.calls, [("repo",)] * 3)

    def test_fork_origin_stops(self):
        self.prep()
        self.forge.repo["fork"] = True
        self.halts("origin is a fork")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_forge_default_branch_mismatch_stops_before_push(self):
        self.prep()
        self.forge.repo["default_branch"] = "develop"
        self.halts("the forge's default branch is 'develop'")
        self.assertEqual(self.remote("refs/heads/plan-loop/001"), "")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_checks_rerun_on_resume(self):
        self.prep()
        self.forge.checks = ["failure"]
        self.halts("CI failed")
        self.assertIn("pr", self.gate())
        self.origin_change({"CLAUDE.md": "# P\n\n## Plan loop\n- protect: src/*\n"})
        self.halts("changes protected paths: 'src/feature.py'")
        self.assertEqual(self.forge.count("pr merge"), 0)
        self.assertEqual(self.fd.kinds, ["pr-review"])

    def test_policy_is_read_from_origin_not_the_checkout(self):
        self.prep()
        (self.co / "CLAUDE.md").write_text("## Plan loop\n- protect: src/*\n")
        self.merged()

    def test_policy_on_origin_applies(self):
        self.origin_change({"AGENTS.md": "## Plan loop\n- protect: src/*\n"})
        self.prep()
        self.halts("changes protected paths: 'src/feature.py'")

    def test_merge_method_comes_from_the_policy(self):
        self.origin_change({"CLAUDE.md": "## Plan loop\n- merge-method: squash\n"})
        self.prep()
        self.merged()
        self.assertIn(("pr", "merge", "7", "--method", "squash", "--head-sha", self.sha), self.forge.calls)

    def test_rewritten_local_origin_ref_is_ignored(self):
        self.prep({".github/workflows/ci.yml": "name: x\n"})
        g(self.co, "update-ref", "refs/remotes/origin/main", self.sha)
        self.halts("changes protected paths")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_already_merged_branch_is_recorded(self):
        self.prep()
        g(self.co, "push", "-q", "origin", f"{self.sha}:refs/heads/main")
        self.go()
        self.assertEqual(self.row("001").cell, f"DONE — `{self.branch}` @ `{self.sha[:7]}`, merged `{self.sha[:7]}`")
        self.assertEqual(self.forge.calls, [("repo",)])
        self.assertEqual(self.remote("refs/heads/plan-loop/001"), "")
        self.assertEqual(self.fd.kinds, [])
        self.assertNotIn("gate", self.loop.state["plans"]["001"])

    def test_criss_cross_base_stops(self):
        other = self.tmp / "other"
        g(self.tmp, "clone", "-q", str(self.tmp / "origin.git"), str(other))
        for name in ("A", "B"):
            g(other, "checkout", "-q", "-b", name, "origin/main")
            (other / f"{name}.txt").write_text(name)
            g(other, "add", "-A")
            g(other, "commit", "-qm", name)
        g(other, "checkout", "-q", "-b", "M1", "A")
        g(other, "merge", "-q", "--no-ff", "-m", "m1", "B")
        g(other, "checkout", "-q", "-b", "M2", "B")
        g(other, "merge", "-q", "--no-ff", "-m", "m2", "A")
        g(other, "push", "-q", "origin", "M1:refs/heads/main", "M2:refs/heads/exec")
        sha = g(other, "rev-parse", "M2")
        g(self.co, "fetch", "-q", "origin", "refs/heads/exec:refs/heads/advisor/001-x")
        self.prep(use=("advisor/001-x", sha))
        self.halts("2 merge bases")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_missing_default_branch_on_origin_stops(self):
        self.prep()
        g(self.tmp / "origin.git", "update-ref", "-d", "refs/heads/main")
        self.halts("origin has no refs/heads/main")
        self.assertEqual(self.forge.calls, [("repo",)])

    def test_ls_remote_suffix_ref_is_ignored(self):
        self.prep()
        g(self.co, "push", "-q", "origin", f"{self.sha}:refs/heads/a/refs/heads/main",
          f"{self.head}:refs/heads/a/refs/heads/plan-loop/001")
        self.merged()


class PushAndPrTest(GateBase):
    def test_existing_remote_branch_at_other_commit_stops(self):
        self.prep()
        ref = "refs/heads/plan-loop/001"
        g(self.co, "push", "-q", "origin", f"{self.head}:{ref}")
        self.halts(f"origin already has plan-loop/001 at {self.head[:7]}")
        g(self.co, "push", "-q", "origin", "--delete", "plan-loop/001")
        branch, other = self.branch_commit({"src/other.py": "1\n"}, branch="advisor/other")
        g(self.co, "push", "-q", "origin", f"{other}:{ref}")
        self.halts("origin already has plan-loop/001")
        self.assertEqual(self.forge.calls, [("repo",)] * 2)

    def test_remote_branch_pushed_by_this_gate_is_reused(self):
        self.prep()
        self.forge.checks = ["failure"]
        self.halts("CI failed")
        self.assertTrue(self.gate()["pushed"])
        self.assertEqual(self.remote("refs/heads/plan-loop/001").split()[0], self.sha)
        self.forge.checks = ["success"]
        self.merged()

    def test_remote_branch_at_sha_not_pushed_by_gate_stops(self):
        self.prep()
        g(self.co, "push", "-q", "origin", f"{self.sha}:refs/heads/plan-loop/001")
        self.halts("origin already has plan-loop/001")
        self.no_call("pr create", "pr list")

    def test_opens_one_pr_and_reuses_it_on_rerun(self):
        self.prep()
        self.forge.checks = ["failure"]
        self.halts("CI failed")
        self.forge.checks = ["success"]
        self.merged()
        self.assertEqual(self.forge.count("pr create"), 1)
        self.assertEqual(self.forge.count("pr list"), 1)
        self.assertEqual(self.fd.kinds, ["pr-review"])

    def test_pr_create_carries_base_head_and_a_body_file(self):
        self.prep()
        self.merged()
        create = next(c for c in self.forge.calls if c[:2] == ("pr", "create"))
        self.assertEqual(create[2:6], ("--base", "main", "--head", "plan-loop/001"))
        title, body = self.forge.created[0]
        self.assertEqual(title, "plan 001: t")
        self.assertIn("approved ok", body)
        self.assertEqual(self.fd.prompts, ["/coding:review PR 7"])

    def test_foreign_open_pr_for_the_head_stops(self):
        self.prep()
        self.forge.open_prs = [{"number": 99, "head": "plan-loop/001"}]
        self.halts("an open PR already uses plan-loop/001: #99")
        self.no_call("pr create", "pr view", "pr checks", "pr merge")
        self.assertEqual(self.fd.kinds, [])

    def test_created_pr_with_wrong_base_stops(self):
        self.prep()
        self.forge.create_overrides = {"base": "develop"}
        self.halts("'develop'")
        self.assertEqual(self.fd.kinds, [])
        self.assertNotIn("pr", self.gate())

    def test_created_pr_with_wrong_head_stops(self):
        self.prep()
        self.forge.create_overrides = {"head": "someone:plan-loop/001"}
        self.halts("from 'someone:plan-loop/001'")
        self.assertEqual(self.fd.kinds, [])

    def test_pr_create_failure_stops(self):
        self.prep()
        self.forge.fail["pr create"] = True
        self.halts("forge `pr create` exited 1")
        self.assertNotIn("pr", self.gate())
        self.assertEqual(self.fd.kinds, [])

    def test_url_closing_reference_in_body_stops_or_is_broken(self):
        text = ("# Plan 001: t\n\n## Why this matters\n\nFixes https://host/o/r/issues/4 and Closes #7\n\n"
                "## Current state\n\nx\n")
        self.prep(plan_text_=text)
        self.merged()
        title, body = self.forge.created[0]
        self.assertIsNone(L.CLOSING.search(body))
        self.assertIsNone(L.CLOSING.search(title))
        self.assertNotIn("/issues/4", body)


class ReviewGateTest(GateBase):
    def verdict_queue(self, *items) -> dict:
        return {"/coding:review PR ": list(items)}

    def test_review_not_approve_stops_and_leaves_the_pr(self):
        self.prep(queues=self.verdict_queue((blk("REVISE", summary="needs work"), 1.0)))
        self.halts("PR #7: /coding:review says REVISE (none): needs work")
        self.no_call("pr checks", "pr merge")
        self.assertEqual(self.forge.pr["state"], "open")

    def test_recorded_rejection_is_not_rerun(self):
        self.prep(queues=self.verdict_queue((blk("BLOCK", summary="bad"), 1.0), (blk("APPROVE"), 1.0)))
        first = self.halts("says BLOCK")
        self.assertIn("close the PR and delete plan-loop/001", first)
        self.assertEqual(self.halts("says BLOCK"), first)
        self.assertEqual(self.fd.kinds, ["pr-review"])
        self.no_call("pr checks", "pr merge")

    def test_escalated_approve_is_recorded_and_stops(self):
        self.prep(queues=self.verdict_queue((blk("APPROVE", escalate="needs-decision", summary="s"), 1.0),
                                            (blk("APPROVE"), 1.0)))
        self.halts("says APPROVE (needs-decision)")
        self.assertEqual(self.gate()["review"]["escalate"], "needs-decision")
        self.halts("says APPROVE (needs-decision)")
        self.assertEqual(self.fd.kinds, ["pr-review"])
        self.no_call("pr checks", "pr merge")

    def test_stopped_pr_review_is_recorded_and_stops(self):
        self.prep(queues=self.verdict_queue((blk("STOPPED", summary="gave up"), 1.0), (blk("APPROVE"), 1.0)))
        self.halts("says STOPPED (none): gave up")
        self.assertEqual(self.gate()["review"]["verdict"], "STOPPED")
        self.halts("says STOPPED")
        self.assertEqual(self.fd.kinds, ["pr-review"])

    def test_unfinished_review_is_not_rerun(self):
        self.prep(queues=self.verdict_queue((None, 1.0), (None, 1.0), (blk("APPROVE"), 1.0)))
        self.halts("gave no valid result")
        self.halts("gave no valid result")
        self.halts("did not finish twice")
        self.assertEqual(self.fd.kinds, ["pr-review", "pr-review"])
        self.assertNotIn("review", self.gate())

    def test_review_without_result_is_retried_once(self):
        self.prep(queues=self.verdict_queue((None, 1.0), (blk("APPROVE"), 1.0)))
        self.halts("gave no valid result")
        self.merged()
        self.assertEqual(self.fd.kinds, ["pr-review", "pr-review"])

    def test_head_moved_before_review_stops(self):
        self.prep()
        self.hook("pr view", 1, head_sha="f" * 40)
        self.halts("head moved before the review")
        self.assertEqual(self.fd.kinds, [])

    def test_head_moved_during_review_stops(self):
        self.prep()
        self.hook("pr view", 2, head_sha="f" * 40)
        self.halts("head moved during the review")
        self.assertEqual(self.fd.kinds, ["pr-review"])
        self.no_call("pr checks", "pr merge")

    def test_budget_stop_before_review_is_not_an_attempt(self):
        self.prep(usd_total=0.5, usd_per_step=1.0)
        self.halts("budget: spent 0.00 of 0.50 USD")
        self.assertEqual(self.fd.kinds, [])
        self.assertEqual(self.gate().get("review_attempts", 0), 0)

    def test_review_required_stops(self):
        self.prep()
        self.forge.create_overrides = {"review_decision": "review_required"}
        self.halts("PR #7 needs a person's review on this repository")
        self.no_call("pr checks", "pr merge")

    def test_pr_review_step_still_trips_the_guard(self):
        def effect(cwd, prompt):
            (cwd / "src" / "a.txt").write_text("changed by the review step")
        self.prep(queues=self.verdict_queue((blk("APPROVE"), 1.0, effect)))
        self.halts("a step changed files outside the plans directory")
        self.no_call("pr checks", "pr merge")


class ChecksAndMergeTest(GateBase):
    def test_head_moved_before_checks_stops(self):
        self.prep()
        self.hook("pr view", 4, head_sha="f" * 40)
        self.halts("not open at the approved commit")
        self.no_call("pr checks", "pr merge")

    def test_red_ci_stops(self):
        self.prep()
        self.forge.checks = ["failure"]
        self.halts("PR #7: CI failed")
        self.no_call("pr merge")

    def test_no_ci_stops(self):
        self.prep()
        self.forge.checks = ["no_checks"]
        self.halts("has no CI")
        self.no_call("pr merge")

    def test_unknown_ci_stops(self):
        self.prep()
        self.forge.checks = ["unknown"]
        self.halts("skipped or neutral")
        self.no_call("pr merge")

    def test_late_check_failure_stops(self):
        self.prep()
        self.forge.checks = ["success", "failure"]
        self.halts("CI failed")
        self.assertEqual(self.clock.slept, [60])
        self.no_call("pr merge")

    def test_thirty_checks_stop(self):
        self.prep()
        self.forge.checks = [{"state": "success", "statuses": [{}] * 30}]
        self.halts("30 or more checks")
        self.no_call("pr merge")

    def test_pending_ci_past_30_minutes_stops(self):
        self.prep()
        self.forge.checks = ["pending"]
        self.halts("CI still pending after 30 minutes")
        self.assertEqual(self.forge.waits[-1], 180)
        self.assertEqual(sum(self.forge.waits), 1800)
        self.no_call("pr merge")

    def test_review_decision_reread_at_merge(self):
        self.prep()
        self.hook("pr checks", 1, review_decision="changes_requested")
        self.halts("needs a person's review")
        self.no_call("pr merge")

    def test_moved_head_stops_before_merge(self):
        self.prep()
        self.hook("pr checks", 1, head_sha="f" * 40)
        self.halts("the head moved to fffffff before the merge")
        self.no_call("pr merge")

    def test_closed_before_merge_stops(self):
        self.prep()
        self.hook("pr checks", 1, state="closed")
        self.halts("is 'closed', not open, at the merge")
        self.no_call("pr merge")

    def test_retargeted_base_stops(self):
        self.prep()
        self.hook("pr checks", 1, base="develop")
        self.halts("retargeted to 'develop'")
        self.no_call("pr merge")

    def closing_at_merge(self, field: str) -> None:
        self.prep()
        self.hook("pr checks", 1, **{field: [12]})
        self.halts("would close issues on merge")
        self.no_call("pr merge")

    def test_closing_issues_at_merge_stop(self):
        self.closing_at_merge("closing_issues")

    def test_closing_issues_external_at_merge_stop(self):
        self.closing_at_merge("closing_issues_external")

    def test_default_branch_changed_stops(self):
        self.prep()
        self.forge.hooks[("repo", 2)] = lambda f: f.repo.update(default_branch="dev")
        self.halts("the forge's default branch changed")
        self.no_call("pr merge")

    def test_merge_refused_stops(self):
        self.prep()
        self.forge.fail["pr merge"] = True
        self.halts("forge `pr merge` exited 1")
        self.assertFalse(L.merged_token(self.row("001").cell))
        self.assertIn("pr", self.gate())

    def test_merge_result_not_merged_stops(self):
        self.prep()
        self.forge.merge_result = {"number": 7, "merged": False}
        self.halts("the forge did not merge it")
        self.assertFalse(L.merged_token(self.row("001").cell))

    def test_merges_with_the_exact_head_and_records_done_merged(self):
        self.prep()
        self.go()
        self.assertIn(("pr", "merge", "7", "--method", "merge", "--head-sha", self.sha), self.forge.calls)
        self.assertEqual(self.row("001").cell, f"DONE — `plan-loop/001` @ `{self.sha[:7]}`, merged #7")
        self.assertNotIn("gate", self.loop.state["plans"]["001"])
        self.assertNotIn("approved", self.loop.state["plans"]["001"])
        self.assertEqual(self.remote("refs/heads/plan-loop/001"), "")
        self.assertEqual(self.loop.notes, [])


class ResumeAndCleanupTest(GateBase):
    def resume(self, **pr) -> None:
        self.prep()
        self.loop.state["plans"]["001"]["gate"] = {"pr": 7, "pushed": True}
        self.forge.set_pr(self.sha, **pr)

    def test_resume_after_merge_on_forge_records_it(self):
        self.resume(state="merged", merged=True)
        self.go()
        self.assertEqual(self.row("001").cell, f"DONE — `plan-loop/001` @ `{self.sha[:7]}`, merged #7")
        self.assertEqual(self.forge.calls, [("repo",), ("pr", "view", "7")])
        self.assertEqual(self.fd.kinds, [])

    def test_merged_by_a_person_at_another_commit_is_noted(self):
        self.resume(state="merged", merged=True, head_sha="e" * 40)
        self.go()
        self.assertEqual(self.row("001").cell, "DONE — `plan-loop/001` @ `eeeeeee`, merged #7")
        self.assertTrue(any("a person merged other work" in n for n in self.loop.notes))

    def test_head_moved_on_resume_stops(self):
        self.resume(head_sha="f" * 40)
        self.halts("PR #7's head moved to fffffff")
        self.assertEqual(self.forge.calls, [("repo",), ("pr", "view", "7")])

    def test_closed_pr_stops(self):
        self.resume(state="closed")
        self.halts("was closed without merging")
        self.assertEqual(self.forge.calls, [("repo",), ("pr", "view", "7")])

    def test_merged_pr_with_other_base_stops(self):
        self.resume(state="merged", merged=True, base="dev")
        self.halts("was merged into 'dev'")
        self.assertEqual(self.row("001").cell.endswith("not merged"), True)

    def test_row_changed_during_merge_stops(self):
        self.prep()
        self.forge.hooks[("pr merge", 1)] = lambda f: L.set_status(self.plans, "001", "TODO")
        self.halts("plan 001's row changed during the merge")

    def test_branch_delete_failure_is_a_note(self):
        self.resume(state="merged", merged=True)
        self.go()
        self.assertTrue(any("could not delete plan-loop/001" in n for n in self.loop.notes))

    def executor(self, name: str = "agent-1", root=None) -> Path:
        path = (root or self.loop.work) / ".claude" / "worktrees" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        g(self.co, "worktree", "add", "-q", str(path), self.branch)
        return path

    def test_removes_a_clean_executor_worktree(self):
        self.prep()
        path = self.executor()
        self.merged()
        self.assertFalse(path.exists())
        self.assertEqual(self.loop.notes, [])

    def test_removes_a_clean_executor_worktree_in_the_checkout(self):
        self.prep()
        path = self.executor(root=self.co)
        self.merged()
        self.assertFalse(path.exists())
        self.assertEqual(self.loop.notes, [])

    def test_keeps_a_dirty_worktree_in_the_checkout(self):
        self.prep()
        path = self.executor(root=self.co)
        (path / "scratch.txt").write_text("keep me")
        self.merged()
        self.assertTrue((path / "scratch.txt").exists())
        self.assertTrue(any("has changes" in n for n in self.loop.notes))

    def test_executor_root_with_a_foreign_gitfile_is_left_alone(self):
        self.prep()
        fake = self.co / ".claude" / "worktrees" / "fake"
        fake.mkdir(parents=True)
        (fake / ".git").write_text(f"gitdir: {self.tmp / 'nowhere'}")
        self.loop.worktrees = lambda: [
            {"path": self.co, "branch": "main", "prunable": False, "locked": False},
            {"path": fake, "branch": self.branch, "prunable": False, "locked": False}]
        self.merged()
        self.assertTrue(fake.exists())
        self.assertTrue(any("is not an executor worktree" in n for n in self.loop.notes))

    def test_keeps_a_dirty_worktree(self):
        self.prep()
        path = self.executor()
        (path / "scratch.txt").write_text("keep me")
        self.merged()
        self.assertTrue((path / "scratch.txt").exists())
        self.assertTrue(any("has changes" in n for n in self.loop.notes))

    def test_locked_worktree_is_a_note(self):
        self.prep()
        path = self.executor()
        g(self.co, "worktree", "lock", str(path))
        self.merged()
        self.assertTrue(path.exists())
        self.assertTrue(any("could not be removed" in n for n in self.loop.notes))

    def test_worktree_outside_the_engine_tree_is_left_alone(self):
        self.prep()
        path = self.tmp / "elsewhere"
        g(self.co, "worktree", "add", "-q", str(path), self.branch)
        self.merged()
        self.assertTrue(path.exists())
        self.assertTrue(any("left alone" in n for n in self.loop.notes))


class RunEndToEndTest(GateBase):
    def test_run_merges_and_unblocks_the_dependent_plan(self):
        branch, sha = self.branch_commit({"src/feature.py": "x\n"})
        self.add_plan("001")
        self.add_plan("002", depends="001")
        self.forge.sha = sha
        loop, fd = self.mk({"/coding:execute-plan": [(approve("001", sha), 1.0),
                                                      (blk("BLOCK", escalate="needs-decision"), 1.0)],
                            "/coding:review PR ": [(blk("APPROVE"), 1.0)]},
                           forge=self.forge, clock=self.clock, sleep=self.clock.sleep)
        self.stops(loop, "execute-plan blocked plan 002 and needs a person", fd, ["execute", "pr-review", "execute"])
        self.assertEqual(self.row("001").cell, f"DONE — `plan-loop/001` @ `{sha[:7]}`, merged #7")
        self.assertIn(("pr", "merge", "7", "--method", "merge", "--head-sha", sha), self.forge.calls)


if __name__ == "__main__":
    unittest.main()
