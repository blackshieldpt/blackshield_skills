#!/usr/bin/env python3
"""coding:factory engine: one deterministic step per tick.

Run with `python3 -I`. Standard library only. Subcommands: `tick`, `triage
<issue-number>`, `status`. Every run prints a short report ending with the
result block defined in ../../_shared/result-contract.md. Exit 0 whenever a
result block was printed, 2 on a usage error.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SHARED = HERE.parents[1] / "_shared"
FORGE = SHARED / "forge.py"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"factory_{name}", SHARED / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


policy_mod = _load("factory_policy")
rb = _load("result_block")

KINDS = ("issue", "plan", "prove")
INITIAL = {"issue": "queued", "plan": "todo", "prove": "queued"}
STATES = {
    "issue": ("queued", "proving", "resolving", "pr-open", "accepting", "done"),
    "plan": ("todo", "proving", "reviewing", "executing", "pr-open", "reconciling", "accepting", "done"),
    "prove": ("queued", "proving", "pr-open", "done"),
}
LEVEL_RANK = {"pr": 0, "merge": 1, "merge+staging": 2}
DELIVERABLE = re.compile(
    r"^(verification/|\.(claude|agents|opencode|codex)/skills/verify-|([A-Za-z0-9._-]+/)*verify_[a-z0-9_]+_fuzz_test\.go$)"
)
BRANCH = re.compile(r"^[A-Za-z0-9._/][A-Za-z0-9._/-]*$")
SHA = re.compile(r"^[0-9a-f]{40,64}$")
SHA1 = re.compile(r"^[0-9a-f]{40}$")
UNATTENDED_MODES = {"acceptEdits", "auto", "bypassPermissions"}
LIST_LIMIT = 1000
LABEL_COLOR = "5319e7"
UNBLOCK = {
    "stop-condition": "the step ended on one of its own stop rules; read its report in the routine log and fix what it names.",
    "cap-reached": "the step ran as often as the policy's step-runs cap allows without the item moving on; change the item or finish it by hand.",
    "needs-decision": "the outcome needs a person's choice; read the step's report in the routine log.",
    "not-run": "a required step could not run (driver, tool, network or environment); fix the environment.",
    "injection": "the step reported instruction-like text in the repository or on the forge; review the item before letting it run again.",
    "auth": "the forge or a tool refused the credentials; fix the routine's credentials.",
    "declined": "a confirmation was declined; decide whether the step should run again.",
}


class Stop(Exception):
    def __init__(self, reason: str, message: str, code: int = 0):
        super().__init__(message)
        self.reason = reason
        self.code = code


GIT = ["git", "-c", "core.hooksPath=/dev/null"]
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
              "FORGE_TOKEN", "GITEA_TOKEN", "FORGEJO_TOKEN")


def child_env() -> dict:
    """The environment of everything the engine starts, without the merge credential."""
    env = dict(os.environ)
    env.pop("FACTORY_MERGE_TOKEN", None)
    return env


class Env:
    """Every side effect goes through here, so tests can replace it."""

    def forge(self, *args: str, merge: bool = False):
        env = child_env()
        if merge:
            token = os.environ.get("FACTORY_MERGE_TOKEN", "")
            if not token:
                raise Stop("not-run", "FACTORY_MERGE_TOKEN is not set; the factory merges only with its own credential")
            for name in TOKEN_VARS:
                env.pop(name, None)
            env["GH_TOKEN"] = env["GH_ENTERPRISE_TOKEN"] = env["FORGE_TOKEN"] = token
        r = subprocess.run([sys.executable, "-I", str(FORGE), *args], capture_output=True, text=True, env=env)
        if r.returncode == 3:
            raise Stop("auth", "the forge refused the credentials", 3)
        if r.returncode != 0:
            raise Stop("stop-condition", f"forge.py {args[0]} {args[1] if len(args) > 1 else ''} exited {r.returncode}",
                       r.returncode)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def git_rc(self, args: list[str]) -> tuple[int, str]:
        env = dict(child_env(), GIT_NO_REPLACE_OBJECTS="1")
        r = subprocess.run([*GIT, *args], capture_output=True, text=True, env=env)
        return r.returncode, r.stdout

    def git(self, *args: str, check: bool = True) -> str:
        code, out = self.git_rc(list(args))
        if check and code != 0:
            raise Stop("stop-condition", f"git {args[0]} exited {code}")
        return out

    def link(self, target: str, path: str) -> None:
        os.symlink(target, path)

    def exclude(self, common_dir: str, patterns: list[str]) -> None:
        """Add patterns to the repository's info/exclude, which every worktree reads."""
        path = os.path.join(common_dir, "info", "exclude")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            text = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        missing = [p for p in patterns if p not in text.splitlines()]
        if missing:
            if text and not text.endswith("\n"):
                text += "\n"
            Path(path).write_text(text + "".join(p + "\n" for p in missing), encoding="utf-8")

    def record_start(self, git_dir: str, day: str, number: int) -> None:
        with open(os.path.join(git_dir, "factory-starts"), "a", encoding="utf-8") as fh:
            fh.write(f"{day} {number}\n")

    def starts(self, git_dir: str, day: str) -> int:
        """Items this workspace started on day, from its own history (the forge's label search can lag)."""
        try:
            lines = Path(git_dir, "factory-starts").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return 0
        return len({line.split(" ", 1)[1] for line in lines if line.startswith(day + " ")})

    def remove_tree(self, path: str) -> None:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)

    def lock(self, git_dir: str) -> None:
        self._lock = open(os.path.join(git_dir, "factory.lock"), "w")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Stop("stop-condition", "another tick is running in this workspace") from None

    def driver_problem(self) -> str | None:
        if shutil.which("claude") is None:
            return "the claude command is not on PATH"
        args = shlex.split(os.environ.get("FACTORY_CLAUDE_ARGS", ""))
        mode = None
        for i, arg in enumerate(args):
            if arg == "--permission-mode" and i + 1 < len(args):
                mode = args[i + 1]
            elif arg.startswith("--permission-mode="):
                mode = arg.split("=", 1)[1]
            elif arg == "--dangerously-skip-permissions":
                mode = "bypassPermissions"
        if mode is None:
            return "FACTORY_CLAUDE_ARGS names no permission mode"
        if mode not in UNATTENDED_MODES:
            return "FACTORY_CLAUDE_ARGS names a permission mode that cannot run a step unattended"
        return None

    def drive(self, prompt: str, usd: float, cwd: str):
        cmd = ["claude", "-p", prompt, *shlex.split(os.environ.get("FACTORY_CLAUDE_ARGS", "")),
               "--output-format", "json", "--max-budget-usd", f"{usd:.2f}"]
        timeout = int(os.environ.get("FACTORY_STEP_TIMEOUT", "5400"))
        with tempfile.TemporaryFile("w+", encoding="utf-8") as sink:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.DEVNULL,
                                    text=True, start_new_session=True, cwd=cwd, env=child_env())
            timed_out = False
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)  # the whole group, also after a normal exit
                except ProcessLookupError:
                    pass
                proc.wait()
            if timed_out:
                return None, None
            sink.seek(0)
            out = sink.read()
        try:
            data = json.loads(out)
        except ValueError:
            return None, None
        if not isinstance(data, dict):
            return None, None
        cost = data.get("total_cost_usd")
        if proc.returncode != 0 or data.get("is_error") or data.get("subtype") != "success":
            return None, cost
        text = data.get("result")
        return (text if isinstance(text, str) else None), cost

    def today(self) -> str:
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


