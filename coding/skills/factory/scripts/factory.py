#!/usr/bin/env python3
"""Factory v1: take one maintainer-labelled issue one step per tick.

The engine runs `/coding:resolve-issue N` until a pull request is open, waits for a person to
merge it, then runs `/coding:qa accept PR M`. It opens pull requests and never merges or
deploys. Each step runs as `claude -p --json-schema`, and the engine decides only from that
structured output, the forge's labels and events, and the `## Factory` policy at upstream main.

Usage: factory.py tick | status   (run inside the factory workspace)
"""
from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

HERE = Path(__file__).resolve().parent
FORGE = HERE.parent.parent / "_shared" / "forge.py"

KIND = "factory:fix"
PR_OPEN = "factory:pr-open"
NEEDS_HUMAN = "factory:needs-human"
DONE = "factory:done"
LABELS = {
    KIND: ("A maintainer asks the factory to fix this issue", "1d76db"),
    PR_OPEN: ("The factory opened a pull request for this issue", "0e8a16"),
    NEEDS_HUMAN: ("The factory stopped; remove this label to retry", "d93f0b"),
    DONE: ("The factory's acceptance check passed", "5319e7"),
}
ESCALATE = ["none", "needs-decision", "stop-condition", "auth", "declined", "cap-reached",
            "not-run", "injection"]
STEPS = {
    "resolving": ("resolve-issue", ["PR-OPEN", "MERGED", "FAILED", "STOPPED"]),
    "accepting": ("qa", ["ACCEPT", "REJECT", "INCONCLUSIVE", "STOPPED"]),
}
EXIT_BUSY = 75


class Stop(Exception):
    """The tick cannot go on; the message says why."""


class PolicyError(Exception):
    pass


# -- policy -------------------------------------------------------------------------------

def parse_policy(text: str) -> Optional[dict[str, Any]]:
    """Parse the `## Factory` section; None when the file has none."""
    lines = text.splitlines()
    try:
        start = lines.index("## Factory")
    except ValueError:
        return None
    policy: dict[str, Any] = {"enabled": None, "mode": "shadow", "maintainers": [],
                              "items-per-day": 5, "usd-per-step": 20.0, "step-runs": 2}
    for number, line in enumerate(lines[start + 1:], start + 2):
        if line.startswith("#"):
            break
        if not line.strip():
            continue
        match = re.fullmatch(r"- ([a-z-]+): (.+)", line.rstrip())
        if not match:
            raise PolicyError(f"line {number}: expected `- <key>: <value>`")
        key, value = match.group(1), match.group(2).strip()
        if key == "enabled":
            if value not in ("yes", "no"):
                raise PolicyError(f"line {number}: `enabled` is `yes` or `no`")
            policy["enabled"] = value == "yes"
        elif key == "mode":
            if value != "shadow":
                raise PolicyError(f"line {number}: this version runs `mode: shadow` only")
        elif key == "maintainers":
            logins = value.split()
            if not all(re.fullmatch(r"@[A-Za-z0-9._-]+", login) for login in logins):
                raise PolicyError(f"line {number}: maintainers are `@login` names")
            policy["maintainers"] = [login[1:] for login in logins]
        elif key == "budget":
            match = re.fullmatch(r"items-per-day (\d+), usd-per-step (\d+(?:\.\d{1,2})?)", value)
            if not match or not 1 <= int(match.group(1)) <= 100 or not 0 < float(match.group(2)) <= 500:
                raise PolicyError(f"line {number}: `budget: items-per-day <1-100>, usd-per-step <0-500>`")
            policy["items-per-day"], policy["usd-per-step"] = int(match.group(1)), float(match.group(2))
        elif key == "caps":
            match = re.fullmatch(r"step-runs ([1-5])", value)
            if not match:
                raise PolicyError(f"line {number}: `caps: step-runs <1-5>`")
            policy["step-runs"] = int(match.group(1))
        else:
            raise PolicyError(f"line {number}: unknown key `{key}`")
    if policy["enabled"] is None:
        raise PolicyError("`enabled` is required")
    if policy["enabled"] and not policy["maintainers"]:
        raise PolicyError("`maintainers` is required when `enabled: yes`")
    return policy


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- the outside world --------------------------------------------------------------------

def run(cmd: list[str], cwd: Path, check: bool = True, **kw: Any) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, **kw)
    if check and proc.returncode != 0:
        raise Stop(f"`{' '.join(cmd[:4])}` failed: {proc.stderr.strip()[:300]}")
    return proc


