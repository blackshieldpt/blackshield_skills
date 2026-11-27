"""Unit tests for factory.py with a fake forge, git and driver.

The lock, the git hardening and the driver run for real against temporary
directories and a stand-in `claude` script, because they are the engine's
contact with the host.
"""

from __future__ import annotations

import contextlib
import datetime
import importlib.util
import io
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location("factory_engine", HERE / "factory.py")
factory = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(factory)

POLICY = (
    "## Factory\n- enabled: yes\n- mode: {mode}\n- protected-paths: token/**\n"
    "- class fix-small: item issue, max-lines 150, tested, unprotected -> merge+staging\n"
    "- class fix: item issue -> pr\n- caps: step-runs 2\n- maintainers: @octo\n"
    "- budget: items-per-day {per_day}, usd-per-step 7.5\n"
)
SHA = "a" * 40
HEAD = "factory:h:" + SHA
MERGE = "e" * 40
PARENT = "1" * 40  # the docs-only merge's first parent
DOCS_RAW = ":100644 100644 1111111 2222222 M\0docs/a.md\0"
DOCS_POLICY = POLICY.format(mode="live", per_day=5).replace(
    "- protected-paths: token/**\n", "- protected-paths: token/** docs/security.md\n- docs-paths: docs/*.md README.md\n")
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


def block(skill, mode, verdict, artifacts="-", escalate="none", vetting="vetted", kind="-", severity="-"):
    lines = ["result-contract: 1", f"skill: {skill}", f"mode: {mode}", f"verdict: {verdict}",
             f"vetting: {vetting}", f"severity: {severity}", f"kind: {kind}",
             f"artifacts: {artifacts}", "next: none", f"escalate: {escalate}"]
    return "Report.\n\n```result\n" + "\n".join(lines) + "\n```\n"


def iso(at):
    return datetime.datetime.fromtimestamp(at, tz=datetime.timezone.utc).isoformat()


def unlabelled(actor, at, label="factory:needs-human", label_id=None):
    return {"event": "unlabeled", "label": label, "label_id": label_id or "id-" + label.replace(":", "-"),
            "actor": actor, "created_at": iso(at)}


def added(actor, label, at, label_id=None):
    return {"event": "labeled", "label": label, "label_id": label_id or "id-" + label.replace(":", "-"),
            "actor": actor, "created_at": iso(at)}


def escalated(at):
    """The engine's own addition of factory:needs-human when the item escalated."""
    return added("factory-bot", "factory:needs-human", at)


def pr(head="fix/7-x", sha=SHA, state="open", merged=False, base="main", closing=(7,), author="factory-step", **extra):
    return dict(head=head, head_sha=sha, state=state, merged=merged, base=base, closing_issues=list(closing),
                author=author, **extra)


class FakeEnv(factory.Env):
    def __init__(self, issues, mode="live", per_day=5, replies=None, prs=None, numstat="10\t2\tsrc/a.go\0",
                 raw=":100644 100644 1111111 2222222 M\0src/a.go\0", workspace="true", dirty="", fork=False,
                 policy=None, checks="success", review=None, merge_error=None, leak=(), step_runner=("step-runner",),
                 probe_uid=2000, identity=("Factory", "factory@example.invalid"), remote="https://github.com/acme/w.git",
                 tracked=(), seed=True):
        self.issues = {i["number"]: dict(i, labels=list(i["labels"])) for i in issues}
        self.policy_text = policy if policy is not None else POLICY.format(mode=mode, per_day=per_day)
        self.replies = list(replies or [])
        self.prs = prs or {}
        self.numstat, self.raw = numstat, raw
        self.workspace, self.dirty, self.fork = workspace, dirty, fork
        self.checks, self.review, self.merge_error = checks, review, merge_error
        self.leak = list(leak)
        self.problem = None
        self.worktrees = ""
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.root)
        self.git_dir = os.path.join(self.root, ".git")
        self.work = os.path.join(self.tmp.name, ".repo-factory-step")
        self.links, self.excluded, self.removed = [], [], []
        self.parents = 2
        self.merged_head = None
        self.calls, self.prompts, self.merges = [], [], []
        self.comments, self.assignees, self.created_prs, self.closed = {}, {}, [], []
        self.on_drive = None
        self.on_merge = None
        self.fail_assign = False
        self.edit_error = None
        self.step_runner, self.probe_uid = list(step_runner), probe_uid
        self.config = {"factory.workspace": workspace, "user.name": identity[0], "user.email": identity[1]}
        self.places, self.fetched, self.merge_log, self.deployed_sha = [], [], [], None
        self.repo_labels, self.deleted_labels = [], []
        self.remote, self.tracked, self.not_on_main, self.busy = remote, set(tracked), set(), False
        self.revs = {}  # rev-parse answers by ref; every other ref resolves to SHA
        self.not_ancestor = set()  # (commit, target) pairs merge-base --is-ancestor answers 1 for
        self.batch = ["b" * 40, "c" * 40, "d" * 40]  # rev-list --first-parent: the commits since the last deploy
        self.known_labels = {l for i in issues for l in i["labels"]} | factory.KIND_LABELS | {"factory:needs-human"}
        self.head_log = {}
        for i in issues if seed else ():
            prs_ = [l[len("factory:pr:"):] for l in i["labels"] if l.startswith("factory:pr:")]
            shas = [l[len("factory:h:"):] for l in i["labels"] if l.startswith("factory:h:")]
            if prs_:
                self.head_log[i["number"]] = (prs_[0], shas[0] if shas else "-")
        self.deploy_log, self.clock = None, 1_000_000.0
        self.intents = set()
        self.accepted_log, self.rejected_log = set(), []
        self.events, self.exchange_removals, self.view_errors, self.comment_errors = {}, [], {}, {}
        self.item_lines = []
        self.label_ids = {}  # a label's forge id; a test changes one to stand for a renamed or recreated label
        known = {l for i in issues for l in i["labels"]} | factory.KIND_LABELS | {"factory:needs-human"}
        self.label_lines = [factory.label_line(l, self.label_id(l), self.clock - 7200)
                            for l in sorted(known) if factory.PINNED.fullmatch(l)]
        for i in issues if seed else ():  # an issue labelled with a state or a flag stands for a recorded item
            self.seed(i["number"], i["labels"])

    def seed(self, number, labels):
        kinds = [k for k in factory.KINDS if f"factory:{k}" in labels]
        states = [l[len("factory:state:"):] for l in labels if l.startswith("factory:state:")]
        marks = set(labels) & (factory.FLAG_LABELS | {"factory:needs-human"})
        if len(kinds) != 1 or not (states or marks) or len(states) > 1 or (states and states[0] not in factory.STATES[kinds[0]]):
            return
        runs = [int(l.rsplit(":", 1)[1]) for l in labels if re.fullmatch(r"factory:runs:[0-9]+", l)]
        plans = [l[len("factory:plan:"):] for l in labels if re.fullmatch(r"factory:plan:[0-9]{3}", l)]
        self.set_item(number, kinds[0], states[0] if states else factory.INITIAL[kinds[0]], runs=max(runs, default=0),
                      plan=plans[0] if len(plans) == 1 else None, flags={l[len("factory:"):] for l in marks} - {"needs-human"},
                      escalated=int(self.clock) - 3600 if "factory:needs-human" in marks else None)

    def set_item(self, number, kind, state, runs=0, day="2026-11-25", plan=None, flags=(), escalated=None):
        self.item_lines.append(factory.item_line(number, {"kind": kind, "state": state, "runs": runs, "day": day,
                                                          "plan": plan, "flags": set(flags), "escalated": escalated}))

    def label_id(self, name):
        return self.label_ids.setdefault(name, "id-" + name.replace(":", "-"))

    def record_label(self, git_dir, line):
        self.label_lines.append(line)

    def label_pins(self, git_dir):
        return factory.parse_labels(self.label_lines)

    def item(self, number):
        return factory.parse_items(self.item_lines).get(number)

    def record_item(self, git_dir, line):
        self.item_lines.append(line)

    def item_records(self, git_dir):
        return factory.parse_items(self.item_lines)

    def record_rejected(self, git_dir, number, commit):
        self.rejected_log.append((str(number), commit))

    def rejected(self, git_dir):
        return {n for n, _ in self.rejected_log}

    def remove_exchange(self, place, runner):
        self.exchange_removals.append((place, list(runner)))
        self.remove_tree(place)

    def runner(self):
        return list(self.step_runner)

    def uid(self):
        return 1000

    def runner_uid(self, runner=None):
        self.calls.append(("probe",) + tuple(runner or ()))
        return self.probe_uid

    def exchange(self, main, root, names, probe=False, pinned=False):
        with mock.patch.dict(os.environ, {"FACTORY_EXCHANGE_DIR": self.tmp.name}):
            place = super().exchange(main, root, names, probe, pinned)
        self.places.append((place, list(names)))
        return place

    def record_head(self, git_dir, number, pr, sha):
        self.head_log[number] = (pr, sha)

    def heads(self, git_dir):
        return dict(self.head_log)

    def deploy_state(self, git_dir):
        return self.deploy_log

    def record_deploy_state(self, git_dir, state):
        self.deploy_log = state

    def now(self):
        return self.clock

    def fetch_branch(self, place, branch):
        self.fetched.append((place, branch))

    def record_merge(self, git_dir, commit, number, level):
        self.merge_log.append((commit, number, level))

    def merge_records(self, git_dir):
        return {c: (str(n), level) for c, n, level in self.merge_log}

    def record_merge_intent(self, git_dir, number, pr, sha):
        self.intents.add((str(number), pr, sha))

    def merge_intents(self, git_dir):
        return set(self.intents)

    def drop_merge_intent(self, git_dir, number, pr, sha):
        self.intents.discard((str(number), pr, sha))

    def record_accepted(self, git_dir, commit):
        self.accepted_log.add(commit)

    def accepted(self, git_dir):
        return set(self.accepted_log)

    def deployed(self, git_dir):
        return self.deployed_sha

    def record_deployed(self, git_dir, sha):
        self.deployed_sha = sha

    def today(self):
        return "2026-11-26"

    def lock(self, git_dir):
        self.calls.append(("lock", git_dir))
        if self.busy:
            raise factory.Stop("stop-condition", "another run holds this workspace's lock", factory.BUSY)

    def link(self, target, path):
        self.links.append((target, path))

    def exclude(self, common_dir, patterns):
        self.excluded.append((common_dir, list(patterns)))

    def remove_tree(self, path):
        self.removed.append(path)

    def driver_problem(self):
        return self.problem

    def drive(self, prompt, usd, cwd, runner=None):
        self.prompts.append((prompt, usd, cwd))
        if self.on_drive:
            self.on_drive(cwd)
        return (self.replies.pop(0) if self.replies else None), 0.5

    def git(self, *args, check=True):
        if args[0] == "-C":
            args = args[2:]
        self.calls.append(("git",) + args)
        if args[:2] == ("config", "--get"):
            return self.config.get(args[2], "") + "\n"
        if args[0] == "status":
            return self.dirty
        if args[:2] == ("rev-parse", "--absolute-git-dir"):
            return self.git_dir + "\n"
        if args[:2] == ("rev-parse", "--show-toplevel"):
            return self.root + "\n"
        if args[:2] == ("rev-parse", "--git-common-dir"):
            return self.git_dir + "\n"
        if args[0] == "rev-parse":
            return self.revs.get(args[-1], SHA) + "\n"
        if args[0] == "diff":
            return self.numstat if "--numstat" in args else self.raw
        if args[:2] == ("rev-list", "--parents"):
            return " ".join([args[-1]] + [c * 40 for c in "cd"[:self.parents]]) + "\n"
        if args[:2] == ("rev-list", "--first-parent"):
            return "".join(c + "\n" for c in self.batch)
        if args[0] == "rev-list":
            raise AssertionError(args)
        if args[:2] == ("worktree", "list"):
            return self.worktrees
        if args[:3] == ("remote", "get-url", "origin"):
            return self.remote + "\n"
        if args[0] == "--version":
            return "git version 2.53.0\n"
        return ""

    def git_rc(self, args):
        self.calls.append(("git",) + tuple(args))
        if args[0] == "rev-parse":
            return 0, self.revs.get(args[-1], SHA)
        if args[0] == "cat-file":
            return (0, "") if args[2].split(":", 1)[1] in self.tracked else (128, "")
        if tuple(args[:2]) == ("merge-base", "--is-ancestor"):
            commit, target = args[2], args[3]
            return (1, "") if ((target == "origin/main" and commit in self.not_on_main)
                               or (commit, target) in self.not_ancestor) else (0, "")
        if args[0] == "show":  # the policy exists only at upstream main
            return (0, self.policy_text) if args[1] == "origin/main:CLAUDE.md" else (128, "")
        return 0, ""

    def forge(self, *args, merge=False):
        self.calls.append(("forge",) + args)
        if args[0] == "repo":
            return {"host": "github.com", "owner": "acme", "name": "w", "default_branch": "main", "fork": self.fork}
        if args[0] == "viewer":
            return {"login": "factory-bot"}
        if args[:2] == ("issue", "list"):
            label = args[args.index("--label") + 1]
            state = args[args.index("--state") + 1] if "--state" in args else "open"  # forge.py's default
            return [dict(i) for i in self.issues.values() if label in i["labels"] and state in ("all", i["state"])] + [
                dict(i) for i in self.leak]
        if args[:2] == ("issue", "view"):
            if int(args[2]) in self.view_errors:
                raise self.view_errors[int(args[2])]
            return dict(self.issues[int(args[2])])
        if args[:2] == ("issue", "events"):
            number = int(args[2])
            if isinstance(self.events.get(number), Exception):
                raise self.events[number]
            if number in self.events:
                return list(self.events[number])
            return [added("octo", l, self.clock - 5400, self.label_id(l))
                    for l in self.issues[number]["labels"] if l in factory.KIND_LABELS or l.startswith("factory:plan:")]
        if args[:2] == ("issue", "edit"):
            if self.edit_error:
                raise self.edit_error
            issue = self.issues[int(args[2])]
            rest = list(args[3:])
            while rest:
                flag, value = rest.pop(0), rest.pop(0)
                if flag == "--add-label" and value not in self.known_labels:
                    raise factory.Stop("stop-condition", "forge.py issue edit exited 4", 4)  # the label does not exist
                if flag == "--add-label" and value not in issue["labels"]:
                    issue["labels"].append(value)
                elif flag == "--remove-label" and value in issue["labels"]:
                    issue["labels"].remove(value)
                elif flag == "--add-assignee":
                    if self.fail_assign:
                        raise factory.Stop("stop-condition", "assign failed", 1)
                    self.assignees.setdefault(int(args[2]), []).append(value)
            return dict(issue)
        if args[:2] == ("issue", "comment"):
            if int(args[2]) in self.comment_errors:
                raise self.comment_errors[int(args[2])]
            path = args[args.index("--body-file") + 1]
            self.comments.setdefault(int(args[2]), []).append(Path(path).read_text())
            return {}
        if args[:2] == ("issue", "close"):
            self.closed.append(int(args[2]))
            return {}
        if args[:2] == ("pr", "view"):
            if isinstance(self.prs.get(str(args[2])), Exception):
                raise self.prs[str(args[2])]
            if str(args[2]) not in self.prs:
                raise factory.Stop("stop-condition", "forge.py pr view exited 4", 4)
            view = dict(self.prs[str(args[2])])
            if "--reviews" in args:
                view["review_decision"] = self.review
            return view
        if args[:2] == ("pr", "checks"):
            return {"state": self.checks, "statuses": []}
        if args[:2] == ("pr", "merge"):
            self.merges.append((args, merge, set(self.issues[7]["labels"])))
            if self.on_merge:
                self.on_merge()
            if isinstance(self.merge_error, Exception):
                raise self.merge_error
            if self.merge_error:
                raise factory.Stop("stop-condition", "merge refused", self.merge_error)
            self.prs[str(args[2])].update(merged=True, state="merged", merge_commit="e" * 40)
            if self.merged_head:
                self.prs[str(args[2])]["head_sha"] = self.merged_head
            return {"number": int(args[2]), "merged": True, "merge_commit": "e" * 40}
        if args[:2] == ("pr", "create"):
            number = 90 + len(self.created_prs)
            self.created_prs.append(args)
            self.prs[str(number)] = pr(head="x")
            return {"number": number}
        if args[:2] == ("label", "create"):
            self.known_labels.add(args[2])
            return {}
        if args[:2] == ("label", "list"):
            names = self.repo_labels or sorted({l for i in self.issues.values() for l in i["labels"]}
                                               | {"factory:needs-human"})
            return [{"name": name, "id": self.label_id(name)} for name in names]
        if args[:2] == ("label", "delete"):
            self.deleted_labels.append(args[2])
            return {"name": args[2], "deleted": True}
        raise AssertionError(args)

    def labels(self, number):
        return set(self.issues[number]["labels"])


def issue(number, *labels, state="open"):
    return {"number": number, "state": state, "labels": list(labels)}


