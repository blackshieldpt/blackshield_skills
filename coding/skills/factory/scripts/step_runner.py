#!/usr/bin/env python3
"""Run one coding:factory step in a fresh clone: `python3 -I step_runner.py <exchange>`.

The engine prepares <exchange>/in (argv.json, main.bundle, main, remote, plan-dirs and
copies of the listed plan directories) and reads <exchange>/out back. This script
runs as the step identity (references/runtime.md wraps it in `systemd-run --uid`),
so the engine's processes, its workspace and its merge credential stay out of
reach. It clones the bundle into a private temporary directory, points `origin`
at the forge (for a deploy, at the engine's bundle of the checked head) and
`origin/HEAD` at `origin/<main>`, copies the plan directories in, runs the step's
argv there with stdin closed, kills the step's process group when it ends or
times out, prints the step's standard output, bundles every local branch into
out/heads.bundle and copies the plan directories to out/. Exit status: the
step's, 124 on a timeout.
A probe (`{"probe": true}` in argv.json) prints this process's user id and exits 0.
Standard library only.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

GIT = ["git", "-c", "core.hooksPath=/dev/null"]


def git(*args: str) -> str:
    return subprocess.run([*GIT, *args], check=True, capture_output=True, text=True).stdout


def main(argv: list[str]) -> int:
    place = Path(argv[1])
    spec = json.loads((place / "in" / "argv.json").read_text(encoding="utf-8"))
    if spec.get("probe"):
        print(os.getuid())
        return 0
    os.umask(0o007)
    main_branch = (place / "in" / "main").read_text(encoding="utf-8").strip()
    names = [n for n in (place / "in" / "plan-dirs").read_text(encoding="utf-8").split() if n in ("plans", "advisor-plans")]
    work = tempfile.mkdtemp(prefix="factory-work-")
    try:
        ref = f"refs/remotes/origin/{main_branch}"
        git("init", "-q", work)
        git("-C", work, "fetch", "-q", "--no-tags", str(place / "in" / "main.bundle"), f"{ref}:{ref}")
        git("-C", work, "remote", "add", "origin", (place / "in" / "remote").read_text(encoding="utf-8").strip())
        git("-C", work, "symbolic-ref", "refs/remotes/origin/HEAD", ref)
        git("-C", work, "switch", "-q", "--detach", ref)
        for name in names:
            if (place / "in" / name).is_dir():
                shutil.copytree(place / "in" / name, Path(work, name), symlinks=True)
        with tempfile.TemporaryFile("w+", encoding="utf-8") as sink:
            proc = subprocess.Popen(spec["argv"], stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.DEVNULL,
                                    text=True, start_new_session=True, cwd=work)
            timed_out = False
            try:
                proc.wait(timeout=int(spec["timeout"]))
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            sink.seek(0)
            sys.stdout.write(sink.read())
        if git("-C", work, "for-each-ref", "--format=%(refname)", "refs/heads").strip():
            git("-C", work, "bundle", "create", "-q", str(place / "out" / "heads.bundle"), "--branches")
        for name in names:
            if Path(work, name).is_dir():
                shutil.copytree(Path(work, name), place / "out" / name, symlinks=True)
        return 124 if timed_out else (1 if proc.returncode else 0)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