class Forge:
    def __init__(self, cwd: Path):
        self.cwd = cwd

    def call(self, *args: str) -> Any:
        proc = run([sys.executable, "-I", str(FORGE), *args], self.cwd, check=False)
        if proc.returncode != 0:
            raise Stop(f"forge `{' '.join(args[:2])}` exited {proc.returncode}: {proc.stderr.strip()[:300]}")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def comment(self, number: int, body: str) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as handle:
            handle.write(body)
        try:
            self.call("issue", "comment", str(number), "--body-file", handle.name)
        finally:
            os.unlink(handle.name)


def schema_for(state: str) -> dict[str, Any]:
    _, verdicts = STEPS[state]
    return {
        "type": "object", "additionalProperties": False,
        "required": ["verdict", "escalate", "artifacts", "summary"],
        "properties": {
            "verdict": {"type": "string", "enum": verdicts},
            "escalate": {"type": "string", "enum": ESCALATE},
            "artifacts": {"type": "array", "items": {"type": "string"},
                          "description": "typed ids such as pr:12, issue:3, sha:<40 hex>"},
            "summary": {"type": "string", "description": "what happened, for a person, in plain words"},
        },
    }


def drive(prompt: str, state: str, usd: float, cwd: Path) -> tuple[Optional[dict], Optional[float]]:
    """Run one step. Returns (structured output or None, cost)."""
    cmd = ["claude", "-p", prompt, "--output-format", "json",
           "--json-schema", json.dumps(schema_for(state)), "--max-budget-usd", str(usd),
           *shlex.split(os.environ.get("FACTORY_CLAUDE_ARGS", ""))]
    timeout = int(os.environ.get("FACTORY_STEP_TIMEOUT", "3600"))
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, None
    cost = data.get("total_cost_usd")
    block = data.get("structured_output")
    if not valid(block, state):
        return None, cost
    return block, cost


def valid(block: Any, state: str) -> bool:
    return (isinstance(block, dict) and block.get("verdict") in STEPS[state][1]
            and block.get("escalate") in ESCALATE
            and isinstance(block.get("artifacts"), list)
            and all(isinstance(a, str) for a in block["artifacts"])
            and isinstance(block.get("summary"), str))


# -- the engine ---------------------------------------------------------------------------