def pr_open(number=7, head=HEAD, *more):
    return issue(number, "factory:issue", "factory:state:pr-open", "factory:pr:31", head, *more)


class FactoryTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FACTORY_MERGE_TOKEN": "merge-secret", "FACTORY_STEP_ISOLATED": "1",
                                               "FACTORY_STEP_LOGIN": "factory-step"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self, env):
        self.addCleanup(env.tmp.cleanup)
        self.out = factory.cmd_tick(env)
        return self.out

    def last_block(self, out):
        lines = out.splitlines()
        start = max(i for i, line in enumerate(lines) if line == "```result")
        return factory.rb.parse_block(lines[start + 1:lines.index("```", start + 1)])

    def outcome(self, env):
        b = self.last_block(self.tick(env))
        return b["verdict"], b["escalate"]

    # -- setup and refusals ------------------------------------------------
    def test_disabled_without_policy(self):
        env = FakeEnv([issue(1, "factory:issue")], policy="# nothing\n")
        self.assertEqual(self.outcome(env), ("DISABLED", "none"))
        self.assertEqual(env.prompts, [])

    def test_refuses_outside_workspace(self):
        env = FakeEnv([issue(1, "factory:issue")], workspace="")
        self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
        self.assertFalse(any(c[0] in ("forge", "lock") for c in env.calls))

    def test_refuses_dirty_workspace(self):
        env = FakeEnv([issue(1, "factory:issue")], dirty=" M a\n")
        self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
        self.assertEqual(env.prompts, [])

    def test_refuses_a_fork(self):
        env = FakeEnv([issue(1, "factory:issue")], fork=True)
        self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
        self.assertEqual(env.prompts, [])

    def test_missing_driver_stops(self):
        env = FakeEnv([issue(7, "factory:issue")])
        env.problem = "FACTORY_CLAUDE_ARGS names no permission mode"
        self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
        self.assertEqual(env.prompts, [])

    def test_internal_error_still_ends_in_a_block(self):
        env = FakeEnv([issue(7, "factory:issue")])
        env.forge = mock.Mock(side_effect=RuntimeError("boom"))
        for run in (lambda: self.tick(env), lambda: factory.cmd_status(env), lambda: factory.cmd_triage(env, 7)):
            try:
                out = run()
            except Exception as exc:  # an escaped exception is the failure this test is about
                out = repr(exc)
            self.assertIn("```result", out)
            b = self.last_block(out)
            self.assertEqual((b["verdict"], b["escalate"]), ("STOPPED", "stop-condition"))

    # -- resolving --------------------------------------------------------
    def test_queued_issue_resolves_in_a_separate_worktree(self):
        env = FakeEnv([issue(7, "factory:issue")],
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31 branch:fix/7-x")],
                      prs={"31": pr()})
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn(("git", "show", "origin/main:CLAUDE.md"), env.calls)  # the policy at upstream main, never the checkout's
        work = env.work
        self.assertEqual(os.path.dirname(work), os.path.dirname(env.root))
        self.assertEqual(len(env.places), 1)
        place = env.places[0][0]
        self.assertEqual(env.prompts, [("/coding:resolve-issue 7", 7.5, place)])
        self.assertIn(place, env.removed)
        self.assertIn(("git", "bundle", "create", "-q", os.path.join(place, "in", "main.bundle"), "refs/remotes/origin/main"),
                      env.calls)
        self.assertIn(("git", "worktree", "add", "-q", "--detach", work, "origin/main"), env.calls)
        self.assertIn(("lock", env.git_dir), env.calls)
        labels = env.labels(7)
        for label in ("factory:state:pr-open", "factory:pr:31", HEAD, "factory:day:2026-11-26"):
            self.assertIn(label, labels)
        self.assertNotIn("factory:claimed", labels)
        edit = next(c for c in env.calls if c[:3] == ("forge", "issue", "edit") and "factory:state:pr-open" in c)
        self.assertIn(("--remove-label", "factory:claimed"), list(zip(edit, edit[1:])))

    def test_reported_pr_must_be_an_open_fix_for_this_issue(self):
        cases = {
            "closed": ("issue:7 pr:31", pr(state="closed")),
            "other base": ("issue:7 pr:31", pr(base="release")),
            "does not close it": ("issue:7 pr:31", pr(closing=(8,))),
            "other issue's branch": ("issue:7 pr:31", pr(head="fix/8-x")),
            "two pull requests": ("issue:7 pr:31 pr:32", pr()),
            "another author": ("issue:7 pr:31", pr(author="someone")),
            "no such pull request": ("issue:7 pr:99", pr()),
        }
        for name, (artifacts, view) in cases.items():
            with self.subTest(case=name):
                env = FakeEnv([issue(7, "factory:issue")], prs={"31": view, "32": pr()},
                              replies=[block("resolve-issue", "fix", "PR-OPEN", artifacts)])
                self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
                self.assertNotIn("factory:pr:31", env.labels(7))

    def test_unvetted_pr_open_escalates(self):
        env = FakeEnv([issue(7, "factory:issue")],
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31", vetting="unvetted")])
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertEqual(env.assignees[7], ["octo"])
        self.assertEqual(env.comments[7], ["The factory stopped this item and needs a person. Why it stopped is in the "
                                           "factory's log on its host.\n\nRemove the `factory:needs-human` label to let the "
                                           "factory run this step again.\n\n@octo\n"])
        self.assertIn("issue 7: escalated (needs-decision) at step `resolving`: `/coding:resolve-issue 7`. Result: skill "
                      "`resolve-issue`, mode `fix`, verdict `PR-OPEN`, vetting `unvetted`, escalate `none`.", self.out)
        comment = next(i for i, c in enumerate(env.calls) if c[:2] == ("forge", "issue") and c[2] == "comment")
        labelled = next(i for i, c in enumerate(env.calls) if c[:3] == ("forge", "issue", "edit") and "factory:needs-human" in c)
        self.assertLess(comment, labelled)

    def test_vetting_at_resolving_must_be_vetted(self):
        for vetting in ("n/a", "self-vetted"):
            with self.subTest(vetting=vetting):
                env = FakeEnv([issue(7, "factory:issue")], prs={"31": pr()},
                              replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31", vetting=vetting)])
                self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
                self.assertNotIn("factory:state:pr-open", env.labels(7))

    def test_vetting_n_a_only_where_the_contract_allows_it(self):
        cases = (
            ([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31")],
             block("qa", "accept", "ACCEPT", "sha:" + SHA + " issue:7", vetting="n/a") + "QA-VERDICT: accept ACCEPT " + SHA + "\n", 7),
            ([issue(9, "factory:plan", "factory:plan:036", "factory:state:executing")],
             block("execute-plan", "execute", "APPROVE", "plan:036 branch:advisor/036-x", vetting="n/a"), 9),
        )
        for issues, reply, number in cases:
            with self.subTest(step=reply.split("skill: ", 1)[1].split("\n", 1)[0]):
                env = FakeEnv(issues, prs={"31": pr(merged=True, state="merged")}, replies=[reply])
                state = env.item(number)["state"]
                self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
                self.assertEqual(env.item(number)["state"], state)
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:reconciling")],
                      replies=[block("reconcile-plans", "-", "RECONCILED", "plan:036", vetting="n/a")])
        Path(env.root, "plans").mkdir()
        Path(env.root, "plans", "README.md").write_text("| 036 | x | P1 | S | - | DONE merged `abc1234` | - |\n")
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.item(9)["state"], "accepting")

    def test_escalation_survives_a_failed_assignment(self):
        env = FakeEnv([issue(7, "factory:issue")],
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="needs-decision")])
        env.fail_assign = True
        out = self.tick(env)
        self.assertEqual(self.last_block(out)["verdict"], "ESCALATED")
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertEqual(len(env.comments[7]), 1)
        self.assertIn("could not assign", out)

    def test_wrong_skill_block_is_retried_then_capped(self):
        reply = block("review", "issue", "APPROVE", "issue:7")
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")], replies=[reply, reply])
        self.tick(env)
        self.assertIn("factory:runs:1", env.labels(7))
        self.assertEqual(self.outcome(env), ("ESCALATED", "cap-reached"))
        self.assertNotIn("factory:runs:1", env.labels(7))
        self.assertEqual((env.item(7) or {}).get("runs"), 0)

    def test_not_run_block_is_retried(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")],
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:runs:1", env.labels(7))
        self.assertNotIn("factory:needs-human", env.labels(7))

    def test_injection_escalates_with_its_reason(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")],
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="injection")])
        self.assertEqual(self.outcome(env), ("ESCALATED", "injection"))

    def test_stale_claim_escalates_without_running(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", "factory:claimed")])
        self.assertEqual(self.outcome(env), ("ESCALATED", "not-run"))
        self.assertEqual(env.prompts, [])

    def test_reset_runs_after_the_claim_and_removes_worktrees(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")])
        env.worktrees = "worktree /w\nHEAD x\n\nworktree /.w-factory-step\nHEAD y\n\nworktree /tmp/other\nHEAD z\n"
        self.tick(env)
        calls = [c for c in env.calls if c[0] == "git"]
        removes = [c for c in calls if c[1:3] == ("worktree", "remove")]
        self.assertIn(("git", "worktree", "remove", "-f", "-f", "/.w-factory-step"), removes)
        self.assertIn(("git", "worktree", "remove", "-f", "-f", "/tmp/other"), removes)
        self.assertNotIn(("git", "worktree", "remove", "-f", "-f", "/w"), removes)
        self.assertIn(env.work, env.removed)
        for needed in (("git", "worktree", "prune"), ("git", "clean", "-q", "-ffd"),
                       ("git", "reset", "-q", "--hard", "origin/main")):
            self.assertIn(needed, calls)
        claim = next(i for i, c in enumerate(env.calls) if c[0] == "forge" and "factory:claimed" in c)
        first_clean = next(i for i, c in enumerate(env.calls) if c[1:3] == ("clean", "-q"))
        add = next(i for i, c in enumerate(env.calls) if c[1:3] == ("worktree", "add"))
        self.assertLess(claim, first_clean)
        self.assertLess(first_clean, add)

    def test_failed_worktree_add_escalates_and_resets(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")])
        real_git = env.git

        def git(*args, check=True):
            if args[:2] == ("worktree", "add"):
                raise factory.Stop("stop-condition", "git worktree exited 128")
            return real_git(*args, check=check)
        env.git = git
        self.assertEqual(self.outcome(env), ("ESCALATED", "stop-condition"))
        self.assertEqual(env.prompts, [])
        self.assertNotIn("factory:claimed", env.labels(7))
        self.assertGreaterEqual(sum(1 for c in env.calls if c[1:3] == ("clean", "-q")), 2)

    # -- classification and the merge ------------------------------------
    def test_shadow_mode_never_merges(self):
        env = FakeEnv([pr_open()], mode="shadow", prs={"31": pr()})
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual((env.prompts, env.merges), ([], []))
        self.assertIn("factory:shadow-level:merge+staging", env.labels(7))
        self.assertIn("issue 7: waits for a person: the repository's `## Factory` policy gives this change the effective level `pr`", self.out)

    def test_live_small_fix_is_merged_by_the_engine_at_the_classified_head(self):
        env = FakeEnv([pr_open()], prs={"31": pr()})
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.prompts, [])
        (args, merge, labels_then), = env.merges
        self.assertTrue(merge)
        self.assertIn("factory:merging", labels_then)
        self.assertEqual(args[args.index("--head-sha") + 1], SHA)
        self.assertIn(("git", "diff", "-z", "--numstat", "--no-renames", "--no-textconv", "--no-ext-diff",
                       "origin/main...refs/factory/pr-31"), env.calls)
        labels = env.labels(7)
        self.assertIn("factory:state:accepting", labels)
        self.assertIn("factory:merged-by-factory", labels)
        self.assertNotIn("factory:merging", labels)
        level = next(l for l in labels if l.startswith("factory:shadow-level:")).rsplit(":", 1)[1]
        self.assertEqual(env.merge_log, [("e" * 40, 7, level)])

    def test_merge_waits_for_green_checks_and_reviews(self):
        for name, kwargs, why in (("pending", {"checks": "pending"}, "its checks are `pending`, not `success`"),
                                  ("failure", {"checks": "failure"}, "its checks are `failure`, not `success`"),
                                  ("no checks", {"checks": "no_checks"}, "its checks are `no_checks`, not `success`"),
                                  ("changes requested", {"review": "changes_requested"}, "its review state is `changes_requested`")):
            with self.subTest(case=name):
                env = FakeEnv([pr_open()], prs={"31": pr()}, **kwargs)
                self.assertEqual(self.outcome(env), ("IDLE", "none"))
                self.assertEqual(env.merges, [])
                self.assertIn(f"issue 7: waits for a person: {why}", self.out)
                self.assertEqual("waiting" in env.item(7)["flags"], name != "pending")

    def test_head_other_than_the_reported_one_is_not_merged(self):
        env = FakeEnv([pr_open(head="factory:h:" + "f" * 40)], prs={"31": pr()})
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.merges, [])
        self.assertIn("factory:shadow-level:pr", env.labels(7))
        self.assertIn("effective level `pr`", self.out)  # untested: the fix-small class does not apply
        untested = POLICY.format(mode="live", per_day=5).replace(", tested", "")
        env = FakeEnv([pr_open(head="factory:h:" + "f" * 40)], prs={"31": pr()}, policy=untested)
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertIn("factory:shadow-level:merge+staging", env.labels(7))
        self.assertEqual(env.merges, [])
        self.assertIn("issue 7: waits for a person: its head is not the commit `resolve-issue` reported", self.out)

    def test_empty_change_escalates(self):
        env = FakeEnv([pr_open()], prs={"31": pr()}, numstat="", raw="")
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertIn("issue 7: escalated (needs-decision)", self.out)
        self.assertEqual(env.merges, [])

    def test_refused_merge_rebases_once_then_escalates(self):
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=5,
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31")])
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:state:resolving", env.labels(7))
        self.assertIn("factory:rebase", env.labels(7))
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:resolve-issue 7: rebase pull request 31 onto origin/main and push it")
        self.assertIn("factory:state:pr-open", env.labels(7))
        self.assertNotIn("factory:rebase", env.labels(7))
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(len(env.merges), 2)

    def test_rebase_landing_is_refused_with_net_change_conditions(self):
        env = FakeEnv([pr_open()], prs={"31": pr()})
        with mock.patch.dict(os.environ, {"FACTORY_MERGE_METHOD": "rebase"}):
            self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
        self.assertEqual(env.merges, [])
        self.assertNotIn("factory:claimed", env.labels(7))
        self.assertNotIn("factory:merging", env.labels(7))

    def test_rebase_landing_is_allowed_without_net_change_conditions(self):
        policy = POLICY.format(mode="live", per_day=5).replace("- protected-paths: token/**\n", "").replace(", unprotected", "")
        env = FakeEnv([pr_open()], prs={"31": pr()}, policy=policy)
        with mock.patch.dict(os.environ, {"FACTORY_MERGE_METHOD": "rebase"}):
            self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        (args, _merge, _labels), = env.merges
        self.assertEqual(args[args.index("--method") + 1], "rebase")

    def test_a_fetched_head_other_than_the_pull_requests_is_not_merged(self):
        env = FakeEnv([pr_open()], prs={"31": pr()})
        env.revs["refs/factory/pr-31"] = "9" * 40
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.merges, [])
        self.assertIn("issue 7: escalated (not-run)", self.out)
        self.assertIsNotNone(env.item(7)["escalated"])

    def test_merge_refusal_reads_the_pull_request_first(self):
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=1)
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertNotIn("factory:rebase", env.labels(7))
        self.assertEqual(env.intents, {("7", "31", SHA)})
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=1)
        env.on_merge = lambda: env.prs["31"].update(state="closed")
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.intents, set())
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=1)
        env.on_merge = lambda: env.prs["31"].update(head_sha="9" * 40)
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:rebase", env.labels(7))
        self.assertEqual(env.intents, set())
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=1)
        env.on_merge = lambda: env.prs["31"].update(merged=True, state="merged")
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:state:accepting", env.labels(7))
        self.assertEqual(env.intents, {("7", "31", SHA)})

    def test_merged_at_another_head_escalates(self):
        env = FakeEnv([pr_open()], prs={"31": pr()})
        env.merged_head = "b" * 40
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertIn("factory:merged-by-factory", env.labels(7))
        self.assertNotIn("factory:state:accepting", env.labels(7))

    def test_credential_refusal_during_merge_releases_the_item(self):
        env = FakeEnv([pr_open()], prs={"31": pr()},
                      merge_error=factory.Stop("auth", "the forge refused the credentials", 3))
        self.assertEqual(self.outcome(env), ("STOPPED", "auth"))
        self.assertFalse({"factory:claimed", "factory:merging"} & env.labels(7))
        self.assertEqual((env.item(7) or {}).get("flags"), set())
        env = FakeEnv([pr_open()], prs={"31": pr()},
                      merge_error=factory.Stop("auth", "the forge refused the credentials", 3))
        env.on_merge = lambda: setattr(env, "edit_error", factory.Stop("auth", "the forge refused the credentials", 3))
        self.assertEqual(self.outcome(env), ("STOPPED", "auth"))
        self.assertIn("factory:claimed", env.labels(7))
        self.assertEqual((env.item(7) or {}).get("flags"), set())

    def test_live_mode_needs_isolated_steps(self):
        with mock.patch.dict(os.environ, {"FACTORY_STEP_ISOLATED": ""}):
            env = FakeEnv([issue(7, "factory:issue")])
            self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
            self.assertEqual(env.prompts, [])
            self.assertNotIn("factory:claimed", env.labels(7))
            env = FakeEnv([issue(7, "factory:issue")], mode="shadow")
            self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
            self.assertEqual(env.prompts, [])
            with mock.patch.dict(os.environ, {"FACTORY_MERGE_TOKEN": ""}):
                env = FakeEnv([issue(7, "factory:issue")], mode="shadow")
                self.tick(env)
                self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 7")

    def test_pull_request_that_is_not_the_factorys_waits_for_a_person(self):
        for view in (pr(base="release"), pr(author="someone"), pr(author="factory-bot")):
            with self.subTest(view=view["base"] + view["author"]):
                env = FakeEnv([pr_open()], prs={"31": view})
                self.assertEqual(self.outcome(env), ("IDLE", "none"))
                self.assertIn("factory:needs-human", env.labels(7))
                self.assertEqual(env.merges, [])

    def test_waiting_is_announced_once(self):
        env = FakeEnv([pr_open()], mode="shadow", prs={"31": pr()})
        self.tick(env)
        self.tick(env)
        self.assertEqual(len(env.comments[7]), 1)
        self.assertEqual(env.comments[7], ["The factory will not merge pull request #31 itself; why is in the factory's "
                                           "log on its host. A person reviews and merges it.\n\n@octo\n"])
        self.assertIn("issue 7: waits for a person: the repository's `## Factory` policy gives this change the effective level `pr`", self.out)
        self.assertIn("factory:waiting", env.labels(7))
        env.prs["31"].update(merged=True, state="merged")
        self.tick(env)
        self.assertEqual(((env.item(7) or {}).get("state"), "waiting" in (env.item(7) or {}).get("flags", {"waiting"})),
                         ("accepting", False))
        env = FakeEnv([pr_open()], prs={"31": pr()}, checks="pending")
        self.tick(env)
        self.assertEqual(env.comments, {})

    def test_crash_during_merge_keeps_merging_until_a_person_decides(self):
        env = FakeEnv([pr_open(7, HEAD, "factory:claimed", "factory:merging")], prs={"31": pr(merged=True, state="merged", sha="b" * 40)})
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertIn("did not record the outcome", self.out)
        self.assertIn("factory:merging", env.labels(7))
        self.assertNotIn("factory:claimed", env.labels(7))
        env.issues[7]["labels"].remove("factory:needs-human")
        env.events[7] = [escalated(env.clock), unlabelled("octo", env.clock + 60)]
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertNotIn("factory:state:accepting", env.labels(7))
        self.assertIn("factory:merged-by-factory", env.labels(7))
        self.assertEqual(len(env.comments[7]), 2)

    def test_pull_request_of_another_issue_is_not_merged(self):
        for view in (pr(head="factory/revert-pr-30", closing=()), pr(closing=()), pr(head="factory/revert-pr-30")):
            with self.subTest(head=view["head"], closing=view["closing_issues"]):
                env = FakeEnv([pr_open()], prs={"31": view})
                self.assertEqual(self.outcome(env), ("IDLE", "none"))
                self.assertIn("factory:needs-human", env.labels(7))
                self.assertEqual(env.merges, [])

    def test_unpinned_merge_refusal_escalates(self):
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=2)
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertNotIn("factory:state:resolving", env.labels(7))

    def test_merge_needs_the_merge_credential(self):
        env = FakeEnv([pr_open()], prs={"31": pr()})
        with mock.patch.dict(os.environ, {"FACTORY_MERGE_TOKEN": ""}):
            self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
        self.assertEqual(env.merges, [])
        self.assertNotIn("factory:claimed", env.labels(7))

    def test_found_merged_while_merging_escalates(self):
        env = FakeEnv([pr_open(7, HEAD, "factory:merging")], prs={"31": pr(merged=True, state="merged", sha="b" * 40)})
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertIn("factory:merged-by-factory", env.labels(7))
        self.assertNotIn("factory:state:accepting", env.labels(7))
        self.assertIn("did not classify", self.out)

    def test_found_merged_at_the_classified_head_moves_on(self):
        env = FakeEnv([pr_open(7, HEAD, "factory:merging")], prs={"31": pr(merged=True, state="merged", merge_commit="e" * 40)},
                      replies=[block("qa", "accept", "ACCEPT", "sha:" + SHA + " issue:7") + "QA-VERDICT: accept ACCEPT " + SHA + "\n"])
        env.intents.add(("7", "31", SHA))
        self.tick(env)
        labels = env.labels(7)
        self.assertNotIn("factory:needs-human", labels)
        self.assertNotIn("factory:merging", labels)
        self.assertIn("factory:merged-by-factory", labels)
        self.assertEqual(env.comments, {})
        self.assertEqual(env.merge_log, [("e" * 40, 7, "merge")])

    def test_a_merge_that_lands_after_a_refused_call_is_the_factorys(self):
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=1)
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.intents, {("7", "31", SHA)})
        env.issues[7]["labels"].remove("factory:needs-human")
        env.events[7] = [escalated(env.clock), unlabelled("octo", env.clock + 60)]
        env.prs["31"].update(merged=True, state="merged", merge_commit="e" * 40)
        env.clock += 120
        self.tick(env)
        self.assertEqual(env.merge_log, [("e" * 40, 7, "merge")])
        self.assertEqual(env.item(7)["state"], "accepting")
        self.assertIn("merged-by-factory", env.item(7)["flags"])
        self.assertNotIn("merged by a person", self.out)

    def test_recovery_never_overwrites_a_merge_record(self):
        env = FakeEnv([pr_open(7, HEAD, "factory:merging")], prs={"31": pr(merged=True, state="merged", merge_commit="e" * 40)})
        env.intents.add(("7", "31", SHA))
        env.merge_log = [("e" * 40, 7, "merge+staging")]
        self.tick(env)
        self.assertEqual(env.item(7)["state"], "accepting")
        self.assertEqual(env.merge_log, [("e" * 40, 7, "merge+staging")])

    def test_an_intent_at_another_head_does_not_claim_a_persons_merge(self):
        env = FakeEnv([pr_open(7, "factory:h:" + "9" * 40)],
                      prs={"31": pr(merged=True, state="merged", sha="9" * 40, merge_commit="e" * 40)})
        env.intents.add(("7", "31", SHA))
        self.tick(env)
        self.assertEqual(env.merge_log, [])
        self.assertNotIn("merged-by-factory", env.item(7)["flags"])
        self.assertIn("merged by a person", self.out)

    def test_crash_recovery_needs_the_merge_intent(self):
        env = FakeEnv([pr_open(7, HEAD, "factory:merging")], prs={"31": pr(merged=True, state="merged", merge_commit="e" * 40)})
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertEqual(env.merge_log, [])
        self.assertIn("recorded no intent", self.out)
        env = FakeEnv([pr_open()], prs={"31": pr()})
        self.outcome(env)
        self.assertEqual(env.intents, {("7", "31", SHA)})

    def test_protected_path_waits_for_a_person(self):
        env = FakeEnv([pr_open()], prs={"31": pr()}, numstat="3\t1\ttoken/token.go\0")
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.merges, [])

    def test_structural_change_waits_for_a_person(self):
        for raw, numstat in ((":160000 160000 1111111 2222222 M\0vendor/lib\0", "1\t1\tvendor/lib\0"),
                             (":100644 120000 1111111 2222222 T\0src/a.go\0", "1\t1\tsrc/a.go\0"),
                             (":120000 120000 1111111 2222222 M\0src/link\0", "1\t1\tsrc/link\0"),
                             (":100644 100755 1111111 1111111 M\0run.sh\0", "0\t0\trun.sh\0")):
            with self.subTest(raw=raw[:14]):
                env = FakeEnv([pr_open()], prs={"31": pr()}, raw=raw, numstat=numstat)
                self.assertEqual(self.outcome(env), ("IDLE", "none"))
                self.assertEqual(env.merges, [])
                self.assertIn("factory:shadow-level:pr", env.labels(7))

    # -- polling ------------------------------------------------------------
    def test_human_merge_moves_to_accepting_and_done_cleans_up(self):
        env = FakeEnv([pr_open()], prs={"31": pr(merged=True, state="merged")},
                      replies=[block("qa", "accept", "ACCEPT", "sha:" + SHA + " issue:7") + "QA-VERDICT: accept ACCEPT " + SHA + "\n"])
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
        self.assertEqual(env.accepted_log, {"-"})
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31", "factory:merge-refused")],
                      prs={"31": pr(merged=True, state="merged")},
                      replies=[block("qa", "accept", "ACCEPT", "sha:" + SHA + " issue:7") + "QA-VERDICT: accept ACCEPT " + SHA + "\n"])
        env.issues[7]["labels"].remove("factory:merge-refused")
        env.merge_log = [("b" * 40, 7, "merge+staging"), ("c" * 40, 8, "merge+staging"), ("e" * 40, 7, "merge+staging")]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.accepted_log, {"e" * 40})
        labels = env.labels(7)
        self.assertIn("factory:state:done", labels)
        self.assertNotIn("factory:issue", labels)
        self.assertNotIn(HEAD, labels)
        self.assertEqual(env.closed, [7])
        self.assertEqual((env.item(7) or {}).get("flags"), set())

    def test_closed_pull_request_escalates(self):
        env = FakeEnv([pr_open()], prs={"31": pr(state="closed")})
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertIn("factory:needs-human", env.labels(7))

    def test_poll_failure_escalates_only_that_item(self):
        env = FakeEnv([pr_open(), issue(8, "factory:issue", "factory:state:resolving")],
                      prs={"31": factory.Stop("stop-condition", "forge.py pr view exited 1", 1)},
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertEqual(env.prompts[0][0], "/coding:resolve-issue 8")

    def test_unexpected_poll_error_escalates_only_that_item(self):
        env = FakeEnv([pr_open(), issue(8, "factory:issue", "factory:state:resolving")],
                      prs={"31": RuntimeError("boom")},
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertEqual(env.prompts[0][0], "/coding:resolve-issue 8")

    def test_auth_failure_is_not_absorbed(self):
        env = FakeEnv([pr_open()], prs={"31": factory.Stop("auth", "the forge refused the credentials", 3)})
        self.assertEqual(self.outcome(env), ("STOPPED", "auth"))
        self.assertNotIn("factory:needs-human", env.labels(7))

    # -- accepting --------------------------------------------------------
    def test_qa_block_disagreeing_with_line_is_not_accepted(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting")],
                      replies=[block("qa", "accept", "ACCEPT", "sha:" + SHA) + "QA-VERDICT: accept REJECT " + SHA + "\n"])
        self.tick(env)
        self.assertIn("factory:runs:1", env.labels(7))
        self.assertNotIn("factory:state:done", env.labels(7))

    def docs_env(self, verdict="GREEN", reported=MERGE, raw=DOCS_RAW, labels=(), policy=DOCS_POLICY, **view):
        reply = block("qa", "main", verdict, "sha:" + reported, vetting="n/a") + f"QA-VERDICT: main {verdict} {reported}\n"
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31", *labels)],
                      prs={"31": pr(**{"merged": True, "state": "merged", "merge_commit": MERGE, **view})}, replies=[reply],
                      raw=raw, policy=policy)
        env.revs[f"{MERGE}^1^{{commit}}"] = PARENT
        return env

    def test_docs_only_merge_is_accepted_by_qa_main(self):
        env = self.docs_env()
        env.merge_log = [(MERGE, 7, "merge")]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.prompts[0][0], f"/coding:qa main {PARENT} --at {MERGE}")
        self.assertIn("factory:state:done", env.labels(7))
        self.assertEqual(env.accepted_log, {MERGE})
        self.assertIn(("git", "diff", "-z", "--raw", "--no-renames", "--no-textconv", "--no-ext-diff", PARENT, MERGE), env.calls)
        self.assertIn(("git", "diff", "-z", "--raw", "--no-renames", "--no-textconv", "--no-ext-diff", f"{PARENT}...{SHA}"), env.calls)
        self.assertIn(("git", "rev-parse", "--verify", "-q", "refs/factory/pr-31^{commit}"), env.calls)
        cases = {
            "a code path": dict(raw=DOCS_RAW + ":100644 100644 1111111 2222222 M\0src/a.go\0"),
            "a protected docs path": dict(raw=":100644 100644 1111111 2222222 M\0docs/security.md\0"),
            "a mode change": dict(raw=":100644 100755 1111111 1111111 M\0docs/a.md\0"),
            "a symbolic link": dict(raw=":100644 120000 1111111 2222222 T\0docs/a.md\0"),
            "not merged": dict(merged=False),
            "no docs-paths": dict(policy=POLICY.format(mode="live", per_day=5)),
            "another head": dict(sha="9" * 40),
        }
        failed = "the docs-only check failed"  # a crash in the check also sends the item to qa accept
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                env = self.docs_env(**kwargs)
                self.tick(env)
                self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
                self.assertNotIn(failed, self.out)
        with self.subTest(case="a fetched head other than the pull request's"):
            env = self.docs_env()
            env.revs["refs/factory/pr-31^{commit}"] = "9" * 40
            self.tick(env)
            self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
            self.assertNotIn(failed, self.out)
        env = self.docs_env(policy=POLICY.format(mode="live", per_day=5))
        self.tick(env)
        self.assertEqual([c for c in env.calls if c[:3] == ("forge", "pr", "view")], [])
        env = self.docs_env()
        env.not_on_main.add(MERGE)
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
        self.assertNotIn(failed, self.out)
        env = self.docs_env()
        env.revs[f"{MERGE}^1^{{commit}}"] = ""
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
        self.assertNotIn(failed, self.out)
        env = self.docs_env()
        env.prs["31"]["merge_commit"] = None
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
        self.assertNotIn(failed, self.out)
        with self.subTest(case="a fast-forward to the head"):
            env = self.docs_env()
            git = env.git
            env.git = lambda *args, **kw: "" if args[-1] == f"{MERGE}^2^{{commit}}" else git(*args, **kw)
            self.tick(env)
            self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
            self.assertIn(("git", "merge-base", "--is-ancestor", SHA, MERGE), env.calls)
            self.assertNotIn(failed, self.out)
        with self.subTest(case="another base"):
            env = self.docs_env(base="release")
            self.tick(env)
            self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
            self.assertNotIn(failed, self.out)
        for case, log, raw, prompt in (
                ("a squash landing", "c" * 40, DOCS_RAW, f"/coding:qa main {PARENT} --at {MERGE}"),
                ("a squash landing with code in one commit", "c" * 40,
                 ":100644 100644 1111111 2222222 M\0src/a.go\0", "/coding:qa accept issue 7"),
                ("a squash landing of a branch with a merge", "m" * 40, DOCS_RAW, "/coding:qa accept issue 7")):
            with self.subTest(case=case):
                env = self.docs_env()
                env.not_ancestor.add((SHA, MERGE))
                git, logs = env.git, []

                def fake(*args, log=log, raw=raw, git=git, logs=logs, **kw):
                    if args[-1] == f"{MERGE}^2^{{commit}}":
                        return ""
                    if args[0] == "log":
                        logs.append(args)
                        return (log + "\n") if ("--merges" in args) == log.startswith("m") else ""
                    if args[0] == "diff" and args[-2:] == (f"{log}^", log):
                        return raw
                    return git(*args, **kw)
                env.git = fake
                self.tick(env)
                self.assertEqual(env.prompts[0][0], prompt)
                self.assertEqual(logs[:1], [("log", "--merges", "--format=%H", f"{PARENT}..{SHA}")])
                self.assertNotIn(failed, self.out)
        with self.subTest(case="code only in the pull request's own diff"):
            env = self.docs_env()
            git = env.git
            env.git = lambda *args, **kw: (DOCS_RAW + ":100644 100644 1111111 2222222 M\0src/a.go\0"
                                           if args[0] == "diff" and args[-1] == f"{PARENT}...{SHA}" else git(*args, **kw))
            self.tick(env)
            self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
            self.assertNotIn(failed, self.out)
        with self.subTest(case="the check fails"):
            env = self.docs_env()
            env.prs["31"] = factory.Stop("stop-condition", "forge.py pr view exited 1", 1)
            out = self.tick(env)
            self.assertEqual(env.prompts and env.prompts[0][0], "/coding:qa accept issue 7", out)
            self.assertIn("the docs-only check failed; running qa accept", out)
            env = self.docs_env()
            env.prs["31"] = factory.Stop("auth", "the forge refused the credentials", 3)
            self.assertEqual(self.outcome(env), ("STOPPED", "auth"))
            self.assertEqual(env.prompts, [])

    def test_docs_only_acceptance_verdicts(self):
        env = self.docs_env("FLAKY-ONLY")
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:runs:1", env.labels(7))
        self.assertIn("factory:state:accepting", env.labels(7))
        env = self.docs_env("NOT-RUN")
        env.replies = [block("qa", "main", "NOT-RUN", "sha:" + MERGE, vetting="n/a", escalate="not-run")
                       + f"QA-VERDICT: main NOT-RUN {MERGE}\n"]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:runs:1", env.labels(7))
        env = self.docs_env()
        env.replies = [block("qa", "main", "GREEN", "sha:" + MERGE, vetting="n/a")]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:runs:1", env.labels(7))
        self.assertNotIn("factory:state:done", env.labels(7))
        env = self.docs_env("RED", reported="9" * 40, labels=("factory:merged-by-factory",), commits=["c"])
        env.merge_log = [(MERGE, 7, "merge")]
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertIn("factory:accept-failed", env.labels(7))
        self.assertEqual(env.created_prs, [])
        self.assertIn("No revert pull request was opened", self.out)
        env = self.docs_env("GREEN", reported="9" * 40)
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertNotIn("factory:state:done", env.labels(7))
        self.assertEqual(env.accepted_log, set())
        env = self.docs_env("RED", labels=("factory:merged-by-factory",), commits=["c"])
        env.merge_log = [(MERGE, 7, "merge")]
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertIn("factory:accept-failed", env.labels(7))
        self.assertEqual(env.rejected_log, [("7", MERGE)])
        self.assertEqual(env.created_prs, [])
        self.assertFalse(any(c[:2] == ("git", "revert") for c in env.calls))
        self.assertIn("qa main found the default branch red after a docs-only change; a person decides", self.out)

    def test_reject_after_factory_merge_opens_revert(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31", "factory:merged-by-factory")],
                      prs={"31": pr(merged=True, state="merged", merge_commit="b" * 40, commits=["c"])},
                      replies=[block("qa", "accept", "REJECT", "sha:" + SHA) + "QA-VERDICT: accept REJECT " + SHA + "\n"])
        env.merge_log = [("b" * 40, 7, "merge+staging")]
        self.assertEqual(self.last_block(self.tick(env))["verdict"], "ESCALATED")
        labels = env.labels(7)
        self.assertIn("factory:accept-failed", labels)
        self.assertIn("factory:revert-pr:90", labels)
        self.assertIn("factory:pr:31", labels)
        self.assertIn(("git", "revert", "--no-edit", "-m", "1", "b" * 40), env.calls)
        self.assertEqual(len(env.created_prs), 1)

    def test_squash_merge_revert_and_a_skipped_revert_is_said(self):
        reply = block("qa", "accept", "REJECT", "sha:" + SHA) + "QA-VERDICT: accept REJECT " + SHA + "\n"
        labels = ("factory:issue", "factory:state:accepting", "factory:pr:31", "factory:merged-by-factory")
        env = FakeEnv([issue(7, *labels)], prs={"31": pr(merged=True, state="merged", merge_commit="b" * 40,
                                                         commits=["c", "d"])}, replies=[reply])
        env.parents = 1
        env.merge_log = [("b" * 40, 7, "merge")]
        self.tick(env)
        self.assertIn(("git", "revert", "--no-edit", "b" * 40), env.calls)
        self.assertIn("factory:revert-pr:90", env.labels(7))
        env = FakeEnv([issue(7, *labels)], prs={"31": pr(merged=True, state="merged")}, replies=[reply])
        self.tick(env)
        self.assertEqual(env.created_prs, [])
        self.assertIn("No revert pull request was opened", self.out)

    def test_the_merge_record_decides_who_merged(self):
        reply = block("qa", "accept", "REJECT", "sha:" + SHA) + "QA-VERDICT: accept REJECT " + SHA + "\n"
        for labels, log in ((("factory:merged-by-factory",), []), ((), [("b" * 40, 7, "merge")])):
            with self.subTest(labels=labels):
                env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31", *labels)],
                              prs={"31": pr(merged=True, state="merged", merge_commit="b" * 40)}, replies=[reply])
                env.merge_log = list(log)
                self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
                self.assertEqual(env.created_prs, [])
                self.assertIn("merge record", self.out)
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31")],
                      prs={"31": pr(merged=True, state="merged", merge_commit="b" * 40)}, replies=[reply])
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.created_prs, [])
        self.assertNotIn("merge record", self.out)
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting")], replies=[reply])
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertNotIn(("forge", "pr", "view", None, "--repo", "github.com/acme/w"), env.calls)

    # -- plans --------------------------------------------------------------
    def test_plan_flow_and_landing(self):
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036")],
                      replies=[block("review-plan", "-", "READY", "plan:036", vetting="n/a")])
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:review-plan 036")
        self.assertIn("factory:state:executing", env.labels(9))
        env.replies = [block("execute-plan", "execute", "APPROVE", "plan:036 branch:advisor/036-x")]
        self.tick(env)
        self.assertEqual(env.prompts[1][0], "/coding:execute-plan 036")
        self.assertIn("factory:state:pr-open", env.labels(9))
        self.assertIn(("git", "push", "-q", "origin", "refs/heads/advisor/036-x:refs/heads/advisor/036-x"), env.calls)
        self.assertEqual(env.head_log.get(9), ("90", "-"))
        env.issues[9]["labels"].remove("factory:pr:90")
        env.prs["90"].update(merged=True, state="merged")
        env.replies = []
        self.tick(env)
        self.assertEqual((env.item(9) or {}).get("state"), "reconciling")

    def test_without_a_runner_the_step_runs_in_the_worktree(self):
        env = FakeEnv([issue(7, "factory:issue")], mode="shadow", step_runner=(),
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31")],
                      prs={"31": pr(author="factory-bot")})
        with mock.patch.dict(os.environ, {"FACTORY_MERGE_TOKEN": ""}):
            self.tick(env)
        self.assertEqual(env.prompts, [("/coding:resolve-issue 7", 7.5, env.work)])
        self.assertEqual(env.places, [])
        self.assertEqual(env.item(7)["state"], "pr-open")
        env = FakeEnv([issue(7, "factory:issue")], mode="shadow", step_runner=())
        self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
        self.assertEqual(env.prompts, [])

    def test_isolated_plan_steps_copy_plans_in_and_back(self):
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:reviewing")],
                      replies=[block("review-plan", "-", "READY", "plan:036", vetting="n/a")])
        Path(env.root, "plans").mkdir()
        Path(env.root, "plans", "036-x.md").write_text("old\n")

        def step(cwd):
            self.assertEqual(Path(cwd, "in", "plans", "036-x.md").read_text(), "old\n")
            Path(cwd, "out", "plans").mkdir()
            Path(cwd, "out", "plans", "036-x.md").write_text("stamped\n")
            Path(cwd, "out", "plans", "README.md").write_text("index\n")
            Path(cwd, "out", "plans", "037-other.md").write_text("planted\n")
        env.on_drive = step
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:review-plan 036")
        self.assertEqual(Path(env.root, "plans", "036-x.md").read_text(), "stamped\n")
        self.assertEqual(Path(env.root, "plans", "README.md").read_text(), "index\n")
        self.assertFalse(Path(env.root, "plans", "037-other.md").exists())
        self.assertEqual((env.excluded, env.links), ([], []))
        self.assertEqual(env.places[0][1], ["plans"])

    def test_isolated_executing_fetches_the_branch_from_the_step(self):
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:executing")],
                      replies=[block("execute-plan", "execute", "APPROVE", "plan:036 branch:advisor/036-x")])
        self.tick(env)
        self.assertEqual(env.fetched, [(env.places[0][0], "advisor/036-x")])
        self.assertIn("factory:state:pr-open", env.labels(9))

    def test_ignored_plans_are_linked_into_plan_steps_only(self):
        self.enterContext(mock.patch.dict(os.environ, {"FACTORY_MERGE_TOKEN": ""}))
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:reviewing")], mode="shadow", step_runner=())
        Path(env.root, "plans").mkdir()
        self.tick(env)
        self.assertEqual(env.excluded, [(env.git_dir, ["/plans"])])
        self.assertEqual(env.links, [(os.path.join(env.root, "plans"), os.path.join(env.work, "plans"))])
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")], mode="shadow", step_runner=())
        Path(env.root, "plans").mkdir()
        self.tick(env)
        self.assertEqual((env.excluded, env.links), ([], []))

    def test_plan_steps_without_a_runner_use_the_worktree(self):
        self.enterContext(mock.patch.dict(os.environ, {"FACTORY_MERGE_TOKEN": ""}))
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:executing")], mode="shadow", step_runner=(),
                      replies=[block("execute-plan", "execute", "APPROVE", "plan:036 branch:advisor/036-x")])
        self.tick(env)
        self.assertEqual((env.fetched, env.places), ([], []))
        self.assertIn(("git", "push", "-q", "origin", "refs/heads/advisor/036-x:refs/heads/advisor/036-x"), env.calls)
        self.assertEqual(env.item(9)["state"], "pr-open")
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:reconciling")], mode="shadow", step_runner=(),
                      replies=[block("reconcile-plans", "-", "RECONCILED", "plan:036", vetting="n/a")])
        Path(env.root, "plans").mkdir()
        Path(env.root, "plans", "README.md").write_text("| 036 | x | P1 | S | - | TODO | - |\n")
        Path(env.work, "plans").mkdir(parents=True)
        Path(env.work, "plans", "README.md").write_text("| 036 | x | P1 | S | - | DONE merged `abc1234` | - |\n")
        self.tick(env)
        self.assertEqual(env.item(9)["state"], "accepting")

    def test_plan_branch_must_be_this_plans_advisor_branch(self):
        for artifacts in ("plan:036 branch:main", "plan:036 branch:advisor/037-x", "plan:036 branch:advisor/036-x branch:advisor/036-y"):
            with self.subTest(artifacts=artifacts):
                env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:executing")],
                              replies=[block("execute-plan", "execute", "APPROVE", artifacts)])
                self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
                self.assertFalse(any(c[:2] == ("git", "push") for c in env.calls))

    def test_review_plan_revise_retries(self):
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:reviewing")],
                      replies=[block("review-plan", "-", "REVISE", "plan:036", vetting="n/a")])
        self.tick(env)
        self.assertIn("factory:runs:1", env.labels(9))
        self.assertIn("factory:state:reviewing", env.labels(9))

    def test_reconcile_decision_escalates_only_for_this_plan(self):
        for status, expected in (("DONE (2026-11-20, merged)", "factory:state:accepting"),
                                 ("BLOCKED (2026-11-20)", "factory:needs-human")):
            with self.subTest(status=status):
                env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:reconciling")],
                              replies=[block("reconcile-plans", "-", "RECONCILED", "plan:037", escalate="needs-decision", vetting="n/a")])

                Path(env.root, "plans").mkdir()

                def write(cwd, status=status):
                    Path(cwd, "out", "plans").mkdir(parents=True)
                    Path(cwd, "out", "plans", "README.md").write_text(f"| 036 | x | P2 | M | 035 | {status} | — |\n")
                env.on_drive = write
                self.tick(env)
                self.assertIn(expected, env.labels(9))

    # -- prove items --------------------------------------------------------
    def test_prove_items_and_proving_states_are_refused(self):
        for labels in (("factory:prove",), ("factory:issue", "factory:state:proving")):
            with self.subTest(labels=labels):
                env = FakeEnv([issue(5, *labels)])
                self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
                self.assertEqual(env.prompts, [])

    def test_prove_delivery_is_restricted_to_verification_paths(self):
        for path in ("verification/tokens", ".claude/skills/verify-tokens", ".codex/skills/verify-x",
                     "pkg/verify_tokens_fuzz_test.go", "verify_a_fuzz_test.go"):
            self.assertTrue(factory.DELIVERABLE.match(path), path)
        for path in ("src/evil.go", "pkg/verify_tokens_test.go", ".claude/settings.json", "averification/x"):
            self.assertFalse(factory.DELIVERABLE.match(path), path)
        env = FakeEnv([issue(5, "factory:prove", "factory:state:proving")])
        self.addCleanup(env.tmp.cleanup)
        tick = factory.Tick(env)
        tick.setup(need_workspace=True)
        tick.work = env.work
        item = factory.Item(env.issues[5])
        with self.assertRaises(factory.Stop):
            tick.after(item, "proving", factory.rb.parse_block(
                block("verify-formal", "create", "HOLDS", "path:src/evil.go", kind="concurrency").split("\n")[3:13]))
        tick.after(item, "proving", factory.rb.parse_block(
            block("verify-formal", "create", "HOLDS", "path:verification/tokens", kind="concurrency").split("\n")[3:13]))
        self.assertEqual(len(env.created_prs), 1)
        self.assertIn(("git", "switch", "-q", "-C", "factory/prove-5"), env.calls)
        tick.isolated, env.calls = True, []  # under a runner the delivered files are in the step's own clone
        with self.assertRaises(factory.Stop) as stop:
            tick.after(item, "proving", factory.rb.parse_block(
                block("verify-formal", "create", "HOLDS", "path:verification/tokens", kind="concurrency").split("\n")[3:13]))
        self.assertEqual(stop.exception.reason, "not-run")
        self.assertEqual((len(env.created_prs), [c for c in env.calls if c[0] == "git"]), (1, []))

    def test_triage_never_proves(self):
        item = factory.Item(issue(3, "factory:issue", "factory:kind:concurrency", "severity:high"))
        self.assertFalse(factory.triage(item)[0])
        env = FakeEnv([issue(3, "factory:issue", "factory:kind:ordering", "severity:critical")],
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:resolve-issue 3")

    # -- records, admission and accounts (plan 044) ------------------------
    def test_admission_needs_a_maintainers_label(self):
        reply = block("resolve-issue", "fix", "STOPPED", escalate="not-run")
        def add(actor, label="factory:issue", at=994_600, label_id=None):
            return added(actor, label, at, label_id)
        cases = {  # events, labels, the label that stays (None: the label is removed)
            "another account": ([add("mallory")], (), None),
            "removed by a maintainer, re-added by the steps": ([add("octo"), unlabelled("octo", 994_700, "factory:issue"),
                                                               add("factory-step", at=994_800)], (), None),
            "added by a maintainer, then by the steps": ([add("octo"), add("factory-step", at=994_800)], (), None),
            "a plan label someone else added": ([add("octo", "factory:plan"), add("mallory", "factory:plan:036")],
                                                ("factory:plan", "factory:plan:036"), None),
            "added before the workspace pinned the label": ([add("octo", at=990_000)], (), None),
            "latest event a removal": ([add("octo"), unlabelled("octo", 994_700, "factory:issue")], (), "factory:issue"),
            "another label's addition, renamed into its name": ([add("octo", label_id="id-bug")], (), "factory:issue"),
            "no event": ([], (), "factory:issue"),
        }
        for name, (events, labels, kept) in cases.items():
            with self.subTest(case=name):
                env = FakeEnv([issue(4, *(labels or ("factory:issue",)))], replies=[reply])
                env.events[4] = events
                out = self.tick(env)
                self.assertEqual(self.last_block(out)["verdict"], "IDLE", out)
                self.assertEqual((env.prompts, env.item(4)), ([], None))
                self.assertIn("issue 4: not admitted", out)
                if kept:
                    self.assertIn(kept, env.labels(4))
                else:
                    self.assertFalse(env.labels(4) & {"factory:issue", "factory:plan:036"})
        env = FakeEnv([issue(4, "factory:issue")], replies=[reply])
        env.events[4] = [add("Octo")]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual((env.item(4) or {}).get("state"), "resolving")
        env = FakeEnv([issue(4, "factory:plan:036")], replies=[reply])  # recorded in its first state, kind label gone
        env.set_item(4, "plan", "todo", plan="036")
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(((env.item(4) or {}).get("escalated"), env.comments), (None, {}))
        self.assertFalse(any(c[:3] == ("forge", "issue", "events") for c in env.calls))

    def test_labels_on_an_unrecorded_issue_are_not_its_state(self):
        labels = ("factory:issue", "factory:state:accepting", "factory:pr:30", "factory:h:" + "c" * 40,
                  "factory:runs:1", "factory:merged-by-factory", "factory:merging")
        env = FakeEnv([issue(4, *labels)], seed=False, prs={"30": pr(merged=True, state="merged")},
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 4")
        entry = env.item(4) or {}
        self.assertEqual((entry.get("state"), entry.get("runs"), entry.get("flags"), entry.get("day")),
                         ("resolving", 1, set(), "2026-11-26"))
        self.assertNotIn("factory:state:accepting", env.labels(4))

    def test_the_record_is_the_items_state(self):
        bad = block("review", "issue", "APPROVE", "issue:7")
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", "factory:runs:1")], replies=[bad])
        env.issues[7]["labels"].remove("factory:runs:1")
        self.assertEqual(self.outcome(env), ("ESCALATED", "cap-reached"))
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31")],
                      prs={"31": pr(merged=True, state="merged")}, replies=[bad])
        env.issues[7]["labels"] = ["factory:issue", "factory:state:resolving"]
        self.tick(env)
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:qa accept issue 7")
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", "factory:claimed")])
        env.issues[7]["labels"].remove("factory:claimed")
        self.assertEqual(self.outcome(env), ("ESCALATED", "not-run"))
        self.assertEqual(env.prompts, [])
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")], replies=[bad])
        env.issues[7]["labels"].remove("factory:issue")
        self.tick(env)
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 7")
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", "factory:needs-human")])
        env.issues[7]["labels"].remove("factory:issue")
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertFalse(any(c[:3] == ("forge", "issue", "view") for c in env.calls))

    def test_only_a_maintainer_clears_an_escalation(self):
        at = escalated(996_400)  # the seeded escalation, and the engine's addition of the label then
        for name, events, runs in (("another account", [at, unlabelled("mallory", 1_000_060)], False),
                                   ("the steps' account", [at, unlabelled("factory-step", 1_000_060)], False),
                                   ("before the escalation", [escalated(990_000), unlabelled("octo", 992_800)], False),
                                   ("before the label's latest addition", [at, unlabelled("octo", 1_000_060),
                                                                         escalated(1_000_100)], False),
                                   ("no addition listed", [unlabelled("octo", 1_000_060)], False),
                                   ("nobody", [at], False),
                                   ("a maintainer's addition", [at, dict(unlabelled("octo", 1_000_060), event="labeled")], False),
                                   ("another label", [at, unlabelled("octo", 1_000_060, "factory:waiting")], False),
                                   ("another label renamed into its name", [at, unlabelled("octo", 1_000_060, label_id="id-bug")], False),
                                   ("an undated removal", [at, dict(unlabelled("octo", 1_000_060), created_at="soon")], False),
                                   ("a maintainer afterwards", [at, unlabelled("mallory", 1_000_060), unlabelled("octo", 1_000_060)], True)):
            with self.subTest(case=name):
                env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", "factory:needs-human")],
                              replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
                env.issues[7]["labels"].remove("factory:needs-human")
                env.events[7] = events
                self.tick(env)
                self.assertEqual(bool(env.prompts), runs)
                self.assertEqual((env.item(7) or {}).get("escalated") is None, runs)
                self.assertEqual("factory:needs-human" in env.labels(7), not runs)
        # factory:needs-human pinned again after a rename: a maintainer's removal of the label renamed into its
        # name, dated after the escalation but before that pin, does not count
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")],
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
        env.set_item(7, "issue", "resolving", escalated=996_400)
        env.label_ids["factory:needs-human"] = "id-bug"
        env.label_lines.append(factory.label_line("factory:needs-human", "id-bug", 999_000))
        env.events[7] = [added("octo", "bug", 990_000, "id-bug"), unlabelled("octo", 998_000, "bug", "id-bug")]
        self.tick(env)
        self.assertEqual((env.prompts, (env.item(7) or {}).get("escalated")), ([], 996_400))
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", "factory:needs-human")])
        env.events[7] = [at, unlabelled("octo", 1_000_060)]
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertFalse(any(c[:3] == ("forge", "issue", "events") for c in env.calls))

    def test_an_unreadable_timeline_holds_only_that_issue(self):
        reply = block("resolve-issue", "fix", "STOPPED", escalate="not-run")
        env = FakeEnv([issue(4, "factory:issue"), issue(5, "factory:issue")], replies=[reply])
        env.events[4] = factory.Stop("stop-condition", "forge.py issue events exited 1", 1)
        out = self.tick(env)
        self.assertEqual(self.last_block(out)["verdict"], "STEPPED", out)
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 5")
        self.assertIn("issue 4: its label events could not be read", out)
        self.assertEqual((env.item(4), "factory:issue" in env.labels(4)), (None, True))
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", "factory:needs-human"), issue(5, "factory:issue")],
                      replies=[reply])
        env.issues[7]["labels"].remove("factory:needs-human")
        env.events[7] = factory.Stop("stop-condition", "forge.py issue events exited 1", 1)
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 5")
        self.assertIsNotNone((env.item(7) or {}).get("escalated"))
        env = FakeEnv([issue(4, "factory:issue")])
        env.events[4] = factory.Stop("auth", "the forge refused the credentials", 3)
        self.assertEqual(self.outcome(env), ("STOPPED", "auth"))
        env = FakeEnv([issue(4, "factory:issue", "factory:plan:036"), issue(5, "factory:issue")], replies=[reply])
        env.events[4] = factory.Stop("stop-condition", "forge.py issue events exited 6", 6)
        out = self.tick(env)
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 5")
        self.assertIn("issue 4: not admitted: it has more label events than the factory reads", out)
        self.assertEqual((env.item(4), env.labels(4) & {"factory:issue", "factory:plan:036"}), (None, set()))
        env = FakeEnv([issue(5, "factory:issue")], replies=[reply])
        env.set_item(7, "issue", "resolving")  # recorded, its kind label gone, so the engine views it
        env.view_errors[7] = factory.Stop("stop-condition", "forge.py issue view exited 1", 1)
        out = self.tick(env)
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 5")
        self.assertIn("issue 7: it could not be read; it waits", out)
        env = FakeEnv([issue(5, "factory:issue")])
        env.set_item(7, "issue", "resolving")
        env.view_errors[7] = factory.Stop("auth", "the forge refused the credentials", 3)
        self.assertEqual(self.outcome(env), ("STOPPED", "auth"))
        for flags in (("claimed",), ("claimed", "merging")):
            with self.subTest(flags=flags):  # in the middle of a step: escalated by number, never resumed
                env = FakeEnv([issue(5, "factory:issue"), issue(7)], replies=[reply],
                              prs={"31": pr(merged=True, state="merged", sha="b" * 40)})
                env.set_item(7, "issue", "pr-open", flags=set(flags))
                env.head_log[7] = ("31", HEAD[len("factory:h:"):])
                env.intents = {(7, "31", HEAD[len("factory:h:"):])}
                env.view_errors[7] = factory.Stop("stop-condition", "forge.py issue view exited 1", 1)
                out = self.tick(env)
                self.assertEqual(self.last_block(out)["verdict"], "STEPPED", out)
                self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 5")
                entry = env.item(7) or {}
                self.assertEqual((entry.get("escalated"), entry.get("flags")), (int(env.clock), set(flags) - {"claimed"}))
                self.assertEqual(len(env.comments.get(7, [])), 1)
                self.assertIn("could not show this issue", self.out)
                self.assertFalse([c for c in env.calls if c[1:3] in (("pr", "merge"), ("pr", "view"))])
                self.assertEqual(env.intents, {(7, "31", HEAD[len("factory:h:"):])})
        env = FakeEnv([issue(5, "factory:issue"), issue(7)], replies=[reply])
        env.set_item(7, "issue", "pr-open", flags={"claimed", "merging"})
        env.view_errors[7] = factory.Stop("stop-condition", "forge.py issue view exited 1", 1)
        env.comment_errors[7] = factory.Stop("stop-condition", "forge.py issue comment exited 1", 1)
        out = self.tick(env)
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 5")
        self.assertEqual((env.item(7) or {}).get("escalated"), int(env.clock))
        self.assertIn("recorded as escalated, the forge refused the comment", out)
        env = FakeEnv([issue(5, "factory:issue"), issue(7)], replies=[reply])
        env.set_item(7, "issue", "pr-open", flags={"claimed"})
        env.view_errors[7] = factory.Stop("stop-condition", "forge.py issue view exited 1", 1)
        env.comment_errors[7] = factory.Stop("auth", "the forge refused the credentials", 3)
        self.assertEqual(self.outcome(env), ("STOPPED", "auth"))

    def test_factory_labels_are_pinned_to_their_forge_ids(self):
        reply = block("resolve-issue", "fix", "STOPPED", escalate="not-run")
        env = FakeEnv([issue(4, "factory:issue")], replies=[reply])
        env.label_lines = []  # a workspace that has not listed the labels yet
        out = self.tick(env)
        self.assertEqual(env.label_pins(None).get("factory:issue"), ("id-factory-issue", int(env.clock)))
        self.assertEqual(env.label_pins(None).get("factory:needs-human"), ("id-factory-needs-human", int(env.clock)))
        self.assertIn("factory:issue was added before the workspace first saw the label", out)
        self.assertEqual((env.prompts, "factory:issue" in env.labels(4)), ([], False))
        env.issues[4]["labels"].append("factory:issue")
        env.events[4] = [added("octo", "factory:issue", env.clock + 60)]
        env.clock += 300
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        env = FakeEnv([issue(4, "factory:issue")], replies=[reply])
        env.label_ids["factory:issue"] = "id-new"  # recreated, or another label renamed into its name
        env.events[4] = [added("octo", "factory:issue", env.clock - 5400, "id-new")]
        out = self.tick(env)
        self.assertIn("the factory label factory:issue was renamed, recreated or deleted; its earlier events no longer count", out)
        self.assertEqual(env.label_pins(None).get("factory:issue"), ("id-new", int(env.clock)))
        self.assertEqual(env.prompts, [])
        self.assertIn("factory:issue was added before the workspace first saw the label", out)
        env = FakeEnv([issue(4, "factory:issue")], replies=[reply])
        env.label_ids["factory:issue"] = ""
        env.label_lines = [l for l in env.label_lines if not l.startswith("factory:issue ")]
        self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
        self.assertEqual(env.prompts, [])
        env = FakeEnv([issue(4, "factory:issue")], replies=[reply])
        env.repo_labels = ["zz", "factory:plan", "factory:prove", "factory:needs-human"]  # factory:issue renamed to zz
        env.label_ids["zz"] = "id-factory-issue"
        out = self.tick(env)
        self.assertIn("the factory label factory:issue was renamed, recreated or deleted", out)
        self.assertEqual(env.label_pins(None).get("factory:issue", ("x",))[0], "-")
        self.assertEqual(env.prompts, [])
        env = FakeEnv([], replies=[reply])
        env.repo_labels = ["factory:issue", "factory:prove", "factory:needs-human"]  # factory:plan deleted
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.label_pins(None)["factory:plan"][0], "-")
        env.repo_labels.append("factory:plan")
        env.label_ids["factory:plan"] = "id-new"
        out = self.tick(env)
        self.assertEqual(self.last_block(out)["verdict"], "IDLE", out)
        self.assertNotIn("renamed, recreated or deleted", out)
        self.assertEqual(env.label_pins(None)["factory:plan"], ("id-new", int(env.clock)))
        env = FakeEnv([issue(4, "factory:issue")], replies=[reply])
        env.repo_labels = [f"l{i}" for i in range(factory.LIST_LIMIT)]
        before = list(env.label_lines)
        out = self.tick(env)
        self.assertEqual(self.last_block(out)["verdict"], "STEPPED", out)
        self.assertIn("the factory's label pins were not checked", out)
        self.assertEqual(env.label_lines, before)
        try:
            pins = factory.parse_labels(["factory:issue id-1 5", "factory:issue id-2 6", "factory:issue id-3", "bug id-4 7",
                                         "factory:plan:36 id-5 8", "factory:prove id 6 9", "factory:prove id-6 x",
                                         "factory:plan - 10", "factory:needs-human LA_k+w/D= 12",
                                         "factory:needs-human id:7 13"])
        except (ValueError, IndexError) as exc:
            self.fail(f"a malformed line broke the parser: {exc!r}")
        self.assertEqual(pins, {"factory:issue": ("id-2", 6), "factory:plan": ("-", 10), "factory:needs-human": ("LA_k+w/D=", 12)})

    def test_a_released_item_in_its_first_state_is_admitted_again(self):
        env = FakeEnv([issue(4, "factory:issue", "factory:plan")],
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
        self.assertEqual(self.outcome(env), ("ESCALATED", "stop-condition"))
        env.issues[4]["labels"] = [l for l in env.issues[4]["labels"] if l not in ("factory:plan", "factory:needs-human")]
        env.events[4] = [added("octo", "factory:issue", env.clock - 5400), escalated(env.clock),
                         unlabelled("octo", env.clock + 60)]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 4")

    def test_steps_have_their_own_forge_account(self):
        for login in ("", "Factory-Bot"):
            with self.subTest(login=login), mock.patch.dict(os.environ, {"FACTORY_STEP_LOGIN": login}):
                env = FakeEnv([issue(7, "factory:issue")])
                self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
                self.assertEqual(env.prompts, [])
        for maintainers in ("@octo @factory-step", "@factory-bot"):
            with self.subTest(maintainers=maintainers):
                env = FakeEnv([issue(7, "factory:issue")], policy=POLICY.format(mode="live", per_day=5).replace(
                    "- maintainers: @octo\n", f"- maintainers: {maintainers}\n"))
                self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
                self.assertEqual(env.prompts, [])
        env = FakeEnv([issue(7, "factory:issue")], prs={"31": pr(author="factory-bot")},
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31")])
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertNotIn("factory:pr:31", env.labels(7))

    def test_docs_only_acceptance_takes_the_recorded_pull_request_and_merge(self):
        env = self.docs_env()
        env.head_log[7] = ("31", SHA)
        env.issues[7]["labels"] = [l if l != "factory:pr:31" else "factory:pr:30" for l in env.issues[7]["labels"]]
        env.prs["30"] = pr(merged=True, state="merged", merge_commit="9" * 40)
        env.merge_log = [(MERGE, 7, "merge")]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.prompts[0][0], f"/coding:qa main {PARENT} --at {MERGE}")
        self.assertEqual(env.accepted_log, {MERGE})
        env = self.docs_env()
        env.merge_log = [("b" * 40, 7, "merge")]
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.accepted_log, set())
        self.assertIn("another merge than the one the workspace recorded", self.out)
        env = self.docs_env("RED", labels=("factory:merged-by-factory",), commits=["c"])
        env.merge_log = [(MERGE, 7, "merge")]
        self.outcome(env)
        self.assertEqual(env.rejected_log, [("7", MERGE)])
        env.issues[7]["labels"] = [l for l in env.issues[7]["labels"] if l not in ("factory:needs-human", "factory:pr:31")]
        env.issues[7]["labels"].append("factory:pr:30")
        env.events[7] = [escalated(env.clock), unlabelled("factory-step", env.clock + 60)]
        env.replies = [block("qa", "main", "GREEN", "sha:" + MERGE, vetting="n/a") + f"QA-VERDICT: main GREEN {MERGE}\n"]
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual((len(env.prompts), env.accepted_log), (1, set()))
        self.assertIn("factory:needs-human", env.labels(7))

    # -- budget, labels and lists ------------------------------------------
    def test_day_budget(self):
        env = FakeEnv([issue(2, "factory:issue")], per_day=1)
        env.set_item(1, "issue", "done", day="2026-11-26")
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.prompts, [])
        env = FakeEnv([issue(1, "factory:day:2026-11-26", "factory:state:done"), issue(2, "factory:issue")], per_day=1,
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 2")

    def test_day_budget_counts_the_workspaces_own_starts(self):
        env = FakeEnv([issue(1, "factory:issue"), issue(2, "factory:issue")], per_day=1,
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:1 pr:31", vetting="unvetted")])
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual((env.item(1) or {}).get("day"), "2026-11-26")
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(len(env.prompts), 1)

    def test_conflicting_labels_escalate_without_echoing_them(self):
        for labels, step in ((("factory:issue", "factory:plan"), "queued"), (("factory:plan", "factory:state:evil`text"), "todo")):
            with self.subTest(labels=labels):
                env = FakeEnv([issue(4, *labels)])
                self.assertEqual(self.outcome(env), ("ESCALATED", "stop-condition"))
                self.assertNotIn("evil", env.comments[4][0])
                self.assertIn(f"at step `{step}`", self.out)
                self.assertIsNotNone((env.item(4) or {}).get("escalated"))
                self.assertEqual(env.prompts, [])

    def test_items_are_filtered_by_label_client_side(self):
        env = FakeEnv([], leak=[issue(6, "bug")])
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.comments, {})
        self.assertEqual((env.prompts, env.item(6)), ([], None))
        env = FakeEnv([issue(6, "bug")], leak=[issue(6, "bug")])  # escalated, then its kind label was removed
        env.set_item(6, "issue", "resolving", escalated=int(env.clock) - 3600)
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertFalse(any(c[:3] == ("forge", "issue", "events") for c in env.calls))
        env = FakeEnv([issue(7, "factory:issue")])  # the adapter exits 1 when Gitea or Forgejo ignores the filter
        forge = env.forge

        def ignored(*args, **kw):
            if args[:2] == ("issue", "list"):
                raise factory.Stop("stop-condition", "forge.py issue list exited 1", 1)
            return forge(*args, **kw)
        env.forge = ignored
        self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
        self.assertEqual((env.prompts, env.item(7)), ([], None))

    def test_full_list_stops(self):
        env = FakeEnv([issue(n, "factory:issue") for n in range(1, factory.LIST_LIMIT + 1)])
        self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
        self.assertEqual(env.prompts, [])

    def test_closed_item_in_a_working_state_escalates(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", state="closed")])
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.prompts, [])
        self.assertFalse(any(c[:3] == ("forge", "issue", "view") for c in env.calls))  # listed with --state all
        env = FakeEnv([dict(pr_open(), state="closed")], prs={"31": pr()})
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.merges, [])
        self.assertIn("its issue is closed", self.out)

    def test_closed_new_items_do_not_start(self):
        env = FakeEnv([issue(2, "factory:issue", state="closed")])
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.prompts, [])

    def test_status_shows_the_labels(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", "factory:claimed", "factory:needs-human")])
        self.addCleanup(env.tmp.cleanup)
        self.assertIn("- issue 7: issue, resolving, claimed, needs-human\n", factory.cmd_status(env))

    def test_output_blocks_parse_and_match_row(self):
        contract = (factory.SHARED / "result-contract.md").read_text()
        self.assertEqual(factory.rb.vetting_na_modes(factory.rb.skills_table(contract)["factory"][7]), {"*"})
        env = FakeEnv([issue(1, "factory:issue")], policy="# none\n")
        factory.rb.check_report(self.tick(env), "factory", "tick", contract)
        factory.rb.check_report(factory.cmd_status(env), "factory", "status", contract)
        env = FakeEnv([issue(3, "factory:issue", "factory:kind:ordering")])
        self.addCleanup(env.tmp.cleanup)
        factory.rb.check_report(factory.cmd_triage(env, 3), "factory", "triage", contract)


class RuntimeTest(unittest.TestCase):
    """Plan 040: the isolated runner seam and the runtime subcommands."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FACTORY_MERGE_TOKEN": "merge-secret", "FACTORY_STEP_ISOLATED": "1",
                                               "FACTORY_DEPLOY_RUNNER": "deploy-runner", "FACTORY_STEP_LOGIN": "factory-step"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def outcome(self, env):
        self.addCleanup(env.tmp.cleanup)
        out = factory.cmd_tick(env)
        b = factory.rb.parse_block(out.rsplit("```result\n", 1)[1].split("\n```")[0].split("\n"))
        return b["verdict"], b["escalate"]

    def run_main(self, env, *argv):
        self.addCleanup(env.tmp.cleanup)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(factory.signal, "signal"):
            code = factory.main(list(argv), env=env)
        return code, out.getvalue()

    def test_workspace_needs_a_git_identity(self):
        for identity in (("", "f@example.invalid"), ("Factory", "")):
            with self.subTest(identity=identity):
                env = FakeEnv([issue(7, "factory:issue")], identity=identity)
                self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
                self.assertEqual(env.prompts, [])

    def test_live_mode_needs_a_runner_that_runs_as_another_user(self):
        for kwargs in ({"step_runner": ()}, {"probe_uid": 1000}, {"probe_uid": None}, {"probe_uid": 0}):
            with self.subTest(**kwargs):
                env = FakeEnv([issue(7, "factory:issue")], **kwargs)
                self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
                self.assertEqual(env.prompts, [])
                self.assertNotIn("factory:claimed", env.labels(7))
        env = FakeEnv([issue(7, "factory:issue")], replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31")],
                      prs={"31": pr()})
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn(("probe",), env.calls)
        env = FakeEnv([issue(7, "factory:issue")], mode="shadow", probe_uid=1000)
        self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
        self.assertIn(("probe",), env.calls)
        self.assertEqual(env.prompts, [])
        with mock.patch.dict(os.environ, {"FACTORY_MERGE_TOKEN": ""}):
            env = FakeEnv([issue(7, "factory:issue")], mode="shadow", probe_uid=1000)
            self.outcome(env)
        self.assertNotIn(("probe",), env.calls)
        self.assertEqual(env.prompts[0][0] if env.prompts else None, "/coding:resolve-issue 7")

    def test_busy_runner_unit_stops_the_tick_in_shadow_mode(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")], mode="shadow")
        env.on_drive = lambda cwd: (_ for _ in ()).throw(factory.RunnerBusy("not-run", "systemd-run refused its name"))
        self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
        labels = env.labels(7)
        self.assertNotIn("factory:needs-human", labels)
        self.assertNotIn("factory:claimed", labels)
        self.assertFalse(any(l.startswith("factory:runs:") for l in labels), labels)
        self.assertIn(env.places[0][0], env.removed)
        self.assertEqual(env.exchange_removals, [(env.places[0][0], ["step-runner"])])

    def test_no_step_prompt_deploys(self):
        for (kind, state) in [(k, s) for k, states in factory.STATES.items() for s in states]:
            item = factory.Item({"number": 3, "state": "open",
                                 "labels": [f"factory:{kind}", f"factory:state:{state}", "factory:plan:036", "factory:pr:31"]})
            try:
                _skill, _mode, prompt = factory.step_for(item, "main")
            except KeyError:
                continue
            self.assertNotIn("deploy", prompt)
        self.assertEqual(factory.DEPLOY_PROMPT, "/coding:qa gate deploy")

    def test_tick_exit_status(self):
        code, out = self.run_main(FakeEnv([issue(7, "factory:issue")], workspace=""), "tick")
        self.assertEqual(code, 1)
        self.assertIn("verdict: STOPPED", out)
        code, _ = self.run_main(FakeEnv([], policy="# none\n"), "tick")
        self.assertEqual(code, 0)
        code, out = self.run_main(FakeEnv([], fork=True), "status")
        self.assertEqual(code, 1)
        self.assertIn("verdict: STOPPED", out)
        code, _ = self.run_main(FakeEnv([]), "status")
        self.assertEqual(code, 0)
        self.assertEqual(factory.exit_for("a report without a block"), 1)

    def test_lock_miss_exits_75(self):
        for argv in (("tick",), ("routine", "qa-main"), ("cleanup",)):
            with self.subTest(argv=argv):
                env = FakeEnv([issue(7, "factory:issue")])
                env.busy = True
                code, out = self.run_main(env, *argv)
                self.assertEqual(code, 75, out)
                self.assertEqual(env.prompts, [])

    def test_origin_url_with_credentials_is_refused(self):
        env = FakeEnv([issue(7, "factory:issue")], remote="https://x-access-token:secret@github.com/acme/w.git",
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31")], prs={"31": pr()})
        self.assertEqual(self.outcome(env), ("ESCALATED", "stop-condition"))
        self.assertEqual(env.prompts, [])
        self.assertNotIn("secret", "".join(env.comments[7]))
        env = FakeEnv([issue(7, "factory:issue")], replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31")],
                      prs={"31": pr()})
        env.on_drive = lambda cwd: self.assertEqual(Path(cwd, "in", "remote").read_text(), "https://github.com/acme/w.git\n")
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))

    def test_the_recorded_head_decides_what_merges(self):
        env = FakeEnv([pr_open()], prs={"31": pr()})
        env.head_log[7] = ("31", "b" * 40)
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.merges, [])
        self.assertNotIn("factory:needs-human", env.labels(7))
        env = FakeEnv([pr_open()], prs={"31": pr(), "30": pr()})
        env.issues[7]["labels"] = [l for l in env.issues[7]["labels"] if not l.startswith(("factory:pr:", "factory:h:"))]
        env.issues[7]["labels"] += ["factory:pr:30", "factory:h:" + "c" * 40]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual([m[0][2] for m in env.merges], ["31"])
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")],
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31")], prs={"31": pr()})
        self.outcome(env)
        self.assertEqual(env.head_log.get(7), ("31", SHA))

    def test_installed_plugin_must_be_the_pinned_version(self):
        with mock.patch.dict(os.environ, {"FACTORY_PLUGIN_VERSION": "0.0.1"}):
            env = FakeEnv([issue(7, "factory:issue")])
            self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
            self.assertEqual(env.prompts, [])
        with mock.patch.dict(os.environ, {"FACTORY_PLUGIN_VERSION": factory.Env().plugin_version()}):
            env = FakeEnv([issue(7, "factory:issue")], replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31")],
                          prs={"31": pr()})
            self.assertEqual(self.outcome(env), ("STEPPED", "none"))

    def test_routines_run_through_the_runner(self):
        env = FakeEnv([], replies=[block("qa", "main", "GREEN", "sha:" + SHA, vetting="n/a") + "QA-VERDICT: main GREEN " + SHA + "\n"])
        code, out = self.run_main(env, "routine", "qa-main")
        self.assertEqual((code, out.strip()), (0, "routine qa-main: GREEN (cost 0.5 USD)"))
        self.assertEqual(env.prompts[0][0], "/coding:qa main")
        self.assertEqual(env.places[0][1], [])
        self.assertIn(("probe", "step-runner"), env.calls)
        self.assertEqual(env.exchange_removals, [(env.places[0][0], ["step-runner"])])
        env = FakeEnv([], replies=[block("improve", "audit", "PLANS-WRITTEN", "plan:040", vetting="vetted")])
        Path(env.root, "plans").mkdir()

        def write(cwd):
            Path(cwd, "out", "plans").mkdir()
            Path(cwd, "out", "plans", "040-x.md").write_text("new plan\n")
        env.on_drive = write
        Path(env.root, "plans", "039-old.md").write_text("kept\n")

        def write_both(cwd):
            write(cwd)
            Path(cwd, "out", "plans", "039-old.md").write_text("overwritten\n")
        env.on_drive = write_both
        code, out = self.run_main(env, "routine", "improve")
        self.assertEqual(code, 0, out)
        self.assertIn("- copied plans/040-x.md", out)
        self.assertEqual(Path(env.root, "plans", "040-x.md").read_text(), "new plan\n")
        self.assertEqual(Path(env.root, "plans", "039-old.md").read_text(), "kept\n")
        env = FakeEnv([], policy="# none\n")
        code, out = self.run_main(env, "routine", "qa-main")
        self.assertEqual((code, out.strip(), env.prompts), (0, "routine qa-main: the factory is disabled in this repository", []))
        code, out = self.run_main(FakeEnv([], step_runner=()), "routine", "qa-main")
        self.assertEqual(code, 1)
        self.assertIn("not-run", out)
        for uid in (1000, 0, None):
            env = FakeEnv([], probe_uid=uid, replies=[block("qa", "main", "GREEN", "sha:" + SHA, vetting="n/a")])
            code, out = self.run_main(env, "routine", "qa-main")
            self.assertEqual((code, env.prompts), (1, []), out)
        env = FakeEnv([], tracked=("plans",), replies=[block("improve", "audit", "PLANS-WRITTEN", "plan:040", vetting="vetted")])
        Path(env.root, "plans").mkdir()
        env.on_drive = write
        code, out = self.run_main(env, "routine", "improve")
        self.assertEqual((code, env.places[0][1]), (0, []), out)
        self.assertFalse(Path(env.root, "plans", "040-x.md").exists())
        code, out = self.run_main(FakeEnv([], replies=["no block"]), "routine", "qa-main")
        self.assertEqual((code, out.strip()), (1, "routine qa-main: no valid result block"))
        stopped = block("qa", "main", "STOPPED", "-", escalate="stop-condition", vetting="n/a") + "QA-VERDICT: main STOPPED -\n"
        code, out = self.run_main(FakeEnv([], replies=[stopped]), "routine", "qa-main")
        self.assertEqual((code, out.strip()), (1, "routine qa-main: STOPPED (cost 0.5 USD)"))

    def deploy_env(self, levels=("merge+staging",) * 3, deployed="f" * 40, reply_sha=SHA):
        env = FakeEnv([issue(1, "factory:state:done", state="closed")],
                      replies=[block("qa", "gate", "DEPLOYED", "sha:" + reply_sha, vetting="n/a")
                               + "QA-VERDICT: gate DEPLOYED " + reply_sha + "\n"])
        env.deployed_sha = deployed
        env.merge_log = [(c * 40, 1, level) for c, level in zip("bcd", levels)]
        env.accepted_log = {c * 40 for c in "bcd"}
        return env

    def test_deploy_only_a_batch_the_factory_merged_at_merge_staging(self):
        env = self.deploy_env()
        remotes = []
        env.on_drive = lambda cwd: remotes.append((cwd, Path(cwd, "in", "remote").read_text().strip()))
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, out.strip()), (0, f"deploy: staging runs {SHA[:12]}"))
        self.assertEqual(env.prompts[0][0], "/coding:qa gate deploy")
        self.assertEqual(env.deployed_sha, SHA)
        self.assertIn(("git", "rev-list", "--first-parent", f"{'f' * 40}..origin/main"), env.calls)
        self.assertEqual(remotes, [(remotes[0][0], os.path.join(remotes[0][0], "in", "origin.bundle"))])
        self.assertFalse(any("refs/tags" in " ".join(c) for c in env.calls if c[:2] == ("git", "fetch")))
        self.assertEqual([c[-2:] for c in env.calls if "tag" in c[:8]], [(factory.DEPLOYED_TAG, "f" * 40)])
        self.assertIn(("probe", "deploy-runner"), env.calls)
        self.assertIsNone(env.deploy_log)
        self.assertEqual(env.exchange_removals, [(remotes[0][0], ["deploy-runner"])])
        env = self.deploy_env(levels=("merge+staging", "merge", "merge+staging"))
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, out.strip()), (0, f"deploy: held at {SHA[:12]} for 0 h: 1 of 3 commits were not merged by the factory at merge+staging"))
        self.assertEqual(env.prompts, [])
        env = self.deploy_env(deployed=None)
        code, out = self.run_main(env, "deploy")
        self.assertEqual(code, 1)
        self.assertIn("needs-decision", out)
        self.assertEqual(env.prompts, [])
        env = self.deploy_env(reply_sha="9" * 40)
        code, out = self.run_main(env, "deploy")
        self.assertEqual(code, 1)
        self.assertIn("main moved during the deploy", out)
        self.assertEqual(env.deployed_sha, "9" * 40)
        with mock.patch.dict(os.environ, {"FACTORY_DEPLOY_RUNNER": ""}):
            code, out = self.run_main(self.deploy_env(), "deploy")
        self.assertEqual(code, 1)
        self.assertIn("not-run", out)
        env = self.deploy_env()
        env.policy_text = POLICY.format(mode="shadow", per_day=5)
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, out.strip()), (0, "deploy: the factory is not live in this repository"))
        env = self.deploy_env()
        env.probe_uid = 1000
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.prompts), (1, []), out)

    def test_deploy_waits_for_acceptance_without_holding(self):
        env = self.deploy_env()
        env.set_item(1, "issue", "accepting")
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.prompts, env.deploy_log), (0, [], ("waiting", SHA, env.clock)), out)
        self.assertIn("issue 1 is still being accepted", out)
        env.clock += 3600
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.prompts, env.deploy_log), (0, [], ("waiting", SHA, env.clock - 3600)), out)
        env.clock += factory.HOLD_ALERT
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.prompts), (1, []), out)
        self.assertIn("issue 1 is still being accepted", out)
        env.set_item(1, "issue", "done")
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, out.strip()), (0, f"deploy: staging runs {SHA[:12]}"))
        env = self.deploy_env()
        env.accepted_log = {"b" * 40, "c" * 40}
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.prompts, env.deploy_log and env.deploy_log[0]), (0, [], "waiting"), out)
        self.assertIn("issue 1 is still being accepted", out)
        env = self.deploy_env()
        env.rejected_log.append(("1", "c" * 40))
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.prompts, env.deploy_log and env.deploy_log[0]), (0, [], "held"), out)
        self.assertIn("issue 1 failed its acceptance check", out)
        env = self.deploy_env()
        env.issues[1]["labels"] += ["factory:accept-failed", "factory:state:accepting"]
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, out.strip()), (0, f"deploy: staging runs {SHA[:12]}"))

    def test_deploy_alert_clock_runs_from_the_first_wait_at_a_head(self):
        env = self.deploy_env()
        env.set_item(1, "issue", "accepting")
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.deploy_log), (0, ("waiting", SHA, env.clock)), out)
        start = env.clock
        env.clock += 3600
        env.rejected_log.append(("1", "-"))
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.deploy_log), (0, ("held", SHA, start)), out)
        env.rejected_log.clear()
        env.clock += 3600
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.deploy_log), (0, ("held", SHA, start)), out)
        self.assertIn("issue 1 is still being accepted", out)
        env.clock = start + factory.HOLD_ALERT
        code, out = self.run_main(env, "deploy")
        self.assertEqual(code, 1, out)
        env = self.deploy_env()
        env.replies = [block("qa", "gate", "HOLD", "sha:" + SHA, vetting="n/a") + "QA-VERDICT: gate HOLD " + SHA + "\n"]
        env.on_drive = lambda cwd: setattr(env, "clock", env.clock + 7200)
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.deploy_log), (0, ("held", SHA, env.clock)), out)

    def test_deploy_backs_off_and_stops_after_a_failed_run(self):
        env = self.deploy_env()
        env.replies = [block("qa", "gate", "HOLD", "sha:" + SHA, vetting="n/a") + "QA-VERDICT: gate HOLD " + SHA + "\n"]
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.deploy_log), (0, ("held", SHA, env.clock)), out)
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, len(env.prompts)), (0, 1), out)
        env.clock += factory.HOLD_ALERT
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, len(env.prompts)), (1, 1), out)
        self.assertIn("held at", out)
        env = self.deploy_env()
        env.replies = []
        code, out = self.run_main(env, "deploy")
        self.assertEqual(code, 1)
        self.assertIn("half deployed", out)
        self.assertEqual(env.deploy_log and env.deploy_log[0], "failed")
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, len(env.prompts)), (1, 1))
        self.assertIn("needs-decision", out)

    def test_deploy_keeps_the_failed_state_when_the_runner_refuses(self):
        env = self.deploy_env()
        env.on_drive = lambda cwd: (_ for _ in ()).throw(factory.RunnerBusy("not-run", "busy"))
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.deploy_log and env.deploy_log[0]), (1, "failed"), out)

    def test_deploy_record_from_a_persons_report(self):
        env = FakeEnv([])
        report = Path(env.tmp.name, "gate.md")
        report.write_text(block("qa", "gate", "DEPLOYED", "sha:" + SHA, vetting="n/a") + "QA-VERDICT: gate DEPLOYED " + SHA + "\n")
        code, out = self.run_main(env, "deploy-record", str(report))
        self.assertEqual((code, env.deployed_sha), (0, SHA))
        report.write_text(block("qa", "gate", "GO", "sha:" + SHA, vetting="n/a") + "QA-VERDICT: gate GO " + SHA + "\n")
        env = FakeEnv([])
        Path(env.tmp.name, "gate.md").write_text(report.read_text())
        code, out = self.run_main(env, "deploy-record", str(Path(env.tmp.name, "gate.md")))
        self.assertEqual((code, env.deployed_sha), (1, None))
        env = FakeEnv([])
        env.not_on_main.add(SHA)
        env.deploy_log = ("failed", SHA, 0.0)
        Path(env.tmp.name, "gate.md").write_text(block("qa", "gate", "DEPLOYED", "sha:" + SHA, vetting="n/a")
                                                 + "QA-VERDICT: gate DEPLOYED " + SHA + "\n")
        code, out = self.run_main(env, "deploy-record", str(Path(env.tmp.name, "gate.md")))
        self.assertEqual((code, env.deployed_sha), (1, None), out)
        env.not_on_main.clear()
        code, out = self.run_main(env, "deploy-record", str(Path(env.tmp.name, "gate.md")))
        self.assertEqual((code, env.deployed_sha, env.deploy_log), (0, SHA, None), out)
        for artifacts, line_sha in (("sha:abc1234", "abc1234"), ("-", "-")):
            env = FakeEnv([])
            Path(env.tmp.name, "gate.md").write_text(block("qa", "gate", "DEPLOYED", artifacts, vetting="n/a")
                                                     + "QA-VERDICT: gate DEPLOYED " + line_sha + "\n")
            code, out = self.run_main(env, "deploy-record", str(Path(env.tmp.name, "gate.md")))
            self.assertEqual((code, out.strip(), env.deployed_sha), (1, "deploy: the report names no full SHA; nothing recorded", None))

    def test_release_clears_an_escalation(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", "factory:needs-human")])
        code, out = self.run_main(env, "release", "7")
        self.assertEqual((code, out.strip()), (0, "release: issue 7 runs again on the next tick"))
        self.assertIsNone((env.item(7) or {"escalated": 0}).get("escalated"))
        self.assertNotIn("factory:needs-human", env.labels(7))
        self.assertIn(("lock", env.git_dir), env.calls)
        code, out = self.run_main(env, "release", "7")
        self.assertEqual((code, out.strip()), (1, "release: issue 7 is not escalated"))
        code, out = self.run_main(FakeEnv([]), "release", "8")
        self.assertEqual((code, out.strip()), (1, "release: issue 8 is not escalated"))

    def test_cleanup_deletes_only_stale_labels(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:pr:31", "factory:state:accepting", state="closed"),
                       issue(8, "factory:pr:32", "factory:state:done", state="closed")])
        env.repo_labels = ["factory:day:2026-11-18", "factory:day:2026-11-19", "factory:pr:31", "factory:pr:32",
                           "factory:issue", "factory:plan:036", "bug"]
        env.label_lines.append(factory.label_line("factory:plan:036", "id-factory-plan-036", env.clock - 7200))
        code, out = self.run_main(env, "cleanup")
        self.assertEqual(code, 0)
        self.assertEqual(env.deleted_labels, ["factory:day:2026-11-18", "factory:plan:036", "factory:pr:32"])
        self.assertEqual(env.label_pins(None)["factory:plan:036"][0], "-")
        self.assertEqual(env.label_pins(None)["factory:issue"][0], "id-factory-issue")
        self.assertEqual(len([c for c in env.calls if c[:3] == ("forge", "issue", "list")]), len(factory.KINDS))

    def test_cleanup_deletes_at_most_its_cap(self):
        env = FakeEnv([])
        env.repo_labels = [f"factory:day:2025-01-{d:02d}" for d in range(1, 29)] + [f"factory:day:2025-02-{d:02d}" for d in range(1, 29)]
        self.run_main(env, "cleanup")
        self.assertEqual(len(env.deleted_labels), factory.CLEANUP_MAX)


class HostTest(unittest.TestCase):
    """The real Env against temporary directories. Run as an unprivileged user: as root,
    the permission cases skip."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in [n for n in os.environ if n.startswith("FACTORY_")]:
            del os.environ[name]

    def test_second_lock_stops(self):
        with tempfile.TemporaryDirectory() as git_dir:
            first, second = factory.Env(), factory.Env()
            first.lock(git_dir)
            with self.assertRaises(factory.Stop) as caught:
                second.lock(git_dir)
            self.assertEqual((caught.exception.reason, caught.exception.code), ("stop-condition", factory.BUSY))
            first._lock.close()
            second.lock(git_dir)
            second._lock.close()

    def test_item_record_keeps_each_items_last_valid_line(self):
        with tempfile.TemporaryDirectory() as git_dir:
            env = factory.Env()
            self.assertEqual((env.item_records(git_dir), env.rejected(git_dir)), ({}, set()))
            first = {"kind": "plan", "state": "reviewing", "runs": 1, "day": "2026-11-26", "plan": "036",
                     "flags": {"waiting", "claimed"}, "escalated": None}
            env.record_item(git_dir, factory.item_line(9, first))
            env.record_item(git_dir, factory.item_line(9, dict(first, state="executing", runs=0, flags=set(), escalated=1234)))
            for bad in ("9 plan nowhere 0 2026-11-26 036 - -", "9 plan done x 2026-11-26 036 - -",
                        "9 plan done 0 2026-11-26 036 evil -", "9 plan done 0 2026-11-26 036 - -  ", "x",
                        "9 plan done 0 someday 036 - -", "9 plan done 0 2026-11-26 36 - -", "9 bug done 0 2026-11-26 036 - -",
                        "9 plan done 0 2026-11-26 036 - soon", "x9 plan done 0 2026-11-26 036 - -"):
                env.record_item(git_dir, bad)
            self.assertEqual(Path(git_dir, "factory-items").read_text().splitlines()[0],
                             "9 plan reviewing 1 2026-11-26 036 claimed,waiting -")
            try:
                records = env.item_records(git_dir)
            except (ValueError, KeyError, IndexError) as exc:
                self.fail(f"a malformed line broke the parser: {exc!r}")
            self.assertEqual(records, {9: {"kind": "plan", "state": "executing", "runs": 0, "day": "2026-11-26",
                                                             "plan": "036", "flags": set(), "escalated": 1234}})
            env.record_rejected(git_dir, 7, "e" * 40)
            env.record_rejected(git_dir, 8, "-")
            self.assertEqual(env.rejected(git_dir), {"7", "8"})
            self.assertEqual(env.label_pins(git_dir), {})
            env.record_label(git_dir, factory.label_line("factory:issue", "LA_kwDO1", 1234.5))
            env.record_label(git_dir, factory.label_line("factory:plan:036", "-", 1300))
            self.assertEqual(env.label_pins(git_dir), {"factory:issue": ("LA_kwDO1", 1234), "factory:plan:036": ("-", 1300)})

    def test_exchange_is_removed_through_the_runner(self):
        if os.getuid() == 0:
            self.skipTest("root removes an unwritable directory itself")
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp, "args")
            runner = Path(tmp, "runner")
            runner.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {log}\n'
                              '[ "$1" = --remove ] || { echo 4242; exit 0; }\nchmod -R u+w "$2" && rm -rf "$2"\n')
            runner.chmod(0o755)

            def place():
                d = tempfile.mkdtemp(dir=tmp, prefix="factory-step-")
                Path(d, "out", "kept").mkdir(parents=True)
                Path(d, "out", "kept", "f").write_text("x")
                Path(d, "out", "kept").chmod(0o500)
                self.addCleanup(lambda: os.path.isdir(d) and (os.chmod(os.path.join(d, "out", "kept"), 0o700), shutil.rmtree(d)))
                return d
            env = factory.Env()
            d = place()
            try:
                env.remove_exchange(d, [str(runner)])
            except factory.Stop as exc:
                self.fail(f"the runner did not remove the directory: {exc}")
            self.assertFalse(os.path.lexists(d))
            self.assertEqual(log.read_text().split(), ["--remove", d])
            with mock.patch.dict(os.environ, {"FACTORY_EXCHANGE_DIR": tmp}):
                self.assertEqual(env.runner_uid([str(runner)]), 4242)
            removed = log.read_text().split()
            self.assertEqual((removed[:1], os.path.lexists(removed[-1])), (["--remove"], False))
            d = place()
            with self.assertRaises(factory.Stop):
                env.remove_exchange(d, ["/bin/true"])
            d = tempfile.mkdtemp(dir=tmp)
            env.remove_exchange(d, [os.path.join(tmp, "missing-runner")])
            self.assertFalse(os.path.lexists(d))

    def test_git_runs_without_hooks_or_replace_objects(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        with tempfile.TemporaryDirectory() as repo, mock.patch.dict(os.environ, GIT_ENV):
            def git(*args):
                return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout
            git("init", "-q")
            hook = Path(repo, ".git", "hooks", "pre-commit")
            hook.write_text(f"#!/bin/sh\ntouch {repo}/hooked\n")
            hook.chmod(0o755)
            Path(repo, "a").write_text("one\n")
            git("add", "a")
            git("commit", "-qm", "one")
            first = git("rev-parse", "HEAD").strip()
            Path(repo, "a").write_text("two\n")
            git("commit", "-qam", "two")
            os.remove(Path(repo, "hooked"))
            git("replace", git("rev-parse", "HEAD").strip(), first)
            env = factory.Env()
            self.assertEqual(env.git("-C", repo, "show", "HEAD:a"), "two\n")
            Path(repo, "a").write_text("three\n")
            env.git("-C", repo, "commit", "-qam", "three")
            self.assertFalse(Path(repo, "hooked").exists())

    def test_linked_plans_leave_the_step_worktree_clean_and_survive_removal(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, GIT_ENV):
            repo = os.path.join(tmp, "repo")
            subprocess.run(["git", "init", "-q", repo], check=True)
            Path(repo, ".gitignore").write_text("plans/\n")
            subprocess.run(["git", "-C", repo, "add", ".gitignore"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "x"], check=True)
            Path(repo, "plans").mkdir()
            Path(repo, "plans", "README.md").write_text("index\n")
            env = factory.Env()
            work = os.path.join(tmp, ".repo-factory-step")
            env.git("-C", repo, "worktree", "add", "-q", "--detach", work, "HEAD")
            common = os.path.abspath(os.path.join(repo, env.git("-C", repo, "rev-parse", "--git-common-dir").strip()))
            env.exclude(common, ["/plans"])
            env.exclude(common, ["/plans"])
            env.link(os.path.join(repo, "plans"), os.path.join(work, "plans"))
            self.assertEqual(Path(work, "plans", "README.md").read_text(), "index\n")
            self.assertEqual(env.git("-C", work, "status", "--porcelain"), "")
            self.assertEqual(Path(common, "info", "exclude").read_text().splitlines().count("/plans"), 1)
            env.git("-C", repo, "worktree", "remove", "-f", "-f", work)
            env.remove_tree(work)
            self.assertFalse(os.path.exists(work))
            self.assertEqual(Path(repo, "plans", "README.md").read_text(), "index\n")

    def test_only_the_merge_call_gets_the_merge_credential(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp, "forge.py")
            script.write_text("import json, os\nprint(json.dumps({k: os.environ.get(k) for k in "
                              "('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN', "
                              "'FORGE_TOKEN', 'FACTORY_MERGE_TOKEN')}))\n")
            tokens = {"GH_TOKEN": "child", "GITHUB_TOKEN": "child2", "GH_ENTERPRISE_TOKEN": "child4",
                      "GITHUB_ENTERPRISE_TOKEN": "child5", "FORGE_TOKEN": "child3", "FACTORY_MERGE_TOKEN": "merge-secret"}
            with mock.patch.object(factory, "FORGE", script), mock.patch.dict(os.environ, tokens):
                self.assertEqual(factory.Env().forge("repo"), {"GH_TOKEN": "child", "GITHUB_TOKEN": "child2",
                                                               "GH_ENTERPRISE_TOKEN": "child4",
                                                               "GITHUB_ENTERPRISE_TOKEN": "child5",
                                                               "FORGE_TOKEN": "child3", "FACTORY_MERGE_TOKEN": None})
                self.assertEqual(factory.Env().forge("pr", "merge", "31", merge=True),
                                 {"GH_TOKEN": "merge-secret", "GITHUB_TOKEN": None, "GH_ENTERPRISE_TOKEN": "merge-secret",
                                  "GITHUB_ENTERPRISE_TOKEN": None, "FORGE_TOKEN": "merge-secret",
                                  "FACTORY_MERGE_TOKEN": None})
            with mock.patch.object(factory, "FORGE", script), mock.patch.dict(os.environ, dict(tokens, FACTORY_MERGE_TOKEN="")):
                with self.assertRaises(factory.Stop):
                    factory.Env().forge("pr", "merge", "31", merge=True)

    def test_copy_back_takes_only_plain_plan_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp, "out"), Path(tmp, "plans")
            (src / "archive").mkdir(parents=True)
            (src / "nested").mkdir()
            dst.mkdir()
            (src / "README.md").write_text("index\n")
            (src / "archive" / "001-a.md").write_text("old\n")
            (src / "notes.txt").write_text("x\n")
            (src / "nested" / "002-b.md").write_text("x\n")
            (src / "big.md").write_bytes(b"x" * (factory.PLAN_MAX + 1))
            (src / "bad.md").write_bytes(b"\xff\xfe")
            Path(tmp, "secret").write_text("secret\n")
            (src / "link.md").symlink_to(Path(tmp, "secret"))
            (src / "target.md").write_text("over\n")
            (dst / "target.md").symlink_to(Path(tmp, "secret"))
            self.assertEqual(factory.copy_back(str(src), str(dst)), ["README.md", "archive/001-a.md"])
            self.assertEqual((dst / "README.md").read_text(), "index\n")
            self.assertEqual(Path(tmp, "secret").read_text(), "secret\n")
            self.assertEqual(sorted(p.name for p in dst.iterdir()), ["README.md", "archive", "target.md"])
            self.assertEqual(sorted(p.name for p in (dst / "archive").iterdir()), ["001-a.md"])

    def test_copy_back_never_writes_through_a_linked_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst, outside = Path(tmp, "out"), Path(tmp, "plans"), Path(tmp, "outside")
            (src / "archive").mkdir(parents=True)
            dst.mkdir()
            outside.mkdir()
            (src / "archive" / "001-a.md").write_text("planted\n")
            (dst / "archive").symlink_to(outside)
            Path(tmp, "elsewhere").mkdir()
            (Path(tmp, "elsewhere") / "002-b.md").write_text("x\n")
            (src / "linked").symlink_to(Path(tmp, "elsewhere"))
            self.assertEqual(factory.copy_back(str(src), str(dst)), [])
            self.assertEqual(list(outside.iterdir()), [])

    def test_copy_back_caps_and_permissions_stop_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp, "out"), Path(tmp, "plans")
            src.mkdir()
            dst.mkdir()
            for n in range(4):
                (src / f"00{n}-x.md").write_text("x" * 10)
            for caps in ({"PLAN_COUNT_MAX": 3}, {"PLAN_TOTAL_MAX": 35}):
                with mock.patch.multiple(factory, **caps):
                    with self.assertRaises(factory.Stop):
                        factory.copy_back(str(src), str(dst))
            self.assertEqual(len(factory.copy_back(str(src), str(dst))), 4)
            if os.geteuid() == 0:
                self.skipTest("root writes through any mode")
            dst.chmod(0o500)
            (src / "004-x.md").write_text("new\n")
            try:
                factory.copy_back(str(src), str(dst))
                outcome = "copied"
            except factory.Stop:
                outcome = "stopped"
            except OSError:
                outcome = "crashed"
            finally:
                dst.chmod(0o700)
            self.assertEqual(outcome, "stopped")

    def test_fetch_branch_takes_a_regular_bundle_through_a_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            place = Path(tmp, "x")
            (place / "out").mkdir(parents=True)
            real = Path(tmp, "real.bundle")
            real.write_bytes(b"bundle bytes")
            fetched = []

            class Recorder(factory.Env):
                def git(self, *args, check=True):
                    fetched.append((args[-2], Path(args[-2]).read_bytes()))
                    return ""
            env = Recorder()
            bundle = place / "out" / "heads.bundle"
            bundle.symlink_to(real)
            with self.assertRaises(factory.Stop):
                env.fetch_branch(str(place), "advisor/036-x")
            bundle.unlink()
            bundle.mkdir()
            with self.assertRaises(factory.Stop):
                env.fetch_branch(str(place), "advisor/036-x")
            bundle.rmdir()
            with self.assertRaises(factory.Stop) as caught:
                env.fetch_branch(str(place), "advisor/036-x")
            self.assertEqual(caught.exception.reason, "needs-decision")
            bundle.write_bytes(b"bundle bytes")
            with mock.patch.object(factory, "BUNDLE_MAX", 4), self.assertRaises(factory.Stop):
                env.fetch_branch(str(place), "advisor/036-x")
            self.assertEqual(fetched, [])
            env.fetch_branch(str(place), "advisor/036-x")
            self.assertEqual(len(fetched), 1)
            self.assertNotEqual(os.path.commonpath([fetched[0][0], str(place)]), str(place))
            self.assertEqual(fetched[0][1], b"bundle bytes")

    def test_a_linked_output_directory_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            place, elsewhere, root = Path(tmp, "x"), Path(tmp, "elsewhere"), Path(tmp, "root")
            (elsewhere / "plans").mkdir(parents=True)
            (elsewhere / "plans" / "036-x.md").write_text("planted\n")
            (elsewhere / "heads.bundle").write_bytes(b"bundle bytes")
            (root / "plans").mkdir(parents=True)
            place.mkdir()
            (place / "out").symlink_to(elsewhere)
            fetched = []

            class Recorder(factory.Env):
                def git(self, *args, check=True):
                    fetched.append(args)
                    return ""
            env = Recorder()
            for call in (lambda: env.collect(str(place), ["plans"], str(root)),
                         lambda: env.fetch_branch(str(place), "advisor/036-x")):
                try:
                    call()
                    outcome = "accepted"
                except factory.Stop as exc:
                    outcome = str(exc)
                self.assertEqual(outcome, "the step replaced its output directory")
            self.assertEqual((fetched, list((root / "plans").iterdir())), ([], []))

    def test_leftovers_and_lock_errors_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = factory.Env()
            with mock.patch.object(factory.fcntl, "flock", side_effect=OSError(5, "Input/output error")):
                with self.assertRaises(factory.Stop) as caught:
                    env.lock(tmp)
            self.assertNotEqual(caught.exception.code, factory.BUSY)
            env._lock.close()
            if os.geteuid() == 0:
                self.skipTest("root removes any tree")
            stuck = Path(tmp, "stuck", "inner")
            stuck.mkdir(parents=True)
            Path(stuck, "f").write_text("x")
            stuck.chmod(0o500)
            try:
                env.remove_tree(str(Path(tmp, "stuck")))
                outcome = "removed"
            except factory.Stop:
                outcome = "stopped"
            finally:
                stuck.chmod(0o700)
            self.assertEqual(outcome, "stopped")

    def test_runner_needs_a_git_that_checks_bundles(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "FACTORY_STEP_RUNNER": sys.executable, "FACTORY_EXCHANGE_DIR": tmp,
                "FACTORY_CLAUDE_ARGS": "--permission-mode acceptEdits"}):
            with mock.patch.object(factory.Env, "git_version", return_value=(2, 45)):
                self.assertIn("2.46", factory.Env().driver_problem() or "")
            with mock.patch.object(factory.Env, "git_version", return_value=(2, 46)):
                self.assertIsNone(factory.Env().driver_problem())

    def test_deploy_origin_is_the_checked_head_and_the_last_deploy(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, dict(GIT_ENV, FACTORY_EXCHANGE_DIR=tmp)):
            origin, repo = Path(tmp, "origin.git"), Path(tmp, "repo")
            subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
            subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
            for name in ("a", "b"):
                Path(repo, name).write_text(name + "\n")
                subprocess.run(["git", "-C", str(repo), "add", name], check=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-qm", name], check=True)
                subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True)
                if name == "a":
                    subprocess.run(["git", "-C", str(repo), "tag", "-a", "-m", "v1", "v1"], check=True)
                    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "v1"], check=True)
                    subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main"], check=True)
            old = os.getcwd()
            os.chdir(repo)
            self.addCleanup(os.chdir, old)
            last = subprocess.run(["git", "-C", str(repo), "rev-parse", "v1^{commit}"], capture_output=True, text=True).stdout.strip()
            place = factory.Env().exchange("main", str(repo), [], pinned=last)
            remote = Path(place, "in", "remote").read_text().strip()
            self.assertEqual(remote, str(Path(place, "in", "origin.bundle")))
            refs = subprocess.run(["git", "ls-remote", remote], capture_output=True, text=True, check=True).stdout
            checked = subprocess.run(["git", "-C", str(repo), "rev-parse", "origin/main"], capture_output=True, text=True).stdout.strip()
            self.assertIn(f"{checked}\trefs/heads/main", refs)
            self.assertEqual(sorted(l.split("\t")[1] for l in refs.splitlines()),
                             ["refs/heads/main", f"refs/tags/{factory.DEPLOYED_TAG}"])
            clone = Path(tmp, "clone")
            subprocess.run(["git", "clone", "-q", "--bare", remote, str(clone)], check=True, capture_output=True)
            tag = f"refs/tags/{factory.DEPLOYED_TAG}"
            show = [subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True).stdout.strip()
                    for args in (["cat-file", "-t", tag], ["rev-parse", tag + "^{commit}"])]
            self.assertEqual(show, ["tag", last])  # an annotated tag, so qa gate's describe takes it as its since-ref

    def test_step_runner_runs_the_step_in_its_own_clone(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, GIT_ENV):
            origin, repo, bin_dir = Path(tmp, "origin.git"), Path(tmp, "repo"), Path(tmp, "bin")
            subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
            subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
            Path(repo, "a").write_text("a\n")
            subprocess.run(["git", "-C", str(repo), "add", "a"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "a"], check=True)
            subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True)
            subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin"], check=True)
            Path(repo, "plans").mkdir()
            Path(repo, "plans", "README.md").write_text("| 036 | x | P2 | M | - | TODO | - |\n")
            bin_dir.mkdir()
            self.fake_claude(bin_dir, "import subprocess\n"
                             "subprocess.run(['git', 'switch', '-q', '-c', 'advisor/036-x'], check=True)\n"
                             "open('b', 'w').write('b\\n')\n"
                             "subprocess.run(['git', 'add', 'b'], check=True)\n"
                             "subprocess.run(['git', 'commit', '-qm', 'b'], check=True)\n"
                             "open('plans/README.md', 'w').write('| 036 | x | P2 | M | - | DONE | - |\\n')\n"
                             "url = subprocess.run(['git', 'remote', 'get-url', 'origin'], capture_output=True, text=True).stdout.strip()\n"
                             "head = subprocess.run(['git', 'symbolic-ref', 'refs/remotes/origin/HEAD'], capture_output=True, text=True).stdout.strip()\n"
                             "print(json.dumps({'subtype': 'success', 'is_error': False, 'result': os.getcwd() + ' ' + url + ' ' + head}))")
            runner = f"{sys.executable} -I {Path(factory.HERE, 'step_runner.py')}"
            env_vars = {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""), "FACTORY_STEP_RUNNER": runner,
                        "FACTORY_EXCHANGE_DIR": tmp, "FACTORY_CLAUDE_ARGS": "--permission-mode acceptEdits"}
            old = os.getcwd()
            os.chdir(repo)
            self.addCleanup(os.chdir, old)
            for broken in ({"FACTORY_STEP_RUNNER": "no-such-runner"}, {"FACTORY_EXCHANGE_DIR": str(Path(tmp, "missing"))}):
                with mock.patch.dict(os.environ, dict(env_vars, **broken)):
                    self.assertIsNotNone(factory.Env().driver_problem())
            with mock.patch.dict(os.environ, env_vars):
                env = factory.Env()
                self.assertIsNone(env.driver_problem())
                self.assertEqual(env.runner_uid(), os.getuid())
                place = env.exchange("main", str(repo), ["plans"])
                text, _cost = env.drive("/coding:execute-plan 036", 7.5, place)
                self.assertIsNotNone(text)
                cwd, url, head = text.split(" ")
                self.assertNotEqual(Path(cwd).resolve(), repo.resolve())
                self.assertFalse(Path(cwd).exists())
                self.assertEqual((url, head), (str(origin), "refs/remotes/origin/main"))
                self.assertEqual(env.collect(place, ["plans"], str(repo)), ["plans/README.md"])
                self.assertTrue(Path(place, "out", "heads.bundle").is_file())
                env.fetch_branch(place, "advisor/036-x")
                env.remove_tree(place)
            self.assertIn("DONE", Path(repo, "plans", "README.md").read_text())
            show = subprocess.run(["git", "-C", str(repo), "show", "advisor/036-x:b"], capture_output=True, text=True)
            self.assertEqual(show.stdout, "b\n")
            self.assertFalse(Path(place).exists())
            self.fake_claude(bin_dir, "sys.exit(75)")
            with mock.patch.dict(os.environ, env_vars):
                env = factory.Env()
                place = env.exchange("main", str(repo), [])
                try:
                    self.assertEqual(env.drive("/coding:resolve-issue 7", 7.5, place), (None, None))
                except factory.RunnerBusy:
                    self.fail("the step's own exit status 75 was read as a busy runner")
                env.remove_tree(place)

    def fake_claude(self, tmp, body):
        script = Path(tmp, "claude")
        script.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{body}\n")
        script.chmod(0o755)

    def test_driver_reads_success_only_and_omits_the_merge_variable(self):
        """The step's environment lacks FACTORY_MERGE_TOKEN. This does not show that a step
        running as the engine's OS user cannot read it some other way (Decision 2)."""
        cases = {
            "success": ('print(json.dumps({"subtype": "success", "is_error": False, "total_cost_usd": 1.5,'
                        '"result": "token=" + str("FACTORY_MERGE_TOKEN" in os.environ)}))', ("token=False", 1.5)),
            "error flag": ('print(json.dumps({"subtype": "success", "is_error": True, "result": "x"}))', (None, None)),
            "budget": ('print(json.dumps({"subtype": "error_max_budget_usd", "is_error": False,'
                       '"total_cost_usd": 7.5, "result": "partial"}))', (None, 7.5)),
            "exit code": ('print(json.dumps({"subtype": "success", "result": "x"})); sys.exit(1)', (None, None)),
            "timeout": ("time.sleep(30)", (None, None)),
        }
        for name, (body, expected) in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                self.fake_claude(tmp, body)
                env = {"PATH": tmp + os.pathsep + os.environ.get("PATH", ""), "FACTORY_MERGE_TOKEN": "merge-secret",
                       "FACTORY_CLAUDE_ARGS": "--permission-mode acceptEdits", "FACTORY_STEP_TIMEOUT": "2"}
                with mock.patch.dict(os.environ, env):
                    self.assertIsNone(factory.Env().driver_problem())
                    self.assertEqual(factory.Env().drive("/coding:resolve-issue 7", 7.5, tmp), expected)

    def test_driver_reports_a_runner_whose_unit_is_still_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, "in"))
            for name, status, busy in (("busy", factory.BUSY, True), ("other", 1, False)):
                runner = Path(tmp, name)
                runner.write_text(f"#!/bin/sh\nexit {status}\n")
                runner.chmod(0o755)
                with self.subTest(case=name), mock.patch.dict(os.environ, {"FACTORY_STEP_TIMEOUT": "20"}):
                    if busy:
                        with self.assertRaises(factory.RunnerBusy):
                            factory.Env().drive("/coding:resolve-issue 7", 7.5, tmp, runner=[str(runner)])
                    else:
                        self.assertEqual(factory.Env().drive("/coding:resolve-issue 7", 7.5, tmp, runner=[str(runner)]), (None, None))

    def test_merge_intent_is_dropped_by_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = factory.Env()
            env.record_merge_intent(tmp, 7, "31", "a" * 40)
            env.record_merge_intent(tmp, 8, "32", "b" * 40)
            env.drop_merge_intent(tmp, 7, "31", "a" * 40)
            self.assertEqual(env.merge_intents(tmp), {("8", "32", "b" * 40)})
            env.record_accepted(tmp, "e" * 40)
            self.assertEqual(env.accepted(tmp), {"e" * 40})

    def test_driver_budget_overrides_the_users(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.fake_claude(tmp, 'print(json.dumps({"subtype": "success", "is_error": False, "result": " ".join(sys.argv[1:])}))')
            env = {"PATH": tmp + os.pathsep + os.environ.get("PATH", ""),
                   "FACTORY_CLAUDE_ARGS": "--permission-mode acceptEdits --max-budget-usd 100", "FACTORY_STEP_TIMEOUT": "20"}
            with mock.patch.dict(os.environ, env):
                argv, _ = factory.Env().drive("/coding:resolve-issue 7", 7.5, tmp)
            self.assertTrue(argv.endswith("--max-budget-usd 7.50"), argv)

    def test_termination_signal_exits_through_the_finally_blocks(self):
        with mock.patch.object(factory.signal, "signal") as install, \
                mock.patch.object(factory, "cmd_status", return_value=factory.block_text("status", "REPORTED", [], "none")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(factory.main(["status"], env=object()), 0)
        handlers = {call.args[0]: call.args[1] for call in install.call_args_list}
        self.assertIn(signal.SIGTERM, handlers)
        with self.assertRaises(SystemExit) as caught:
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        self.assertEqual(caught.exception.code, 143)

    def test_driver_kills_the_step_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp, "child.pid")
            self.fake_claude(tmp, "import subprocess\n"
                             f"child = subprocess.Popen(['sleep', '30'])\nopen({str(pid_file)!r}, 'w').write(str(child.pid))\n"
                             'print(json.dumps({"subtype": "success", "is_error": False, "result": "ok"}))')
            env = {"PATH": tmp + os.pathsep + os.environ.get("PATH", ""),
                   "FACTORY_CLAUDE_ARGS": "--permission-mode acceptEdits", "FACTORY_STEP_TIMEOUT": "20"}
            with mock.patch.dict(os.environ, env):
                self.assertEqual(factory.Env().drive("/coding:resolve-issue 7", 7.5, tmp), ("ok", None))
            pid = int(pid_file.read_text())
            deadline = time.monotonic() + 5
            alive = True
            while alive and time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                    with open(f"/proc/{pid}/stat") as fh:
                        alive = fh.read().split(") ", 1)[1][0] != "Z"
                except (ProcessLookupError, FileNotFoundError):
                    alive = False
                if alive:
                    time.sleep(0.05)
            if alive:
                os.kill(pid, 9)
            self.assertFalse(alive, "a process the step started outlived it")

    def test_driver_needs_an_unattended_permission_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.fake_claude(tmp, "pass")
            path = tmp + os.pathsep + os.environ.get("PATH", "")
            for args in ("", "--model opus"):
                with mock.patch.dict(os.environ, {"PATH": path, "FACTORY_CLAUDE_ARGS": args}):
                    self.assertIn("names no permission mode", factory.Env().driver_problem() or "")
            for args in ("--permission-mode default", "--permission-mode=plan"):
                with mock.patch.dict(os.environ, {"PATH": path, "FACTORY_CLAUDE_ARGS": args}):
                    self.assertIn("cannot run a step unattended", factory.Env().driver_problem() or "")
            for args in ("--permission-mode=auto", "--dangerously-skip-permissions"):
                with mock.patch.dict(os.environ, {"PATH": path, "FACTORY_CLAUDE_ARGS": args}):
                    self.assertIsNone(factory.Env().driver_problem())
            with mock.patch.dict(os.environ, {"PATH": tmp}):
                os.remove(Path(tmp, "claude"))
                self.assertIn("not on PATH", factory.Env().driver_problem() or "")


if __name__ == "__main__":
    unittest.main()