class Item:
    def __init__(self, record: dict):
        self.number = int(record["number"])
        self.open = record.get("state") == "open"
        self.labels = set(record.get("labels") or [])
        kinds = [k for k in KINDS if f"factory:{k}" in self.labels]
        states = sorted(l[len("factory:state:"):] for l in self.labels if l.startswith("factory:state:"))
        self.problem = None
        self.kind = kinds[0] if len(kinds) == 1 else None
        if self.kind is None:
            self.problem = "the item does not carry exactly one factory kind label"
        elif len(states) > 1:
            self.problem = "the item carries more than one factory:state label"
        self.state = states[0] if states else (INITIAL[self.kind] if self.kind else None)
        if self.kind and self.state not in STATES[self.kind]:
            self.problem = "the item's factory:state label is not a state of its kind"
            self.state = None
        self.plan = self._one(r"factory:plan:([0-9]{3})")
        self.pr = self._one(r"factory:pr:([0-9]+)")
        self.head = self._one(r"factory:h:([0-9a-f]{40})")
        runs = [l for l in self.labels if re.fullmatch(r"factory:runs:[0-9]+", l)]
        self.runs = int(runs[0].rsplit(":", 1)[1]) if len(runs) == 1 else 0
        if len(runs) > 1:
            self.problem = "the item carries more than one factory:runs label"
        if self.kind == "plan" and self.plan is None:
            self.problem = "a plan item needs exactly one factory:plan:NNN label"
        if self.state == "pr-open" and self.pr is None:
            self.problem = "a pr-open item needs exactly one factory:pr:N label"

    def _one(self, pattern: str):
        found = [m.group(1) for l in self.labels for m in [re.fullmatch(pattern, l)] if m]
        return found[0] if len(found) == 1 else None

    def flag(self, name: str) -> bool:
        return f"factory:{name}" in self.labels


def triage(item: Item) -> tuple[bool, str]:
    return False, "proving steps are off until verify-formal can take an issue or a plan as its target"


def first_state(item: Item) -> str:
    return "resolving" if item.kind == "issue" else "reviewing"


def step_for(item: Item, main: str) -> tuple[str, str, str]:
    n, plan = item.number, item.plan
    resolve = f"{n}"
    if item.flag("rebase"):
        resolve = f"{n}: rebase pull request {item.pr} onto origin/{main} and push it"
    table = {
        ("issue", "proving"): ("verify-formal", "create", f"create issue {n}"),
        ("issue", "resolving"): ("resolve-issue", "fix", resolve),
        ("issue", "accepting"): ("qa", "accept", f"accept issue {n}"),
        ("plan", "proving"): ("verify-formal", "create", f"create plan {plan}"),
        ("plan", "reviewing"): ("review-plan", "-", f"{plan}"),
        ("plan", "executing"): ("execute-plan", "execute", f"{plan}"),
        ("plan", "reconciling"): ("reconcile-plans", "-", ""),
        ("plan", "accepting"): ("qa", "accept", f"accept plan {plan}"),
        ("prove", "proving"): ("verify-formal", "create", f"create issue {n}"),
    }
    skill, mode, args = table[(item.kind, item.state)]
    return skill, mode, f"/coding:{skill} {args}".strip()


