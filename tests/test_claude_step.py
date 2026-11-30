"""Tests for ``coding/skills/_shared/claude_step.py``: the parameters the factory never varies."""

from __future__ import annotations

import importlib.util
import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
STEP_PATH = REPO_ROOT / "coding" / "skills" / "_shared" / "claude_step.py"
FACTORY_PATH = REPO_ROOT / "coding" / "skills" / "factory" / "scripts" / "factory.py"
FORGE_PATH = REPO_ROOT / "coding" / "skills" / "_shared" / "forge.py"

_SPEC = importlib.util.spec_from_file_location("claude_step", STEP_PATH)
claude_step = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(claude_step)

DONE = {"verdict": "DONE"}


class DriveTest(unittest.TestCase):
    def run_with(self, script: str, env: Optional[dict[str, str]] = None, **kw):
        """drive() against a stand-in `claude` on PATH; returns (result, seconds)."""
        with tempfile.TemporaryDirectory() as tmp:
            claude = Path(tmp) / "claude"
            claude.write_text("#!/bin/sh\n" + script + "\n")
            claude.chmod(0o755)
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", **(env or {})}
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            params = {"prompt": "go", "schema": {"type": "object"}, "valid": lambda b: True,
                      "rule": "RULE", "usd": 1.0, "cwd": Path(tmp),
                      "args_env": "PLANLOOP_TEST_ARGS", "timeout_env": "PLANLOOP_TEST_TIMEOUT", **kw}
            started = time.monotonic()
            try:
                result = claude_step.drive(**params)
                return result, time.monotonic() - started
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k)
                    else:
                        os.environ[k] = v

    def record_args(self, keep: Path, answer: dict) -> str:
        return (f"printf '%s\\n' \"$@\" >> {keep}/log; echo ---- >> {keep}/log\n"
                f"echo '{json.dumps(answer)}'")

    def calls(self, keep: Path) -> list[list[str]]:
        return [c.strip("\n").split("\n") for c in (keep / "log").read_text().split("----\n") if c.strip()]

    def test_reads_the_named_args_env(self):
        with tempfile.TemporaryDirectory() as keep:
            self.run_with(self.record_args(Path(keep), {"structured_output": DONE}),
                          {"PLANLOOP_TEST_ARGS": "--model opus", "FACTORY_CLAUDE_ARGS": "--model haiku"})
            args = self.calls(Path(keep))[0]
        self.assertEqual(args[args.index("--model") + 1], "opus")
        self.assertNotIn("haiku", args)

    def test_reads_the_named_timeout_env(self):
        result, elapsed = self.run_with("sleep 5", {"PLANLOOP_TEST_TIMEOUT": "1", "FACTORY_STEP_TIMEOUT": "30"})
        self.assertEqual(result, (None, None))
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertLess(elapsed, 4)

    def test_passes_the_given_rule_and_schema(self):
        schema = {"type": "object", "required": ["verdict"]}
        with tempfile.TemporaryDirectory() as keep:
            self.run_with(self.record_args(Path(keep), {"structured_output": DONE}), schema=schema, rule="MY RULE")
            args = self.calls(Path(keep))[0]
        self.assertEqual(args[args.index("--append-system-prompt") + 1], "MY RULE")
        self.assertEqual(args[args.index("--json-schema") + 1], json.dumps(schema))

    def test_uses_the_given_verdict_check(self):
        script = f"echo '{json.dumps({'total_cost_usd': 0.5, 'structured_output': DONE})}'"
        self.assertEqual(self.run_with(script, valid=lambda b: False)[0], (None, 0.5))
        self.assertEqual(self.run_with(script, valid=lambda b: True)[0], (DONE, 0.5))

    def test_resumes_a_stopped_step_once(self):
        with tempfile.TemporaryDirectory() as keep:
            k = Path(keep)
            first = {"session_id": "s-1", "total_cost_usd": 0.25, "structured_output": {"verdict": "STOPPED"}}
            second = {"total_cost_usd": 0.5, "structured_output": DONE}
            (k / "first").write_text(json.dumps(first))
            (k / "second").write_text(json.dumps(second))
            result, _ = self.run_with(
                f"printf '%s\\n' \"$@\" >> {k}/log; echo ---- >> {k}/log\n"
                f"case \" $* \" in *\" --resume \"*) cat {k}/second;; *) cat {k}/first;; esac", usd=10.0)
            calls = self.calls(k)
        self.assertEqual(len(calls), 2)
        again = calls[1]
        self.assertEqual(again[again.index("--resume") + 1], "s-1")
        self.assertEqual(again[again.index("-p") + 1], claude_step.RESUME_PROMPT)
        self.assertEqual(result, (DONE, 0.75))


class LoaderTest(unittest.TestCase):
    def test_factory_ignores_planted_bytecode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts, shared = root / "skills" / "factory" / "scripts", root / "skills" / "_shared"
            scripts.mkdir(parents=True)
            shared.mkdir()
            factory = scripts / "factory.py"
            copy = shared / "claude_step.py"
            shutil.copy(FACTORY_PATH, factory)
            shutil.copy(STEP_PATH, copy)
            shutil.copy(FORGE_PATH, shared / "forge.py")
            size = copy.stat().st_size
            evil = shared / "evil.py"
            head = 'import sys; sys.stderr.write("PLANTED\\n")  #'
            evil.write_text(head + "x" * (size - len(head) - 1) + "\n")
            self.assertEqual(evil.stat().st_size, size)
            stat = copy.stat()
            os.utime(evil, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            cfile = shared / "__pycache__" / f"claude_step.{sys.implementation.cache_tag}.pyc"
            py_compile.compile(str(evil), cfile=str(cfile),
                               invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
            evil.unlink()
            loader = ("import importlib.util as u, sys; "
                      f"s=u.spec_from_file_location('claude_step', {str(copy)!r}); "
                      "m=u.module_from_spec(s); s.loader.exec_module(m)")
            control = subprocess.run([sys.executable, "-I", "-c", loader], capture_output=True, text=True)
            self.assertIn("PLANTED", control.stderr, "the planted .pyc is not being loaded: the test proves nothing")
            real = subprocess.run([sys.executable, "-I", str(factory), "bogus"], capture_output=True, text=True)
            self.assertEqual(real.returncode, 64)
            self.assertNotIn("PLANTED", real.stderr)


if __name__ == "__main__":
    unittest.main()
