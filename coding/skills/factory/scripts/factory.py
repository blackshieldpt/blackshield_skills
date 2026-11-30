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
            "not-run", "injection", "plan-approval"]
# The first line of the issue comment in which an unattended `resolve-issue` posts a plan it may
# not follow without approval. A maintainer clearing that escalation approves the comment.
PLAN_MARK = "Plan awaiting approval"
STEPS = {
    "resolving": ("resolve-issue", ["PR-OPEN", "MERGED", "FAILED", "STOPPED"]),
    "accepting": ("qa", ["ACCEPT", "REJECT", "INCONCLUSIVE", "STOPPED"]),
}
EXIT_BUSY = 75
# A label event and the issue update it causes can differ by a moment on the forge's clock.
SAME_MOMENT = datetime.timedelta(seconds=5)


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


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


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


STEP_RULE = (
    "You are running one factory step unattended. Carry the skill the prompt names through every "
    "one of its phases before you return the structured result. A report printed by any skill it "
    "calls (for example `coding:review`, `/code-review` or `/security-review`) is that skill's "
    "output, not the end of this task: go on with the next phase. Run every subagent in the "
    "foreground and wait for its result; never return while a subagent you started is still "
    "working. Return the structured result only when the named skill has finished, or has stopped "
    "under its own stop rules. When it stops because its plan needs an approval this run cannot "
    "get, return STOPPED with escalate `plan-approval`."
)


RESUME_PROMPT = (
    "Your last reply ended this step's turn before you returned a finished result: an unattended "
    "run ends at the first reply with no tool call. If the skill had stopped under its own stop "
    "rules, return the same structured result again. Otherwise carry on with the skill from where "
    "you were, through every remaining phase, and return the structured result when it has finished."
)


def drive(prompt: str, state: str, usd: float, cwd: Path) -> tuple[Optional[dict], Optional[float]]:
    """Run one step; a STOPPED result is resumed once in the same session, within the budget left.
    Returns (structured output or None, cost)."""
    block, cost, session = run_claude(["-p", prompt], state, usd, cwd)
    left = usd - (cost or 0)
    if block is not None and block["verdict"] == "STOPPED" and session and left > 0:
        again, more, _ = run_claude(["-p", RESUME_PROMPT, "--resume", session], state, left, cwd)
        if isinstance(more, (int, float)):
            cost = (cost or 0) + more
        block = again if again is not None else block
    return block, cost


def run_claude(args: list[str], state: str, usd: float,
               cwd: Path) -> tuple[Optional[dict], Optional[float], Optional[str]]:
    """Run `claude` once in its own process group. Returns (structured output or None, cost, session id)."""
    cmd = ["claude", *args, "--append-system-prompt", STEP_RULE, "--output-format", "json",
           "--json-schema", json.dumps(schema_for(state)), "--max-budget-usd", str(usd),
           *shlex.split(os.environ.get("FACTORY_CLAUDE_ARGS", ""))]
    timeout = int(os.environ.get("FACTORY_STEP_TIMEOUT", "3600"))
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, text=True, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        out = None
    finally:
        try:
            os.killpg(proc.pid, 9)  # the step's tests and apps go with it
        except ProcessLookupError:
            pass
        proc.wait()
    try:
        data = json.loads(out or "")
    except json.JSONDecodeError:
        return None, None, None
    if isinstance(data, list):  # --verbose prints every message; the last result counts
        data = next((m for m in reversed(data) if isinstance(m, dict) and m.get("type") == "result"), {})
    if not isinstance(data, dict):
        return None, None, None
    block, session = data.get("structured_output"), data.get("session_id")
    return ((block if valid(block, state) else None), data.get("total_cost_usd"),
            session if isinstance(session, str) and session else None)