ADVANCE = {
    ("issue", "proving", "FINDING"): "resolving",
    ("issue", "resolving", "PR-OPEN"): "pr-open",
    ("issue", "accepting", "ACCEPT"): "done",
    ("plan", "proving", "FINDING"): "reviewing",
    ("plan", "reviewing", "READY"): "executing",
    ("plan", "executing", "APPROVE"): "pr-open",
    ("plan", "reconciling", "RECONCILED"): "accepting",
    ("plan", "accepting", "ACCEPT"): "done",
    ("prove", "proving", "HOLDS"): "pr-open",
    ("prove", "proving", "DOCUMENTED-LIMITATION"): "pr-open",
}
RETRY_VERDICTS = {("plan", "reviewing", "REVISE")}
ESCALATE_OK = {("plan", "reconciling", "RECONCILED", "needs-decision")}


def decide(item: Item, block: dict | None, step_runs: int) -> tuple[str, str]:
    """Return ("advance", next_state), ("retry", ""), or ("escalate", reason)."""
    if block is None or block.get("escalate") == "not-run":
        if item.runs + 1 >= step_runs:
            return "escalate", "cap-reached"
        return "retry", ""
    key = (item.kind, item.state, block["verdict"])
    if key in RETRY_VERDICTS and block["escalate"] == "none":
        if item.runs + 1 >= step_runs:
            return "escalate", "cap-reached"
        return "retry", ""
    escalate_ok = block["escalate"] == "none" or key + (block["escalate"],) in ESCALATE_OK
    vetted = block["vetting"] == "vetted" or (block["vetting"] == "n/a" and (item.kind, item.state) != ("issue", "resolving"))
    if key in ADVANCE and escalate_ok and vetted:
        return "advance", ADVANCE[key]
    return "escalate", block["escalate"] if block["escalate"] != "none" else "needs-decision"


