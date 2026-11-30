#!/usr/bin/env python3
"""plan-loop engine: work the plan backlog one plan at a time, headless, until a person is needed.

Each step runs as `claude -p --json-schema` in an engine-owned worktree of the repository; the
engine decides only from the structured result and the plans index. It pushes and merges only
through the merge gate (`merge()`).

Usage: loop.py run [--usd-total N] [--usd-per-step N] [--max-plans N] [--improve-rounds N]
                   [--effort quick|standard|deep] [--stop-reject] | forget NNN | status
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import time
import types
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional

HERE = Path(__file__).resolve().parent
FORGE = HERE.parent.parent / "_shared" / "forge.py"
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
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": "/dev/null"}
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


def plan_branch(text: str) -> Optional[str]:
    """The plan's Git workflow branch (`- Branch: `<name>``), or None."""
    match = re.search(r"^- Branch: `([^`]+)`", text, re.M)
    return match[1] if match else None


# -- the forge ----------------------------------------------------------------------------

class Forge:
    """The shared forge adapter, one call per command; any non-zero exit is a stop."""

    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd

    def call(self, *args: str) -> Any:
        try:
            proc = subprocess.run([sys.executable, "-I", str(FORGE), *args], cwd=self.cwd,
                                  capture_output=True, text=True, timeout=1800)
        except subprocess.TimeoutExpired:
            raise Stop(f"forge `{' '.join(args[:2])}` timed out; check the forge and run again")
        if proc.returncode != 0:
            raise Stop(f"forge `{' '.join(args[:2])}` exited {proc.returncode}: {proc.stderr.strip()[:300]}")
        try:
            return json.loads(proc.stdout) if proc.stdout.strip() else None
        except ValueError:
            raise Stop(f"forge `{' '.join(args[:2])}` printed something that is not JSON: {proc.stdout[:100]!r}")


# -- the merge gate's policy --------------------------------------------------------------