class Tick:
    def __init__(self, workspace: Path, forge: Any, driver: Callable = drive, today: Optional[str] = None):
        self.ws = workspace
        self.forge = forge
        self.driver = driver
        self.today = today or datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        self.notes: list[str] = []
        git_dir = Path(run(["git", "rev-parse", "--absolute-git-dir"], workspace).stdout.strip())
        self.dir = git_dir / "factory"
        self.dir.mkdir(exist_ok=True)
        self.state_file = self.dir / "state.json"
        self.state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        self.state.setdefault("items", {})
        self.state.setdefault("admitted", {})

    def save(self) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True))
        tmp.replace(self.state_file)

    def git(self, *args: str, check: bool = True) -> str:
        return run(["git", *args], self.ws, check=check).stdout.strip()

    def prepare(self) -> Optional[dict]:
        """Check the workspace and read the policy. None when the factory is disabled."""
        if self.git("config", "--bool", "factory.workspace", check=False) != "true":
            raise Stop("not a factory workspace (`git config factory.workspace true` is unset)")
        if self.git("status", "--porcelain"):
            raise Stop("the workspace has uncommitted changes")
        repo = self.forge.call("repo")
        if repo.get("fork"):
            raise Stop("the workspace is a fork; this version runs only in the upstream repository")
        self.main = repo["default_branch"]
        self.git("fetch", "-q", "origin", self.main)
        policy, source = None, None
        for name in ("CLAUDE.md", "AGENTS.md"):
            text = self.git("show", f"origin/{self.main}:{name}", check=False)
            try:
                policy = parse_policy(text)
            except PolicyError as exc:
                raise Stop(f"the `## Factory` policy in {name} at origin/{self.main} is invalid: {exc}")
            if policy is not None:
                source = name
                break
        if policy is None or not policy["enabled"]:
            return None
        self.policy, self.source = policy, source
        self.login = self.forge.call("viewer")["login"]
        if self.login in policy["maintainers"]:
            raise Stop(f"the policy lists the factory's own account @{self.login} as a maintainer")
        return policy

    def by_maintainer(self, number: int, event: str, label: str, after: str = "") -> bool:
        """The last `event` on the pinned `label` was a maintainer's, later than `after` and than
        the pin, so a label renamed or recreated into the factory's name never carries old events."""
        pin = self.state["labels"][label]
        events = [e for e in self.forge.call("issue", "events", str(number))
                  if e.get("event") == event and e.get("label_id") == pin["id"]]
        return (bool(events) and events[-1].get("actor") in self.policy["maintainers"]
                and events[-1].get("created_at", "") > max(after, pin["at"]))

    def pin_labels(self) -> None:
        """Create the factory's labels, pin their ids on first sight, and stop if one was replaced."""
        pins = self.state.setdefault("labels", {})
        current = {}
        for _ in range(2):
            current = {l["name"]: l.get("id", "") for l in self.forge.call("label", "list", "--limit", "1000")}
            missing = [name for name in LABELS if name not in current]
            if not missing:
                break
            for name in missing:
                description, color = LABELS[name]
                self.forge.call("label", "create", name, "--description", description, "--color", color,
                                "--if-not-exists")
        for name in LABELS:
            if not current.get(name):
                raise Stop(f"label `{name}` has no id on the forge")
            if name not in pins:
                pins[name] = {"id": current[name], "at": now()}
            elif pins[name]["id"] != current[name]:
                raise Stop(f"label `{name}` was deleted or replaced since the factory pinned it; "
                           f"a person checks why, then removes its entry under `labels` in state.json")
        self.save()

    def fingerprint(self, issue: dict) -> str:
        return hashlib.sha256(json.dumps([issue.get("title", ""), issue.get("body", "")]).encode()).hexdigest()

    def still_admitted(self, number: int, item: dict) -> Optional[str]:
        """Why the item may no longer run, or None."""
        issue = self.forge.call("issue", "view", str(number))
        if issue.get("state") != "open" and item["state"] == "resolving":
            return "the issue is closed"
        if KIND not in issue.get("labels", []):
            return f"the `{KIND}` label was removed"
        if self.fingerprint(issue) != item.get("text"):
            return "the issue's title or body changed after it was admitted; a maintainer reads it again"
        return None

    def labels(self, number: int, add: list[str] = (), remove: list[str] = (), assign: bool = False) -> None:
        args = ["issue", "edit", str(number)]
        args += [x for name in add for x in ("--add-label", name)]
        args += [x for name in remove for x in ("--remove-label", name)]
        if assign:
            args += [x for login in self.policy["maintainers"] for x in ("--add-assignee", login)]
        self.forge.call(*args)

    def escalate(self, number: int, item: dict, reason: str, detail: str) -> None:
        item["resume"], item["state"] = item["state"], "escalated"
        item["escalated_at"] = now()
        self.save()
        mentions = " ".join(f"@{m}" for m in self.policy["maintainers"])
        self.forge.comment(number, f"The factory stopped on this issue ({reason}).\n\n{detail}\n\n"
                                   f"{mentions}: remove the `{NEEDS_HUMAN}` label to let it retry this step.")
        self.labels(number, add=[NEEDS_HUMAN], assign=True)
        self.notes.append(f"#{number}: escalated ({reason}). {detail}")

    def tick(self) -> int:
        if self.prepare() is None:
            print("The factory is disabled: no `## Factory` section with `enabled: yes` at upstream main.")
            return 0
        self.pin_labels()
        items = self.state["items"]
        self.resume_escalated(items)
        self.follow_prs(items)
        number = next((int(n) for n, i in sorted(items.items(), key=lambda kv: int(kv[0]))
                       if i["state"] in STEPS), None)
        if number is None:
            number = self.admit()
        if number is None:
            self.notes.append("Nothing to do.")
        else:
            self.step(number, items[str(number)])
        print("\n".join(self.notes))
        return 0

    def resume_escalated(self, items: dict) -> None:
        for n, item in items.items():
            if item["state"] != "escalated":
                continue
            issue = self.forge.call("issue", "view", n)
            if NEEDS_HUMAN in issue["labels"]:
                continue
            if self.by_maintainer(int(n), "unlabeled", NEEDS_HUMAN, after=item.get("escalated_at", "")):
                item["state"], item["runs"] = item.pop("resume"), 0
                item["text"] = self.fingerprint(issue)
                self.notes.append(f"#{n}: a maintainer cleared the escalation; retrying `{item['state']}`.")
            else:
                self.labels(int(n), add=[NEEDS_HUMAN])
                self.notes.append(f"#{n}: `{NEEDS_HUMAN}` is missing but no maintainer removed it; put back.")
            self.save()

    def follow_prs(self, items: dict) -> None:
        for n, item in items.items():
            if item["state"] != "pr-open":
                continue
            pr = self.forge.call("pr", "view", str(item["pr"]))
            if pr.get("merged"):
                item["state"], item["runs"] = "accepting", 0
                self.notes.append(f"#{n}: PR #{item['pr']} was merged; acceptance check next.")
            elif pr.get("state") == "closed":
                self.escalate(int(n), item, "needs-decision", f"PR #{item['pr']} was closed without merging.")
            self.save()

    def admit(self) -> Optional[int]:
        if self.state["admitted"].get(self.today, 0) >= self.policy["items-per-day"]:
            self.notes.append(f"Today's budget of {self.policy['items-per-day']} new items is used up.")
            return None
        issues = self.forge.call("issue", "list", "--label", KIND, "--state", "open", "--limit", "100")
        for issue in sorted(issues, key=lambda i: i["number"]):
            n = issue["number"]
            if str(n) in self.state["items"] or not self.by_maintainer(n, "labeled", KIND):
                continue
            text = self.fingerprint(self.forge.call("issue", "view", str(n)))
            self.state["items"][str(n)] = {"state": "resolving", "runs": 0, "pr": None,
                                           "admitted": self.today, "text": text}
            self.state["admitted"][self.today] = self.state["admitted"].get(self.today, 0) + 1
            self.save()
            self.notes.append(f"#{n}: admitted.")
            return n
        return None

    def step(self, number: int, item: dict) -> None:
        state = item["state"]
        prompt = (f"/coding:resolve-issue {number}" if state == "resolving"
                  else f"/coding:qa accept PR {item['pr']}")
        why = self.still_admitted(number, item)
        if why:
            self.escalate(number, item, "needs-decision", f"The factory did not run `{prompt}`: {why}.")
            return
        self.git("checkout", "-q", "--detach", f"origin/{self.main}")
        item["runs"] += 1
        self.save()
        block, cost = self.driver(prompt, state, self.policy["usd-per-step"], self.ws)
        spent = f" (cost {cost:.2f} USD)" if isinstance(cost, (int, float)) else ""
        self.notes.append(f"#{number}: ran `{prompt}`{spent}.")
        if self.git("status", "--porcelain"):
            self.escalate(number, item, "stop-condition", f"`{prompt}` left uncommitted changes in the workspace.")
            raise Stop("the step left the workspace dirty; clean it by hand")
        if block is None:
            if item["runs"] >= self.policy["step-runs"]:
                self.escalate(number, item, "not-run",
                              f"`{prompt}` gave no valid result in {item['runs']} runs.")
            else:
                self.notes.append(f"#{number}: no valid result; it will run again next tick.")
            return
        verdict, summary = block["verdict"], block["summary"].strip()
        if state == "resolving" and verdict == "PR-OPEN":
            pr = self.opened_pr(number, block["artifacts"])
            if pr is None:
                self.escalate(number, item, "needs-decision",
                              f"`{prompt}` said a PR is open but named none that closes this issue.\n\n{summary}")
                return
            item["state"], item["pr"] = "pr-open", pr
            self.save()
            self.forge.comment(number, f"The factory opened PR #{pr}. A person reviews and merges it; "
                                       f"the factory then checks the merged change with `qa accept`.\n\n{summary}")
            self.labels(number, add=[PR_OPEN])
            self.notes.append(f"#{number}: PR #{pr} is open and waits for a person to merge it.")
        elif state == "accepting" and verdict == "ACCEPT":
            item["state"] = "done"
            self.save()
            self.forge.comment(number, f"The factory's acceptance check passed on the merged PR #{item['pr']}.\n\n{summary}")
            self.labels(number, add=[DONE], remove=[PR_OPEN])
            self.notes.append(f"#{number}: done.")
        else:
            reason = block["escalate"] if block["escalate"] != "none" else "needs-decision"
            self.escalate(number, item, reason, f"`{prompt}` ended with {verdict}.\n\n{summary}")

    def opened_pr(self, number: int, artifacts: list[str]) -> Optional[int]:
        for artifact in artifacts:
            match = re.fullmatch(r"pr:#?(\d+)", artifact.strip())
            if not match:
                continue
            pr = self.forge.call("pr", "view", match.group(1))
            if (pr.get("state") == "open" and pr.get("author") == self.login
                    and number in (pr.get("closing_issues") or [])):
                return int(match.group(1))
        return None

    def status(self) -> int:
        if self.prepare() is None:
            print("The factory is disabled: no `## Factory` section with `enabled: yes` at upstream main.")
            return 0
        print(f"Policy: {self.source} at origin/{self.main}; maintainers "
              + ", ".join(f"@{m}" for m in self.policy["maintainers"]) + ".")
        items = self.state["items"]
        if not items:
            print("No items yet.")
        for n, item in sorted(items.items(), key=lambda kv: int(kv[0])):
            pr = f", PR #{item['pr']}" if item.get("pr") else ""
            resume = f" (at `{item['resume']}`)" if item["state"] == "escalated" else ""
            print(f"#{n}: {item['state']}{resume}{pr}, {item['runs']} run(s) of the current step.")
        return 0


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("tick", "status"):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 64
    workspace = Path.cwd()
    try:
        tick = Tick(workspace, Forge(workspace))
    except Stop as exc:
        print(f"Stopped: {exc}")
        return 1
    with open(tick.dir / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another tick is running in this workspace.")
            return EXIT_BUSY
        try:
            return tick.tick() if argv[0] == "tick" else tick.status()
        except Stop as exc:
            print("\n".join([*tick.notes, f"Stopped: {exc}"]))
            return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
