#!/usr/bin/env python3
"""coding:factory engine: one deterministic step per tick.

Run with `python3 -I`. Standard library only. Skill subcommands: `tick`,
`triage <issue-number>`, `status`; each prints a short report ending with the
result block defined in ../../_shared/result-contract.md. Runtime subcommands,
run by the host's timers (references/runtime.md): `routine <name>`, `deploy`,
`deploy-record <report>`, `cleanup`, and the operator's `release <issue-number>`; each
prints a short report without a block.
Exit 75 when another run holds the workspace lock, 1 when a run stopped (a
skill subcommand whose verdict is `STOPPED` or that printed no result block, or a
runtime subcommand that did not finish), 2 on a usage error, 0 otherwise.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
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
EVENTS_TOO_MANY = 6  # forge.py's exit status for an issue with more label events than it reads
LABEL_COLOR = "5319e7"
PLAN_DIRS = ("plans", "advisor-plans")
PLAN_FILE = re.compile(r"^(?:archive/)?[A-Za-z0-9][A-Za-z0-9._-]*\.md$")
PLAN_MAX = 1 << 20
PLAN_TOTAL_MAX = 32 << 20
PLAN_COUNT_MAX = 1000
BUNDLE_MAX = 1 << 30
GIT_MIN = (2, 46)
BUSY = 75
RUNNER_GRACE = 600
HOLD_ALERT = 24 * 3600
ROUTINES = {
    "qa-main": ("qa", "main", "/coding:qa main", False),
    "improve": ("improve", "audit", "/coding:improve", True),
}
DEPLOY_PROMPT = "/coding:qa gate deploy"
DEPLOYED_TAG = "factory-staging-deployed"
STALE_DAYS = 7
CLEANUP_MAX = 50
ITEM_LABEL = re.compile(r"^factory:(pr|revert-pr|plan|h|runs|shadow-level):[A-Za-z0-9+._-]+$")
KIND_LABELS = {f"factory:{k}" for k in KINDS}
FLAGS = ("claimed", "merging", "rebase", "merge-refused", "waiting", "merged-by-factory", "accept-failed")
FLAG_LABELS = {f"factory:{f}" for f in FLAGS}
DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
PINNED = re.compile(r"factory:(issue|plan|prove|needs-human|plan:[0-9]{3})")  # the labels whose events the engine reads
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


class RunnerBusy(Stop):
    """The step runner did not start the step: its fixed unit name is still loaded by an earlier one."""


GIT = ["git", "-c", "core.hooksPath=/dev/null"]
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
              "FORGE_TOKEN", "GITEA_TOKEN", "FORGEJO_TOKEN")


def copy_back(src: str, dst: str, allow: re.Pattern | None = None, new_only: bool = False) -> list[str]:
    """Copy a step's plan files into the workspace: regular UTF-8 `*.md` files only,
    at the top level or under archive/, at most PLAN_MAX bytes each and PLAN_TOTAL_MAX
    in all; never through a link. allow: only paths it matches; new_only: never over
    an existing file. More than PLAN_COUNT_MAX files, more than PLAN_TOTAL_MAX bytes,
    or a file it cannot read or write stops the copy."""
    copied, seen, total = [], 0, 0
    try:
        for dirpath, _dirnames, filenames in os.walk(src):
            seen += len(filenames)
            if seen > PLAN_COUNT_MAX:
                raise Stop("stop-condition", f"the step left more than {PLAN_COUNT_MAX} files in its plan directories")
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, src)
                if not PLAN_FILE.match(rel) or (allow is not None and not allow.match(rel)):
                    continue
                info = os.lstat(full)
                if not stat.S_ISREG(info.st_mode) or info.st_size > PLAN_MAX:
                    continue
                fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as fh:
                    data = fh.read(PLAN_MAX + 1)
                if len(data) > PLAN_MAX:
                    continue
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                total += len(data)
                if total > PLAN_TOTAL_MAX:
                    raise Stop("stop-condition", f"the step's plan files exceed {PLAN_TOTAL_MAX} bytes")
                target = os.path.join(dst, rel)
                parent = os.path.dirname(target)
                if os.path.islink(dst) or os.path.islink(parent) or os.path.islink(target):
                    continue
                if new_only and os.path.lexists(target):
                    continue
                os.makedirs(parent, exist_ok=True)
                tmp = os.path.join(parent, f".{name}.factory-tmp")
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp)
                out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
                with os.fdopen(out, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, target)
                copied.append(rel)
    except PermissionError:
        raise Stop("stop-condition", "a plan file could not be read or written") from None
    return copied


def item_line(number: int, entry: dict) -> str:
    """One line of the factory-items record: number kind state runs day plan flags escalated."""
    flags = ",".join(f for f in FLAGS if f in entry["flags"]) or "-"
    escalated = "-" if entry["escalated"] is None else str(int(entry["escalated"]))
    return (f"{number} {entry['kind']} {entry['state']} {entry['runs']} {entry['day']} "
            f"{entry['plan'] or '-'} {flags} {escalated}")


def label_line(name: str, label_id: str, when: float) -> str:
    """One line of the factory-labels record: name, the forge's id for it (- once deleted), epoch pinned."""
    return f"{name} {label_id} {int(when)}"


def parse_labels(lines: list[str]) -> dict:
    """Each pinned label's (id, epoch) in the factory-labels record; the last valid line wins."""
    pins = {}
    for line in lines:
        f = line.split(" ")
        if (len(f) == 3 and PINNED.fullmatch(f[0]) and re.fullmatch(r"-|[A-Za-z0-9_=+/-]+", f[1])
                and re.fullmatch(r"[0-9]+", f[2])):
            pins[f[0]] = (f[1], int(f[2]))
    return pins


def parse_items(lines: list[str]) -> dict:
    """Each item's entry in the factory-items record; the last valid line wins."""
    items = {}
    for line in lines:
        f = line.split(" ")
        if (len(f) != 8 or not re.fullmatch(r"[0-9]+", f[0]) or f[1] not in KINDS or f[2] not in STATES[f[1]]
                or not re.fullmatch(r"[0-9]+", f[3]) or not DAY.match(f[4]) or not re.fullmatch(r"-|[0-9]{3}", f[5])
                or not (f[6] == "-" or set(f[6].split(",")) <= set(FLAGS))
                or not re.fullmatch(r"-|[0-9]+", f[7])):
            continue
        items[int(f[0])] = {"kind": f[1], "state": f[2], "runs": int(f[3]), "day": f[4],
                            "plan": None if f[5] == "-" else f[5],
                            "flags": set() if f[6] == "-" else set(f[6].split(",")),
                            "escalated": None if f[7] == "-" else int(f[7])}
    return items


def event_time(text: str) -> float | None:
    try:
        when = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.timestamp()


def child_env() -> dict:
    """The environment of everything the engine starts, without the merge credential."""
    env = dict(os.environ)
    env.pop("FACTORY_MERGE_TOKEN", None)
    return env


