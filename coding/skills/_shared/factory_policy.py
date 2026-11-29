#!/usr/bin/env python3
"""Parse a repository's `## Factory` policy section and classify a change.

Run with `python3 -I`. Standard library only. Exit codes: 0 success, 2 usage
or policy error (the message names the line), 4 ref not found.
The format is documented in factory-policy.md next to this file.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
import unicodedata

LEVELS = ["pr", "merge"]
ITEMS = ["issue", "plan", "prove"]
ALWAYS_PROTECTED = ["CLAUDE.md", "CLAUDE.local.md", "AGENTS*.md", "CODEOWNERS", ".gitmodules",
                    ".gitattributes", ".lfsconfig", ".mcp.json", "opencode.json", "opencode.jsonc",
                    "**/.claude/**", "**/.agents/**", "**/.opencode/**", "**/.codex/**", ".github/**",
                    ".forgejo/**", ".gitea/**", ".woodpecker/**", ".woodpecker.yml", ".woodpecker.yaml",
                    ".drone.yml", "verification/**", "verify_*_fuzz_test.go"]
WHEN = {"item", "max-lines", "tested", "unprotected", "docs"}
KEYS = ["enabled", "mode", "protected-paths", "docs-paths", "class", "default", "caps",
        "maintainers", "budget"]
RULE_FILES = ["CLAUDE.md", "AGENTS.md"]
LOGIN = re.compile(r"^@[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
GLOB = re.compile(r"^[A-Za-z0-9._*?/+-]+$")
LINE = re.compile(r"^- ([a-z-]+)(?: ([a-z][a-z0-9-]*))?: (.+)$")


class PolicyError(Exception):
    pass


class HiddenHeading(PolicyError):
    """A refused heading in a file with no `## Factory` line: it matters only when a later rule file has a section."""


class RefError(Exception):
    pass


# Leading whitespace and the quote and list markers in front of a line's text.
CONTAINERS = re.compile(r"[ \t]*(?:>[ \t]*|(?:[-*+]|\d+[.)])[ \t]+)*")
# An HTML tag or comment, quoted attribute values included (an autolink and `< x >` show as text);
# and a line that is an ATX heading.
TAG = re.compile(r"<(?![A-Za-z][A-Za-z0-9+.-]{1,31}:)(?=[A-Za-z/!?])(?:[^>\"']|\"[^\"]*\"|'[^']*')*>")
# Letters that look like a Latin letter, mapped to it: a heuristic, not Unicode's full confusables skeleton.
CONFUSABLES = str.maketrans({
    "а": "a", "с": "c", "о": "o", "р": "p", "у": "y", "х": "x", "е": "e", "т": "t", "г": "r",  # Cyrillic
    "ο": "o", "α": "a", "τ": "t", "ρ": "p", "υ": "y", "γ": "y", "κ": "k",  # Greek
    "ƒ": "f", "ɑ": "a", "ᴄ": "c", "ᴏ": "o", "ʀ": "r", "ʏ": "y", "ɾ": "r", "ⲥ": "c",  # Latin extended, Coptic
})
ATX = re.compile(r"[ \t]*(?:>[ \t]*|(?:[-*+]|\d+[.)])[ \t]+)*#{1,6}(?:[ \t]|$)")


def section(text: str) -> list[tuple[int, str]] | None:
    # Only CR and LF end a line: splitlines() would also split on U+2028 and other
    # characters that a reader sees inside one line.
    if text.startswith("\ufeff"):
        text = text[1:]  # renderers drop a leading byte order mark
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    starts = [i for i, line in enumerate(lines) if line.rstrip() == "## Factory"]
    refused = PolicyError if starts else HiddenHeading
    for i, line in enumerate(lines):
        # A heading a reader sees that mentions Factory and is not the exact line could hide the
        # section, and read_rules would then read AGENTS.md. A line is heading-like when, past its
        # quote and list markers, it starts with #, when the next line underlines it, or when it
        # holds an HTML heading tag (an underlined heading is the whole paragraph above the line); its
        # letters, tags and link targets stripped, entities decoded, NFKC-normalised and look-alikes
        # mapped to Latin, must then not contain factory, nor a seven-letter mix of ASCII letters that
        # stand where factory has them with other letters.
        if line.rstrip() == "## Factory":
            continue
        rest = line[CONTAINERS.match(line).end():]
        below = lines[i + 1][CONTAINERS.match(lines[i + 1]).end():] if i + 1 < len(lines) else ""
        setext = rest.strip() and re.fullmatch(r"(?:=+|-+)[ \t]*", below)
        if rest.startswith("#") or setext or re.search(r"</?h[1-6]", line, re.I):
            first = i
            while setext and first > 0 and lines[first - 1].strip(" \t") and not ATX.match(lines[first - 1]):
                first -= 1
            shown = re.sub(TAG, "", "\n".join(lines[first:i + 1]))
            shown = re.sub(r"\]\([^)]*\)|\]\[[^\]]*\]", "]", shown)  # a link shows its text, not its target
            letters = unicodedata.normalize("NFKC", html.unescape(shown))
            letters = "".join(c for c in letters if c.isalpha()).casefold()
            windows = (letters[k:k + 7] for k in range(len(letters) - 6))
            # each look-alike letter read as the Latin letter it shows; or a letter the table does not know
            # beside two or more ASCII letters that all stand where factory has them
            if "factory" in letters.translate(CONFUSABLES) or any(
                    not w.isascii() and sum(c.isascii() for c in w) >= 2
                    and all(not c.isascii() or c == f for c, f in zip(w, "factory")) for w in windows):
                raise refused(f"line {i + 1}: a heading that mentions factory must be exactly the line ## Factory")
    if not starts:
        for i, line in enumerate(lines):
            if re.search(r"</?h[1-6]", line, re.I):  # an HTML heading split over lines could read Factory
                raise HiddenHeading(f"line {i + 1}: an HTML heading in a file with no ## Factory line")
        return None
    start = starts[0]
    # A renderer may hide or show as code what follows a fence, HTML or a comment, so the
    # section must come before any of them: then what a reader sees is what is parsed.
    for i in range(start):
        if re.match(r"[ \t]*(```|~~~|<|\$\$)", lines[i]) or (i == 0 and lines[0].rstrip() == "---"):
            raise PolicyError(f"line {i + 1}: the ## Factory section must come before any code fence, "
                              "HTML or comment in the file")
    if len(starts) > 1:
        raise PolicyError(f"line {starts[1] + 1}: a second ## Factory section")
    out = []
    for j in range(start + 1, len(lines)):
        if re.match(r"#{1,6}(?:[ \t]|$)", lines[j]):
            break
        out.append((j + 1, lines[j]))
    return out


def glob_regex(pattern: str) -> re.Pattern:
    if (not GLOB.match(pattern) or pattern.startswith("/") or pattern.endswith("/")
            or ".." in pattern.split("/")):
        raise ValueError(pattern)
    anchored = "/" in pattern
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(("^" if anchored else "^(?:.*/)?") + out + "(?:/.*)?$", re.IGNORECASE | re.DOTALL)


def protected(path: str, patterns: list[str]) -> bool:
    return any(glob_regex(p).match(path) for p in patterns)


def docs_only(policy: dict, paths: list[str]) -> bool:
    """True when paths is not empty and each one matches docs-paths and neither
    protected-paths nor the always-protected paths: a path in both lists is not docs."""
    guarded = policy.get("protected", []) + ALWAYS_PROTECTED
    # a docs pattern names files: unlike protected(), it does not also match everything under a directory of that name
    docs = [re.compile(glob_regex(d).pattern[:-len("(?:/.*)?$")] + "$", re.IGNORECASE | re.DOTALL)
            for d in policy.get("docs", [])]
    return bool(paths) and all(any(d.match(p) for d in docs) and not protected(p, guarded) for p in paths)


def parse_conditions(text: str, where: str) -> dict:
    cond: dict = {}
    for part in text.split(", "):
        words = part.split(" ")
        if len(words) == 2 and words[0] == "item" and words[1] in ITEMS and "item" not in cond:
            cond["item"] = words[1]
        elif len(words) == 2 and words[0] == "max-lines" and re.fullmatch(r"[0-9]+", words[1]) and "max-lines" not in cond:
            cond["max-lines"] = int(words[1])
        elif part in ("tested", "unprotected", "docs") and part not in cond:
            cond[part] = True
        else:
            raise PolicyError(f"{where}: unknown or repeated condition {part!r}")
    if "item" not in cond:
        raise PolicyError(f"{where}: a class needs an item condition")
    return cond


def parse(text: str) -> dict:
    body = section(text)
    if body is None:
        return {"enabled": False, "reason": "no ## Factory section"}
    policy: dict = {"enabled": None, "mode": "shadow", "protected": [], "docs": [], "classes": [],
                    "step-runs": 2, "maintainers": [], "items-per-day": 5,
                    "usd-per-step": 20.0}
    seen, class_lines = set(), {}
    for number, line in body:
        if not line.strip():
            continue
        where = f"line {number}"
        m = LINE.match(line)
        if not m or m.group(1) not in KEYS:
            raise PolicyError(f"{where}: not a policy line")
        key, name, value = m.group(1), m.group(2), m.group(3)
        if (key == "class") != (name is not None):
            raise PolicyError(f"{where}: only class lines carry a name")
        if key != "class":
            if key in seen:
                raise PolicyError(f"{where}: {key} repeated")
            seen.add(key)
        if key == "enabled":
            if value not in ("yes", "no"):
                raise PolicyError(f"{where}: enabled is yes or no")
            policy["enabled"] = value == "yes"
        elif key == "mode":
            if value not in ("shadow", "live"):
                raise PolicyError(f"{where}: mode is shadow or live")
            policy["mode"] = value
        elif key in ("protected-paths", "docs-paths"):
            pats = value.split(" ")
            for p in pats:
                try:
                    glob_regex(p)
                except ValueError:
                    raise PolicyError(f"{where}: bad path pattern {p!r}") from None
            policy["protected" if key == "protected-paths" else "docs"] = pats
        elif key == "class":
            if any(c["name"] == name for c in policy["classes"]):
                raise PolicyError(f"{where}: class {name} repeated")
            if " -> " not in value:
                raise PolicyError(f"{where}: a class line ends with -> <level>")
            conds, level = value.rsplit(" -> ", 1)
            if level == "merge+staging":
                raise PolicyError(f"{where}: the level merge+staging was removed, because the factory no longer "
                                  "deploys; write merge, and a person runs qa gate deploy")
            if level not in LEVELS:
                raise PolicyError(f"{where}: level is pr or merge")
            policy["classes"].append({"name": name, "when": parse_conditions(conds, where), "level": level})
            class_lines[name] = where
        elif key == "default":
            if value != "pr":
                raise PolicyError(f"{where}: default is always pr")
        elif key == "caps":
            m2 = re.fullmatch(r"step-runs ([1-5])", value)
            if not m2:
                raise PolicyError(f"{where}: caps is step-runs <1-5>")
            policy["step-runs"] = int(m2.group(1))
        elif key == "maintainers":
            logins = value.split(" ")
            if not all(LOGIN.match(x) for x in logins) or len(set(logins)) != len(logins):
                raise PolicyError(f"{where}: maintainers are distinct @logins")
            policy["maintainers"] = [x[1:] for x in logins]
        elif key == "budget":
            m2 = re.fullmatch(r"items-per-day ([1-9][0-9]?|100), usd-per-step ([0-9]+(?:\.[0-9]{1,2})?)", value)
            if not m2 or not 0 < float(m2.group(2)) <= 500:
                raise PolicyError(f"{where}: budget is items-per-day <1-100>, usd-per-step <amount above 0, at most 500>")
            policy["items-per-day"] = int(m2.group(1))
            policy["usd-per-step"] = float(m2.group(2))
    if policy["enabled"] is None:
        raise PolicyError("the section has no enabled line")
    if policy["enabled"] and not policy["maintainers"]:
        raise PolicyError("an enabled policy names at least one maintainer")
    if policy["protected"]:
        for cls in policy["classes"]:
            if cls["level"] != "pr" and not cls["when"].get("unprotected"):
                raise PolicyError(f"{class_lines[cls['name']]}: a class above pr needs the unprotected "
                                  "condition when protected-paths is set")
    return policy


def check_inputs(policy: dict, facts: dict) -> None:
    """Raise ValueError unless policy and facts have the shapes parse() and the format define."""
    if not isinstance(policy, dict) or not isinstance(facts, dict):
        raise ValueError("policy and facts are objects")
    if not isinstance(policy.get("enabled"), bool):
        raise ValueError("enabled is a boolean")
    if policy.get("mode", "shadow") not in ("shadow", "live"):
        raise ValueError("mode is shadow or live")
    patterns = policy.get("protected", [])
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        raise ValueError("protected is a list of patterns")
    classes = policy.get("classes", [])
    if not isinstance(classes, list) or not all(
            isinstance(c, dict) and isinstance(c.get("when"), dict) and c.get("level") in LEVELS
            and c["when"].get("item") in ITEMS for c in classes):
        raise ValueError("classes have an item condition and a level in " + ", ".join(LEVELS))
    for c in classes:
        when = c["when"]
        if not set(when) <= WHEN:
            raise ValueError("a class condition is item, max-lines, tested, unprotected or docs")
        if "max-lines" in when and (type(when["max-lines"]) is not int or when["max-lines"] < 0):
            raise ValueError("max-lines is a non-negative integer")
        if any(k in when and when[k] is not True for k in ("tested", "unprotected", "docs")):
            raise ValueError("tested, unprotected and docs are true when present")
        if patterns and c["level"] != "pr" and not when.get("unprotected"):
            raise ValueError("a class above pr needs the unprotected condition when protected-paths is set")
    if facts.get("item") not in ITEMS:
        raise ValueError("item is issue, plan or prove")
    paths = facts.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        raise ValueError("paths is a non-empty list of non-empty strings")
    if type(facts.get("lines")) is not int or facts["lines"] < 0:
        raise ValueError("lines is a non-negative integer")
    for key in ("binary", "tested", "special"):
        if type(facts.get(key)) is not bool:
            raise ValueError(f"{key} is a boolean")


def classify(policy: dict, facts: dict) -> dict:
    check_inputs(policy, facts)
    paths = facts["paths"]
    always = [p for p in paths if protected(p, ALWAYS_PROTECTED)]
    unprotected = not any(protected(p, policy.get("protected", []) + ALWAYS_PROTECTED) for p in paths)
    chosen = None
    for cls in policy.get("classes", []):
        w = cls["when"]
        if w["item"] != facts["item"]:
            continue
        if "max-lines" in w and (facts["binary"] or facts["lines"] > w["max-lines"]):
            continue
        if w.get("tested") and not facts["tested"]:
            continue
        if w.get("unprotected") and not unprotected:
            continue
        if w.get("docs") and not docs_only(policy, paths):
            continue
        chosen = cls
        break
    level = chosen["level"] if chosen else "pr"
    if always or facts["special"] or facts["item"] != "issue" or not policy["enabled"]:
        level = "pr"
    effective = level if policy.get("mode") == "live" else "pr"
    return {"class": chosen["name"] if chosen else "default", "level": level,
            "effective": effective, "always-protected": always}


def _git(repo_dir: str, args: list[str]) -> tuple[int, str]:
    r = subprocess.run(["git", "-C", repo_dir, *args], capture_output=True, text=True)
    return r.returncode, r.stdout


def read_rules(repo_dir: str, ref: str, git=None) -> tuple[str, str] | None:
    """Return (file name, text) of the rule file whose ## Factory section counts at ref.

    CLAUDE.md is read first; AGENTS.md counts only when CLAUDE.md has no section.
    `git(args) -> (returncode, stdout)` runs a git command in the repository;
    tests and plan 039's engine pass their own.
    """
    git = git or (lambda args: _git(repo_dir, args))
    code, _ = git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
    if code != 0:
        raise RefError(f"ref not found: {ref}")
    hidden = None
    for name in RULE_FILES:
        code, text = git(["show", f"{ref}:{name}"])
        if code != 0:
            continue
        try:
            found = section(text)
        except HiddenHeading as exc:  # it could hide a section only from a later file that has one
            hidden = hidden or PolicyError(f"{name}, {exc}")
            continue
        except PolicyError as exc:
            raise PolicyError(f"{name}, {exc}") from None
        if found is not None:
            if hidden is not None:
                raise hidden
            return name, text
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="factory_policy.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_parse = sub.add_parser("parse")
    src = p_parse.add_mutually_exclusive_group(required=True)
    src.add_argument("--file")
    src.add_argument("--ref")
    p_parse.add_argument("--repo-dir", default=".")
    p_cls = sub.add_parser("classify")
    p_cls.add_argument("--policy", required=True)
    p_cls.add_argument("--facts", required=True)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "parse":
            if args.file:
                with open(args.file, encoding="utf-8") as fh:
                    policy = parse(fh.read())
            else:
                found = read_rules(args.repo_dir, args.ref)
                policy = parse(found[1] if found else "")
                policy["source"] = found[0] if found else None
            print(json.dumps(policy, indent=2, sort_keys=True))
        else:
            with open(args.policy, encoding="utf-8") as fh:
                policy = json.load(fh)
            with open(args.facts, encoding="utf-8") as fh:
                facts = json.load(fh)
            print(json.dumps(classify(policy, facts), indent=2, sort_keys=True))
    except RefError as exc:
        print(f"factory_policy.py: {exc}", file=sys.stderr)
        return 4
    except PolicyError as exc:
        print(f"factory_policy.py: {exc}", file=sys.stderr)
        return 2
    except (ValueError, KeyError, TypeError) as exc:
        print(f"factory_policy.py: the policy or facts file is malformed: {exc!r}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"factory_policy.py: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
