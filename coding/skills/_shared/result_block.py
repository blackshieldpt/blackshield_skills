#!/usr/bin/env python3
"""Parse and check the result block defined in result-contract.md.

Run with `python3 -I`. Standard library only. `check` exits 0 and prints the
block as JSON when the report's last result block parses, matches the invoked
skill and mode, belongs to the skill's row, and ends the report (only qa's
QA-VERDICT line may follow it); otherwise it exits 1 and names the reason.
Exit 2 is a usage error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

CONTRACT = Path(__file__).resolve().parent / "result-contract.md"
KEYS = ["result-contract", "skill", "mode", "verdict", "vetting", "severity",
        "kind", "artifacts", "next", "escalate"]
SEVERITY = ["critical", "high", "medium", "low", "-"]
KINDS = ["concurrency", "state-machine", "ordering", "idempotency", "logic", "other"]
ESCALATE = ["stop-condition", "cap-reached", "needs-decision", "not-run",
            "injection", "auth", "declined"]
NAME = re.compile(r"^[a-z][a-z-]*$")
VERDICT = re.compile(r"^[A-Z][A-Z-]*$")
TYPED = re.compile(
    r"^(issue:[0-9]+|pr:[0-9]+|plan:[0-9]{3}|sha:[0-9a-f]{7,64}"
    r"|branch:[A-Za-z0-9._/][A-Za-z0-9._/-]*|path:[A-Za-z0-9._][A-Za-z0-9._/-]*)$"
)
QA_LINE = re.compile(r"^QA-VERDICT: ([a-z]+) ([A-Z-]+) ([0-9a-f]+|-)( unvetted)?$")
TICKS = re.compile(r"`([^`]*)`")
NA_MODES = re.compile(r"`n/a` for ((?:`[a-z-]+`(?:, | and )?)+)")
NA_ALWAYS = re.compile(r"`vetting` is `n/a`(?:;|$)")


def check_typed(token: str) -> None:
    if not TYPED.match(token):
        raise ValueError(token)
    if token.startswith("path:"):
        rel = token[len("path:"):]
        if rel.startswith("/") or ".." in rel.split("/"):
            raise ValueError(token)


def check_list(value: str, allowed=None, typed=False) -> None:
    items = value.split(" ")
    if len(items) != len(set(items)) or "" in items:
        raise ValueError(value)
    for item in items:
        if typed:
            check_typed(item)
        elif item not in allowed:
            raise ValueError(item)


def parse_block(lines: list[str]) -> dict[str, str]:
    if len(lines) != len(KEYS):
        raise ValueError("line count")
    out = {}
    for key, line in zip(KEYS, lines):
        prefix = key + ": "
        if not line.startswith(prefix):
            raise ValueError(key)
        value = line[len(prefix):]
        if not value or value != value.strip():
            raise ValueError(key)
        out[key] = value
    if out["result-contract"] != "1":
        raise ValueError("version")
    if not NAME.match(out["skill"]):
        raise ValueError("skill")
    if out["mode"] != "-" and not NAME.match(out["mode"]):
        raise ValueError("mode")
    if not VERDICT.match(out["verdict"]):
        raise ValueError("verdict")
    if out["vetting"] not in ("vetted", "self-vetted", "unvetted", "n/a"):
        raise ValueError("vetting")
    if out["severity"] not in SEVERITY:
        raise ValueError("severity")
    if out["kind"] != "-":
        check_list(out["kind"], allowed=KINDS)
    if out["artifacts"] != "-":
        check_list(out["artifacts"], typed=True)
    if out["next"] != "none":
        parts = out["next"].split(" ")
        if not NAME.match(parts[0]):
            raise ValueError("next")
        rest = parts[1:]
        if rest and NAME.match(rest[0]):
            rest = rest[1:]
        for token in rest:
            check_typed(token)
    if out["escalate"] != "none" and out["escalate"] not in ESCALATE:
        raise ValueError("escalate")
    if out["verdict"] == "STOPPED" and out["escalate"] == "none":
        raise ValueError("stopped needs a reason")
    return out


def blocks(text: str) -> list[list[str]]:
    lines, found, i = text.splitlines(), [], 0
    while i < len(lines):
        if lines[i] == "```result":
            j = i + 1
            while j < len(lines) and lines[j] != "```":
                j += 1
            found.append(lines[i + 1:j])
            i = j
        i += 1
    return found


def skills_table(contract_text: str) -> dict[str, list[str]]:
    section = contract_text.split("## Skills", 1)[1]
    rows = {}
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 8 and cells[0] not in ("Skill", "---"):
            rows[cells[0]] = cells
    return rows


def row_verdicts(cell: str) -> dict[str, list[str]]:
    if "`: " in cell:
        out = {}
        for part in cell.split("; "):
            mode, lst = part.split(": ", 1)
            out[mode.strip("`")] = TICKS.findall(lst)
        return out
    return {"*": TICKS.findall(cell)}


def vetting_na_modes(notes: str) -> set[str]:
    """Modes whose `vetting` a row's Notes cell fixes to `n/a`; {"*"} when it fixes every mode."""
    if NA_ALWAYS.search(notes):
        return {"*"}
    modes: set[str] = set()
    for match in NA_MODES.finditer(notes):
        modes.update(TICKS.findall(match.group(1)))
    return modes


