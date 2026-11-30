"""Run one headless `claude -p` step with a JSON schema, a budget and a process-group timeout.

Shared by the factory and plan-loop engines; each passes its own schema, verdict check,
system-prompt rule and environment-variable names."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

RESUME_PROMPT = (
    "Your last reply ended this step's turn before you returned a finished result: an unattended "
    "run ends at the first reply with no tool call. If the skill had stopped under its own stop "
    "rules, return the same structured result again. Otherwise carry on with the skill from where "
    "you were, through every remaining phase, and return the structured result when it has finished."
)


def drive(prompt: str, schema: dict[str, Any], valid: Callable[[Any], bool], rule: str,
          usd: float, cwd: Path, args_env: str, timeout_env: str
          ) -> tuple[Optional[dict], Optional[float]]:
    """Run one step; a STOPPED result is resumed once in the same session, within the budget left.
    Returns (structured output or None, cost)."""
    block, cost, session = run_claude(["-p", prompt], schema, valid, rule, usd, cwd, args_env, timeout_env)
    left = usd - (cost or 0)
    if block is not None and block["verdict"] == "STOPPED" and session and left > 0:
        again, more, _ = run_claude(["-p", RESUME_PROMPT, "--resume", session], schema, valid, rule,
                                    left, cwd, args_env, timeout_env)
        if isinstance(more, (int, float)):
            cost = (cost or 0) + more
        block = again if again is not None else block
    return block, cost


def run_claude(args: list[str], schema: dict[str, Any], valid: Callable[[Any], bool], rule: str,
               usd: float, cwd: Path, args_env: str, timeout_env: str
               ) -> tuple[Optional[dict], Optional[float], Optional[str]]:
    """Run `claude` once in its own process group. Returns (structured output or None, cost, session id)."""
    cmd = ["claude", *args, "--append-system-prompt", rule, "--output-format", "json",
           "--json-schema", json.dumps(schema), "--max-budget-usd", str(usd),
           *shlex.split(os.environ.get(args_env, ""))]
    timeout = int(os.environ.get(timeout_env, "3600"))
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
    return ((block if valid(block) else None), data.get("total_cost_usd"),
            session if isinstance(session, str) and session else None)