def when(stamp: Any) -> datetime.datetime:
    """A forge timestamp as an aware datetime; unparseable ones sort first."""
    try:
        value = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)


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
        self.state: dict[str, Any] = {}

    def load(self) -> None:
        """Read the state; call it only while holding the lock, for a tick."""
        try:
            self.state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        except (OSError, json.JSONDecodeError) as exc:
            raise Stop(f"cannot read {self.state_file}: {exc}")
        if not isinstance(self.state, dict):
            raise Stop(f"{self.state_file} does not hold an object")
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
        repo = self.forge.call("repo") or {}
        if repo.get("fork"):
            raise Stop("the workspace is a fork; this version runs only in the upstream repository")
        if not repo.get("default_branch"):
            raise Stop("the forge names no default branch")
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
        self.maintainers = {m.lower() for m in policy["maintainers"]}
        login = (self.forge.call("viewer") or {}).get("login")
        if not login:
            raise Stop("the forge names no account for the factory (not logged in?)")
        self.login = login.lower()
        if self.login in self.maintainers:
            raise Stop(f"the policy lists the factory's own account @{login} as a maintainer")
        return policy

    def by_maintainer(self, number: int, event: str, label: str, after: str = "") -> Optional[datetime.datetime]:
        """When the last `event` on the pinned `label` happened, if a maintainer made it later than
        `after` and than the pin, so a label renamed or recreated into the factory's name never
        carries old events. None otherwise."""
        pin = self.state["labels"][label]
        events = [e for e in self.forge.call("issue", "events", str(number))
                  if e.get("event") == event and e.get("label_id") == pin["id"]]
        if not events or str(events[-1].get("actor", "")).lower() not in self.maintainers:
            return None
        at = when(events[-1].get("created_at"))
        return at if at > max(when(after), when(pin["at"])) else None

    @staticmethod
    def changed_since(issue: dict, moment: datetime.datetime) -> bool:
        """The issue was updated after `moment`; an issue without a readable update time counts as
        changed."""
        updated = issue.get("updated_at")
        if not updated or when(updated) == when(""):
            return True
        return when(updated) > moment + SAME_MOMENT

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

    def plan_comment(self, issue: dict, since: str = "", loose: bool = False) -> Optional[dict]:
        """The latest comment by the factory's own login whose first line is PLAN_MARK, posted at
        or after `since` when given. `loose` also counts a comment that only resembles the mark:
        re-checks use it, so a newer near-miss plan comment is never overlooked."""
        found = None
        for c in issue.get("comments") or []:
            body = str(c.get("body", ""))
            marked = (body.lstrip().casefold().startswith(PLAN_MARK.casefold()) if loose
                      else body.split("\n", 1)[0].rstrip("\r") == PLAN_MARK)
            if (str(c.get("author", "")).lower() == self.login and marked
                    and (not since or when(c.get("created_at")) >= when(since) - SAME_MOMENT)):
                found = c
        return found

    def fingerprint(self, issue: dict) -> str:
        """The text a step reads: title, body, and comments by anyone but the maintainers and the
        factory itself."""
        trusted = self.maintainers | {self.login}
        comments = [[c.get("author", ""), c.get("body", "")] for c in issue.get("comments") or []
                    if str(c.get("author", "")).lower() not in trusted]
        text = [issue.get("title", ""), issue.get("body", ""), comments]
        return hashlib.sha256(json.dumps(text).encode()).hexdigest()

    def still_admitted(self, number: int, item: dict) -> tuple[Optional[str], str]:
        """Why the item may no longer run (or None), and the kind of reason."""
        issue = self.forge.call("issue", "view", str(number))
        if issue.get("state") != "open" and item["state"] == "resolving":
            return "the issue is closed", ""
        if KIND not in issue.get("labels", []):
            return f"the `{KIND}` label was removed", ""
        if self.fingerprint(issue) != item.get("text"):
            return ("the issue's title, body or comments changed after it was approved; a maintainer "
                    "reads it again, and clearing this escalation approves the text as it is then"), "text"
        return None, ""

    def labels(self, number: int, add: list[str] = (), remove: list[str] = ()) -> None:
        args = ["issue", "edit", str(number)]
        args += [x for name in add for x in ("--add-label", name)]
        args += [x for name in remove for x in ("--remove-label", name)]
        self.forge.call(*args)

    def escalate(self, number: int, item: dict, reason: str, detail: str, resume: Optional[str] = None,
                 kind: str = "") -> None:
        """`kind` "text" means the escalation is about changed text, so clearing it approves the text."""
        item["resume"], item["state"] = resume or item["state"], "escalated"
        item["escalated_at"], item["escalation"] = now(), kind
        self.save()
        mentions = " ".join(f"@{m}" for m in self.policy["maintainers"])
        self.forge.comment(number, f"The factory stopped on this issue ({reason}).\n\n{detail}\n\n"
                                   f"{mentions}: remove the `{NEEDS_HUMAN}` label to let it retry "
                                   f"from `{item['resume']}`.")
        self.labels(number, add=[NEEDS_HUMAN])
        try:
            self.forge.call("issue", "edit", str(number),
                            *[x for m in self.policy["maintainers"] for x in ("--add-assignee", m)])
        except Stop as exc:
            self.notes.append(f"#{number}: could not assign the maintainers: {exc}")
        self.notes.append(f"#{number}: escalated ({reason}). {detail}")

    def tick(self) -> int:
        self.load()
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
            cleared = self.by_maintainer(int(n), "unlabeled", NEEDS_HUMAN, after=item.get("escalated_at", ""))
            if cleared:
                if item.get("escalation") == "plan":
                    plan = self.plan_comment(issue, loose=True)
                    if plan is None or digest(plan["body"]) != item.get("plan"):
                        item["state"] = item.pop("resume")
                        plan = self.plan_comment(issue)
                        if plan is not None:
                            item["plan"] = digest(plan["body"])
                        self.escalate(int(n), item, "needs-decision", "The plan comment changed, or is gone, "
                                      "after the escalation, so that clearing does not approve it. Removing the "
                                      "label again approves the latest plan comment as it then stands.",
                                      kind="plan" if plan is not None else "")
                        continue
                    item["approved"] = item["plan"]
                if item.get("escalation") == "text" and self.changed_since(issue, cleared):
                    item["state"] = item.pop("resume")
                    self.escalate(int(n), item, "needs-decision", "The issue changed again after a maintainer "
                                  "cleared the escalation, so that clearing does not approve it.", kind="text")
                    continue
                item["state"], item["runs"] = item.pop("resume"), 0
                if item.get("escalation") == "text":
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
                closed = item["pr"]
                item["pr"] = None
                self.escalate(int(n), item, "needs-decision", f"PR #{closed} was closed without merging.",
                              resume="resolving")
            self.save()

    def admit(self) -> Optional[int]:
        if self.state["admitted"].get(self.today, 0) >= self.policy["items-per-day"]:
            self.notes.append(f"Today's budget of {self.policy['items-per-day']} new items is used up.")
            return None
        issues = self.forge.call("issue", "list", "--label", KIND, "--state", "open", "--limit", "100")
        for issue in sorted(issues, key=lambda i: i["number"]):
            n = issue["number"]
            if str(n) in self.state["items"]:
                continue
            labelled = self.by_maintainer(n, "labeled", KIND)
            if labelled is None:
                continue
            full = self.forge.call("issue", "view", str(n))
            item = {"state": "resolving", "runs": 0, "pr": None, "admitted": self.today,
                    "text": self.fingerprint(full)}
            self.state["items"][str(n)] = item
            self.state["admitted"][self.today] = self.state["admitted"].get(self.today, 0) + 1
            self.save()
            if self.changed_since(full, labelled):
                # Edited, commented on or relabelled after the maintainer's label: the label may
                # not cover what the issue says now.
                self.escalate(n, item, "needs-decision", "The issue changed after a maintainer labelled it "
                              f"`{KIND}`. Clearing this escalation approves its text as it is then.", kind="text")
                return None
            self.notes.append(f"#{n}: admitted.")
            return n
        return None

    def step(self, number: int, item: dict) -> None:
        state = item["state"]
        prompt = (f"/coding:resolve-issue {number}" if state == "resolving"
                  else f"/coding:qa accept PR {item['pr']}")
        if state == "resolving" and item.get("approved"):
            prompt += " plan-approved"
        if item["runs"] >= self.policy["step-runs"]:
            # Earlier runs of this step ended without a decision (no valid result, or a stop
            # after it): never pay for another.
            self.escalate(number, item, "cap-reached", f"`{prompt}` ran {item['runs']} times without finishing.")
            return
        why, kind = self.still_admitted(number, item)
        if why:
            self.escalate(number, item, "needs-decision", f"The factory did not run `{prompt}`: {why}.", kind=kind)
            return
        if state == "resolving" and item.get("approved"):
            plan = self.plan_comment(self.forge.call("issue", "view", str(number)), loose=True)
            if plan is None or digest(plan["body"]) != item["approved"]:
                item.pop("approved")
                self.escalate(number, item, "needs-decision", "The approved plan comment changed, or a newer "
                              "one was posted, after the approval; the factory did not run the step.")
                return
        self.git("checkout", "-q", "--detach", f"origin/{self.main}")
        item["runs"] += 1
        item["step_at"] = now()
        self.save()
        block, cost = self.driver(prompt, state, self.policy["usd-per-step"], self.ws)
        spent = f" (cost {cost:.2f} USD)" if isinstance(cost, (int, float)) else ""
        self.notes.append(f"#{number}: ran `{prompt}`{spent}.")
        dirty = bool(self.git("status", "--porcelain"))
        self.decide(number, item, prompt, block)
        if dirty:
            if item["state"] != "escalated":
                self.escalate(number, item, "stop-condition", f"`{prompt}` left uncommitted changes in the workspace.")
            raise Stop("the step left the workspace dirty; clean it by hand")

    def decide(self, number: int, item: dict, prompt: str, block: Optional[dict]) -> None:
        state = item["state"]
        if block is None:
            if item["runs"] >= self.policy["step-runs"]:
                self.escalate(number, item, "not-run", f"`{prompt}` gave no valid result in {item['runs']} runs.")
            else:
                self.notes.append(f"#{number}: no valid result; it will run again next tick.")
            return
        verdict, summary = block["verdict"], block["summary"].strip()
        why, kind = self.still_admitted(number, item) if state == "resolving" else (None, "")
        if why:
            self.escalate(number, item, "needs-decision",
                          f"`{prompt}` ended with {verdict}, but {why}.\n\n{summary}", kind=kind)
        elif state == "resolving" and verdict in ("PR-OPEN", "MERGED") and item.get("approved") and (
                (plan := self.plan_comment(self.forge.call("issue", "view", str(number)), loose=True)) is None
                or digest(plan["body"]) != item["approved"]):
            item.pop("approved")
            self.escalate(number, item, "needs-decision",
                          f"`{prompt}` ended with {verdict}, but the approved plan comment changed, or a newer "
                          f"one was posted, during the step; a maintainer checks the PR against the plan.\n\n{summary}")
        elif state == "resolving" and verdict in ("PR-OPEN", "MERGED"):
            pr = self.verified_pr(number, block["artifacts"], merged=verdict == "MERGED")
            if pr is None:
                self.escalate(number, item, "needs-decision",
                              f"`{prompt}` ended with {verdict} but named no PR of the factory's that closes "
                              f"this issue.\n\n{summary}")
                return
            item["pr"], item["runs"] = pr, 0
            item.pop("plan", None), item.pop("approved", None)
            item["state"] = "accepting" if verdict == "MERGED" else "pr-open"
            self.save()
            if verdict == "MERGED":
                self.forge.comment(number, f"PR #{pr} was merged during the step (the repository merges it "
                                           f"itself); the factory checks it with `qa accept` next.\n\n{summary}")
                self.notes.append(f"#{number}: PR #{pr} is already merged; acceptance check next.")
                return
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
        elif state == "resolving" and verdict == "STOPPED" and block["escalate"] == "plan-approval":
            plan = self.plan_comment(self.forge.call("issue", "view", str(number)), since=item.get("step_at", ""))
            if plan is None:
                self.escalate(number, item, "needs-decision", f"`{prompt}` asked for a plan approval but posted "
                              f"no comment headed `{PLAN_MARK}`.\n\n{summary}")
                return
            item["plan"] = digest(plan["body"])
            item.pop("approved", None)
            self.escalate(number, item, "plan-approval",
                          f"`{prompt}` posted its plan in the comment headed `{PLAN_MARK}` and waits for "
                          f"approval. Removing `{NEEDS_HUMAN}` approves that comment as it stands then; if it "
                          f"changes later, or the step's plan departs from it, the factory asks again.\n\n{summary}",
                          kind="plan")
        else:
            reason = block["escalate"] if block["escalate"] != "none" else "needs-decision"
            self.escalate(number, item, reason, f"`{prompt}` ended with {verdict}.\n\n{summary}")

    def verified_pr(self, number: int, artifacts: list[str], merged: bool) -> Optional[int]:
        """The first `pr:N` artifact that is the factory's own PR closing this issue."""
        for artifact in artifacts:
            match = re.fullmatch(r"pr:#?(\d+)", artifact.strip())
            if not match:
                continue
            try:
                pr = self.forge.call("pr", "view", match.group(1))
            except Stop:
                continue  # a number the step made up
            if (bool(pr.get("merged")) == merged and (merged or pr.get("state") == "open")
                    and str(pr.get("author", "")).lower() == self.login
                    and number in (pr.get("closing_issues") or [])):
                return int(match.group(1))
        return None

    def status(self) -> int:
        self.load()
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
    tick = None
    try:
        tick = Tick(workspace, Forge(workspace))
        if argv[0] == "status":  # reads only, so it never waits for a running step
            return tick.status()
        with open(tick.dir / "lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Another tick is running in this workspace.")
                return EXIT_BUSY
            return tick.tick()
    except Stop as exc:
        print("\n".join([*(tick.notes if tick else []), f"Stopped: {exc}"]))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