PROTECTED_CORE = (
    ".github/*", ".gitlab-ci.yml", ".gitlab/*", ".circleci/*", ".forgejo/*", ".gitea/*", "Jenkinsfile",
    ".woodpecker/*", ".woodpecker.yml", ".woodpecker.yaml", ".drone.yml", ".travis.yml", "azure-pipelines.yml",
    "bitbucket-pipelines.yml", ".buildkite/*",
    "CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "GEMINI.md", ".mcp.json", ".claude/*", ".claude-plugin/*",
    ".opencode/*", ".codex/*", "opencode.json", "opencode.jsonc", "AGENTS.override.md", ".gemini/*", ".cursor/*", ".vscode/*", ".cursorrules",
    ".windsurfrules", ".clinerules", ".clinerules/*", ".aider*", ".continue/*", ".agents/*", ".windsurf/*",
    ".roo/*", ".kiro/*", ".junie/*", ".amazonq/*",
    ".gitattributes", ".gitmodules", ".gitignore", "CODEOWNERS", ".husky/*", ".githooks/*", "lefthook.yml", "lefthook.*", ".lefthook.*",
    ".pre-commit-config.yaml", ".npmrc", ".yarnrc", ".yarnrc.yml", ".pnpmfile.cjs", "setup.py", "setup.cfg",
    ".envrc", ".devcontainer/*", ".idea/*", "gradle/wrapper/*", ".cargo/config.toml", ".cargo/config", "npm-shrinkwrap.json", "bun.lock", "bun.lockb",
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "go.mod", "go.sum", "pyproject.toml",
    "requirements*.txt", "uv.lock", "poetry.lock", "Pipfile", "Pipfile.lock", "Cargo.toml", "Cargo.lock",
    "Gemfile", "Gemfile.lock", "composer.json", "composer.lock",
    "coding/skills/plan-loop/*", "coding/skills/factory/*", "coding/skills/_shared/*",
    "coding/skills/review/*", "coding/skills/review-plan/*", "coding/skills/execute-plan/*",
    "coding/skills/reconcile-plans/*", "coding/skills/improve/*", "coding/skills/qa/*",
    "coding/skills/resolve-issue/*",
)
INSTRUCTION_FILES = ("claude.md", "claude.local.md", "agents.md", "gemini.md")
CLOSING = re.compile(r"(?i)\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\b\s*:?\s*\S*(#\d+|/issues/\d+)")
ZERO_WIDTH = "​"
MERGE_METHODS = ("merge", "squash", "rebase")


def protected(path: str, patterns: Any) -> bool:
    """Case-insensitive; no `/` in a pattern: the last component; with `/`: the path or a suffix after a `/`."""
    low = path.lower()
    suffixes = [low] + [low[i + 1:] for i, c in enumerate(low) if c == "/"]
    for pattern in patterns:
        pat = pattern.lower()
        if "/" not in pat:
            if fnmatch.fnmatchcase(low.rsplit("/", 1)[-1], pat):
                return True
        elif any(fnmatch.fnmatchcase(s, pat) or (pat.endswith("/*") and s == pat[:-2]) for s in suffixes):
            return True
    return False


def parse_policy(text: str) -> dict[str, Any]:
    """Read the `## Plan loop` section: `- <key>: <value>` lines up to the next heading."""
    policy: dict[str, Any] = {"protect": [], "merge-method": "merge"}
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.rstrip() == "## Plan loop"), None)
    if start is None:
        return policy
    for number, line in enumerate(lines[start + 1:], start + 2):
        if line.startswith("#"):
            break
        if not line.strip():
            continue
        match = re.fullmatch(r"- ([a-z-]+): (.+)", line.rstrip())
        if not match:
            raise Stop(f"the `## Plan loop` section, line {number} ({line.strip()[:80]!r}): expected `- <key>: <value>`")
        key, value = match[1], match[2].strip()
        if key == "protect":
            for pattern in value.split():
                if pattern.startswith(("/", "./")):
                    raise Stop(f"`## Plan loop` protect pattern {pattern!r}: git never prints such paths; write it relative to the root")
                if pattern.endswith("/"):
                    raise Stop(f"`## Plan loop` protect pattern {pattern!r} would match nothing; write `dir/*`")
                policy["protect"].append(pattern)
        elif key == "merge-method":
            if value not in MERGE_METHODS:
                raise Stop(f"`## Plan loop` merge-method {value!r}: use merge, squash or rebase")
            policy["merge-method"] = value
        else:
            raise Stop(f"the `## Plan loop` section, line {number} ({line.strip()[:80]!r}): unknown key {key!r}")
    return policy


def effective_patterns(policy: dict[str, Any], plans_name: str) -> list[str]:
    return [*PROTECTED_CORE, *policy["protect"], f"{plans_name}/*"]


def parse_raw_diff(out: str) -> list[tuple[str, str, str]]:
    """`git diff --raw -z --no-renames` -> (new mode, status, path) per record."""
    tokens = out.split("\0")
    records: list[tuple[str, str, str]] = []
    for i in range(0, len(tokens) - 1, 2):
        meta = tokens[i]
        fields = meta[1:].split(" ")
        if not meta.startswith(":") or len(fields) < 5:
            raise Stop(f"unexpected `git diff --raw` output: {meta[:80]!r}")
        records.append((fields[1], fields[4], tokens[i + 1]))
    return records


def neutralize(text: str) -> str:
    """Plan text is untrusted: break `#<digit>`, `@` and `/issues/` so no forge reads a reference in it."""
    text = re.sub(r"#(?=\d)", "#" + ZERO_WIDTH, text)
    return text.replace("@", "@" + ZERO_WIDTH).replace("/issues/", "/issues" + ZERO_WIDTH + "/")


def fenced(text: str) -> str:
    text = neutralize(text.strip())
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def why_section(text: str) -> Optional[str]:
    lines = text.split("\n")
    start = next((i for i, line in enumerate(lines) if line.strip() == "## Why this matters"), None)
    if start is None:
        return None
    body: list[str] = []
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        body.append(line)
    return "\n".join(body).strip()


def pr_title(plan: str, text: str, file_name: str) -> str:
    match = re.search(r"(?m)^# (.+)$", text)
    name = match[1].strip() if match else file_name
    name = re.sub(rf"^Plan {plan}: ", "", name)
    name = name.replace("#", "").replace("@", "").replace("/issues/", "/issues" + ZERO_WIDTH + "/")
    return f"plan {plan}: {name}"[:200]


def pr_body(plan: str, ref: str, text: str, summary: str) -> str:
    why = why_section(text) or '(no "Why this matters" section)'
    return (f"Opened by coding:plan-loop for plan {plan} ({neutralize(ref)}, not tracked in the repository).\n\n"
            f"## Why this matters\n\n{fenced(why)}\n\n## Approved summary\n\n{fenced(summary)}\n")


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
                 today: Optional[str] = None, forge: Any = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.checkout = checkout.resolve()
        self.opts = opts
        self.driver = driver
        self.forge = forge or Forge(self.checkout)
        self.clock = clock
        self.sleep = sleep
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

    def executor_roots(self) -> list[Path]:
        """Where the Agent tool puts executor worktrees: under the main worktree (measured) or the
        engine's own worktree."""
        roots: list[Path] = []
        for top in (self.worktrees()[0]["path"], self.work):
            root = (top / ".claude" / "worktrees").resolve()
            if root not in roots:
                roots.append(root)
        return roots

    def is_executor_worktree(self, path: Path) -> bool:
        """Under one of `executor_roots()`, and its `.git` file points into this repository."""
        path = path.resolve()
        if not any(root in path.parents for root in self.executor_roots()):
            return False
        try:
            gitfile = (path / ".git").read_text().strip().removeprefix("gitdir:").strip()
        except OSError:
            return False
        return (self.common / "worktrees").resolve() in (path / gitfile).resolve().parents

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
        if kind == "pr-review":
            return block
        escalate, verdict, summary = block["escalate"], block["verdict"], block["summary"]
        if escalate in ("injection", "auth"):
            raise Stop(f"{kind} step: {escalate}: {summary}")
        if verdict == "STOPPED":
            raise Stop(f"{kind} step stopped: {summary}")
        if escalate != "none" and verdict not in ("BLOCK", "REJECT"):
            raise Stop(f"{kind} step: {escalate}: {summary}")
        return block

    # -- one iteration --------------------------------------------------------------------

    # -- the merge gate -------------------------------------------------------------------

    def merge(self, row: Row, branch: str, sha: str) -> None:
        """Merge an approved plan only through its own reviewed, green PR; safe to call again at any point."""
        nnn = row.plan
        gate = self.plan_state(nnn).setdefault("gate", {})
        self.save()
        # G0: upstream only
        repo = self.forge.call("repo")
        if repo.get("fork"):
            raise Stop("origin is a fork; plan-loop merges only in the upstream repository")
        if repo.get("default_branch") != self.default:
            raise Stop(f"the forge's default branch is {repo.get('default_branch')!r}, origin/HEAD says "
                       f"{self.default!r}: run git remote set-head origin --auto")
        # G1: a recorded PR
        if "pr" in gate:
            number = gate["pr"]
            pr = self.forge.call("pr", "view", str(number))
            if pr.get("merged") or pr.get("state") == "merged":
                if pr.get("base") != self.default:
                    raise Stop(f"PR #{number} for plan {nnn} was merged into {pr.get('base')!r}, not {self.default!r}; check it")
                if pr.get("head_sha") != sha:
                    self.notes.append(f"plan {nnn}: PR #{number} was merged at {str(pr.get('head_sha'))[:7]}, "
                                      f"not the approved {sha[:7]}: a person merged other work")
                return self.record(row, branch, pr.get("head_sha") or sha, number, True)
            if pr.get("state") == "closed":
                raise Stop(f"PR #{number} for plan {nnn} was closed without merging: delete plan-loop/{nnn} on "
                           f"origin, set the plan's row to TODO or REJECTED, then loop.py forget {nnn}")
            if pr.get("head_sha") != sha:
                raise Stop(f"PR #{number}'s head moved to {str(pr.get('head_sha'))[:7]}: a person changed it; "
                           "merge or close it yourself, then run")
        # G2: the commit
        if not gate.get("pushed"):
            have = git_proc("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=self.checkout,
                            check=False).stdout.strip()
            if have != sha:
                raise Stop(f"plan {nnn}'s branch {branch!r} is no longer at the approved commit; check it")
        # G3: changed paths and commits
        method, already = self.check_changes(nnn, sha)
        if already:
            return self.record(row, branch, sha, None, bool(gate.get("pushed")))
        self.push(nnn, sha, gate)
        number = self.open_pr(row, gate)
        self.review(nnn, number, sha, gate)
        self.await_checks(number, sha)
        pr = self.forge.call("pr", "view", str(number), "--reviews")
        if pr.get("head_sha") != sha:
            raise Stop(f"PR #{number}: the head moved to {str(pr.get('head_sha'))[:7]} before the merge; check it")
        if pr.get("state") != "open":
            raise Stop(f"PR #{number} is {pr.get('state')!r}, not open, at the merge; check it")
        if pr.get("base") != self.default:
            raise Stop(f"PR #{number} was retargeted to {pr.get('base')!r}; check it")
        if pr.get("review_decision") in ("review_required", "changes_requested"):
            raise Stop(f"PR #{number} needs a person's review on this repository: merge it yourself")
        if pr.get("closing_issues") or pr.get("closing_issues_external"):
            raise Stop(f"PR #{number} would close issues on merge: reword its commits or merge it yourself")
        if self.forge.call("repo").get("default_branch") != self.default:
            raise Stop(f"the forge's default branch changed during the run; PR #{number} was not merged")
        result = self.forge.call("pr", "merge", str(number), "--method", method, "--head-sha", sha)
        if not isinstance(result, dict) or result.get("merged") is not True:
            raise Stop(f"PR #{number}: the forge did not merge it; check it")
        self.record(row, branch, sha, number, True)

    def check_changes(self, nnn: str, sha: str) -> tuple[str, bool]:
        """G3: returns (merge method, already merged). Stops before anything is pushed."""
        co, default = self.checkout, self.default
        remote = self.remote_ref(f"refs/heads/{default}")
        if remote is None:
            raise Stop(f"origin has no refs/heads/{default}; check the remote")
        git("fetch", "-q", "origin", f"+refs/heads/{default}:refs/plan-loop/base", cwd=co)
        if git("rev-parse", "refs/plan-loop/base", cwd=co) != remote:
            raise Stop(f"origin's {default} moved during the fetch; run again")
        policy = parse_policy("")
        for name in ("CLAUDE.md", "AGENTS.md"):
            shown = git_proc("show", f"refs/plan-loop/base:{name}", cwd=co, check=False)
            if shown.returncode == 0 and re.search(r"(?m)^## Plan loop\s*$", shown.stdout):
                policy = parse_policy(shown.stdout)
                break
        patterns = effective_patterns(policy, self.need_plans().name)
        if git_proc("merge-base", "--is-ancestor", sha, "refs/plan-loop/base", cwd=co, check=False).returncode == 0:
            return policy["merge-method"], True
        bases = git("merge-base", "--all", "refs/plan-loop/base", sha, cwd=co).split()
        if len(bases) != 1:
            raise Stop(f"plan {nnn}'s branch and {default} have {len(bases)} merge bases (criss-cross history); "
                       "review and merge it yourself")
        base = bases[0]
        raw = git_proc("diff", "--raw", "-z", "--no-renames", "--ignore-submodules=none", base, sha, cwd=co).stdout
        records = parse_raw_diff(raw)
        paths = [path for _, _, path in records]
        odd = [path for mode, _, path in records if mode in ("120000", "160000")]
        if odd:
            raise Stop(f"plan {nnn} adds or changes a symlink or submodule: {', '.join(map(repr, odd))}; "
                       "review and merge it yourself")
        hit = [path for path in paths if protected(path, patterns)]
        if hit:
            raise Stop(f"plan {nnn} changes protected paths: {', '.join(map(repr, hit))}; review and merge it yourself")
        changed = [p.lower() for p in paths]
        for mode, obj, path in self.tree_entries(sha):
            if mode == "120000" and protected(path, patterns):
                target = git_proc("cat-file", "blob", obj, cwd=co).stdout
                resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target)).lower()
                outside = target.startswith("/") or resolved == ".." or resolved.startswith("../") or resolved == "."
                for i, c in enumerate(changed):
                    if outside or c == resolved or c.startswith(resolved + "/"):
                        raise Stop(f"plan {nnn} changes {paths[i]!r}, which the protected symlink {path!r} points at")
            elif mode not in ("120000", "160000") and path.lower().rsplit("/", 1)[-1] in INSTRUCTION_FILES:
                text = git_proc("cat-file", "blob", obj, cwd=co).stdout
                for imported in re.findall(r"(?m)^@(\S+)", text):
                    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), imported)).lower()
                    if resolved in changed:
                        raise Stop(f"plan {nnn} changes {paths[changed.index(resolved)]!r}, which {path!r} imports")
        messages = git_proc("log", "--format=%B", f"{base}..{sha}", cwd=co).stdout
        closing = CLOSING.search(messages)
        if closing:
            raise Stop(f"plan {nnn}'s commits would close issues on merge: {closing[0]!r}; reword them")
        return policy["merge-method"], False

    def tree_entries(self, sha: str) -> list[tuple[str, str, str]]:
        out = git_proc("ls-tree", "-r", "-z", sha, cwd=self.checkout).stdout
        entries = []
        for record in out.split("\0"):
            if record:
                meta, path = record.split("\t", 1)
                mode, _, obj = meta.split(" ")
                entries.append((mode, obj, path))
        return entries

    def remote_ref(self, ref: str) -> Optional[str]:
        """The sha on the `ls-remote` line whose refname is exactly `ref` (ls-remote matches suffixes)."""
        found = None
        for line in git("ls-remote", "origin", ref, cwd=self.checkout).split("\n"):
            fields = line.split("\t")
            if len(fields) == 2 and fields[1] == ref:
                found = fields[0]
        return found

    def push(self, nnn: str, sha: str, gate: dict[str, Any]) -> None:
        """G4."""
        ref = f"refs/heads/plan-loop/{nnn}"
        have = self.remote_ref(ref)
        if have is None:
            git("push", f"--force-with-lease={ref}:", "origin", f"{sha}:{ref}", cwd=self.checkout)
        elif not (have == sha and gate.get("pushed")):
            raise Stop(f"origin already has plan-loop/{nnn} at {have[:7]}: if it is a previous attempt's, "
                       f"delete it with git push origin --delete plan-loop/{nnn}")
        gate["pushed"] = True
        self.save()

    def open_pr(self, row: Row, gate: dict[str, Any]) -> int:
        """G5."""
        nnn = row.plan
        if "pr" in gate:
            return gate["pr"]
        head = f"plan-loop/{nnn}"
        found = self.forge.call("pr", "list", "--head", head, "--state", "open")
        if found:
            raise Stop(f"an open PR already uses {head}: {', '.join('#' + str(p.get('number')) for p in found)}; "
                       "plan-loop opens its own")
        plans = self.need_plans()
        file = plan_file(plans, nnn)
        text = file.read_text()
        title = pr_title(nnn, text, file.name)
        body = pr_body(nnn, f"{plans.name}/{file.name}", text, self.plan_state(nnn).get("approved", {}).get("summary", ""))
        if CLOSING.search(title) or CLOSING.search(body):
            raise Stop(f"plan {nnn}'s PR text would close an issue on merge; check the plan's text")
        body_file = self.dir / f"pr-body-{nnn}.md"
        body_file.write_text(body)
        pr = self.forge.call("pr", "create", "--base", self.default, "--head", head, "--title", title,
                             "--body-file", str(body_file))
        if pr.get("base") != self.default or pr.get("head") != head:
            raise Stop(f"the forge created PR #{pr.get('number')} from {pr.get('head')!r} into {pr.get('base')!r}, "
                       f"not {head!r} into {self.default!r}; check it")
        gate["pr"] = pr["number"]
        self.save()
        return gate["pr"]

    def review(self, nnn: str, number: int, sha: str, gate: dict[str, Any]) -> None:
        """G6 and G6a."""
        rec = gate.get("review")
        if not (rec and rec.get("sha") == sha):
            if gate.get("review_attempts", 0) >= 2:
                raise Stop(f"the review of PR #{number} did not finish twice; review it yourself or reset the row")
            if self.forge.call("pr", "view", str(number)).get("head_sha") != sha:
                raise Stop(f"PR #{number}'s head moved before the review; check it")
            o, spent = self.opts, self.state.get("spent", 0.0)
            if spent + o.usd_per_step > o.usd_total:
                raise Stop(f"budget: spent {spent:.2f} of {o.usd_total:.2f} USD; raise --usd-total to go on")
            gate["review_attempts"] = gate.get("review_attempts", 0) + 1
            self.save()
            block = self.step("pr-review", f"/coding:review PR {number}")
            if self.forge.call("pr", "view", str(number)).get("head_sha") != sha:
                raise Stop(f"PR #{number}'s head moved during the review; check it")
            rec = gate["review"] = {"sha": sha, "verdict": block["verdict"], "escalate": block["escalate"],
                                    "summary": block["summary"]}
            self.save()
        if rec["verdict"] != "APPROVE" or rec["escalate"] != "none":
            raise Stop(f"PR #{number}: /coding:review says {rec['verdict']} ({rec['escalate']}): {rec['summary']}; "
                       f"close the PR and delete plan-loop/{nnn} before resetting the row")
        if self.forge.call("pr", "view", str(number), "--reviews").get("review_decision") in (
                "review_required", "changes_requested"):
            raise Stop(f"PR #{number} needs a person's review on this repository: merge it yourself")

    def await_checks(self, number: int, sha: str) -> None:
        """G7."""
        pr = self.forge.call("pr", "view", str(number))
        if pr.get("head_sha") != sha or pr.get("state") != "open":
            raise Stop(f"PR #{number} is {pr.get('state')!r} at {str(pr.get('head_sha'))[:7]}, not open at the "
                       "approved commit; check it")
        deadline = self.clock() + 1800
        while True:
            wait = min(540, int(deadline - self.clock()))
            if wait <= 0:
                raise Stop(f"PR #{number}: CI still pending after 30 minutes; run again later")
            state = self.checks_state(number, self.forge.call("pr", "checks", str(number), "--wait", str(wait)))
            if state == "success":
                self.sleep(60)
                state = self.checks_state(number, self.forge.call("pr", "checks", str(number)))
                if state == "success":
                    return
            if state == "pending":
                continue
            if state == "failure":
                raise Stop(f"PR #{number}: CI failed; fix it or reset the row")
            if state == "no_checks":
                raise Stop(f"PR #{number} has no CI; plan-loop merges only green PRs: merge it yourself")
            raise Stop(f"PR #{number}: some checks were skipped or neutral; a person must judge and merge")

    @staticmethod
    def checks_state(number: int, result: Any) -> Any:
        if len(result.get("statuses") or []) >= 30:
            raise Stop(f"PR #{number} reports 30 or more checks; the adapter reads one page, so a person must "
                       "judge and merge")
        return result.get("state")

    def record(self, row: Row, branch: str, sha: str, number: Optional[int], delete: bool) -> None:
        """G9 and G10."""
        nnn = row.plan
        plans = self.need_plans()
        now_row = next((r for r in self.rows() if r.plan == nnn and not r.old), None)
        if now_row is None or now_row.status != "DONE":
            raise Stop(f"plan {nnn}'s row changed during the merge; set it to DONE — merged "
                       f"{'#' + str(number) if number else 'yourself'}")
        if number is not None:
            cell = f"DONE — `plan-loop/{nnn}` @ `{sha[:7]}`, merged #{number}"
        else:
            cell = f"DONE — `{branch}` @ `{sha[:7]}`, merged `{sha[:7]}`"
        set_status(plans, nnn, cell)
        ps = self.plan_state(nnn)
        ps.pop("gate", None)
        ps.pop("approved", None)
        self.save()
        if delete:
            gone = git_proc("push", "origin", "--delete", f"plan-loop/{nnn}", cwd=self.checkout, check=False)
            if gone.returncode != 0:
                self.notes.append(f"plan {nnn}: could not delete plan-loop/{nnn} on origin: {gone.stderr.strip()[:200]}")
        for w in self.worktrees():
            if w["branch"] != branch:
                continue
            path = w["path"].resolve()
            if not self.is_executor_worktree(path):
                self.notes.append(f"worktree {path} is not an executor worktree of this repository; left alone")
                continue
            clean = git_proc("status", "--porcelain", cwd=path, check=False)
            if clean.returncode != 0 or clean.stdout.strip():
                self.notes.append(f"executor worktree {path} has changes or cannot be read; left in place")
            elif git_proc("worktree", "remove", str(path), cwd=self.work, check=False).returncode != 0:
                self.notes.append(f"executor worktree {path} could not be removed; left in place")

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
                           f"git worktree list (executor worktrees are under {self.worktrees()[0]['path']}/.claude/worktrees/), "
                           f"set the row, then loop.py forget {n}")
        for r in rows:
            if r.status == "IN PROGRESS":
                raise Stop(f"plan {r.plan} is IN PROGRESS: a previous execute step stopped mid-run; check "
                           f"git worktree list (executor worktrees are under {self.worktrees()[0]['path']}/.claude/worktrees/), "
                           "then set the row to TODO or DONE")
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
                ps.pop("gate", None)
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
        self.clean_executors(plan_branch(text))
        set_status(plans_dir, plan, "TODO")
        return None

    def clean_executors(self, plan_branch: Optional[str]) -> None:
        """After a BLOCK: remove the step's clean executor worktrees and move their branches aside."""
        own = (self.work / ".claude" / "worktrees").resolve()
        entries = {w["path"].resolve(): w for w in self.worktrees()}
        for path in self.new_worktrees:
            path = path.resolve()
            entry = entries.get(path, {})
            branch = entry.get("branch")
            if not self.is_executor_worktree(path):
                self.notes.append(f"worktree {path} is not an executor worktree of this repository; left alone")
                continue
            if own not in path.parents and (branch is None or branch != plan_branch or entry.get("locked")):
                self.notes.append(f"worktree {path} (branch {branch}) appeared during the step but is not "
                                  "this plan's; left alone")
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