def escalate_tokens(contract_text: str) -> list[str]:
    section = contract_text.split("## Escalate reasons", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"(?m)^- `([a-z-]+)`:", section)


def check_row(block: dict[str, str], row: list[str]) -> None:
    _, modes_cell, verdicts_cell, artifacts_cell, kind_cell, severity_cell = row[:6]
    modes = TICKS.findall(modes_cell)
    if modes_cell == "-":
        if block["mode"] != "-":
            raise ValueError("mode not in row")
    elif block["mode"] not in modes:
        raise ValueError("mode not in row")
    verdicts = row_verdicts(verdicts_cell)
    allowed = verdicts.get(block["mode"], verdicts.get("*", []))
    if block["verdict"] not in allowed:
        raise ValueError("verdict not in row")
    types = [t.rstrip(":") for t in TICKS.findall(artifacts_cell)]
    if block["artifacts"] != "-":
        for token in block["artifacts"].split(" "):
            if token.split(":", 1)[0] not in types:
                raise ValueError("artifact type not in row")
    if kind_cell == "-" and block["kind"] != "-":
        raise ValueError("kind not in row")
    if severity_cell == "-" and block["severity"] != "-":
        raise ValueError("severity not in row")
    na_modes = vetting_na_modes(row[7])
    if ("*" in na_modes or block["mode"] in na_modes) and block["vetting"] != "n/a":
        raise ValueError("vetting not allowed by row")


def check_report(text: str, skill: str, mode: str, contract_text: str) -> dict[str, str]:
    # Only a line feed ends a line: splitlines() would also split at U+2028 and
    # other characters a reader sees inside one line, and so find a forged fence.
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    opens = [i for i, line in enumerate(lines) if line == "```result"]
    if not opens:
        raise ValueError("no result block")
    if any(lines[i + 2:i + 3] == ["skill: " + skill] for i in opens[:-1]):
        raise ValueError("more than one result block from the invoked skill")
    start = opens[-1]
    end = next((j for j in range(start + 1, len(lines)) if lines[j] == "```"), None)
    if end is None:
        raise ValueError("the last result block is not closed")
    block = parse_block(lines[start + 1:end])
    tail = [line for line in lines[end + 1:] if line.strip()]
    if block["skill"] != skill or block["mode"] != mode:
        raise ValueError("block is not from the invoked skill and mode")
    if block["escalate"] != "none" and block["escalate"] not in escalate_tokens(contract_text):
        raise ValueError("escalate is not one of the contract's reasons")
    rows = skills_table(contract_text)
    if skill not in rows:
        raise ValueError("skill has no row")
    check_row(block, rows[skill])
    if skill != "qa":
        if tail:
            raise ValueError("text after the result block")
        return block
    m = QA_LINE.match(tail[0]) if len(tail) == 1 else None
    if not m:
        raise ValueError("the result block is not followed by exactly the QA-VERDICT line")
    shas = [t[4:] for t in block["artifacts"].split(" ") if t.startswith("sha:")]
    if m.group(1) != block["mode"] or m.group(2) != block["verdict"]:
        raise ValueError("block disagrees with QA-VERDICT")
    if shas != ([] if m.group(3) == "-" else [m.group(3)]):
        raise ValueError("block sha disagrees with QA-VERDICT")
    if m.group(4) and block["vetting"] != "unvetted":
        raise ValueError("block vetting disagrees with QA-VERDICT")
    return block


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="result_block.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    chk = sub.add_parser("check")
    chk.add_argument("--skill", required=True)
    chk.add_argument("--mode", required=True)
    chk.add_argument("report")
    args = ap.parse_args(argv)
    try:
        text = Path(args.report).read_bytes().decode("utf-8")  # no newline translation: lines end at LF only
        block = check_report(text, args.skill, args.mode, CONTRACT.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"result_block.py: non-success: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(block, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
