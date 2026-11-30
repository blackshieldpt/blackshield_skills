#!/usr/bin/env python3
"""plan-loop engine: work the plan backlog one plan at a time, headless, until a person is needed.

Each step runs as `claude -p --json-schema` in an engine-owned worktree of the repository; the
engine decides only from the structured result and the plans index. It never pushes or merges here.

Usage: loop.py run [--usd-total N] [--usd-per-step N] [--max-plans N] [--improve-rounds N]
                   [--effort quick|standard|deep] [--stop-reject] | forget NNN | status
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import types
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional

HERE = Path(__file__).resolve().parent
CLAUDE_STEP = HERE.parent.parent / "_shared" / "claude_step.py"
claude_step = types.ModuleType("claude_step")
claude_step.__file__ = str(CLAUDE_STEP)
exec(compile(CLAUDE_STEP.read_bytes(), str(CLAUDE_STEP), "exec", dont_inherit=True), claude_step.__dict__)

STATUSES = ("TODO", "IN PROGRESS", "DONE", "BLOCKED", "REJECTED", "SUPERSEDED")
ESCALATE = ["none", "needs-decision", "stop-condition", "auth", "injection"]
HEADING = "## Execution order & status"
EXIT_REFUSED = 2
EXIT_USAGE = 64
EXIT_BUSY = 75
KINDS = {
    "review-plan": ["READY", "REVISE", "REJECT", "STOPPED"],
    "execute": ["APPROVE", "BLOCK", "STOPPED"],
    "reconcile": ["DONE", "STOPPED"],
    "improve": ["PLANS-WRITTEN", "NOTHING", "STOPPED"],
    "pr-review": ["APPROVE", "REVISE", "BLOCK", "STOPPED"],
}
STEP_RULE = (
    "You are running one `coding:plan-loop` step unattended, in the engine's own worktree of the "
    "repository. Carry the skill the prompt names through every one of its phases before you "
    "return the structured result. A report printed by any skill it calls is that skill's output, "
    "not the end of this task. Run every subagent in the foreground and wait for its result. "
    "Never ask a question: when the skill needs a person, return STOPPED with escalate "
    "`needs-decision` and say what is needed in the summary. In the user's checkout and in this "
    "worktree, write nothing outside the plans directory except the executor worktrees "
    "`coding:execute-plan` creates; scratch directories elsewhere are fine. Never push, never "
    "merge, and never write to the forge (no PRs, comments or labels); the engine does those."
)


class Stop(Exception):
    """The loop cannot go on; the message says why and what a person should do."""


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- git ----------------------------------------------------------------------------------

def git_proc(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    """Run git with no hooks and no prompts; the only way the engine runs git."""
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env, timeout=300)
    except subprocess.TimeoutExpired:
        raise Stop(f"`git {' '.join(args[:3])}` timed out after 300 s; check the repository and run again")
    if check and proc.returncode != 0:
        raise Stop(f"`git {' '.join(args[:3])}` failed: {proc.stderr.strip()[:300]}")
    return proc


def git(*args: str, cwd: Path, check: bool = True) -> str:
    return git_proc(*args, cwd=cwd, check=check).stdout.strip()


# -- the plans index ----------------------------------------------------------------------

@dataclass
class Row:
    plan: str
    old: bool
    depends: list[str]
    status: str
    cell: str
    line: int


def parse_depends(cell: str) -> list[str]:
    cell = cell.strip()
    if cell in ("", "—", "-", "none"):
        return []
    out: list[str] = []
    for part in cell.split(","):
        part = part.strip()
        span = re.fullmatch(r"(\d+)\s*[–-]\s*(\d+)", part)
        if span:
            out.extend(f"{n:03d}" for n in range(int(span[1]), int(span[2]) + 1))
        elif part:
            out.append(part)
    return out


def parse_index(text: str) -> list[Row]:
    rows: list[Row] = []
    inside = False
    for number, line in enumerate(text.split("\n"), 1):
        if line.startswith("## "):
            inside = line.strip() == HEADING
            continue
        stripped = line.strip()
        if not inside or not stripped.startswith("|"):
            continue
        body = stripped[1:-1] if stripped.endswith("|") else stripped[1:]
        cells = [c.strip() for c in body.split("|")]
        match = re.fullmatch(r"(\d{3})( \(old\))?", cells[0])
        if not match or len(cells) < 6:
            continue
        cell = cells[5]
        status = next((s for s in ("IN PROGRESS", *STATUSES) if cell.startswith(s)), None)
        if status is None:
            raise Stop(f"plans index line {number}: unknown status {cell[:40]!r}; fix the cell")
        rows.append(Row(match[1], bool(match[2]), parse_depends(cells[4]), status, cell, number))
    return rows


def done_commit(cell: str) -> Optional[str]:
    match = re.search(r"@ `([0-9a-f]{7,40})`", cell)
    return match[1] if match else None


def merged_token(cell: str) -> bool:
    return bool(re.search(r"(merged `[0-9a-f]{7,40}`|merged #\d+)\s*$", cell))


def set_status(plans_dir: Path, plan: str, new_cell: str) -> None:
    """Replace the status cell of the one non-old row for `plan`; every other byte stays."""
    index = plans_dir / "README.md"
    text = index.read_bytes().decode()
    found = [r for r in parse_index(text) if r.plan == plan and not r.old]
    if len(found) != 1:
        raise Stop(f"plan {plan}: expected one row in {index}, found {len(found)}; fix the index")
    new_cell = new_cell.replace("|", "/").replace("\r", " ").replace("\n", " ")
    lines = text.split("\n")
    line = lines[found[0].line - 1]
    pipes = [i for i, c in enumerate(line) if c == "|"]
    if len(pipes) < 7:
        raise Stop(f"plan {plan}: the index row has no sixth cell to set; fix the index")
    lines[found[0].line - 1] = line[:pipes[5] + 1] + " " + new_cell + " " + line[pipes[6]:]
    tmp = index.with_suffix(".tmp")
    tmp.write_bytes("\n".join(lines).encode())
    tmp.replace(index)


def plan_file(plans_dir: Path, plan: str) -> Path:
    found = sorted(plans_dir.glob(f"{plan}-*.md"))
    if len(found) != 1:
        raise Stop(f"plan {plan}: expected one {plan}-*.md in {plans_dir}, found {len(found)}")
    return found[0]


def premise_ok(text: str) -> bool:
    for line in text.split("\n"):
        if "**Premise verified**:" in line:
            value = line.split("**Premise verified**:", 1)[1].replace("`", "").strip()
            return bool(re.match(r"\d{4}-\d{2}-\d{2}, by coding:review-plan", value)
                        or value.startswith("skipped at quick")
                        or value.startswith("n/a — below the bar"))
    return False


def drift_line(text: str) -> Optional[tuple[str, list[str]]]:
    match = re.search(r"\*\*Drift check[^*]*\*\*: `git diff --stat ([0-9a-f]{7,40})\.\.HEAD -- ([^`]+)`", text)
    if not match:
        return None
    try:
        return match[1], shlex.split(match[2])
    except ValueError:
        return None


# -- steps --------------------------------------------------------------------------------

def schema_for(kind: str) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["verdict", "escalate", "artifacts", "summary"],
        "properties": {
            "verdict": {"enum": KINDS[kind]},
            "escalate": {"enum": ESCALATE},
            "artifacts": {"type": "array", "items": {"type": "string"},
                          "description": "typed ids such as branch:<name>, sha:<40 hex>, pr:<n>"},
            "summary": {"type": "string", "description": "what happened, for a person, in plain words"},
        },
    }


def valid(block: Any, kind: str) -> bool:
    return (isinstance(block, dict) and block.get("verdict") in KINDS[kind]
            and block.get("escalate") in ESCALATE
            and isinstance(block.get("artifacts"), list)
            and all(isinstance(a, str) for a in block["artifacts"])
            and isinstance(block.get("summary"), str))


def drive(prompt: str, kind: str, usd: float, cwd: Path) -> tuple[Optional[dict], Optional[float]]:
    return claude_step.drive(prompt, schema_for(kind), lambda b: valid(b, kind), STEP_RULE, usd, cwd,
                             "PLAN_LOOP_CLAUDE_ARGS", "PLAN_LOOP_STEP_TIMEOUT")


@dataclass
class Options:
    usd_total: float = 50.0
    usd_per_step: float = 10.0
    max_plans: int = 10
    improve_rounds: int = 1
    effort: str = "standard"
    stop_reject: bool = False


def file_digests(paths: list[Path]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in paths:
        try:
            out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            pass
    return out


class Loop:
    def __init__(self, checkout: Path, opts: Options, driver: Callable = drive,
                 today: Optional[str] = None) -> None:
        self.checkout = checkout.resolve()
        self.opts = opts
        self.driver = driver
        self.today = today or date.today().isoformat()
        self.common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir",
                               cwd=self.checkout)).resolve()
        self.dir = self.common / "plan-loop"
        self.dir.mkdir(exist_ok=True)
        self.state_file = self.dir / "state.json"
        self.state: dict[str, Any] = {}
        self.default = ""
        self.notes: list[str] = []
        self.last_drifted: Optional[str] = None
        self.last_reconciled_dep: Optional[str] = None
        self.new_worktrees: list[Path] = []
        self.plans_dir: Optional[Path] = next(
            (d for d in (self.checkout / "plans", self.checkout / "advisor-plans")
             if (d / "README.md").is_file() and HEADING in (d / "README.md").read_text()), None)
        key = hashlib.sha256(str(self.common).encode()).hexdigest()[:16]
        state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        self.work = Path(state_home) / "plan-loop" / key / "work"

    # -- state ----------------------------------------------------------------------------

    def load(self) -> None:
        try:
            self.state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        except (OSError, json.JSONDecodeError) as exc:
            raise Stop(f"cannot read {self.state_file}: {exc}; fix or delete it")
        if not isinstance(self.state, dict):
            raise Stop(f"cannot read {self.state_file}: it does not hold an object; fix or delete it")
        self.state.setdefault("plans", {})

    def save(self) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True))
        tmp.replace(self.state_file)

    def need_plans(self) -> Path:
        if self.plans_dir is None:
            raise Stop("no plans index: run /coding:improve first")
        return self.plans_dir

    def plan_state(self, plan: str) -> dict[str, Any]:
        return self.state["plans"].setdefault(plan, {})

    def rows(self) -> list[Row]:
        return parse_index((self.need_plans() / "README.md").read_text())

    # -- the engine's worktree ------------------------------------------------------------

    def worktrees(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for line in git("worktree", "list", "--porcelain", cwd=self.checkout).split("\n"):
            if line.startswith("worktree "):
                out.append({"path": Path(line[9:]), "branch": None, "prunable": False, "locked": False})
            elif out and line.startswith("branch "):
                out[-1]["branch"] = line[7:].removeprefix("refs/heads/")
            elif out and line.startswith("prunable"):
                out[-1]["prunable"] = True
            elif out and line.startswith("locked"):
                out[-1]["locked"] = True
        return out

    def filtered_status(self, cwd: Path) -> list[str]:
        name = self.need_plans().name
        raw = git_proc("status", "--porcelain=v1", "-z", "--untracked-files=all", cwd=cwd).stdout
        parts = [p for p in raw.split("\0") if p]
        out: list[str] = []
        i = 0
        while i < len(parts):
            entry = parts[i]
            i += 1
            if entry[0] in "RC" or entry[1] in "RC":
                i += 1  # the original path of a rename or copy, with no prefix
            path = entry[3:]
            if path == name or path.startswith(name + "/") or path.startswith(".claude/worktrees/"):
                continue
            out.append(entry)
        return out

    def prepare(self) -> None:
        plans = self.need_plans()
        git("fetch", "-q", "origin", cwd=self.checkout)
        head = git_proc("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=self.checkout, check=False)
        if head.returncode != 0:
            raise Stop("origin/HEAD is unset: run git remote set-head origin --auto")
        self.default = head.stdout.strip().removeprefix("origin/")
        tracked = git_proc("cat-file", "-e", f"origin/{self.default}:{plans.name}", cwd=self.checkout, check=False)
        if tracked.returncode == 0:
            raise Stop(f"plan-loop needs the plans directory untracked; it is tracked at origin/{self.default}")
        work = self.work
        listed = self.worktrees()
        if any(w["prunable"] and w["path"].resolve() == work.resolve() for w in listed):
            git("worktree", "prune", cwd=self.checkout)
            listed = self.worktrees()
        registered = any(w["path"].resolve() == work.resolve() for w in listed)
        if not registered:
            if work.exists() or work.is_symlink():
                raise Stop(f"{work} is left over from an old run: delete it")
            work.parent.mkdir(parents=True, exist_ok=True)
            git("worktree", "add", "--detach", str(work), f"origin/{self.default}", cwd=self.checkout)
        else:
            for line in git("ls-files", "-v", cwd=work).split("\n"):
                if line and (line[0].islower() or line[0] == "S"):
                    raise Stop(f"the plan-loop worktree {work} has hidden index flags: delete it and run again")
            dirty = self.filtered_status(work)
            if dirty:
                raise Stop(f"the plan-loop worktree {work} has changes: {dirty}; inspect them, clean with "
                           f"git -C {work} clean -fd / checkout -- ., and add build outputs to .git/info/exclude")
            git("checkout", "-q", "--detach", f"origin/{self.default}", cwd=work)
            git("clean", "-ffdxq", "-e", plans.name, "-e", ".claude/worktrees", cwd=work)
        link = work / plans.name
        if link.is_symlink():
            if link.resolve() != plans.resolve():
                raise Stop(f"{work} belongs to another checkout of this repository: "
                           "plan-loop supports one plans directory per repository")
        elif link.exists():
            raise Stop(f"{work} belongs to another checkout of this repository: "
                       "plan-loop supports one plans directory per repository")
        else:
            os.symlink(plans, link)

    # -- one step -------------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        common, work = self.common, self.work
        files = [p for p in sorted((common / "hooks").rglob("*")) if p.is_file()] if (common / "hooks").is_dir() else []
        files += [common / "info" / "attributes", common / "info" / "exclude", common / "config.worktree"]
        files += sorted(common.glob("worktrees/*/config.worktree"))
        admin = [work / ".git"]
        for gitdir in sorted(common.glob("worktrees/*/gitdir")):
            try:
                if Path(gitdir.read_text().strip()).resolve() == (work / ".git").resolve():
                    admin += [gitdir, gitdir.parent / "commondir"]
            except OSError:
                pass
        config = git_proc("config", "--file", str(common / "config"), "--list", cwd=self.checkout, check=False)
        heads: dict[str, str] = {}
        for path in (self.checkout, work):
            heads[f"{path} HEAD"] = git_proc("rev-parse", "HEAD", cwd=path, check=False).stdout.strip()
            heads[f"{path} branch"] = git_proc("symbolic-ref", "-q", "HEAD", cwd=path, check=False).stdout.strip()
        return {
            "checkout": self.filtered_status(self.checkout),
            "work": self.filtered_status(work),
            "config": sorted(l for l in config.stdout.split("\n") if l and not l.startswith("branch.")),
            "files": file_digests(files),
            "admin": file_digests(admin),
            "heads": heads,
            "worktrees": sorted(str(w["path"]) for w in self.worktrees()),
        }

    def step(self, kind: str, prompt: str, plan: Optional[str] = None) -> dict[str, Any]:
        o = self.opts
        spent = self.state.get("spent", 0.0)
        if spent + o.usd_per_step > o.usd_total:
            raise Stop(f"budget: spent {spent:.2f} of {o.usd_total:.2f} USD; raise --usd-total to go on")
        before = self.snapshot()
        if kind == "execute":
            self.state["executing"] = plan
            self.save()
        block, cost = self.driver(prompt, kind, o.usd_per_step, self.work)
        if isinstance(cost, bool) or not isinstance(cost, (int, float)):
            cost = o.usd_per_step
        self.state["spent"] = spent + cost
        self.save()
        after = self.snapshot()
        for label, path in (("checkout", self.checkout), ("work", self.work)):
            if before[label] != after[label]:
                changed = sorted(set(before[label]) ^ set(after[label]))
                raise Stop(f"a step changed files outside the plans directory: {changed} in {path}; inspect "
                           "them (build or test output belongs in .git/info/exclude), then run")
        if (before["config"], before["files"], before["admin"]) != (after["config"], after["files"], after["admin"]):
            names = sorted({k for k in {*before["files"], *after["files"], *before["admin"], *after["admin"]}
                            if (before["files"].get(k), before["admin"].get(k)) != (after["files"].get(k), after["admin"].get(k))}
                           | set(before["config"]) ^ set(after["config"]))
            raise Stop(f"a step changed the repository's git config or hooks: {names}; inspect them, then run")
        if before["heads"] != after["heads"]:
            where = sorted({k.rsplit(" ", 1)[0] for k in after["heads"] if before["heads"].get(k) != after["heads"][k]})
            raise Stop(f"a step committed or switched branches in {', '.join(where)}; inspect it, then run")
        self.new_worktrees = [Path(p) for p in after["worktrees"] if p not in before["worktrees"]]
        if kind in ("reconcile", "execute") and isinstance(block, dict) and isinstance(block.get("summary"), str):
            self.notes.append(f"{kind}: {block['summary'][:500]}")
        if block is None:
            raise Stop(f"the {kind} step gave no valid result; check the plan's index row, then run")
        escalate, verdict, summary = block["escalate"], block["verdict"], block["summary"]
        if escalate in ("injection", "auth"):
            raise Stop(f"{kind} step: {escalate}: {summary}")
        if verdict == "STOPPED":
            raise Stop(f"{kind} step stopped: {summary}")
        if escalate != "none" and verdict not in ("BLOCK", "REJECT"):
            raise Stop(f"{kind} step: {escalate}: {summary}")
        return block

    # -- one iteration --------------------------------------------------------------------

    def merge(self, row: Row, branch: str, sha: str) -> None:
        """Plan 053 replaces this with the merge gate."""
        raise Stop(f"plan {row.plan} is approved on {branch} @ {sha[:7]}; merging is not built yet")

    def after_merge(self, plan: str) -> Optional[str]:
        ps = self.plan_state(plan)
        ps.pop("approved", None)
        ps["blocks"] = 0
        done = self.state.setdefault("done", [])
        if plan not in done:
            done.append(plan)
        self.save()
        return "max plans reached" if len(done) >= self.opts.max_plans else None

    def reconcile(self, next_plan: str) -> None:
        self.step("reconcile", f"/coding:reconcile-plans\n\nDriver: coding:plan-loop. Next plan: {next_plan}.")

    def iterate(self) -> Optional[str]:
        plans_dir = self.need_plans()
        self.prepare()
        rows = [r for r in self.rows() if not r.old]
        by: dict[str, Row] = {}
        for r in rows:
            by.setdefault(r.plan, r)
        st = self.state
        pst = st["plans"]
        work = self.work

        # 2. work in flight
        n = st.get("executing")
        if n:
            row = by.get(n)
            if row is not None and row.status == "TODO":
                del st["executing"]
                self.save()
            elif row is None or row.status not in ("IN PROGRESS", "DONE") or (
                    row.status == "DONE" and "approved" not in pst.get(n, {})):
                raise Stop(f"plan {n}'s execute step ended without a recorded result: check its row and "
                           f"{work}/.claude/worktrees/, set the row, then loop.py forget {n}")
        for r in rows:
            if r.status == "IN PROGRESS":
                raise Stop(f"plan {r.plan} is IN PROGRESS: a previous execute step stopped mid-run; check "
                           f"{work}/.claude/worktrees/, then set the row to TODO or DONE")
        for pid in list(pst):
            ps = pst[pid]
            row = by.get(pid)
            if ("approved" in ps or "gate" in ps) and (row is None or row.status != "DONE" or merged_token(row.cell)):
                ps.pop("approved", None)
                ps.pop("gate", None)
                self.save()
        for pid in list(pst):
            ps = pst[pid]
            if "approved" not in ps:
                continue
            row = by[pid]
            commit = done_commit(row.cell)
            if not commit or not ps["approved"]["sha"].startswith(commit):
                ps.pop("approved")
                self.notes.append(f"plan {pid}: its row was changed by a person; the approved result was dropped")
                self.save()
                continue
            self.merge(row, ps["approved"]["branch"], ps["approved"]["sha"])
            return self.after_merge(pid)

        # 3. next plan
        todo = [r for r in rows if r.status == "TODO"]

        def met(dep: str) -> bool:
            d = by.get(dep)
            return d is not None and d.status == "DONE" and merged_token(d.cell)

        chosen = next((r for r in todo if all(met(d) for d in r.depends)), None)
        if chosen is None:
            if not todo:
                if st.get("improve_rounds", 0) >= self.opts.improve_rounds:
                    return "backlog done"
                word = "" if self.opts.effort == "standard" else f" {self.opts.effort}"
                block = self.step("improve", f"/coding:improve{word}")
                st["improve_rounds"] = st.get("improve_rounds", 0) + 1
                self.save()
                link = work / "plans"
                if link.exists() or link.is_symlink():
                    if not link.is_symlink() or link.resolve() != plans_dir.resolve():
                        raise Stop("improve wrote plans to plans/ in the engine worktree, not advisor-plans/: "
                                   "move them, then run")
                return "backlog done" if block["verdict"] == "NOTHING" else None
            first = todo[0]
            dep = next(d for d in first.depends if not met(d))
            drow = by.get(dep)
            if drow is None:
                raise Stop(f"plan {first.plan} depends on {dep}, which has no index row")
            if drow.status != "DONE":
                raise Stop(f"no runnable plan: {first.plan} waits on {dep} ({drow.status})")
            if self.last_reconciled_dep == dep:
                raise Stop(f"no runnable plan: {first.plan} waits on {dep}, which is DONE but not recorded as merged")
            self.last_reconciled_dep = dep
            self.reconcile(first.plan)
            return None
        plan = chosen.plan
        pl = plan_file(plans_dir, plan)
        text = pl.read_text()

        # 4. drift
        found = drift_line(text)
        if found is None:
            raise Stop(f"plan {plan} has no drift-check line in the template form; add one")
        sha, paths = found
        if git_proc("cat-file", "-e", f"{sha}^{{commit}}", cwd=work, check=False).returncode != 0:
            raise Stop(f"plan {plan}'s drift sha {sha} is not in this repository: run /coding:reconcile-plans")
        if git("diff", "--stat", f"{sha}..origin/{self.default}", "--", *paths, cwd=work):
            if self.last_drifted == plan:
                raise Stop(f"reconcile-plans did not refresh plan {plan} (if origin moved meanwhile, run again)")
            self.last_drifted = plan
            self.plan_state(plan)["needs_review"] = True
            self.save()
            self.reconcile(plan)
            return None
        self.last_drifted = None

        # 5. premise
        ps = self.plan_state(plan)
        ref = f"{plans_dir.name}/{pl.name}"
        if not premise_ok(text) or ps.get("needs_review"):
            block = self.step("review-plan", f"/coding:review-plan {ref}")
            summary = block["summary"]
            if block["verdict"] == "READY":
                ps["revises"], ps["needs_review"] = 0, False
                self.save()
                if not premise_ok(pl.read_text()):
                    raise Stop(f"review-plan returned READY but did not stamp plan {plan}; run it yourself")
            elif block["verdict"] == "REVISE":
                ps["revises"] = ps.get("revises", 0) + 1
                ps["needs_review"] = True
                self.save()
                if ps["revises"] >= 2:
                    raise Stop(f"review-plan asked to revise plan {plan} twice: {summary}")
            else:
                if self.opts.stop_reject:
                    raise Stop(f"review-plan rejected plan {plan}: {summary}")
                first_sentence = re.split(r"\. |\n", summary, maxsplit=1)[0][:200]
                set_status(plans_dir, plan, f"REJECTED — {first_sentence} (plan-loop {self.today})")
            return None

        # 6. execute
        base = git("rev-parse", f"origin/{self.default}", cwd=work)
        block = self.step("execute", f"/coding:execute-plan {ref}\n\nDriver: coding:plan-loop. Base commit: {base}.",
                          plan=plan)
        if block["verdict"] == "APPROVE":
            row = next((r for r in self.rows() if r.plan == plan and not r.old), None)
            commit = done_commit(row.cell) if row else None
            arts = block["artifacts"]
            branch = next((a[7:] for a in arts if a.startswith("branch:")), None)
            sha40 = next((a[4:] for a in arts if re.fullmatch(r"sha:[0-9a-f]{40}", a)), None)
            if not (row and row.status == "DONE" and commit and branch and sha40 and sha40.startswith(commit)):
                raise Stop(f"execute-plan approved plan {plan} but its result and the index disagree; check the row")
            ps["approved"] = {"branch": branch, "sha": sha40, "summary": block["summary"]}
            st.pop("executing", None)
            self.save()
            self.merge(row, branch, sha40)
            return self.after_merge(plan)
        ps["blocks"] = ps.get("blocks", 0) + 1
        ps["needs_review"] = True
        ps["last_block"] = block["summary"]
        st.pop("executing", None)
        self.save()
        if block["escalate"] in ("needs-decision", "stop-condition"):
            raise Stop(f"execute-plan blocked plan {plan} and needs a person: {block['summary']}")
        if ps["blocks"] >= 2:
            raise Stop(f"execute-plan blocked plan {plan} twice: {block['summary']}")
        self.clean_executors()
        set_status(plans_dir, plan, "TODO")
        return None

    def clean_executors(self) -> None:
        """After a BLOCK: remove the step's clean executor worktrees and move their branches aside."""
        base = (self.work / ".claude" / "worktrees").resolve()
        branches = {w["path"].resolve(): w["branch"] for w in self.worktrees()}
        for path in self.new_worktrees:
            path = path.resolve()
            if base not in path.parents:
                continue
            branch = branches.get(path)
            try:
                gitfile = (path / ".git").read_text().strip().removeprefix("gitdir:").strip()
                inside = (self.common / "worktrees").resolve() in Path(gitfile).resolve().parents
            except OSError:
                inside = False
            if not inside:
                self.notes.append(f"executor worktree {path} does not point into the repository; left alone")
                continue
            if git("status", "--porcelain", cwd=path):
                self.notes.append(f"executor worktree {path} (branch {branch}) has changes; left in place")
                continue
            if git_proc("worktree", "remove", str(path), cwd=self.work, check=False).returncode != 0:
                self.notes.append(f"executor worktree {path} (branch {branch}) could not be removed; left in place")
                continue
            if branch is None:
                self.notes.append(f"removed executor worktree {path}")
                continue
            n = 1
            while git_proc("show-ref", "--verify", "-q", f"refs/heads/{branch}-blocked-{n}",
                           cwd=self.work, check=False).returncode == 0:
                n += 1
            git("branch", "-m", branch, f"{branch}-blocked-{n}", cwd=self.work)
            self.notes.append(f"removed executor worktree {path}; its commits stay on {branch}-blocked-{n}")

    def run(self) -> str:
        self.need_plans()
        self.load()
        for key in ("spent", "improve_rounds"):
            self.state[key] = 0
        self.state["done"] = []
        self.state.pop("stopped", None)
        self.last_drifted = self.last_reconciled_dep = None
        self.new_worktrees = []
        self.save()
        try:
            while True:
                reason = self.iterate()
                if reason is not None:
                    return reason
        except Stop as exc:
            self.state["stopped"] = {"reason": str(exc), "at": now()}
            self.save()
            raise

    def forget(self, plan: str) -> None:
        self.load()
        self.state["plans"].pop(plan, None)
        if self.state.get("executing") == plan:
            del self.state["executing"]
        self.save()

    def status(self) -> int:
        self.load()
        print(f"plans directory: {self.plans_dir or 'none'}")
        if "stopped" in self.state:
            print(f"stopped: {self.state['stopped']['reason']} ({self.state['stopped']['at']})")
        if self.state.get("executing"):
            print(f"executing: {self.state['executing']}")
        for pid, ps in sorted(self.state["plans"].items()):
            print(f"{pid}: revises {ps.get('revises', 0)}, blocks {ps.get('blocks', 0)}, "
                  f"needs_review {ps.get('needs_review', False)}, approved {'approved' in ps}")
        return 0


