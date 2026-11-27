"""Unit tests for factory.py with a fake forge, git and driver.

The lock, the git hardening and the driver run for real against temporary
directories and a stand-in `claude` script, because they are the engine's
contact with the host.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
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


def pr(head="fix/7-x", sha=SHA, state="open", merged=False, base="main", closing=(7,), author="factory-bot", **extra):
    return dict(head=head, head_sha=sha, state=state, merged=merged, base=base, closing_issues=list(closing),
                author=author, **extra)


class FakeEnv(factory.Env):
    def __init__(self, issues, mode="live", per_day=5, replies=None, prs=None, numstat="10\t2\tsrc/a.go\0",
                 raw=":100644 100644 1111111 2222222 M\0src/a.go\0", workspace="true", dirty="", fork=False,
                 policy=None, checks="success", review=None, merge_error=None, leak=(), step_runner=("step-runner",),
                 probe_uid=2000, identity=("Factory", "factory@example.invalid"), remote="https://github.com/acme/w.git",
                 tracked=()):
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
        self.started, self.lagging = [], False
        self.parents = 2
        self.merged_head = None
        self.calls, self.prompts, self.merges = [], [], []
        self.comments, self.assignees, self.created_prs, self.closed = {}, {}, [], []
        self.on_drive = None
        self.on_merge = None
        self.fail_assign = False
        self.step_runner, self.probe_uid = list(step_runner), probe_uid
        self.config = {"factory.workspace": workspace, "user.name": identity[0], "user.email": identity[1]}
        self.places, self.fetched, self.merge_log, self.deployed_sha = [], [], [], None
        self.repo_labels, self.deleted_labels = [], []
        self.remote, self.tracked, self.not_on_main, self.busy = remote, set(tracked), set(), False
        self.head_log = {}
        for i in issues:
            prs_ = [l[len("factory:pr:"):] for l in i["labels"] if l.startswith("factory:pr:")]
            shas = [l[len("factory:h:"):] for l in i["labels"] if l.startswith("factory:h:")]
            if prs_ and shas:
                self.head_log[i["number"]] = (prs_[0], shas[0])
        self.deploy_log, self.clock = None, 1_000_000.0
        self.intents = set()
        self.accepted_log = set()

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

    def record_start(self, git_dir, day, number):
        self.started.append((git_dir, day, number))

    def starts(self, git_dir, day):
        return len({n for g, d, n in self.started if (g, d) == (git_dir, day)})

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
            return SHA + "\n"
        if args[0] == "diff":
            return self.numstat if "--numstat" in args else self.raw
        if args[0] == "rev-list":
            return " ".join(["b" * 40] + [c * 40 for c in "cd"[:self.parents]]) + "\n"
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
            return 0, SHA
        if args[0] == "cat-file":
            return (0, "") if args[2].split(":", 1)[1] in self.tracked else (128, "")
        if args[0] == "merge-base":
            return (1, "") if args[2] in self.not_on_main else (0, "")
        if args[0] == "show":
            return (0, self.policy_text) if args[1].endswith(":CLAUDE.md") else (128, "")
        return 0, ""

    def forge(self, *args, merge=False):
        self.calls.append(("forge",) + args)
        if args[0] == "repo":
            return {"host": "github.com", "owner": "acme", "name": "w", "default_branch": "main", "fork": self.fork}
        if args[0] == "viewer":
            return {"login": "factory-bot"}
        if args[:2] == ("issue", "list"):
            label = args[args.index("--label") + 1]
            if self.lagging and label.startswith("factory:day:"):
                return []
            return [dict(i) for i in self.issues.values() if label in i["labels"]] + [dict(i) for i in self.leak]
        if args[:2] == ("issue", "view"):
            return dict(self.issues[int(args[2])])
        if args[:2] == ("issue", "edit"):
            issue = self.issues[int(args[2])]
            rest = list(args[3:])
            while rest:
                flag, value = rest.pop(0), rest.pop(0)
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
            return {}
        if args[:2] == ("label", "list"):
            return [{"name": name} for name in self.repo_labels]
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
        patcher = mock.patch.dict(os.environ, {"FACTORY_MERGE_TOKEN": "merge-secret", "FACTORY_STEP_ISOLATED": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self, env):
        self.addCleanup(env.tmp.cleanup)
        return factory.cmd_tick(env)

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
        self.assertIn("@octo", env.comments[7][0])
        self.assertNotIn("```", env.comments[7][0])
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
        for name, kwargs in (("pending", {"checks": "pending"}), ("failure", {"checks": "failure"}),
                             ("no checks", {"checks": "no_checks"}), ("changes requested", {"review": "changes_requested"})):
            with self.subTest(case=name):
                env = FakeEnv([pr_open()], prs={"31": pr()}, **kwargs)
                self.assertEqual(self.outcome(env), ("IDLE", "none"))
                self.assertEqual(env.merges, [])

    def test_head_other_than_the_reported_one_is_not_merged(self):
        env = FakeEnv([pr_open(head="factory:h:" + "f" * 40)], prs={"31": pr()})
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.merges, [])
        self.assertIn("factory:shadow-level:pr", env.labels(7))
        untested = POLICY.format(mode="live", per_day=5).replace(", tested", "")
        env = FakeEnv([pr_open(head="factory:h:" + "f" * 40)], prs={"31": pr()}, policy=untested)
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertIn("factory:shadow-level:merge+staging", env.labels(7))
        self.assertEqual(env.merges, [])

    def test_empty_change_escalates(self):
        env = FakeEnv([pr_open()], prs={"31": pr()}, numstat="", raw="")
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertIn("Why: `needs-decision`", env.comments[7][-1])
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

    def test_merge_refusal_reads_the_pull_request_first(self):
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=1)
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertNotIn("factory:rebase", env.labels(7))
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

    def test_live_mode_needs_isolated_steps(self):
        with mock.patch.dict(os.environ, {"FACTORY_STEP_ISOLATED": ""}):
            env = FakeEnv([issue(7, "factory:issue")])
            self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
            self.assertEqual(env.prompts, [])
            self.assertNotIn("factory:claimed", env.labels(7))
            env = FakeEnv([issue(7, "factory:issue")], mode="shadow")
            self.tick(env)
            self.assertEqual(env.prompts[0][0], "/coding:resolve-issue 7")

    def test_pull_request_that_is_not_the_factorys_waits_for_a_person(self):
        for view in (pr(base="release"), pr(author="someone")):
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
        self.assertIn("will not merge pull request #31", env.comments[7][0])
        self.assertIn("@octo", env.comments[7][0])
        self.assertIn("factory:waiting", env.labels(7))
        env = FakeEnv([pr_open()], prs={"31": pr()}, checks="pending")
        self.tick(env)
        self.assertEqual(env.comments, {})

    def test_crash_during_merge_keeps_merging_until_a_person_decides(self):
        env = FakeEnv([pr_open(7, HEAD, "factory:claimed", "factory:merging")], prs={"31": pr(merged=True, state="merged", sha="b" * 40)})
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertIn("did not record the outcome", env.comments[7][0])
        self.assertIn("factory:merging", env.labels(7))
        self.assertNotIn("factory:claimed", env.labels(7))
        env.issues[7]["labels"].remove("factory:needs-human")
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
        self.assertIn("did not classify", env.comments[7][0])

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

    def test_crash_recovery_needs_the_merge_intent(self):
        env = FakeEnv([pr_open(7, HEAD, "factory:merging")], prs={"31": pr(merged=True, state="merged", merge_commit="e" * 40)})
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertIn("factory:needs-human", env.labels(7))
        self.assertEqual(env.merge_log, [])
        self.assertIn("recorded no intent", env.comments[7][0])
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
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31")],
                      prs={"31": pr(merged=True, state="merged")},
                      replies=[block("qa", "accept", "ACCEPT", "sha:" + SHA + " issue:7") + "QA-VERDICT: accept ACCEPT " + SHA + "\n"])
        env.merge_log = [("b" * 40, 7, "merge+staging"), ("c" * 40, 8, "merge+staging"), ("e" * 40, 7, "merge+staging")]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.accepted_log, {"e" * 40})
        labels = env.labels(7)
        self.assertIn("factory:state:done", labels)
        self.assertNotIn("factory:issue", labels)
        self.assertNotIn(HEAD, labels)
        self.assertEqual(env.closed, [7])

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
        return env

    def test_docs_only_merge_is_accepted_by_qa_main(self):
        env = self.docs_env()
        env.merge_log = [(MERGE, 7, "merge")]
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertEqual(env.prompts[0][0], f"/coding:qa main {SHA} --at {MERGE}")
        self.assertIn("factory:state:done", env.labels(7))
        self.assertEqual(env.accepted_log, {MERGE})
        self.assertIn(("git", "diff", "-z", "--raw", "--no-renames", "--no-textconv", "--no-ext-diff", SHA, MERGE), env.calls)
        self.assertIn(("git", "diff", "-z", "--raw", "--no-renames", "--no-textconv", "--no-ext-diff", f"{SHA}...{SHA}"), env.calls)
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
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                env = self.docs_env(**kwargs)
                self.tick(env)
                self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
        env = self.docs_env(policy=POLICY.format(mode="live", per_day=5))
        self.tick(env)
        self.assertEqual([c for c in env.calls if c[:3] == ("forge", "pr", "view")], [])
        env = self.docs_env()
        env.not_on_main.add(MERGE)
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
        env = self.docs_env()
        git = env.git
        env.git = lambda *args, **kw: "" if args[-1] == f"{MERGE}^1^{{commit}}" else git(*args, **kw)
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
        env = self.docs_env()
        env.prs["31"]["merge_commit"] = None
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
        with self.subTest(case="a fast-forward to the head"):
            env = self.docs_env()
            git = env.git
            env.git = lambda *args, **kw: "" if args[-1] == f"{MERGE}^2^{{commit}}" else git(*args, **kw)
            self.tick(env)
            self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
            self.assertIn(("git", "merge-base", "--is-ancestor", SHA, MERGE), env.calls)
        with self.subTest(case="another base"):
            env = self.docs_env(base="release")
            self.tick(env)
            self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
        for case, log, raw, prompt in (
                ("a squash landing", "c" * 40, DOCS_RAW, f"/coding:qa main {SHA} --at {MERGE}"),
                ("a squash landing with code in one commit", "c" * 40,
                 ":100644 100644 1111111 2222222 M\0src/a.go\0", "/coding:qa accept issue 7"),
                ("a squash landing of a branch with a merge", "m" * 40, DOCS_RAW, "/coding:qa accept issue 7")):
            with self.subTest(case=case):
                env = self.docs_env()
                env.not_on_main.add(SHA)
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
                self.assertEqual(logs[0], ("log", "--merges", "--format=%H", f"{SHA}..{SHA}"))
        with self.subTest(case="code only in the pull request's own diff"):
            env = self.docs_env()
            git = env.git
            env.git = lambda *args, **kw: (DOCS_RAW + ":100644 100644 1111111 2222222 M\0src/a.go\0"
                                           if args[0] == "diff" and args[-1] == f"{SHA}...{SHA}" else git(*args, **kw))
            self.tick(env)
            self.assertEqual(env.prompts[0][0], "/coding:qa accept issue 7")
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
        self.assertIn("qa main did not report the merge commit", env.comments[7][0])
        env = self.docs_env("GREEN", reported="9" * 40)
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertNotIn("factory:state:done", env.labels(7))
        self.assertEqual(env.accepted_log, set())
        env = self.docs_env("RED", labels=("factory:merged-by-factory",), commits=["c"])
        env.merge_log = [(MERGE, 7, "merge")]
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        labels = env.labels(7)
        self.assertIn("factory:accept-failed", labels)
        self.assertIn("factory:revert-pr:90", labels)
        self.assertIn(("git", "revert", "--no-edit", "-m", "1", MERGE), env.calls)
        self.assertIn("qa main found the default branch red", env.created_prs[0][env.created_prs[0].index("--title") + 1])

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
        self.assertIn("No revert pull request was opened", env.comments[7][0])

    def test_the_merge_record_decides_who_merged(self):
        reply = block("qa", "accept", "REJECT", "sha:" + SHA) + "QA-VERDICT: accept REJECT " + SHA + "\n"
        for labels, log in ((("factory:merged-by-factory",), []), ((), [("b" * 40, 7, "merge")])):
            with self.subTest(labels=labels):
                env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31", *labels)],
                              prs={"31": pr(merged=True, state="merged", merge_commit="b" * 40)}, replies=[reply])
                env.merge_log = list(log)
                self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
                self.assertEqual(env.created_prs, [])
                self.assertIn("merge record", env.comments[7][0])
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31")],
                      prs={"31": pr(merged=True, state="merged", merge_commit="b" * 40)}, replies=[reply])
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.created_prs, [])
        self.assertNotIn("merge record", env.comments[7][0])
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

    def test_without_a_runner_the_step_runs_in_the_worktree(self):
        env = FakeEnv([issue(7, "factory:issue")], mode="shadow", step_runner=(),
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:7 pr:31")], prs={"31": pr()})
        self.tick(env)
        self.assertEqual(env.prompts, [("/coding:resolve-issue 7", 7.5, env.work)])
        self.assertEqual(env.places, [])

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
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:reviewing")], mode="shadow", step_runner=())
        Path(env.root, "plans").mkdir()
        self.tick(env)
        self.assertEqual(env.excluded, [(env.git_dir, ["/plans"])])
        self.assertEqual(env.links, [(os.path.join(env.root, "plans"), os.path.join(env.work, "plans"))])
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")], mode="shadow", step_runner=())
        Path(env.root, "plans").mkdir()
        self.tick(env)
        self.assertEqual((env.excluded, env.links), ([], []))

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

    def test_triage_never_proves(self):
        item = factory.Item(issue(3, "factory:issue", "factory:kind:concurrency", "severity:high"))
        self.assertFalse(factory.triage(item)[0])
        env = FakeEnv([issue(3, "factory:issue", "factory:kind:ordering", "severity:critical")],
                      replies=[block("resolve-issue", "fix", "STOPPED", escalate="not-run")])
        self.tick(env)
        self.assertEqual(env.prompts[0][0], "/coding:resolve-issue 3")

    # -- budget, labels and lists ------------------------------------------
    def test_day_budget(self):
        env = FakeEnv([issue(1, "factory:day:2026-11-26", "factory:state:done"), issue(2, "factory:issue")], per_day=1)
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.prompts, [])

    def test_day_budget_counts_the_workspaces_own_starts(self):
        env = FakeEnv([issue(1, "factory:issue"), issue(2, "factory:issue")], per_day=1,
                      replies=[block("resolve-issue", "fix", "PR-OPEN", "issue:1 pr:31", vetting="unvetted")])
        env.lagging = True
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.started, [(env.git_dir, "2026-11-26", 1)])
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(len(env.prompts), 1)

    def test_conflicting_labels_escalate_without_echoing_them(self):
        for labels in (("factory:issue", "factory:plan"), ("factory:issue", "factory:runs:1", "factory:runs:2"),
                       ("factory:issue", "factory:state:evil`text")):
            with self.subTest(labels=labels):
                env = FakeEnv([issue(4, *labels)])
                self.assertEqual(self.outcome(env), ("ESCALATED", "stop-condition"))
                self.assertNotIn("evil", env.comments[4][0])
        self.assertIn("at step `-`", env.comments[4][0])

    def test_items_are_filtered_by_label_client_side(self):
        env = FakeEnv([], leak=[issue(6, "bug")])
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.comments, {})

    def test_full_list_stops(self):
        env = FakeEnv([issue(n, "factory:issue") for n in range(1, factory.LIST_LIMIT + 1)])
        self.assertEqual(self.outcome(env), ("STOPPED", "stop-condition"))
        self.assertEqual(env.prompts, [])

    def test_closed_item_in_a_working_state_escalates(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving", state="closed")])
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.prompts, [])
        env = FakeEnv([dict(pr_open(), state="closed")], prs={"31": pr()})
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertEqual(env.merges, [])
        self.assertIn("its issue is closed", env.comments[7][0])

    def test_closed_new_items_do_not_start(self):
        env = FakeEnv([issue(2, "factory:issue", state="closed")])
        self.assertEqual(self.outcome(env), ("IDLE", "none"))
        self.assertEqual(env.prompts, [])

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
                                               "FACTORY_DEPLOY_RUNNER": "deploy-runner"})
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
        self.outcome(env)
        self.assertNotIn(("probe",), env.calls)
        self.assertEqual(env.prompts[0][0], "/coding:resolve-issue 7")

    def test_busy_runner_unit_stops_the_tick_in_shadow_mode(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")], mode="shadow")
        env.on_drive = lambda cwd: (_ for _ in ()).throw(factory.RunnerBusy("not-run", "systemd-run refused its name"))
        self.assertEqual(self.outcome(env), ("STOPPED", "not-run"))
        labels = env.labels(7)
        self.assertNotIn("factory:needs-human", labels)
        self.assertNotIn("factory:claimed", labels)
        self.assertFalse(any(l.startswith("factory:runs:") for l in labels), labels)
        self.assertIn(env.places[0][0], env.removed)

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
        self.assertIn("factory:needs-human", env.labels(7))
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
        self.assertIn(("git", "fetch", "-q", "origin", "+refs/tags/*:refs/tags/*"), env.calls)
        self.assertIn(("probe", "deploy-runner"), env.calls)
        self.assertIsNone(env.deploy_log)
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
        env.issues[1]["labels"].append("factory:state:accepting")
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
        env.issues[1]["labels"].remove("factory:state:accepting")
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, out.strip()), (0, f"deploy: staging runs {SHA[:12]}"))
        env = self.deploy_env()
        env.accepted_log = {"b" * 40, "c" * 40}
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.prompts, env.deploy_log and env.deploy_log[0]), (0, [], "waiting"), out)
        self.assertIn("issue 1 is still being accepted", out)
        env = self.deploy_env()
        env.issues[1]["labels"].append("factory:accept-failed")
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.prompts, env.deploy_log and env.deploy_log[0]), (0, [], "held"), out)
        self.assertIn("issue 1 failed its acceptance check", out)

    def test_deploy_alert_clock_runs_from_the_first_wait_at_a_head(self):
        env = self.deploy_env()
        env.issues[1]["labels"].append("factory:state:accepting")
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.deploy_log), (0, ("waiting", SHA, env.clock)), out)
        start = env.clock
        env.clock += 3600
        env.issues[1]["labels"].append("factory:accept-failed")
        code, out = self.run_main(env, "deploy")
        self.assertEqual((code, env.deploy_log), (0, ("held", SHA, start)), out)
        env.issues[1]["labels"].remove("factory:accept-failed")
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

    def test_cleanup_deletes_only_stale_labels(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:pr:31", "factory:state:accepting", state="closed"),
                       issue(8, "factory:pr:32", "factory:state:done", state="closed")])
        env.repo_labels = ["factory:day:2026-11-18", "factory:day:2026-11-19", "factory:pr:31", "factory:pr:32",
                           "factory:issue", "bug"]
        code, out = self.run_main(env, "cleanup")
        self.assertEqual(code, 0)
        self.assertEqual(env.deleted_labels, ["factory:day:2026-11-18", "factory:pr:32"])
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

    def test_start_history_counts_distinct_items_per_day(self):
        with tempfile.TemporaryDirectory() as git_dir:
            env = factory.Env()
            self.assertEqual(env.starts(git_dir, "2026-11-26"), 0)
            for day, number in (("2026-11-25", 1), ("2026-11-26", 2), ("2026-11-26", 3), ("2026-11-26", 2)):
                env.record_start(git_dir, day, number)
            self.assertEqual(env.starts(git_dir, "2026-11-26"), 2)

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

    def test_deploy_origin_is_the_checked_head_with_its_tags(self):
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
            place = factory.Env().exchange("main", str(repo), [], pinned=True)
            remote = Path(place, "in", "remote").read_text().strip()
            self.assertEqual(remote, str(Path(place, "in", "origin.bundle")))
            refs = subprocess.run(["git", "ls-remote", remote], capture_output=True, text=True, check=True).stdout
            checked = subprocess.run(["git", "-C", str(repo), "rev-parse", "origin/main"], capture_output=True, text=True).stdout.strip()
            tag = subprocess.run(["git", "-C", str(repo), "rev-parse", "refs/tags/v1"], capture_output=True, text=True).stdout.strip()
            self.assertIn(f"{checked}\trefs/heads/main", refs)
            self.assertIn(f"{tag}\trefs/tags/v1", refs)
            self.assertNotIn("refs/remotes/", refs)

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
