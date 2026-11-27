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
                 policy=None, checks="success", review=None, merge_error=None, leak=()):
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

    def today(self):
        return "2026-11-26"

    def lock(self, git_dir):
        self.calls.append(("lock", git_dir))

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

    def drive(self, prompt, usd, cwd):
        self.prompts.append((prompt, usd, cwd))
        if self.on_drive:
            self.on_drive(cwd)
        return (self.replies.pop(0) if self.replies else None), 0.5

    def git(self, *args, check=True):
        if args[0] == "-C":
            args = args[2:]
        self.calls.append(("git",) + args)
        if args[:2] == ("config", "--get"):
            return self.workspace + "\n"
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
        return ""

    def git_rc(self, args):
        self.calls.append(("git",) + tuple(args))
        if args[0] == "rev-parse":
            return 0, SHA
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
        self.assertEqual(env.prompts, [("/coding:resolve-issue 7", 7.5, work)])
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

    def test_merge_refusal_reads_the_pull_request_first(self):
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=1)
        self.assertEqual(self.outcome(env), ("ESCALATED", "needs-decision"))
        self.assertNotIn("factory:rebase", env.labels(7))
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=1)
        env.on_merge = lambda: env.prs["31"].update(head_sha="9" * 40)
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:rebase", env.labels(7))
        env = FakeEnv([pr_open()], prs={"31": pr()}, merge_error=1)
        env.on_merge = lambda: env.prs["31"].update(merged=True, state="merged")
        self.assertEqual(self.outcome(env), ("STEPPED", "none"))
        self.assertIn("factory:state:accepting", env.labels(7))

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
        env = FakeEnv([pr_open(7, HEAD, "factory:merging")], prs={"31": pr(merged=True, state="merged")},
                      replies=[block("qa", "accept", "ACCEPT", "sha:" + SHA + " issue:7") + "QA-VERDICT: accept ACCEPT " + SHA + "\n"])
        self.tick(env)
        labels = env.labels(7)
        self.assertNotIn("factory:needs-human", labels)
        self.assertNotIn("factory:merging", labels)
        self.assertIn("factory:merged-by-factory", labels)
        self.assertEqual(env.comments, {})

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

    def test_reject_after_factory_merge_opens_revert(self):
        env = FakeEnv([issue(7, "factory:issue", "factory:state:accepting", "factory:pr:31", "factory:merged-by-factory")],
                      prs={"31": pr(merged=True, state="merged", merge_commit="b" * 40, commits=["c"])},
                      replies=[block("qa", "accept", "REJECT", "sha:" + SHA) + "QA-VERDICT: accept REJECT " + SHA + "\n"])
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
        self.tick(env)
        self.assertIn(("git", "revert", "--no-edit", "b" * 40), env.calls)
        self.assertIn("factory:revert-pr:90", env.labels(7))
        env = FakeEnv([issue(7, *labels)], prs={"31": pr(merged=True, state="merged")}, replies=[reply])
        self.tick(env)
        self.assertEqual(env.created_prs, [])
        self.assertIn("No revert pull request was opened", env.comments[7][0])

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

    def test_ignored_plans_are_linked_into_plan_steps_only(self):
        env = FakeEnv([issue(9, "factory:plan", "factory:plan:036", "factory:state:reviewing")])
        Path(env.root, "plans").mkdir()
        self.tick(env)
        self.assertEqual(env.excluded, [(env.git_dir, ["/plans"])])
        self.assertEqual(env.links, [(os.path.join(env.root, "plans"), os.path.join(env.work, "plans"))])
        env = FakeEnv([issue(7, "factory:issue", "factory:state:resolving")])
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

                def write(cwd, status=status):
                    Path(cwd, "plans").mkdir(parents=True)
                    Path(cwd, "plans", "README.md").write_text(f"| 036 | x | P2 | M | 035 | {status} | — |\n")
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


class HostTest(unittest.TestCase):
    """The real Env against temporary directories."""

    def test_second_lock_stops(self):
        with tempfile.TemporaryDirectory() as git_dir:
            first, second = factory.Env(), factory.Env()
            first.lock(git_dir)
            with self.assertRaises(factory.Stop) as caught:
                second.lock(git_dir)
            self.assertEqual(caught.exception.reason, "stop-condition")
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
                mock.patch.object(factory, "cmd_status", return_value="status"), \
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