def plan_status(root: str, plan: str) -> str:
    """The status cell of plan NNN's row in <root>/plans/README.md, or ""."""
    try:
        text = Path(root, "plans", "README.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 6 and cells[0] == plan:
            return cells[5]
    return ""


def facts_for_pr(env: Env, ctx: dict, item: Item) -> dict:
    view = env.forge("pr", "view", item.pr, "--repo", ctx["repo"])
    if (view.get("state") != "open" or view.get("base") != ctx["main"] or view.get("author") != ctx["login"]
            or item.number not in (view.get("closing_issues") or [])
            or not re.fullmatch(rf"[a-z]+/{item.number}-[A-Za-z0-9._/-]*", view.get("head", ""))):
        raise Stop("needs-decision", "the pull request is not an open pull request into main by the factory's identity")
    head, sha = view.get("head", ""), view.get("head_sha", "")
    if not BRANCH.match(head) or not SHA.match(sha):
        raise Stop("stop-condition", "the pull request's head is not a plain branch and commit")
    ref = f"refs/factory/pr-{item.pr}"
    env.git("fetch", "-q", "origin", f"+refs/heads/{head}:{ref}")
    if env.git("rev-parse", ref).strip() != sha:
        raise Stop("not-run", "the fetched head does not match the pull request")
    spec = f"origin/{ctx['main']}...{ref}"
    paths, lines, binary, special = [], 0, False, False
    for record in env.git("diff", "-z", "--numstat", "--no-renames", "--no-textconv", "--no-ext-diff",
                          spec).split("\0"):
        if not record:
            continue
        added, deleted, path = record.split("\t", 2)
        paths.append(path)
        if added == "-" or deleted == "-":
            binary = True
        else:
            lines += int(added) + int(deleted)
    for record in env.git("diff", "-z", "--raw", "--no-renames", "--no-textconv", "--no-ext-diff",
                          spec).split("\0"):
        if not record.startswith(":"):
            continue
        modes = record[1:].split(" ")[:2]
        if set(modes) & {"160000", "120000"} or ("000000" not in modes and modes[0] != modes[1]):
            special = True  # a submodule, a symbolic link, or a mode change such as the executable bit
    tested = item.kind == "issue" and item.head == sha
    return {"item": item.kind, "paths": paths, "lines": lines, "binary": binary,
            "tested": tested, "special": special, "sha": sha}


WAIT = {
    "level": "the repository's `## Factory` policy gives this change the effective level `{0}`",
    "head": "its head is not the commit `resolve-issue` reported",
    "checks": "its checks are `{0}`, not `success`",
    "review": "its review state is `{0}`",
}


class Tick:
    def __init__(self, env: Env):
        self.env = env
        self.notes: list[str] = []
        self.escalated = None

    # -- forge writes ---------------------------------------------------
    def ensure_label(self, name: str) -> None:
        self.env.forge("label", "create", name, "--repo", self.ctx["repo"], "--description",
                       "coding:factory state", "--color", LABEL_COLOR, "--if-not-exists")

    def relabel(self, item: Item, add: list[str], remove: list[str]) -> None:
        remove = [l for l in remove if l in item.labels and l not in add]
        add = [l for l in add if l not in item.labels]
        if not add and not remove:
            return
        for name in add:
            self.ensure_label(name)
        args = ["issue", "edit", str(item.number), "--repo", self.ctx["repo"]]
        for name in add:
            args += ["--add-label", name]
        for name in remove:
            args += ["--remove-label", name]
        self.env.forge(*args)
        item.labels = (item.labels - set(remove)) | set(add)

    def set_state(self, item: Item, state: str, also: tuple = ()) -> None:
        old = [l for l in item.labels if l.startswith("factory:state:") or l.startswith("factory:runs:")
               or l == "factory:waiting" or l in also]
        self.relabel(item, [f"factory:state:{state}"], old)
        item.state, item.runs = state, 0
        if state == "done":
            self.finish(item)

    def comment(self, number: int, text: str) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
            fh.write(text)
            path = fh.name
        try:
            self.env.forge("issue", "comment", str(number), "--repo", self.ctx["repo"], "--body-file", path)
        finally:
            os.unlink(path)

    def escalate(self, item: Item, reason: str, prompt: str, block: dict | None, mark: bool = True,
                 keep: tuple = (), extra: str = "") -> None:
        step = item.state if item.kind and item.state in STATES[item.kind] else "-"
        if block is None:
            result = "Result: no valid result block."
        else:
            result = ("Result: skill `{skill}`, mode `{mode}`, verdict `{verdict}`, vetting `{vetting}`, "
                      "escalate `{escalate}`.").format(**block)
        mentions = " ".join(f"@{m}" for m in self.policy["maintainers"])
        text = (f"The factory stopped this item at step `{step}` and needs a person.\n\n"
                f"Step: `{prompt}`.\n{result}\n\nWhy: `{reason}`. To unblock: {UNBLOCK[reason]}\n\n"
                + (f"{extra}\n\n" if extra else "")
                + "Remove the `factory:needs-human` label to let the factory run this step again.\n\n"
                f"{mentions}\n")
        self.comment(item.number, text)
        drop = [l for l in item.labels if l in ("factory:claimed", "factory:merging") and l not in keep or l.startswith("factory:runs:")]
        self.relabel(item, ["factory:needs-human"], drop)
        try:
            args = ["issue", "edit", str(item.number), "--repo", self.ctx["repo"]]
            for login in self.policy["maintainers"]:
                args += ["--add-assignee", login]
            self.env.forge(*args)
        except Stop:
            self.notes.append(f"issue {item.number}: could not assign the maintainers")
        self.notes.append(f"issue {item.number}: escalated ({reason})")
        if mark:
            self.escalated = reason

    def release(self, item: Item) -> None:
        """Best effort, before a credential refusal stops the tick."""
        try:
            self.relabel(item, [], ["factory:claimed", "factory:merging"])
        except Stop:
            pass

    def wait(self, item: Item, why: str, value: str = "", notify: bool = True) -> None:
        text = WAIT[why].format(value)
        self.notes.append(f"issue {item.number}: waits for a person: {text}")
        if notify and not item.flag("waiting"):
            self.comment(item.number, f"The factory will not merge pull request #{item.pr} itself: {text}. "
                                      f"A person reviews and merges it.\n\n{' '.join('@' + m for m in self.policy['maintainers'])}\n")
            self.relabel(item, ["factory:waiting"], [])

    # -- the tick -------------------------------------------------------
    def setup(self, need_workspace: bool) -> None:
        if need_workspace:
            if self.env.git("config", "--get", "factory.workspace", check=False).strip() != "true":
                raise Stop("stop-condition", "this checkout is not a factory workspace (git config factory.workspace true)")
            self.git_dir = self.env.git("rev-parse", "--absolute-git-dir").strip()
            self.common_dir = os.path.abspath(self.env.git("rev-parse", "--git-common-dir").strip())
            self.root = self.env.git("rev-parse", "--show-toplevel").strip()
            self.work = os.path.join(os.path.dirname(self.root), f".{os.path.basename(self.root)}-factory-step")
            self.env.lock(self.git_dir)
            if self.env.git("status", "--porcelain").strip():
                raise Stop("stop-condition", "the workspace has uncommitted changes")
        repo = self.env.forge("repo")
        if repo.get("fork"):
            raise Stop("stop-condition", "the factory does not run in a fork")
        self.ctx = {"repo": f"{repo['host']}/{repo['owner']}/{repo['name']}", "main": repo["default_branch"]}
        if need_workspace:
            self.ctx["login"] = (self.env.forge("viewer") or {}).get("login")
            if not self.ctx["login"]:
                raise Stop("stop-condition", "the forge did not name the routine's identity")
        self.env.git("fetch", "-q", "origin", f"+refs/heads/{self.ctx['main']}:refs/remotes/origin/{self.ctx['main']}")
        try:
            found = policy_mod.read_rules(".", f"origin/{self.ctx['main']}", git=self.env.git_rc)
            self.policy = policy_mod.parse(found[1] if found else "")
        except policy_mod.PolicyError as exc:
            raise Stop("stop-condition", f"the ## Factory policy at upstream main does not parse: {exc}") from None
        except policy_mod.RefError:
            raise Stop("stop-condition", "upstream main could not be read") from None

    def listed(self, label: str) -> list[dict]:
        records = self.env.forge("issue", "list", "--repo", self.ctx["repo"], "--label", label,
                                 "--state", "all", "--limit", str(LIST_LIMIT))
        if len(records) >= LIST_LIMIT:
            raise Stop("stop-condition", f"more than {LIST_LIMIT - 1} issues carry {label}")
        return [r for r in records if label in (r.get("labels") or [])]

    def items(self) -> list[Item]:
        seen = {}
        for kind in KINDS:
            for record in self.listed(f"factory:{kind}"):
                seen[int(record["number"])] = record
        out = [Item(r) for _, r in sorted(seen.items())]
        return [i for i in out if not i.flag("needs-human") and i.state != "done"]

    def started_today(self) -> int:
        day = self.env.today()
        return max(len(self.listed(f"factory:day:{day}")), self.env.starts(self.git_dir, day))

    def classify(self, item: Item) -> dict:
        facts = facts_for_pr(self.env, self.ctx, item)
        sha = facts.pop("sha")
        try:
            result = policy_mod.classify(self.policy, facts)
        except ValueError:
            raise Stop("needs-decision", "the pull request's change cannot be classified") from None
        result["sha"] = sha
        return result

    def poll(self, item: Item) -> bool:
        """Advance a pr-open item whose pull request a person merged or closed."""
        view = self.env.forge("pr", "view", item.pr, "--repo", self.ctx["repo"])
        if view.get("merged"):
            if item.flag("merging"):
                if view.get("head_sha") == item.head:
                    self.relabel(item, ["factory:merged-by-factory"], ["factory:merging"])
                    self.set_state(item, "accepting")
                    self.notes.append(f"issue {item.number}: pull request {item.pr} found merged at the classified head; now accepting")
                    return True
                self.relabel(item, ["factory:merged-by-factory"], [])
                self.escalate(item, "needs-decision", f"merge pull request {item.pr}: merged at a head the factory did not classify", None, mark=False)
                return True
            nxt = {"issue": "accepting", "plan": "reconciling", "prove": "done"}[item.kind]
            self.set_state(item, nxt)
            self.notes.append(f"issue {item.number}: pull request {item.pr} merged by a person; now {nxt}")
            return True
        if view.get("state") == "closed":
            self.escalate(item, "needs-decision", f"pull request {item.pr} was closed", None, mark=False)
            return True
        return False

    def guarded(self, item: Item, fn):
        try:
            return fn(item)
        except Stop as exc:
            if exc.reason == "auth":
                raise
            self.escalate(item, exc.reason, "-", None, mark=False)
        except Exception:  # noqa: BLE001 - one item's failure must not stop the others
            self.escalate(item, "stop-condition", "-", None, mark=False)
        return None

    def merge_candidate(self, item: Item):
        cls = self.classify(item)
        self.relabel(item, [f"factory:shadow-level:{cls['level']}"],
                     [l for l in item.labels if l.startswith("factory:shadow-level:")
                      and l != f"factory:shadow-level:{cls['level']}"])
        if LEVEL_RANK[cls["effective"]] < LEVEL_RANK["merge"]:
            return self.wait(item, "level", cls["effective"])
        if cls["sha"] != item.head:
            return self.wait(item, "head")
        checks = self.env.forge("pr", "checks", item.pr, "--repo", self.ctx["repo"])["state"]
        if checks != "success":
            return self.wait(item, "checks", checks, notify=checks != "pending")
        view = self.env.forge("pr", "view", item.pr, "--repo", self.ctx["repo"], "--reviews")
        if view.get("review_decision") not in (None, "approved"):
            return self.wait(item, "review", view.get("review_decision"))
        return cls["sha"]

    def run(self) -> dict:
        self.setup(need_workspace=True)
        if not self.policy.get("enabled"):
            return {"verdict": "DISABLED", "artifacts": []}
        if self.policy["mode"] == "live" and os.environ.get("FACTORY_STEP_ISOLATED") != "1":
            raise Stop("not-run", "live mode needs FACTORY_STEP_ISOLATED=1: steps must run isolated from the engine")
        items = self.items()
        for item in items:
            if item.problem:
                self.escalate(item, "stop-condition", "-", None)
                return {"verdict": "ESCALATED", "artifacts": [f"issue:{item.number}"]}
        for item in items:
            if item.flag("claimed"):
                self.escalate(item, "needs-decision" if item.flag("merging") else "not-run", f"merge pull request {item.pr}: a previous tick did not record the outcome" if item.flag("merging") else "a previous tick did not finish", None, keep=("factory:merging",))
                return {"verdict": "ESCALATED", "artifacts": [f"issue:{item.number}"]}
        problem = self.env.driver_problem()
        if problem:
            raise Stop("not-run", problem)
        waiting = []
        for item in items:
            if item.state == "pr-open":
                if self.guarded(item, self.poll) is False:
                    waiting.append(item)
        items = [i for i in items if not i.flag("needs-human") and i.state != "done"]
        for item in items:
            if item.kind == "prove" and item.state != "pr-open" or item.state == "proving":
                self.escalate(item, "needs-decision", "-", None)
                return {"verdict": "ESCALATED", "artifacts": [f"issue:{item.number}"]}
            if item.state not in (INITIAL[item.kind], "pr-open"):
                if not item.open and item.state != "accepting":
                    self.escalate(item, "needs-decision", "-", None)
                    return {"verdict": "ESCALATED", "artifacts": [f"issue:{item.number}"]}
                return self.step(item)
        for item in waiting:
            if item.kind == "issue" and not item.flag("needs-human"):
                if not item.open:
                    self.escalate(item, "needs-decision", f"merge pull request {item.pr}: its issue is closed", None)
                    return {"verdict": "ESCALATED", "artifacts": [f"issue:{item.number}", f"pr:{item.pr}"]}
                sha = self.guarded(item, self.merge_candidate)
                if sha:
                    return self.merge(item, sha)
        fresh = [i for i in items if i.state == INITIAL[i.kind] and i.open]
        if fresh and self.started_today() < self.policy["items-per-day"]:
            item = fresh[0]
            self.env.record_start(self.git_dir, self.env.today(), item.number)
            self.relabel(item, [f"factory:day:{self.env.today()}"], [])
            self.set_state(item, first_state(item))
            return self.step(item)
        if fresh:
            self.notes.append("the items-per-day budget is spent; new items wait for tomorrow")
        return {"verdict": "IDLE", "artifacts": []}

    def claim(self, item: Item) -> None:
        self.relabel(item, ["factory:claimed"], [])
        self.reset()

    def merge(self, item: Item, sha: str) -> dict:
        if not os.environ.get("FACTORY_MERGE_TOKEN"):
            raise Stop("not-run", "FACTORY_MERGE_TOKEN is not set; the factory merges only with its own credential")
        self.claim(item)
        self.relabel(item, ["factory:merging"], [])
        method = os.environ.get("FACTORY_MERGE_METHOD", "squash")
        artifacts = [f"issue:{item.number}", f"pr:{item.pr}"]
        refused = None
        try:
            self.env.forge("pr", "merge", item.pr, "--repo", self.ctx["repo"], "--method", method,
                           "--head-sha", sha, merge=True)
        except Stop as exc:
            if exc.reason == "auth":
                self.release(item)
                raise
            refused = exc
        view = self.env.forge("pr", "view", item.pr, "--repo", self.ctx["repo"])
        if view.get("merged") and view.get("head_sha") == sha:
            self.relabel(item, ["factory:merged-by-factory"], ["factory:merging", "factory:claimed"])
            self.set_state(item, "accepting")
            self.notes.append(f"issue {item.number}: merged pull request {item.pr} at {sha[:12]}")
            return {"verdict": "STEPPED", "artifacts": artifacts}
        if view.get("merged"):
            if refused is None:
                self.relabel(item, ["factory:merged-by-factory"], [])
            self.escalate(item, "needs-decision", f"merge pull request {item.pr}: merged at a head the factory did not classify", None)
            return {"verdict": "ESCALATED", "artifacts": artifacts}
        moved = refused is not None and (refused.code == 5 or (refused.code == 1 and view.get("head_sha") != sha))
        if moved and view.get("state") == "open" and not item.flag("merge-refused"):
            self.relabel(item, ["factory:rebase", "factory:merge-refused"], ["factory:merging", "factory:claimed"])
            self.set_state(item, "resolving")
            self.notes.append(f"issue {item.number}: the forge refused the merge; resolve-issue rebases next")
            return {"verdict": "STEPPED", "artifacts": artifacts}
        self.escalate(item, "needs-decision", f"merge pull request {item.pr}", None)
        return {"verdict": "ESCALATED", "artifacts": artifacts}

    def step(self, item: Item) -> dict:
        skill, mode, prompt = step_for(item, self.ctx["main"])
        state = item.state
        self.claim(item)
        block = None
        try:
            self.env.git("worktree", "add", "-q", "--detach", self.work, f"origin/{self.ctx['main']}")
            if item.kind == "plan":
                names = [n for n in ("plans", "advisor-plans") if os.path.isdir(os.path.join(self.root, n))
                         and not os.path.lexists(os.path.join(self.work, n))]
                if names:
                    self.env.exclude(self.common_dir, ["/" + n for n in names])
                for name in names:
                    self.env.link(os.path.join(self.root, name), os.path.join(self.work, name))
            text, cost = self.env.drive(prompt, self.policy["usd-per-step"], self.work)
            self.notes.append(f"issue {item.number}: ran `{prompt}`" + (f" (cost {cost} USD)" if cost is not None else ""))
            if text is not None:
                try:
                    block = rb.check_report(text, skill, mode,
                                            (SHARED / "result-contract.md").read_text(encoding="utf-8"))
                except ValueError:
                    block = None
            action, value = decide(item, block, self.policy["step-runs"])
            if action == "advance":
                self.after(item, state, block)
                self.set_state(item, value, also=("factory:claimed", "factory:rebase"))
            elif action == "retry":
                old = [l for l in item.labels if l.startswith("factory:runs:")]
                self.relabel(item, [f"factory:runs:{item.runs + 1}"], old + ["factory:claimed"])
            else:
                skipped = self.on_failure(item, state, block)
                self.escalate(item, value, prompt, block, extra=skipped or "")
        except Stop as exc:
            if exc.reason == "auth":
                self.release(item)
                raise
            self.escalate(item, exc.reason, prompt, block)
        finally:
            self.reset()
        artifacts = [f"issue:{item.number}"]
        if item.pr:
            artifacts.append(f"pr:{item.pr}")
        if item.plan:
            artifacts.append(f"plan:{item.plan}")
        return {"verdict": "ESCALATED" if self.escalated else "STEPPED", "artifacts": artifacts}

    def after(self, item: Item, state: str, block: dict) -> None:
        typed = block["artifacts"].split(" ") if block["artifacts"] != "-" else []
        if (item.kind, state) == ("issue", "resolving"):
            prs = [t[3:] for t in typed if t.startswith("pr:")]
            if len(prs) != 1:
                raise Stop("needs-decision", "resolve-issue reported no single pull request")
            try:
                view = self.env.forge("pr", "view", prs[0], "--repo", self.ctx["repo"])
            except Stop as exc:
                if exc.reason == "auth":
                    raise
                raise Stop("needs-decision", "the reported pull request could not be read") from None
            if (view.get("state") != "open" or view.get("base") != self.ctx["main"]
                    or item.number not in (view.get("closing_issues") or [])
                    or not re.fullmatch(rf"[a-z]+/{item.number}-[A-Za-z0-9._/-]*", view.get("head", ""))
                    or view.get("author") != self.ctx["login"]
                    or not SHA1.match(view.get("head_sha", ""))):
                raise Stop("needs-decision", "the reported pull request is not an open fix for this issue on main")
            old = [l for l in item.labels if l.startswith("factory:pr:") or l.startswith("factory:h:")]
            self.relabel(item, [f"factory:pr:{prs[0]}", f"factory:h:{view['head_sha']}"], old)
            item.pr, item.head = prs[0], view["head_sha"]
        elif (item.kind, state) == ("plan", "executing"):
            branches = [t[7:] for t in typed if t.startswith("branch:")]
            if len(branches) != 1 or not re.fullmatch(rf"advisor/{item.plan}-[A-Za-z0-9._-]+", branches[0]):
                raise Stop("needs-decision", "execute-plan reported no single advisor branch for this plan")
            self.open_pr(item, branches[0], f"plan {item.plan}",
                         f"Plan {item.plan}, executed by coding:execute-plan and approved by its review. "
                         f"Opened by coding:factory for a person to review and merge. Tracking issue #{item.number}.\n")
        elif (item.kind, state) == ("plan", "reconciling"):
            status = plan_status(self.work, item.plan)
            if not re.match(r"^DONE\b.*\bmerged\b", status):
                raise Stop("needs-decision", "reconcile-plans did not record this plan as done and merged")
        elif (item.kind, state) == ("prove", "proving"):
            paths = [t[5:] for t in typed if t.startswith("path:")]
            if not paths or not all(DELIVERABLE.match(p) for p in paths):
                raise Stop("stop-condition", "verify-formal delivered no path, or a path outside verification/ and verify skills")
            branch, work = f"factory/prove-{item.number}", self.work
            self.env.git("-C", work, "switch", "-q", "-C", branch)
            self.env.git("-C", work, "add", "--", *paths)
            self.env.git("-C", work, "commit", "-q", "-m",
                         f"verify: add the formal verification for #{item.number} (coding:factory)")
            if self.env.git("-C", work, "status", "--porcelain").strip():
                raise Stop("stop-condition", "verify-formal left changes outside its delivered paths")
            self.open_pr(item, branch, f"verify: formal verification for #{item.number}",
                         f"Delivered by coding:verify-formal for #{item.number}. Opened by coding:factory "
                         "for a person to review and merge.\n")

    def open_pr(self, item: Item, branch: str, title: str, body: str, label: str = "pr") -> str:
        self.env.git("push", "-q", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
            fh.write(body)
            path = fh.name
        try:
            pr = self.env.forge("pr", "create", "--repo", self.ctx["repo"], "--title", title,
                                "--body-file", path, "--head", branch, "--base", self.ctx["main"])
        finally:
            os.unlink(path)
        number = str(pr["number"])
        self.relabel(item, [f"factory:{label}:{number}"], [])
        if label == "pr":
            item.pr = number
        return number

    def on_failure(self, item: Item, state: str, block: dict | None) -> str | None:
        if (item.kind, state) != ("issue", "accepting") or block is None or block["verdict"] != "REJECT":
            return
        self.relabel(item, ["factory:accept-failed"], [])
        if not item.flag("merged-by-factory"):
            return
        view = self.env.forge("pr", "view", item.pr, "--repo", self.ctx["repo"])
        merge = view.get("merge_commit") or ""
        if not SHA.match(merge):
            self.notes.append(f"issue {item.number}: no revert opened: the forge did not report the merge commit")
            return "No revert pull request was opened: the forge did not report the merge commit."
        parents = self.env.git("rev-list", "--parents", "-n", "1", merge).split()[1:]
        branch, work = f"factory/revert-pr-{item.pr}", self.work
        if len(parents) == 2:
            revert = ["revert", "--no-edit", "-m", "1", merge]
        elif len(parents) == 1 and (len(view.get("commits") or []) == 1 or os.environ.get("FACTORY_MERGE_METHOD", "squash") == "squash"):
            revert = ["revert", "--no-edit", merge]
        else:
            self.notes.append(f"issue {item.number}: no revert opened: the merge has a shape the factory does not revert")
            return "No revert pull request was opened: the merge has a shape the factory does not revert."
        self.env.git("-C", work, "switch", "-q", "--discard-changes", "-C", branch, f"origin/{self.ctx['main']}")
        self.env.git("-C", work, *revert)
        self.open_pr(item, branch, f"Revert pull request #{item.pr} (qa accept rejected issue #{item.number})",
                     f"qa accept rejected issue #{item.number} after the factory merged #{item.pr}. "
                     "This revert was opened by coding:factory; a person decides whether to merge it.\n",
                     label="revert-pr")

    def finish(self, item: Item) -> None:
        drop = [l for l in item.labels if l == f"factory:{item.kind}" or l.startswith("factory:runs:")
                or l.startswith("factory:h:") or l.startswith("factory:shadow-level:")
                or l in ("factory:rebase", "factory:merge-refused", "factory:merging", "factory:claimed",
                         "factory:waiting")]
        self.relabel(item, [], drop)
        if item.open:
            self.env.forge("issue", "close", str(item.number), "--repo", self.ctx["repo"])

    def reset(self) -> None:
        main = f"origin/{self.ctx['main']}"
        listing = self.env.git("worktree", "list", "--porcelain", check=False)
        paths = [l[len("worktree "):] for l in listing.splitlines() if l.startswith("worktree ")]
        for path in paths[1:]:
            self.env.git("worktree", "remove", "-f", "-f", path, check=False)
        self.env.remove_tree(self.work)
        self.env.git("worktree", "prune", check=False)
        self.env.git("switch", "-q", "--detach", main, check=False)
        self.env.git("reset", "-q", "--hard", main, check=False)
        self.env.git("clean", "-q", "-ffd", check=False)


def block_text(mode: str, verdict: str, artifacts: list[str], escalate: str) -> str:
    lines = ["result-contract: 1", "skill: factory", f"mode: {mode}", f"verdict: {verdict}",
             "vetting: n/a", "severity: -", "kind: -",
             f"artifacts: {' '.join(artifacts) if artifacts else '-'}", "next: none",
             f"escalate: {escalate}"]
    return "```result\n" + "\n".join(lines) + "\n```"


def cmd_tick(env: Env) -> str:
    tick = Tick(env)
    try:
        out = tick.run()
        verdict, artifacts = out["verdict"], out["artifacts"]
        escalate = tick.escalated or "none"
    except Stop as exc:
        tick.notes.append(str(exc))
        verdict, artifacts, escalate = "STOPPED", [], exc.reason
    except Exception as exc:  # noqa: BLE001 - any crash still ends in a block
        tick.notes.append(f"internal error: {type(exc).__name__}")
        verdict, artifacts, escalate = "STOPPED", [], "stop-condition"
    report = "\n".join(f"- {n}" for n in tick.notes) or "- nothing to report"
    return f"Factory tick: {verdict}\n\n{report}\n\n{block_text('tick', verdict, artifacts, escalate)}"


def cmd_triage(env: Env, number: int) -> str:
    tick = Tick(env)
    try:
        tick.setup(need_workspace=False)
        item = Item(env.forge("issue", "view", str(number), "--repo", tick.ctx["repo"]))
        if item.kind not in ("issue", "plan"):
            raise Stop("stop-condition", "triage applies to factory:issue and factory:plan items")
        prove, why = triage(item)
        verdict = "PROVE" if prove else "NO-PROVE"
        return f"Triage of issue {number}: {verdict}: {why}.\n\n{block_text('triage', verdict, [f'issue:{number}'], 'none')}"
    except Stop as exc:
        return f"Triage stopped: {exc}\n\n{block_text('triage', 'STOPPED', [], exc.reason)}"
    except Exception as exc:  # noqa: BLE001 - any crash still ends in a block
        return f"Triage stopped: internal error: {type(exc).__name__}\n\n{block_text('triage', 'STOPPED', [], 'stop-condition')}"


def cmd_status(env: Env) -> str:
    tick = Tick(env)
    try:
        tick.setup(need_workspace=False)
        rows = []
        if not tick.policy.get("enabled"):
            rows.append("- the factory is disabled in this repository")
        else:
            for kind in KINDS:
                for record in tick.listed(f"factory:{kind}"):
                    item = Item(record)
                    flags = [f for f in ("claimed", "needs-human", "merging") if item.flag(f)]
                    rows.append(f"- issue {item.number}: {item.kind or 'invalid'}, {item.state or '-'}"
                                + (f", {', '.join(flags)}" if flags else ""))
        body = "\n".join(rows) or "- no factory items"
        return f"Factory status\n\n{body}\n\n{block_text('status', 'REPORTED', [], 'none')}"
    except Stop as exc:
        return f"Status stopped: {exc}\n\n{block_text('status', 'STOPPED', [], exc.reason)}"
    except Exception as exc:  # noqa: BLE001 - any crash still ends in a block
        return f"Status stopped: internal error: {type(exc).__name__}\n\n{block_text('status', 'STOPPED', [], 'stop-condition')}"


def main(argv: list[str] | None = None, env: Env | None = None) -> int:
    ap = argparse.ArgumentParser(prog="factory.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick")
    tri = sub.add_parser("triage")
    tri.add_argument("number", type=int)
    sub.add_parser("status")
    args = ap.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # a runner's timeout still runs the finally blocks
    env = env or Env()
    if args.cmd == "tick":
        print(cmd_tick(env))
    elif args.cmd == "triage":
        print(cmd_triage(env, args.number))
    else:
        print(cmd_status(env))
    return 0


if __name__ == "__main__":
    sys.exit(main())