def step_out(place: str) -> str:
    """The step's output directory, refused when the step replaced it with a link."""
    out = os.path.join(place, "out")
    if os.path.islink(out) or not os.path.isdir(out):
        raise Stop("stop-condition", "the step replaced its output directory")
    return out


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

    def record_item(self, git_dir: str, line: str) -> None:
        with open(os.path.join(git_dir, "factory-items"), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def item_records(self, git_dir: str) -> dict:
        """The workspace's record of each admitted item: the factory's state, never the labels."""
        try:
            return parse_items(Path(git_dir, "factory-items").read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            return {}

    def record_label(self, git_dir: str, line: str) -> None:
        with open(os.path.join(git_dir, "factory-labels"), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def label_pins(self, git_dir: str) -> dict:
        """The forge id the workspace pinned for each factory label it reads events of, and when."""
        try:
            return parse_labels(Path(git_dir, "factory-labels").read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            return {}

    def runner(self) -> list[str]:
        return shlex.split(os.environ.get("FACTORY_STEP_RUNNER", ""))

    def uid(self) -> int:
        return os.getuid()

    def exchange(self, main: str, root: str, names: list[str], probe: bool = False, pinned: str | None = None) -> str:
        """A directory the step runner reads its input from and writes its output to.
        pinned: the last recorded staging deploy; the step's origin is then a bundle of origin/<main>
        (as <main>) and DEPLOYED_TAG at that commit, so it sees exactly the head the engine checked."""
        url = "" if probe else self.git("remote", "get-url", "origin").strip()
        if re.match(r"^https?://[^/]*@", url):
            raise Stop("stop-condition", "origin's URL carries credentials; use an https URL without them and a credential helper")
        place = tempfile.mkdtemp(prefix="factory-step-", dir=os.environ.get("FACTORY_EXCHANGE_DIR") or None)
        for sub in ("in", "out"):
            os.mkdir(os.path.join(place, sub))
        if not probe:
            self.git("bundle", "create", "-q", os.path.join(place, "in", "main.bundle"), f"refs/remotes/origin/{main}")
            Path(place, "in", "main").write_text(main + "\n", encoding="utf-8")
            if pinned:
                url = os.path.join(place, "in", "origin.bundle")
                self.pin_origin(main, url, pinned)
            Path(place, "in", "remote").write_text(url + "\n", encoding="utf-8")
            Path(place, "in", "plan-dirs").write_text("".join(n + "\n" for n in names), encoding="utf-8")
            for name in names:
                if os.path.isdir(os.path.join(root, name)):
                    shutil.copytree(os.path.join(root, name), os.path.join(place, "in", name), symlinks=True)
        for dirpath, dirnames, filenames in os.walk(place):  # the step identity shares the group
            os.chmod(dirpath, 0o2770)
            for name in filenames:
                if not os.path.islink(os.path.join(dirpath, name)):
                    os.chmod(os.path.join(dirpath, name), 0o660)
        return place

    def pin_origin(self, main: str, path: str, since: str) -> None:
        """Bundle origin/<main> as refs/heads/<main> and one annotated tag, DEPLOYED_TAG, at since, through a
        bare repository the engine owns: qa gate takes that tag as its since-ref, and no tag a step pushed."""
        bare = tempfile.mkdtemp(prefix="factory-origin-")
        try:
            self.git("init", "-q", "--bare", bare)
            self.git("-C", bare, "fetch", "-q", "--no-tags", os.path.abspath("."),
                     f"+refs/remotes/origin/{main}:refs/heads/{main}")
            self.git("-C", bare, "-c", "user.name=coding-factory", "-c", "user.email=coding-factory@localhost",
                     "-c", "tag.gpgSign=false", "tag", "-a", "-m", "the last staging deploy the factory recorded",
                     DEPLOYED_TAG, since)
            self.git("-C", bare, "bundle", "create", "-q", path, "--all")
        finally:
            shutil.rmtree(bare, ignore_errors=True)

    def runner_uid(self, runner: list[str] | None = None) -> int | None:
        """The user id a runner runs a step as, from a probe run."""
        place = self.exchange("", "", [], probe=True)
        try:
            Path(place, "in", "argv.json").write_text(json.dumps({"probe": True}), encoding="utf-8")
            r = subprocess.run([*(self.runner() if runner is None else runner), place], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=120, env=child_env())
            out = r.stdout.strip()
            return int(out) if r.returncode == 0 and out.isdigit() else None
        except (OSError, subprocess.TimeoutExpired):
            return None
        finally:
            self.remove_exchange(place, self.runner() if runner is None else runner)

    def collect(self, place: str, names: list[str], root: str, allow: re.Pattern | None = None,
                new_only: bool = False) -> list[str]:
        out = step_out(place)
        copied = []
        for name in names:
            src = os.path.join(out, name)
            if os.path.isdir(src) and not os.path.islink(src):
                copied += [f"{name}/{rel}" for rel in copy_back(src, os.path.join(root, name), allow, new_only)]
        return copied

    def fetch_branch(self, place: str, branch: str) -> None:
        """Fetch a branch from the step's bundle, through a copy the engine owns."""
        bundle = os.path.join(step_out(place), "heads.bundle")
        try:
            info = os.lstat(bundle)
        except FileNotFoundError:
            raise Stop("needs-decision", "the step left no branch bundle") from None
        if not stat.S_ISREG(info.st_mode) or info.st_size > BUNDLE_MAX:
            raise Stop("stop-condition", "the step's branch bundle is not a regular file within the size cap")
        with tempfile.NamedTemporaryFile(prefix="factory-heads-", suffix=".bundle") as copy:
            fd = os.open(bundle, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as fh:
                size = 0
                while chunk := fh.read(1 << 20):
                    size += len(chunk)
                    if size > BUNDLE_MAX:
                        raise Stop("stop-condition", "the step's branch bundle is not a regular file within the size cap")
                    copy.write(chunk)
            copy.flush()
            self.git("-c", "fetch.fsckObjects=true", "fetch", "-q", "--no-tags", copy.name,
                     f"+refs/heads/{branch}:refs/heads/{branch}")

    def record_merge(self, git_dir: str, commit: str, number: int, level: str) -> None:
        with open(os.path.join(git_dir, "factory-merges"), "a", encoding="utf-8") as fh:
            fh.write(f"{commit} {number} {level}\n")

    def merge_records(self, git_dir: str) -> dict:
        try:
            lines = Path(git_dir, "factory-merges").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return {}
        return {f[0]: (f[1], f[2]) for f in (line.split(" ") for line in lines) if len(f) == 3}

    def record_merge_intent(self, git_dir: str, number: int, pr: str, sha: str) -> None:
        with open(os.path.join(git_dir, "factory-merge-intents"), "a", encoding="utf-8") as fh:
            fh.write(f"{number} {pr} {sha}\n")

    def merge_intents(self, git_dir: str) -> set:
        try:
            lines = Path(git_dir, "factory-merge-intents").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return set()
        return {tuple(f) for f in (line.split(" ") for line in lines) if len(f) == 3}

    def drop_merge_intent(self, git_dir: str, number: int, pr: str, sha: str) -> None:
        """Consume an intent whose merge call returned without merging."""
        path = Path(git_dir, "factory-merge-intents")
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return
        gone = f"{number} {pr} {sha}"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text("".join(line + "\n" for line in lines if line != gone), encoding="utf-8")
        os.replace(tmp, path)

    def record_rejected(self, git_dir: str, number: int, commit: str) -> None:
        with open(os.path.join(git_dir, "factory-rejected"), "a", encoding="utf-8") as fh:
            fh.write(f"{number} {commit}\n")

    def rejected(self, git_dir: str) -> set:
        """Issues whose acceptance check failed; the staging deploy reads this, not the labels."""
        try:
            lines = Path(git_dir, "factory-rejected").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return set()
        return {line.split(" ", 1)[0] for line in lines if line.strip()}

    def record_accepted(self, git_dir: str, commit: str) -> None:
        with open(os.path.join(git_dir, "factory-accepted"), "a", encoding="utf-8") as fh:
            fh.write(f"{commit}\n")

    def accepted(self, git_dir: str) -> set:
        try:
            return set(Path(git_dir, "factory-accepted").read_text(encoding="utf-8").split())
        except FileNotFoundError:
            return set()

    def record_head(self, git_dir: str, number: int, pr: str, sha: str) -> None:
        with open(os.path.join(git_dir, "factory-heads"), "a", encoding="utf-8") as fh:
            fh.write(f"{number} {pr} {sha}\n")

    def heads(self, git_dir: str) -> dict:
        """The pull request and head the engine recorded for each item; the last line wins."""
        try:
            lines = Path(git_dir, "factory-heads").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return {}
        return {int(f[0]): (f[1], f[2]) for f in (line.split(" ") for line in lines) if len(f) == 3 and f[0].isdigit()}

    def deploy_state(self, git_dir: str) -> tuple[str, str, float] | None:
        """(held|failed, head, since) of the last deploy run that did not deploy."""
        try:
            f = Path(git_dir, "factory-deploy-state").read_text(encoding="utf-8").split()
        except FileNotFoundError:
            return None
        return (f[0], f[1], float(f[2])) if len(f) == 3 else ("failed", "-", 0.0)

    def record_deploy_state(self, git_dir: str, state: tuple[str, str, float] | None) -> None:
        path = Path(git_dir, "factory-deploy-state")
        if state is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(f"{state[0]} {state[1]} {state[2]:.0f}\n", encoding="utf-8")

    def now(self) -> float:
        return time.time()

    def plugin_version(self) -> str | None:
        try:
            return json.loads((HERE.parents[2] / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")).get("version")
        except (OSError, ValueError):
            return None

    def git_version(self) -> tuple[int, int]:
        found = re.search(r"(\d+)\.(\d+)", self.git("--version", check=False))
        return (int(found.group(1)), int(found.group(2))) if found else (0, 0)

    def deployed(self, git_dir: str) -> str | None:
        try:
            sha = Path(git_dir, "factory-deployed").read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        return sha if SHA1.match(sha) else None

    def record_deployed(self, git_dir: str, sha: str) -> None:
        Path(git_dir, "factory-deployed").write_text(sha + "\n", encoding="utf-8")

    def remove_tree(self, path: str) -> None:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
            if os.path.lexists(path):
                raise Stop("stop-condition", f"{path} could not be removed")

    def remove_exchange(self, place: str, runner: list[str]) -> None:
        """Remove a step's exchange directory through its runner first (`<runner> --remove <dir>`,
        which runs as root, so nothing the step made unwritable survives), then with the engine's
        own removal, which stops when anything is left."""
        if runner:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run([*runner, "--remove", place], stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=120, env=child_env())
        self.remove_tree(place)

    def lock(self, git_dir: str) -> None:
        self._lock = open(os.path.join(git_dir, "factory.lock"), "w")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("stop-condition", "another run holds this workspace's lock", BUSY) from None
        except OSError as exc:
            raise Stop("stop-condition", f"the workspace's lock could not be taken: {exc.strerror}") from None

    def driver_problem(self) -> str | None:
        runner = self.runner()
        if runner:
            if shutil.which(runner[0]) is None:
                return "the FACTORY_STEP_RUNNER command is not on PATH"
            if not os.path.isdir(os.environ.get("FACTORY_EXCHANGE_DIR", "")):
                return "FACTORY_STEP_RUNNER needs FACTORY_EXCHANGE_DIR, a directory the step identity can use"
            if self.git_version() < GIT_MIN:
                return "the runner needs git 2.46 or later, which checks the objects of a fetched bundle"
        elif shutil.which("claude") is None:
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

    def drive(self, prompt: str, usd: float, cwd: str, runner: list[str] | None = None):
        cmd = ["claude", "-p", prompt, *shlex.split(os.environ.get("FACTORY_CLAUDE_ARGS", "")),
               "--output-format", "json", "--max-budget-usd", f"{usd:.2f}"]
        timeout = int(os.environ.get("FACTORY_STEP_TIMEOUT", "5400"))
        runner = self.runner() if runner is None else runner
        if runner:  # the runner starts the step as its own identity, in its own clone, and ends it by the timeout
            argv = Path(cwd, "in", "argv.json")
            argv.write_text(json.dumps({"argv": cmd, "timeout": timeout}), encoding="utf-8")
            os.chmod(argv, 0o660)
            cmd, timeout = [*runner, cwd], timeout + RUNNER_GRACE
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
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait()
            if timed_out:
                return None, None
            sink.seek(0)
            out = sink.read()
            if runner and proc.returncode == BUSY and not out.strip():
                raise RunnerBusy("not-run", "the step runner's unit still runs an earlier step")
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
    """An issue as its labels show it (status, triage and admission read this view), or, from
    from_record(), as the workspace's factory-items record holds it, which is what the tick decides from."""

    def __init__(self, record: dict):
        self.record = record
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
        self.flags = {l[len("factory:"):] for l in self.labels & FLAG_LABELS}
        self.escalated = 0 if "factory:needs-human" in self.labels else None
        self.day, self.recorded, self.saved = None, False, None

    @classmethod
    def from_record(cls, record: dict, entry: dict, head: tuple | None) -> "Item":
        """The item as the workspace recorded it; its labels are kept only to update them for display.
        head: (pull request, head commit) from factory-heads."""
        item = cls({"number": record["number"], "state": record.get("state"), "labels": []})
        item.record, item.labels = record, set(record.get("labels") or [])
        item.kind, item.state, item.runs, item.day, item.plan = (entry["kind"], entry["state"], entry["runs"],
                                                                 entry["day"], entry["plan"])
        item.flags, item.escalated = set(entry["flags"]), entry["escalated"]
        item.pr, item.head = head if head else (None, None)
        item.problem, item.recorded = None, True
        item.saved = item_line(item.number, item.entry())
        return item

    def entry(self) -> dict:
        return {"kind": self.kind, "state": self.state, "runs": self.runs, "day": self.day, "plan": self.plan,
                "flags": self.flags, "escalated": self.escalated}

    def _one(self, pattern: str):
        found = [m.group(1) for l in self.labels for m in [re.fullmatch(pattern, l)] if m]
        return found[0] if len(found) == 1 else None

    def flag(self, name: str) -> bool:
        return self.escalated is not None if name == "needs-human" else name in self.flags


def triage(item: Item) -> tuple[bool, str]:
    return False, "proving steps are off until verify-formal can take an issue or a plan as its target"


def first_state(item: Item) -> str:
    return "resolving" if item.kind == "issue" else "reviewing"


def step_for(item: Item, main: str, docs: tuple[str, str] | None = None) -> tuple[str, str, str]:
    """docs: (first parent, merge commit) of an issue's docs-only merge, accepted by qa main there."""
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
    if docs and (item.kind, item.state) == ("issue", "accepting"):
        table[("issue", "accepting")] = ("qa", "main", f"main {docs[0]} --at {docs[1]}")
    skill, mode, args = table[(item.kind, item.state)]
    return skill, mode, f"/coding:{skill} {args}".strip()


ADVANCE = {
    ("issue", "proving", "FINDING"): "resolving",
    ("issue", "resolving", "PR-OPEN"): "pr-open",
    ("issue", "accepting", "ACCEPT"): "done",
    ("issue", "accepting", "GREEN"): "done",
    ("plan", "proving", "FINDING"): "reviewing",
    ("plan", "reviewing", "READY"): "executing",
    ("plan", "executing", "APPROVE"): "pr-open",
    ("plan", "reconciling", "RECONCILED"): "accepting",
    ("plan", "accepting", "ACCEPT"): "done",
    ("prove", "proving", "HOLDS"): "pr-open",
    ("prove", "proving", "DOCUMENTED-LIMITATION"): "pr-open",
}
RETRY_VERDICTS = {("plan", "reviewing", "REVISE"), ("issue", "accepting", "FLAKY-ONLY")}
NA_VETTING = {("qa", "main"), ("review-plan", "-"), ("reconcile-plans", "-")}  # the steps whose contract row allows n/a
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
    vetted = block["vetting"] == "vetted" or (block["vetting"] == "n/a" and (block["skill"], block["mode"]) in NA_VETTING)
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
    if (view.get("state") != "open" or view.get("base") != ctx["main"] or view.get("author") != ctx["step"]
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
        self.merge_level = "pr"
        self.isolated = False
        self.docs: tuple[str, str] | None = None
        self.pins: dict = {}

    # -- forge writes ---------------------------------------------------
    def ensure_label(self, name: str) -> None:
        self.env.forge("label", "create", name, "--repo", self.ctx["repo"], "--description",
                       "coding:factory state", "--color", LABEL_COLOR, "--if-not-exists")

    def save(self, item: Item) -> None:
        """Append the item's entry to the workspace's factory-items record when it changed."""
        if item.recorded:
            line = item_line(item.number, item.entry())
            if line != item.saved:
                self.env.record_item(self.git_dir, line)
                item.saved = line

    def relabel(self, item: Item, add: list[str], remove: list[str]) -> None:
        """Change the item's flags in the record and its labels, which only display them."""
        gone = {l[len("factory:"):] for l in remove if l in FLAG_LABELS and l not in add}
        new = {l[len("factory:"):] for l in add if l in FLAG_LABELS}
        remove = [l for l in remove if l in item.labels and l not in add]
        add = [l for l in add if l not in item.labels]
        if add or remove:
            for name in add:
                self.ensure_label(name)
            args = ["issue", "edit", str(item.number), "--repo", self.ctx["repo"]]
            for name in add:
                args += ["--add-label", name]
            for name in remove:
                args += ["--remove-label", name]
            self.env.forge(*args)
            item.labels = (item.labels - set(remove)) | set(add)
        item.flags = (item.flags - gone) | new
        self.save(item)

    def set_state(self, item: Item, state: str, also: tuple = ()) -> None:
        old = [l for l in item.labels if l.startswith("factory:state:") or l.startswith("factory:runs:")]
        item.state, item.runs = state, 0
        self.relabel(item, [f"factory:state:{state}"], old + ["factory:waiting", *also])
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
        text = ("The factory stopped this item and needs a person. Why it stopped is in the factory's log on its host.\n\n"
                "Remove the `factory:needs-human` label to let the factory run this step again.\n\n"
                f"{mentions}\n")
        self.comment(item.number, text)
        drop = [l for l in ("factory:claimed", "factory:merging") if l not in keep]
        drop += [l for l in item.labels if l.startswith("factory:runs:")]
        item.runs, item.escalated = 0, int(self.env.now())
        self.relabel(item, ["factory:needs-human"], drop)
        try:
            args = ["issue", "edit", str(item.number), "--repo", self.ctx["repo"]]
            for login in self.policy["maintainers"]:
                args += ["--add-assignee", login]
            self.env.forge(*args)
        except Stop:
            self.notes.append(f"issue {item.number}: could not assign the maintainers")
        self.notes.append(f"issue {item.number}: escalated ({reason}) at step `{step}`: `{prompt}`. {result} "
                          f"To unblock: {UNBLOCK[reason]}" + (f" {extra}" if extra else ""))
        if mark:
            self.escalated = reason

    def release(self, item: Item) -> None:
        """Before a credential refusal stops the tick: the record first, then the labels, best effort."""
        item.flags -= {"claimed", "merging"}
        self.save(item)
        try:
            self.relabel(item, [], ["factory:claimed", "factory:merging"])
        except Stop:
            pass

    def wait(self, item: Item, why: str, value: str = "", notify: bool = True) -> None:
        text = WAIT[why].format(value)
        self.notes.append(f"issue {item.number}: waits for a person: {text}")
        if notify and not item.flag("waiting"):
            self.comment(item.number, f"The factory will not merge pull request #{item.pr} itself; why is in the factory's "
                                      f"log on its host. A person reviews and merges it.\n\n{' '.join('@' + m for m in self.policy['maintainers'])}\n")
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
            if not (self.env.git("config", "--get", "user.name", check=False).strip()
                    and self.env.git("config", "--get", "user.email", check=False).strip()):
                raise Stop("stop-condition", "the workspace has no git identity (git config user.name and user.email)")
            if self.env.git("status", "--porcelain").strip():
                raise Stop("stop-condition", "the workspace has uncommitted changes")
            pinned = os.environ.get("FACTORY_PLUGIN_VERSION")
            if pinned and pinned != self.env.plugin_version():
                raise Stop("not-run", f"the installed plugin is not the pinned version {pinned}")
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

    def accounts(self) -> None:
        """The steps' forge account must be another than the engine's, and neither may be a maintainer."""
        if self.env.runner():
            self.ctx["step"] = os.environ.get("FACTORY_STEP_LOGIN", "")
            if not self.ctx["step"] or self.ctx["step"].lower() == self.ctx["login"].lower():
                raise Stop("not-run", "FACTORY_STEP_LOGIN must name the steps' own forge account, not the engine's")
        else:
            self.ctx["step"] = self.ctx["login"]  # without a runner a step runs with the engine's own token
        if {self.ctx["login"].lower(), self.ctx["step"].lower()} & {m.lower() for m in self.policy["maintainers"]}:
            raise Stop("stop-condition", "the policy's maintainers name the factory's own forge account")

    def maintainer(self, login: str) -> bool:
        return login.lower() in {m.lower() for m in self.policy["maintainers"]}

    def pin_labels(self) -> None:
        """Pin each factory label whose events the engine reads to the forge's id for it, the first
        time the engine lists it. A pinned label renamed, recreated or deleted is pinned afresh, so
        its earlier events no longer count."""
        self.pins = self.env.label_pins(self.git_dir)
        found = self.env.forge("label", "list", "--repo", self.ctx["repo"], "--limit", str(LIST_LIMIT)) or []
        if len(found) >= LIST_LIMIT:
            self.notes.append(f"the repository has more than {LIST_LIMIT - 1} labels; the factory's label pins were not checked")
            return
        current = {l.get("name", ""): str(l.get("id") or "") for l in found if isinstance(l, dict)}
        for name, (pinned, _when) in sorted(self.pins.items()):
            if pinned != "-" and current.get(name) != pinned:
                self.env.record_label(self.git_dir, label_line(name, "-", self.env.now()))
                self.notes.append(f"the factory label {name} was renamed, recreated or deleted; its earlier events no longer count")
        pins = self.env.label_pins(self.git_dir)
        for name, label_id in sorted(current.items()):
            if PINNED.fullmatch(name) and pins.get(name, ("-", 0))[0] == "-":
                if not label_id:
                    raise Stop("stop-condition", f"the forge gave no id for the label {name}")
                self.env.record_label(self.git_dir, label_line(name, label_id, self.env.now()))
        self.pins = self.env.label_pins(self.git_dir)

    def events(self, number: int) -> tuple[list[dict] | None, bool]:
        """(the issue's label events, whether the adapter refused them as too many); the events are
        None when the forge could not list them, so only that issue waits."""
        try:
            found = self.env.forge("issue", "events", str(number), "--repo", self.ctx["repo"]) or []
        except Stop as exc:
            if exc.reason == "auth":
                raise
            if exc.code == EVENTS_TOO_MANY:
                return None, True
            self.notes.append(f"issue {number}: its label events could not be read; it waits")
            return None, False
        return [e for e in found if isinstance(e, dict)], False

    def pinned(self, name: str) -> str:
        pin = self.pins.get(name)
        return pin[0] if pin and pin[0] != "-" else ""

    def items(self) -> tuple[list[Item], list[Item]]:
        """(the recorded items that are neither done nor escalated, the issues that may be admitted:
        a kind label and no record, or a record still in its kind's first state)."""
        seen = {}
        for kind in KINDS:
            for record in self.listed(f"factory:{kind}"):
                seen[int(record["number"])] = record
        entries, heads = self.env.item_records(self.git_dir), self.env.heads(self.git_dir)
        items, fresh = [], [Item(r) for n, r in sorted(seen.items()) if n not in entries]
        for number, entry in sorted(entries.items()):
            if entry["state"] == "done" or (entry["escalated"] is not None and number not in seen):
                continue
            record = seen.get(number)
            if record is None:
                try:
                    record = self.env.forge("issue", "view", str(number), "--repo", self.ctx["repo"])
                except Stop as exc:
                    if exc.reason == "auth":
                        raise
                    if not entry["flags"] & {"claimed", "merging"}:
                        self.notes.append(f"issue {number}: it could not be read; it waits")
                        continue
                    self.escalate_unread(Item.from_record({"number": number, "state": "open", "labels": []},
                                                          entry, heads.get(number)))
                    continue
            item = Item.from_record(record, entry, heads.get(number))
            if item.escalated is not None and not self.released(item):
                continue
            if item.state == INITIAL[item.kind]:
                fresh.append(Item(record))
            else:
                items.append(item)
        return items, sorted(fresh, key=lambda i: i.number)

    def escalate_unread(self, item: Item) -> None:
        """A recorded item in the middle of a step whose issue the forge cannot show: escalate it by
        number only, never resume or recover its step from the stand-in record; a merge intent stays
        for a later tick or a person to reconcile."""
        why = "the forge could not show this issue while the workspace recorded it in the middle of a step"
        try:
            self.escalate(item, "needs-decision", "-", None, mark=False, keep=("factory:merging",), extra=f"Why it stopped: {why}.")
        except Stop as exc:
            if exc.reason == "auth":
                raise
            item.runs, item.escalated = 0, int(self.env.now())
            self.save(item)
            self.notes.append(f"issue {item.number}: {why}; recorded as escalated, the forge refused the comment")

    def released(self, item: Item) -> bool:
        """An escalated item runs again once a maintainer removed factory:needs-human after it escalated:
        after the label's latest addition in the issue's timeline, and later than the recorded escalation."""
        events = None if "factory:needs-human" in item.labels else self.events(item.number)[0]
        if events is None:
            return False
        ours = [e for e in events if self.pinned("factory:needs-human") and e.get("label_id") == self.pinned("factory:needs-human")]
        added = max((k for k, e in enumerate(ours) if e.get("event") == "labeled"), default=len(ours))
        since = max(item.escalated, self.pins.get("factory:needs-human", ("-", 0))[1])  # neither before the escalation nor before the pin
        for event in ours[added + 1:]:
            when = event_time(event.get("created_at"))
            if self.maintainer(event.get("actor") or "") and when is not None and when > since:
                item.escalated = None
                self.notes.append(f"issue {item.number}: a maintainer removed factory:needs-human; it runs again")
                return True
        self.relabel(item, ["factory:needs-human"], [])  # the label displays the record's escalation
        return False

    def admitted(self, item: Item) -> bool:
        """Whether a maintainer added each factory kind and plan label the issue carries: the latest
        event on each must be its `labeled` event by a maintainer. A label someone else added is removed;
        one whose latest event is no addition (the timeline disagrees with the labels) waits, kept.
        Events count by the label's pinned forge id, and only once the workspace had pinned it."""
        names = [l for l in item.labels if l in KIND_LABELS or re.fullmatch(r"factory:plan:[0-9]{3}", l)]
        if not any(n in KIND_LABELS for n in names):
            return False
        events, capped = self.events(item.number)
        if capped:
            self.relabel(item, [], names)
            self.notes.append(f"issue {item.number}: not admitted: it has more label events than the factory reads; "
                              f"its factory labels were removed")
            return False
        if events is None:
            return False
        ids = {self.pinned(n): n for n in names if self.pinned(n)}
        last = {}
        for event in events:
            if event.get("label_id") in ids:
                last[ids[event["label_id"]]] = event
        unseen = [n for n in names if (last.get(n) or {}).get("event") != "labeled"]
        foreign = [n for n in names if n not in unseen and not self.maintainer(last[n].get("actor") or "")]
        early = [n for n in names if n not in unseen and n not in foreign
                 and not (event_time(last[n].get("created_at")) or 0) > self.pins[n][1]]
        if foreign or early:
            self.relabel(item, [], foreign + early)
        if foreign:
            self.notes.append(f"issue {item.number}: not admitted: no maintainer added {', '.join(sorted(foreign))}")
        if early:
            self.notes.append(f"issue {item.number}: not admitted: {', '.join(sorted(early))} was added before the "
                              f"workspace first saw the label; a maintainer adds it again")
        if unseen:
            self.notes.append(f"issue {item.number}: not admitted: the timeline shows no addition of {', '.join(sorted(unseen))}")
        return not foreign and not unseen and not early

    def admit(self, fresh: Item) -> dict:
        """Record the item in the workspace, counted against today's items-per-day, and take its first step."""
        kinds = [k for k in KINDS if f"factory:{k}" in fresh.labels]
        entry = {"kind": kinds[0] if kinds else "issue", "state": INITIAL[kinds[0] if kinds else "issue"],
                 "runs": 0, "day": self.env.today(), "plan": fresh.plan, "flags": set(), "escalated": None}
        item = Item.from_record(fresh.record, entry, None)
        self.relabel(item, [f"factory:day:{self.env.today()}"], [])
        if len(kinds) != 1 or (item.kind == "plan" and item.plan is None):
            self.escalate(item, "stop-condition", "-", None)
            return {"verdict": "ESCALATED", "artifacts": [f"issue:{item.number}"]}
        if item.kind == "prove":
            self.escalate(item, "needs-decision", "-", None)
            return {"verdict": "ESCALATED", "artifacts": [f"issue:{item.number}"]}
        self.set_state(item, first_state(item))
        return self.step(item)

    def started_today(self) -> int:
        day = self.env.today()
        return sum(1 for entry in self.env.item_records(self.git_dir).values() if entry["day"] == day)

    def classify(self, item: Item) -> dict:
        facts = facts_for_pr(self.env, self.ctx, item)
        sha = facts.pop("sha")
        try:
            result = policy_mod.classify(self.policy, facts)
        except ValueError:
            raise Stop("needs-decision", "the pull request's change cannot be classified") from None
        result["sha"] = sha
        return result

    def docs_merge(self, item: Item) -> tuple[str, str] | None:
        """(first parent, merge commit) when every path the item's merged pull request changed is a
        docs path (factory_policy.docs_only), judged on the merge commit against its first parent and
        on the pull request's classified head against its merge base; None sends it to qa accept."""
        if not item.pr or not self.policy.get("docs"):
            return None
        view = self.env.forge("pr", "view", item.pr, "--repo", self.ctx["repo"])
        merge, head = view.get("merge_commit") or "", view.get("head_sha") or ""
        if not view.get("merged") or view.get("base") != self.ctx["main"] or not SHA1.match(merge) or not SHA1.match(head):
            return None
        ref = f"refs/factory/pr-{item.pr}^{{commit}}"
        if self.env.git("rev-parse", "--verify", "-q", ref, check=False).strip() != head:
            return None  # the head the engine fetched when it classified the pull request
        if self.env.git_rc(["merge-base", "--is-ancestor", merge, f"origin/{self.ctx['main']}"])[0] != 0:
            return None
        parent = self.env.git("rev-parse", "--verify", "-q", f"{merge}^1^{{commit}}", check=False).strip()
        if not SHA1.match(parent):
            return None
        if (self.env.git_rc(["merge-base", "--is-ancestor", head, merge])[0] == 0
                and self.env.git("rev-parse", "--verify", "-q", f"{merge}^2^{{commit}}", check=False).strip() != head):
            return None
        paths, specs = [], [[parent, merge], [f"{parent}...{head}"]]
        if self.env.git("rev-parse", "--verify", "-q", f"{merge}^2^{{commit}}", check=False).strip() != head:
            # a squash or rebase landing: judge each commit of the pull request too, and refuse merges inside it
            if self.env.git("log", "--merges", "--format=%H", f"{parent}..{head}").strip():
                return None
            specs += [[f"{c}^", c] for c in self.env.git("log", "--no-merges", "--format=%H", f"{parent}..{head}").split()]
        for spec in specs:
            fields = self.env.git("diff", "-z", "--raw", "--no-renames", "--no-textconv", "--no-ext-diff",
                                  *spec).split("\0")
            for meta, path in zip(fields[0::2], fields[1::2]):
                modes = meta[1:].split(" ")[:2]
                if set(modes) & {"160000", "120000"} or ("000000" not in modes and modes[0] != modes[1]):
                    return None
                paths.append(path)
        return (parent, merge) if policy_mod.docs_only(self.policy, paths) else None

    def poll(self, item: Item) -> bool:
        """Advance a pr-open item whose pull request a person merged or closed."""
        view = self.env.forge("pr", "view", item.pr, "--repo", self.ctx["repo"])
        if view.get("merged"):
            intent = (str(item.number), item.pr, view.get("head_sha")) in self.env.merge_intents(self.git_dir)
            if item.flag("merging") or intent:
                if view.get("head_sha") == item.head and not intent:
                    self.escalate(item, "needs-decision", f"merge pull request {item.pr}: merged, but the workspace recorded no intent to merge it", None, mark=False)
                    return True
                if view.get("head_sha") == item.head:
                    merge = view.get("merge_commit") or ""
                    if SHA1.match(merge) and merge not in self.env.merge_records(self.git_dir):
                        self.env.record_merge(self.git_dir, merge, item.number, "merge")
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
        self.merge_level = cls["effective"]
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
        if self.policy["mode"] == "live" or os.environ.get("FACTORY_MERGE_TOKEN"):
            if os.environ.get("FACTORY_STEP_ISOLATED") != "1" or not self.env.runner():
                raise Stop("not-run", "live mode, and any tick that holds FACTORY_MERGE_TOKEN, needs FACTORY_STEP_RUNNER "
                           "and FACTORY_STEP_ISOLATED=1: steps must run isolated from the engine")
            if self.env.runner_uid() in (None, 0, self.env.uid()):
                raise Stop("not-run", "the step runner did not run its probe as another, unprivileged user")
        self.accounts()
        self.pin_labels()
        items, fresh = self.items()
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
        fresh = [i for i in fresh if i.open]
        if fresh and self.started_today() < self.policy["items-per-day"]:
            for item in fresh:
                if self.admitted(item):
                    return self.admit(item)
        elif fresh:
            self.notes.append("the items-per-day budget is spent; new items wait for tomorrow")
        return {"verdict": "IDLE", "artifacts": []}

    def claim(self, item: Item) -> None:
        self.relabel(item, ["factory:claimed"], [])
        self.reset()

    def merge(self, item: Item, sha: str) -> dict:
        if not os.environ.get("FACTORY_MERGE_TOKEN"):
            raise Stop("not-run", "FACTORY_MERGE_TOKEN is not set; the factory merges only with its own credential")
        method = os.environ.get("FACTORY_MERGE_METHOD", "squash")
        if method == "rebase" and any(c["level"] != "pr" and (c["when"].get("docs") or c["when"].get("unprotected"))
                                      for c in self.policy["classes"]):
            raise Stop("stop-condition", "FACTORY_MERGE_METHOD=rebase lands each commit, but the policy's docs and "
                       "unprotected conditions judge the pull request's net change; use squash or merge")
        self.claim(item)
        self.relabel(item, ["factory:merging"], [])
        artifacts = [f"issue:{item.number}", f"pr:{item.pr}"]
        refused = None
        self.env.record_merge_intent(self.git_dir, item.number, item.pr, sha)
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
            if SHA1.match(view.get("merge_commit") or ""):
                self.env.record_merge(self.git_dir, view["merge_commit"], item.number, self.merge_level)
            self.relabel(item, ["factory:merged-by-factory"], ["factory:merging", "factory:claimed"])
            self.set_state(item, "accepting")
            self.notes.append(f"issue {item.number}: merged pull request {item.pr} at {sha[:12]}")
            return {"verdict": "STEPPED", "artifacts": artifacts}
        if not view.get("merged") and (view.get("state") != "open" or view.get("head_sha") != sha):
            self.env.drop_merge_intent(self.git_dir, item.number, item.pr, sha)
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
        self.docs = None
        if (item.kind, item.state) == ("issue", "accepting"):
            try:
                self.docs = self.docs_merge(item)
            except Exception as exc:  # noqa: BLE001 - the item falls back to qa accept
                if isinstance(exc, Stop) and exc.reason == "auth":
                    raise
                self.notes.append(f"issue {item.number}: the docs-only check failed; running qa accept")
        skill, mode, prompt = step_for(item, self.ctx["main"], self.docs)
        state = item.state
        self.claim(item)
        block = None
        self.isolated = bool(self.env.runner())
        self.place = self.work
        try:
            self.env.git("worktree", "add", "-q", "--detach", self.work, f"origin/{self.ctx['main']}")
            names = []
            if item.kind == "plan":
                names = [n for n in PLAN_DIRS if os.path.isdir(os.path.join(self.root, n))
                         and not os.path.lexists(os.path.join(self.work, n))]
                if names and not self.isolated:
                    self.env.exclude(self.common_dir, ["/" + n for n in names])
                    for name in names:
                        self.env.link(os.path.join(self.root, name), os.path.join(self.work, name))
            if self.isolated:
                self.place = self.env.exchange(self.ctx["main"], self.root, names)
            text, cost = self.env.drive(prompt, self.policy["usd-per-step"], self.place)
            if self.isolated and names:
                own = re.compile(rf"^(?:archive/)?{re.escape(item.plan)}-[A-Za-z0-9._-]*\.md$|^README\.md$")
                self.env.collect(self.place, names, self.root, allow=own)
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
                item.runs += 1
                self.relabel(item, [f"factory:runs:{item.runs}"], old + ["factory:claimed"])
            else:
                skipped = self.on_failure(item, state, block)
                self.escalate(item, value, prompt, block, extra=skipped or "")
        except Stop as exc:
            if exc.reason == "auth" or isinstance(exc, RunnerBusy):
                self.release(item)
                raise
            self.escalate(item, exc.reason, prompt, block, extra=f"The engine stopped because {exc}.")
        finally:
            try:
                if self.place != self.work:
                    self.env.remove_exchange(self.place, self.env.runner())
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
                    or view.get("author") != self.ctx["step"]
                    or not SHA1.match(view.get("head_sha", ""))):
                raise Stop("needs-decision", "the reported pull request is not an open fix for this issue on main")
            self.env.record_head(self.git_dir, item.number, prs[0], view["head_sha"])
            old = [l for l in item.labels if l.startswith("factory:pr:") or l.startswith("factory:h:")]
            self.relabel(item, [f"factory:pr:{prs[0]}", f"factory:h:{view['head_sha']}"], old)
            item.pr, item.head = prs[0], view["head_sha"]
        elif (item.kind, state) == ("issue", "accepting"):
            merged = self.recorded_merge(item)
            if self.docs and f"sha:{self.docs[1]}" not in typed:
                raise Stop("needs-decision", "qa main reported another commit than the merge it was asked to check")
            if self.docs and merged and self.docs[1] != merged:
                raise Stop("needs-decision", "qa main checked another merge than the one the workspace recorded for this item")
            self.env.record_accepted(self.git_dir, merged or "-")
        elif (item.kind, state) == ("plan", "executing"):
            branches = [t[7:] for t in typed if t.startswith("branch:")]
            if len(branches) != 1 or not re.fullmatch(rf"advisor/{item.plan}-[A-Za-z0-9._-]+", branches[0]):
                raise Stop("needs-decision", "execute-plan reported no single advisor branch for this plan")
            if self.isolated:
                self.env.fetch_branch(self.place, branches[0])
            self.open_pr(item, branches[0], f"plan {item.plan}",
                         f"Plan {item.plan}, executed by coding:execute-plan and approved by its review. "
                         f"Opened by coding:factory for a person to review and merge. Tracking issue #{item.number}.\n")
        elif (item.kind, state) == ("plan", "reconciling"):
            status = plan_status(self.root if self.isolated else self.work, item.plan)
            if not re.match(r"^DONE\b.*\bmerged\b", status):
                raise Stop("needs-decision", "reconcile-plans did not record this plan as done and merged")
        elif (item.kind, state) == ("prove", "proving"):
            if self.isolated:
                raise Stop("not-run", "a proving step's delivery is in its own clone, which the engine does not fetch yet")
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

    def recorded_merge(self, item: Item) -> str | None:
        """The item's latest merge in the workspace's factory-merges record."""
        commits = [c for c, (n, _lvl) in self.env.merge_records(self.git_dir).items() if n == str(item.number)]
        return commits[-1] if commits else None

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
        if label == "pr":
            self.env.record_head(self.git_dir, item.number, number, "-")
            item.pr = number
        self.relabel(item, [f"factory:{label}:{number}"], [])
        return number

    def on_failure(self, item: Item, state: str, block: dict | None) -> str | None:
        if (item.kind, state) != ("issue", "accepting") or block is None or block["verdict"] not in ("REJECT", "RED"):
            return
        self.env.record_rejected(self.git_dir, item.number, self.recorded_merge(item) or "-")
        self.relabel(item, ["factory:accept-failed"], [])
        if block["verdict"] == "RED":
            return "No revert pull request was opened: qa main found the default branch red after a docs-only change; a person decides."
        if not item.pr:
            return
        view = self.env.forge("pr", "view", item.pr, "--repo", self.ctx["repo"])
        merge = view.get("merge_commit") or ""
        recorded = merge in self.env.merge_records(self.git_dir)
        if recorded != item.flag("merged-by-factory") and (recorded or SHA.match(merge)):
            raise Stop("needs-decision", f"the workspace's merge record and the item's labels disagree about pull request {item.pr}")
        if not item.flag("merged-by-factory"):
            return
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
                or l.startswith("factory:h:") or l.startswith("factory:shadow-level:")]
        self.relabel(item, [], drop + ["factory:rebase", "factory:merge-refused", "factory:merging", "factory:claimed",
                                       "factory:waiting"])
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


def tick_report(env: Env) -> tuple[str, int]:
    tick = Tick(env)
    code = 0
    try:
        out = tick.run()
        verdict, artifacts = out["verdict"], out["artifacts"]
        escalate = tick.escalated or "none"
    except Stop as exc:
        tick.notes.append(str(exc))
        verdict, artifacts, escalate = "STOPPED", [], exc.reason
        code = BUSY if exc.code == BUSY else 1
    except Exception as exc:  # noqa: BLE001 - any crash still ends in a block
        tick.notes.append(f"internal error: {type(exc).__name__}")
        verdict, artifacts, escalate, code = "STOPPED", [], "stop-condition", 1
    report = "\n".join(f"- {n}" for n in tick.notes) or "- nothing to report"
    return f"Factory tick: {verdict}\n\n{report}\n\n{block_text('tick', verdict, artifacts, escalate)}", code


def cmd_tick(env: Env) -> str:
    return tick_report(env)[0]


def exit_for(out: str) -> int:
    """0 only for a report that ends in a result block whose verdict is not STOPPED."""
    try:
        found = rb.parse_block(out.rsplit("```result\n", 1)[1].split("\n```")[0].split("\n"))
    except (IndexError, ValueError):
        return 1
    return 1 if found.get("verdict") in (None, "STOPPED") else 0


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


def untracked_plan_dirs(env: Env, main: str) -> list[str]:
    return [n for n in PLAN_DIRS if env.git_rc(["cat-file", "-e", f"origin/{main}:{n}"])[0] != 0]


def probe(env: Env, runner: list[str], name: str) -> None:
    if env.runner_uid(runner) in (None, 0, env.uid()):
        raise Stop("not-run", f"{name} did not run its probe as another, unprivileged user")


def run_routine(env: Env, name: str) -> tuple[str, int]:
    """Run a fixed routine prompt as the step identity; copy improve's plans back
    into the workspace's untracked plan directories (none when plans/ is tracked)."""
    tick = Tick(env)
    tick.setup(need_workspace=True)
    if not tick.policy.get("enabled"):
        return f"routine {name}: the factory is disabled in this repository", 0
    if not env.runner():
        raise Stop("not-run", "routines run only through FACTORY_STEP_RUNNER, never as the engine's user")
    probe(env, env.runner(), "FACTORY_STEP_RUNNER")
    skill, mode, prompt, plans = ROUTINES[name]
    names = []
    if plans:
        untracked = untracked_plan_dirs(env, tick.ctx["main"])
        names = [n for n in untracked if os.path.isdir(os.path.join(tick.root, n))] or [n for n in untracked if n == "plans"]
    place = env.exchange(tick.ctx["main"], tick.root, names)
    try:
        text, cost = env.drive(prompt, tick.policy["usd-per-step"], place)
        try:
            block = rb.check_report(text or "", skill, mode, (SHARED / "result-contract.md").read_text(encoding="utf-8"))
        except ValueError:
            return f"routine {name}: no valid result block", 1
        copied = env.collect(place, names, tick.root, new_only=True) if names else []
    finally:
        env.remove_exchange(place, env.runner())
    lines = [f"routine {name}: {block['verdict']}" + (f" (cost {cost} USD)" if cost is not None else "")]
    lines += [f"- copied {rel}" for rel in copied]
    return "\n".join(lines), 1 if block["verdict"] == "STOPPED" else 0


def hold(env: Env, git_dir: str, head: str, why: str) -> tuple[str, int]:
    """Hold the deploy at head until main moves; alert once it has been held for HOLD_ALERT seconds."""
    state = env.deploy_state(git_dir)
    if state is None or state[1] != head or state[0] == "failed":
        state = ("held", head, env.now())
    else:
        state = ("held", head, state[2])  # the alert clock runs from the first wait or hold at this head
    env.record_deploy_state(git_dir, state)
    hours = (env.now() - state[2]) / 3600
    return f"deploy: held at {head[:12]} for {hours:.0f} h: {why}", 1 if hours * 3600 >= HOLD_ALERT else 0


def run_deploy(env: Env) -> tuple[str, int]:
    """Deploy to staging only a batch the factory merged entirely at merge+staging."""
    tick = Tick(env)
    tick.setup(need_workspace=True)
    if not tick.policy.get("enabled") or tick.policy["mode"] != "live":
        return "deploy: the factory is not live in this repository", 0
    runner = shlex.split(os.environ.get("FACTORY_DEPLOY_RUNNER", ""))
    if not runner:
        raise Stop("not-run", "FACTORY_DEPLOY_RUNNER is not set; the deploy runs only as the deploy identity")
    state = env.deploy_state(tick.git_dir)
    if state is not None and state[0] == "failed":
        raise Stop("needs-decision", "the last deploy ended without a verdict; a person checks staging and records it with deploy-record")
    last = env.deployed(tick.git_dir)
    if last is None:
        raise Stop("needs-decision", "no staging deploy is recorded; a person runs the first and records it with deploy-record")
    main = f"origin/{tick.ctx['main']}"
    head = env.git("rev-parse", main).strip()
    commits = env.git("rev-list", "--first-parent", f"{last}..{main}").split()
    if not commits:
        return "deploy: nothing merged since the last staging deploy", 0
    merges = env.merge_records(tick.git_dir)
    held = [c for c in commits if merges.get(c, (None, None))[1] != "merge+staging"]
    if held:
        return hold(env, tick.git_dir, head, f"{len(held)} of {len(commits)} commits were not merged by the factory at merge+staging")
    accepted, rejected = env.accepted(tick.git_dir), env.rejected(tick.git_dir)
    items = env.item_records(tick.git_dir)
    for c in commits:
        if merges[c][0] in rejected:
            return hold(env, tick.git_dir, head, f"issue {merges[c][0]} failed its acceptance check")
        if (items.get(int(merges[c][0])) or {}).get("state") == "accepting" or c not in accepted:
            if state is None or state[1] != head or state[0] == "failed":
                state = ("waiting", head, env.now())
                env.record_deploy_state(tick.git_dir, state)
            hours = (env.now() - state[2]) / 3600
            return (f"deploy: waits at {head[:12]} for {hours:.0f} h: issue {merges[c][0]} is still being accepted",
                    1 if hours * 3600 >= HOLD_ALERT else 0)
    if state is not None and state[0] == "held" and state[1] == head:
        return hold(env, tick.git_dir, head, "qa gate did not deploy this head; the next run waits for main to move")
    probe(env, runner, "FACTORY_DEPLOY_RUNNER")
    place = env.exchange(tick.ctx["main"], tick.root, [], pinned=last)
    try:
        env.record_deploy_state(tick.git_dir, ("failed", head, env.now()))
        text, _cost = env.drive(DEPLOY_PROMPT, tick.policy["usd-per-step"], place, runner=runner)
    finally:
        env.remove_exchange(place, runner)
    return record_deploy(env, tick.git_dir, tick.ctx["main"], text or "", head)


def record_deploy(env: Env, git_dir: str, main: str, text: str, expected: str | None) -> tuple[str, int]:
    try:
        block = rb.check_report(text, "qa", "gate", (SHARED / "result-contract.md").read_text(encoding="utf-8"))
    except ValueError:
        return "deploy: the qa gate report has no valid result block; staging may be half deployed: a person checks it", 1
    if block["verdict"] == "HOLD" and expected is not None:
        return hold(env, git_dir, expected, "qa gate answered HOLD")
    if block["verdict"] != "DEPLOYED":
        return f"deploy: qa gate answered {block['verdict']}; a person checks staging", 1
    sha = next((t[4:] for t in block["artifacts"].split(" ") if t.startswith("sha:")), "")
    if not SHA1.match(sha):
        return "deploy: the report names no full SHA; nothing recorded", 1
    if env.git_rc(["merge-base", "--is-ancestor", sha, f"origin/{main}"])[0] != 0:
        return f"deploy: {sha[:12]} is not on origin/{main}; nothing recorded", 1
    env.record_deployed(git_dir, sha)
    env.record_deploy_state(git_dir, None)
    if expected is not None and sha != expected:
        return f"deploy: staging now runs {sha[:12]}, not the checked {expected[:12]}; main moved during the deploy", 1
    return f"deploy: staging runs {sha[:12]}", 0


def record_from_file(env: Env, path: str) -> tuple[str, int]:
    """Record a staging deploy a person ran, from its qa gate report."""
    tick = Tick(env)
    tick.setup(need_workspace=True)
    return record_deploy(env, tick.git_dir, tick.ctx["main"], Path(path).read_bytes().decode("utf-8"), None)


def run_release(env: Env, number: int) -> tuple[str, int]:
    """The operator's release of an escalated item: the next tick runs its step again."""
    tick = Tick(env)
    tick.setup(need_workspace=True)
    entry = env.item_records(tick.git_dir).get(number)
    if entry is None or entry["escalated"] is None:
        return f"release: issue {number} is not escalated", 1
    record = env.forge("issue", "view", str(number), "--repo", tick.ctx["repo"])
    item = Item.from_record(record, entry, None)
    item.escalated = None
    tick.relabel(item, [], ["factory:needs-human"])
    return f"release: issue {number} runs again on the next tick", 0


def run_cleanup(env: Env) -> tuple[str, int]:
    """Delete day labels older than STALE_DAYS and per-item labels no unfinished item carries."""
    tick = Tick(env)
    tick.setup(need_workspace=True)
    repo = tick.ctx["repo"]
    cutoff = (datetime.date.fromisoformat(env.today()) - datetime.timedelta(days=STALE_DAYS)).isoformat()
    names = sorted(l.get("name", "") for l in env.forge("label", "list", "--repo", repo, "--limit", str(LIST_LIMIT)))
    carried = {l for k in KINDS for r in tick.listed(f"factory:{k}") for l in (r.get("labels") or [])}
    stale = []
    for name in names:
        day = re.fullmatch(r"factory:day:(\d{4}-\d{2}-\d{2})", name)
        if day:
            if day.group(1) < cutoff:
                stale.append(name)
        elif ITEM_LABEL.match(name) and name not in carried:
            stale.append(name)
        if len(stale) >= CLEANUP_MAX:
            break
    for name in stale:
        env.forge("label", "delete", name, "--repo", repo)
        if PINNED.fullmatch(name):
            env.record_label(tick.git_dir, label_line(name, "-", env.now()))
    return f"cleanup: deleted {len(stale)} labels" + "".join(f"\n- {n}" for n in stale), 0


def runtime(fn, *args) -> tuple[str, int]:
    try:
        return fn(*args)
    except Stop as exc:
        return f"stopped ({exc.reason}): {exc}", BUSY if exc.code == BUSY else 1
    except Exception as exc:  # noqa: BLE001 - a runtime command reports instead of crashing
        return f"stopped (stop-condition): internal error: {type(exc).__name__}", 1


def main(argv: list[str] | None = None, env: Env | None = None) -> int:
    ap = argparse.ArgumentParser(prog="factory.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick")
    tri = sub.add_parser("triage")
    tri.add_argument("number", type=int)
    sub.add_parser("status")
    rou = sub.add_parser("routine")
    rou.add_argument("name", choices=sorted(ROUTINES))
    sub.add_parser("deploy")
    rec = sub.add_parser("deploy-record")
    rec.add_argument("report")
    sub.add_parser("cleanup")
    rel = sub.add_parser("release")
    rel.add_argument("number", type=int)
    args = ap.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # a runner's timeout still runs the finally blocks
    env = env or Env()
    if args.cmd == "tick":
        out, code = tick_report(env)
        print(out)
        return code or exit_for(out)
    if args.cmd in ("triage", "status"):
        out = cmd_triage(env, args.number) if args.cmd == "triage" else cmd_status(env)
        print(out)
        return exit_for(out)
    if args.cmd == "routine":
        text, code = runtime(run_routine, env, args.name)
    elif args.cmd == "deploy":
        text, code = runtime(run_deploy, env)
    elif args.cmd == "deploy-record":
        text, code = runtime(record_from_file, env, args.report)
    elif args.cmd == "release":
        text, code = runtime(run_release, env, args.number)
    else:
        text, code = runtime(run_cleanup, env)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