# -- CLI ----------------------------------------------------------------------------------

class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        sys.exit(EXIT_USAGE)


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(prog="loop.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True, parser_class=Parser)
    run = sub.add_parser("run")
    run.add_argument("--usd-total", type=float, default=50.0)
    run.add_argument("--usd-per-step", type=float, default=10.0)
    run.add_argument("--max-plans", type=int, default=10)
    run.add_argument("--improve-rounds", type=int, default=1)
    run.add_argument("--effort", choices=["quick", "standard", "deep"], default="standard")
    run.add_argument("--stop-reject", action="store_true")
    forget = sub.add_parser("forget")
    forget.add_argument("plan")
    sub.add_parser("status")
    return parser


def main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "forget" and not re.fullmatch(r"\d{3}", args.plan):
        parser.error("forget takes a three-digit plan number")
    if args.cmd == "run" and not os.environ.get("PLAN_LOOP_CLAUDE_ARGS"):
        print("PLAN_LOOP_CLAUDE_ARGS is not set: its value decides what every unattended step may do as "
              "you, so set it to the claude flags you accept (for example a permission mode) and run again.",
              file=sys.stderr)
        return EXIT_REFUSED
    loop: Optional[Loop] = None
    try:
        checkout = Path(git("rev-parse", "--show-toplevel", cwd=Path.cwd()))
        opts = Options(**{k: getattr(args, k) for k in vars(Options()) if hasattr(args, k)})
        loop = Loop(checkout, opts)
        if args.cmd == "status":
            return loop.status()
        with open(loop.dir / "lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Another plan-loop is running in this repository.")
                return EXIT_BUSY
            if args.cmd == "forget":
                loop.forget(args.plan)
                return 0
            reason = loop.run()
            print("\n".join([*loop.notes, reason]))
            return 0
    except Stop as exc:
        print("\n".join([*(loop.notes if loop else []), f"Stopped: {exc}"]))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
