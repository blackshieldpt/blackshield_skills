"""Tests for ``coding/skills/_shared/factory_policy.py``.

The script is imported by path and called in-process. One test drives real
``git`` in a temporary repository, because reading the policy at a ref rather
than the working copy cannot be shown without it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SHARED = REPO_ROOT / "coding" / "skills" / "_shared"

_SPEC = importlib.util.spec_from_file_location("factory_policy", SHARED / "factory_policy.py")
fp = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(fp)

GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}
BASE = "## Factory\n- enabled: yes\n- maintainers: @a\n"
SMALL = {"item": "issue", "paths": ["docs/x.go"], "lines": 20, "binary": False, "tested": True,
         "special": False}


def doc_example() -> str:
    text = (SHARED / "factory-policy.md").read_text(encoding="utf-8")
    return text.split("## Example", 1)[1].split("```", 2)[1].strip("\n") + "\n"


def live(text: str) -> str:
    return text.replace("- mode: shadow", "- mode: live")


def git(repo: str, *args: str) -> None:
    subprocess.run(["git", "-C", repo, *args], check=True, env=GIT_ENV, capture_output=True)


class FactoryPolicyTest(unittest.TestCase):
    def test_doc_example_parses(self):
        policy = fp.parse(doc_example())
        self.assertIs(policy["enabled"], True)
        self.assertEqual(policy["mode"], "shadow")
        self.assertEqual(policy["maintainers"], ["octo-cat"])
        self.assertEqual([c["name"] for c in policy["classes"]], ["fix-small", "fix", "plan"])
        self.assertEqual(policy["classes"][0]["when"],
                         {"item": "issue", "max-lines": 150, "tested": True, "unprotected": True})
        self.assertEqual(policy["classes"][0]["level"], "merge")
        self.assertEqual((policy["step-runs"], policy["items-per-day"], policy["usd-per-step"]), (2, 5, 20.0))
        for login in ("@first.last", "@a_b"):
            self.assertTrue(fp.LOGIN.match(login), login)
        self.assertEqual(fp.parse(BASE.replace("@a", "@first.last @a_b"))["maintainers"], ["first.last", "a_b"])

    def test_docs_paths(self):
        try:
            example = fp.parse(doc_example())
        except fp.PolicyError as exc:
            self.fail(f"the documented example does not parse: {exc}")
        self.assertEqual(example.get("docs"), ["docs/*.md", "README.md", "CHANGELOG.md"])
        self.assertEqual(fp.parse(BASE).get("docs"), [])
        for line in ("- docs-paths: docs/", "- docs-paths: ../x", "- docs-paths: a.md\n- docs-paths: b.md"):
            with self.subTest(line=line):
                with self.assertRaises(fp.PolicyError):
                    fp.parse(BASE + line + "\n")
        policy = fp.parse(BASE + "- protected-paths: docs/security.md\n- docs-paths: docs/*.md README.md\n")
        cases = [(["docs/a.md"], True), (["docs/a.md", "sub/README.md"], True), ([], False),
                 (["docs/a.md", "src/a.go"], False), (["docs/security.md"], False), (["docs/sub/a.md"], False),
                 (["docs/a.md/x.sh"], False)]
        for paths, expected in cases:
            with self.subTest(paths=paths):
                self.assertEqual(fp.docs_only(policy, paths), expected)
        wide = fp.parse(BASE + "- docs-paths: *.md\n")
        for path, expected in (("notes.md", True), ("CLAUDE.md", False), (".github/a.md", False)):
            with self.subTest(path=path):
                self.assertEqual(fp.docs_only(wide, [path]), expected)
        self.assertFalse(fp.docs_only(fp.parse("# none\n"), ["notes.md"]))

    def test_docs_condition(self):
        pilot = ("## Factory\n- enabled: yes\n- mode: shadow\n"
                 "- protected-paths: token/** store/** auth*.go localauth/** *crypt* go.mod go.sum mfa/** webhook/** "
                 "resettoken/** oidcmgr/** social/** model/** passkey*.go device_*.go oidc_state_store.go config.go "
                 "*_test.go .golangci.yml Makefile examples/** duration/** internal/** plans/** docs/security.md "
                 "docs/http-handlers.md *.go go.work*\n"
                 "- docs-paths: docs/*.md README.md CHANGELOG.md LICENSE .gitignore\n"
                 "- class fix-small: item issue, max-lines 150, tested, unprotected, docs -> merge\n"
                 "- class fix: item issue -> pr\n- default: pr\n- caps: step-runs 2\n- maintainers: @a @b\n"
                 "- budget: items-per-day 5, usd-per-step 20\n")
        try:
            policy = fp.parse(pilot)
        except fp.PolicyError as exc:
            self.fail(f"plan 041's week-1 policy does not parse: {exc}")
        self.assertEqual((len(policy["protected"]), len(policy["docs"])), (28, 5))
        self.assertEqual(policy["classes"][0]["when"],
                         {"item": "issue", "max-lines": 150, "tested": True, "unprotected": True, "docs": True})
        policy = fp.parse(live(pilot))
        for paths, expected in ((["docs/tokens.md"], ("fix-small", "merge")), (["notes.txt"], ("fix", "pr")),
                                (["docs/tokens.md", "notes.txt"], ("fix", "pr"))):
            with self.subTest(paths=paths):
                try:
                    result = fp.classify(policy, dict(SMALL, paths=paths))
                except ValueError as exc:
                    self.fail(f"the docs condition is refused: {exc}")
                self.assertEqual((result["class"], result["level"]), expected)
        bad = dict(policy, classes=[{"name": "x", "when": {"item": "issue", "docs": "yes"}, "level": "pr"}])
        with self.assertRaises(ValueError):
            fp.classify(bad, SMALL)
        with self.assertRaises(fp.PolicyError):
            fp.parse(BASE + "- class x: item issue, docs, docs -> pr\n")

    def test_no_section_is_disabled(self):
        self.assertEqual(fp.parse("# Title\n## QA\n- suite: make test\n"),
                         {"enabled": False, "reason": "no ## Factory section"})

    def test_a_heading_that_mentions_factory_must_be_the_exact_line(self):
        for line in (" ## Factory", "##  Factory", "##\tFactory", "## Factory ##", "# Factory", "### factory",
                     "Factory\n=======", "Factory\n---", "## *Factory*", "## `Factory`", "## F\\actory", "## &#70;actory",
                     "Factory\n===", "## \uff26\uff41\uff43\uff54\uff4f\uff52\uff59", "## F\u0430ct\u043ery", "<h2>Factory</h2>",
                     "## Fac&shy;tory", "## \u24bbactory", "> ## Factory", "- ## Factory", "1. Factory\n===",
                     "## [Factory](x)", "## Factory {#id}", "## Factory :gear:", "## Factory setup", "> - ## Factory",
                     "## Factory notes", "## The f\u0430ctory", "1. ## Factory", "> Factory\n> ===", "## Fac<b></b>tory",
                     "## \u0192\u0430\u0441t\u043er\u0443", "## \ua730actory", "## Our fac\u0167ory", "## \u0192\u0430\u0441\u03c4\u043e\u0433\u0443", "## [Fac](x)tory", "## Fac[](x)tory", "## [Fac][a]tory", '## Fac<span title="a>b">tory</span>',
                     "## <1 Factory>", "## < Factory >", "## <https://Factory>"):
            with self.subTest(line=line):
                with self.assertRaises(fp.PolicyError) as caught:
                    fp.section("intro\n" + line + "\n- enabled: yes\n")
                self.assertEqual(str(caught.exception),
                                 "line 2: a heading that mentions factory must be exactly the line ## Factory")
        with self.assertRaises(fp.PolicyError) as caught:
            fp.section("intro\n\nFac<!--\n-->tory\n===\n- enabled: yes\n")  # an underline makes its paragraph the heading
        self.assertEqual(str(caught.exception), "line 4: a heading that mentions factory must be exactly the line ## Factory")
        for text, at in (("intro\n\nFac\n\u00a0\ntory\n===\n- enabled: yes\n", 5),  # a no-break space line is not blank
                         ("intro\n\n#Fac<!--\n-->tory\n===\n- enabled: yes\n", 4)):  # #Fac is no ATX heading
            with self.subTest(text=text):
                with self.assertRaises(fp.PolicyError) as caught:
                    fp.section(text)
                self.assertEqual(str(caught.exception), f"line {at}: a heading that mentions factory must be exactly the line ## Factory")
        for text in ("intro\n<h2>Fac\ntory</h2>\n- enabled: yes\n", "intro\n<h2>\nFactory\n</h2>\n"):
            with self.subTest(text=text):
                with self.assertRaises(fp.PolicyError) as caught:
                    fp.section(text)
                self.assertEqual(str(caught.exception), "line 2: an HTML heading in a file with no ## Factory line")
        self.assertIsNone(fp.section("intro\n<hr>\n<p>no heading</p>\n"))
        files = {"AGENTS.md": BASE}

        def git(args):
            if args[0] == "rev-parse":
                return 0, ""
            name = args[1].split(":", 1)[1]
            return (0, files[name]) if name in files else (128, "")
        for text in (" ## Factory\n- enabled: no\n", "<h2>Factory</h2>\n- enabled: no\n", "<H2>Fac\ntory</H2>\n- enabled: no\n"):
            files["CLAUDE.md"] = text
            with self.subTest(claude=text[:16]):
                with self.assertRaises(fp.PolicyError):
                    fp.read_rules(".", "origin/main", git=git)
        files.pop("AGENTS.md")  # with no later section to hide, a hidden heading leaves the repository without a policy
        for text in ("<h1>Project</h1>\n", "## Factory setup\n- enabled: yes\n", " ## Factory\n- enabled: yes\n"):
            files["CLAUDE.md"] = text
            with self.subTest(alone=text[:16]):
                try:
                    self.assertIsNone(fp.read_rules(".", "origin/main", git=git))
                except fp.PolicyError as error:
                    self.fail(f"refused: {error}")
        files["CLAUDE.md"] = BASE + "\n<h1>Notes</h1>\n> ## Factory\n"  # in the file whose section counts, it still stops
        with self.assertRaises(fp.PolicyError) as caught:
            fp.read_rules(".", "origin/main", git=git)
        self.assertEqual(str(caught.exception), "CLAUDE.md, line 6: a heading that mentions factory must be exactly the line ## Factory")
        for text in (BASE.replace("## Factory", "## Factory  "), "Factory\n" + BASE, "The factory merges what it classified.\n" + BASE,
                     "## F\u00fcrsten\n" + BASE, BASE + "## Notes\n<h2>Fac\ntory</h2>\n", "- Factory: see below\n" + BASE,
                     BASE + "## Notes\nsee below\n---\n", "When a < b and c > d, the factory waits.\n" + BASE,
                     "## \u0423\u0441\u0442\u0430\u043d\u043e\u0432\u043a\u0430\n" + BASE, "## \u958b\u767a\u74b0\u5883\u306e\u8a2d\u5b9a\u65b9\u6cd5\n" + BASE,
                     "## \u03a3\u03c5\u03bd\u03b5\u03b9\u03c3\u03c6\u03bf\u03c1\u03ac\n" + BASE,
                     "## Работа с YAML\n" + BASE, "## Описание yarn\n" + BASE, "## Сборка через Yarn\n" + BASE,
                     "## Ρυθμίσεις YAML\n" + BASE):  # non-Latin headings are no look-alikes  # an underlined paragraph ends at a heading above it
            with self.subTest(text=text[:20]):
                try:
                    fp.parse(text)
                except fp.PolicyError as error:
                    self.fail(f"refused: {error}")

    def test_the_section_ends_at_a_heading_of_one_to_six_hashes(self):
        self.assertEqual(fp.parse(BASE + "###### Notes\nnot a policy line\n")["maintainers"], ["a"])
        with self.assertRaises(fp.PolicyError) as caught:  # seven hashes is no heading: the line stays in the section
            fp.parse(BASE + "####### Notes\n- mode: live\n")
        self.assertEqual(str(caught.exception), "line 4: not a policy line")

    def test_merge_staging_was_removed(self):
        with self.assertRaises(fp.PolicyError) as caught:
            fp.parse(BASE + "- class x: item issue, unprotected -> merge+staging\n")
        self.assertEqual(str(caught.exception), "line 4: the level merge+staging was removed, because the factory no "
                         "longer deploys; write merge, and a person runs qa gate deploy")
        self.assertEqual(fp.LEVELS, ["pr", "merge"])

    def test_enabled_no(self):
        self.assertIs(fp.parse("## Factory\n- enabled: no\n")["enabled"], False)

    def test_malformed_lines_rejected(self):
        appended = [
            "- mode: on", "- class x: item issue -> deploy", "- class x: tested -> pr", "- class x: item issue",
            "- class x: item issue, tested, tested -> pr", "- class x: item issue, max-lines many -> pr",
            "- class x: item issue, max-lines ٣ -> pr", "- caps: step-runs 9", "- protected-paths: ../x",
            "- protected-paths: /etc", "- protected-paths: token/", "- foo: bar", "- default: merge",
            "- budget: items-per-day 0, usd-per-step 5", "- budget: items-per-day 101, usd-per-step 5",
            "- budget: items-per-day 5, usd-per-step 0", "- budget: items-per-day 5, usd-per-step 501",
            "free text", "- enabled: yes", "- class: item issue -> pr", "- enabled x: yes",
            "- class fix: item issue -> pr\n- class fix: item issue -> pr",
            "- protected-paths: token/**\n- class x: item issue, tested -> merge",
            "- caps: step-runs 2\u2028- mode: live",
        ]
        for line in appended:
            with self.subTest(line=line):
                with self.assertRaises(fp.PolicyError):
                    fp.parse(BASE + line + "\n")
        for text in ("## Factory\n- enabled: yes\n- maintainers: octo\n",
                     "## Factory\n- enabled: yes\n- maintainers: @a @a\n"):
            with self.subTest(text=text):
                with self.assertRaises(fp.PolicyError):
                    fp.parse(text)

    def test_the_section_comes_before_any_fence_html_or_comment(self):
        refused = {
            "fenced": "```\n" + BASE + "```\n",
            "tilde fence": "~~~md\n" + BASE + "~~~\n",
            "longer fence": "````\n```\n" + BASE + "````\n",
            "comment": "<!--\n" + BASE + "-->\n",
            "comment opened after text": "<!-- hidden\n" + BASE + "-->\n",
            "fenced, then a real one": "```\n" + BASE + "```\n" + BASE,
            "nbsp after the closing fence": "```\nx\n```\u00a0\n" + BASE + "# end\n```\n",
            "form feed after the closing fence": "```\nx\n```\f\n" + BASE + "# end\n```\n",
            "comment with a heading inside": "<!--\n" + BASE + "# end\n-->\n",
            "fence inside a list item": "- a\n  ```\nb\n```\n" + BASE + "# end\n```\n",
            "tilde fence inside a numbered item": "1. a\n   ~~~\nb\n~~~\n" + BASE + "# end\n~~~\n",
            "list fence reopened at two spaces": "- a\n  ```\n  b\n  ```\n  ```\n" + BASE + "# end\n```\n",
            "fence inside an HTML block": "<div>\n```\n</div>\n" + BASE + "# end\n```\n",
            "fence opened inside a comment": "<!--\n```\n-->\n" + BASE + "# end\n```\n",
            "closed fence": "```\nx\n```\n" + BASE,
            "backtick in the info string": "``` x ` y\n" + BASE,
            "indented four spaces": "    ```\n" + BASE,
            "tab-indented tilde fence": "\t~~~\n" + BASE,
            "HTML badge": '<img src="badge.svg">\n' + BASE,
            "byte order mark before a fence": "\ufeff```\n" + BASE + "# end\n```\n",
            "front matter": "---\n" + BASE + "# end\n---\n",
            "math block": "$$\n" + BASE + "# end\n$$\n",
        }
        for name, text in refused.items():
            with self.subTest(name=name):
                with self.assertRaises(fp.PolicyError) as caught:
                    fp.parse(text)
                self.assertIn("the ## Factory section must come before any code fence, HTML or comment",
                              str(caught.exception))
        with self.assertRaises(fp.PolicyError) as caught:
            fp.parse("intro\n<!-- banner -->\n" + BASE)
        self.assertEqual(str(caught.exception), "line 2: the ## Factory section must come before any code "
                         "fence, HTML or comment in the file")
        for name, text in {"comment": BASE + "<!--\n# x\n-->\n", "fence": BASE + "```\n# x\n```\n",
                           "HTML": BASE + "<div>\n", "note": BASE + "#note\n",
                           "indented heading": BASE + "   ## Next\n"}.items():
            with self.subTest(inside=name):
                with self.assertRaises(fp.PolicyError) as caught:
                    fp.parse(text)
                self.assertEqual(str(caught.exception), "line 4: not a policy line")
        for name, text in {"fenced examples and a badge after it":
                               "intro\n" + BASE + "## Usage\n```\n## x\n```\n~~~\n# y\n~~~\n<img src=\"b.svg\">\n",
                           "generated banner after it": BASE + "# Notes\n<!-- generated -->\n",
                           "byte order mark": "\ufeff" + BASE}.items():
            with self.subTest(parsed=name):
                try:
                    policy = fp.parse(text)
                except fp.PolicyError as error:
                    self.fail(f"refused: {error}")
                self.assertTrue(policy["enabled"])
        self.assertIn("Put the `## Factory` section before any code fence, `$$` math block, HTML or comment in "
                      "the file, and not in front matter; the parser refuses it otherwise, so what a reader sees "
                      "rendered is exactly what it parses.",
                      (SHARED / "factory-policy.md").read_text(encoding="utf-8"))

    def test_errors_name_the_line(self):
        with self.assertRaises(fp.PolicyError) as caught:
            fp.parse("intro\n## Factory\n- enabled: maybe\n")
        self.assertTrue(str(caught.exception).startswith("line 3:"), str(caught.exception))

    def test_required_lines(self):
        cases = [("## Factory\n- mode: live\n", "the section has no enabled line"),
                 ("## Factory\n- enabled: yes\n", "an enabled policy names at least one maintainer"),
                 (BASE + "## Factory\n- enabled: no\n", "a second ## Factory section")]
        for text, message in cases:
            with self.subTest(message=message):
                with self.assertRaises(fp.PolicyError) as caught:
                    fp.parse(text)
                self.assertIn(message, str(caught.exception))

    def test_glob_semantics(self):
        cases = [("token/**", "token/a/b.go", True), ("token/**", "tokens/a.go", False),
                 ("auth*.go", "a/b/authz.go", True), ("auth*.go", "auth/x.go", False),
                 ("*crypt*", "x/aescrypt.go", True), ("go.mod", "sub/go.mod", True),
                 ("docs/*.md", "docs/a/b.md", False), ("docs/**/*.md", "docs/b.md", True),
                 ("a?.go", "ab.go", True), ("a?.go", "a/.go", False),
                 ("localauth", "localauth/x.go", True), ("Token/**", "token/a.go", True),
                 ("token/**", "token/a\nb.go", True)]
        for pattern, path, expected in cases:
            with self.subTest(pattern=pattern, path=path):
                self.assertEqual(bool(fp.glob_regex(pattern).match(path)), expected)
        for pattern in ("/go.mod", "token/", "a/../b"):
            with self.subTest(pattern=pattern):
                with self.assertRaises(ValueError):
                    fp.glob_regex(pattern)

    def test_always_protected_paths(self):
        policy = fp.parse(BASE + "- mode: live\n- class any: item issue -> merge\n")
        for path in ("CLAUDE.md", "sub/AGENTS.md", "claude.md", "CODEOWNERS", "docs/CODEOWNERS", ".gitmodules",
                     ".mcp.json", ".claude/skills/x/SKILL.md", "pkg/.claude/settings.json", ".agents/a",
                     ".github/workflows/ci.yml", ".forgejo/workflows/ci.yml", ".gitea/workflows/ci.yml",
                     "verification/area/check.sh", ".claude/skills/a\nb/SKILL.md", "pkg/verify_tokens_fuzz_test.go",
                     "a/.opencode/agent.md", ".codex/config.toml", "CLAUDE.local.md", ".gitattributes",
                     ".lfsconfig", ".woodpecker/ci.yml", ".woodpecker.yml", ".drone.yml", "a/AGENTS.override.md",
                     "opencode.json", "sub/opencode.jsonc", ".woodpecker.yaml"):
            with self.subTest(path=path):
                result = fp.classify(policy, dict(SMALL, paths=[path]))
                self.assertEqual(result["level"], "pr")
                self.assertEqual(result["always-protected"], [path])
        self.assertEqual(fp.classify(policy, dict(SMALL, paths=["src/a.go"]))["level"], "merge")

    def test_special_changes_are_pr(self):
        policy = fp.parse(BASE + "- mode: live\n- class any: item issue -> merge\n")
        result = fp.classify(policy, dict(SMALL, special=True))
        self.assertEqual((result["class"], result["level"], result["effective"]), ("any", "pr", "pr"))

    def test_classify_rejects_malformed_inputs(self):
        def outcome(policy, facts):
            try:
                fp.classify(policy, facts)
            except ValueError:
                return "refused"
            except Exception as exc:  # a crash is not a refusal
                return f"crashed: {exc!r}"
            return "accepted"

        policy = fp.parse(BASE + "- mode: live\n- class any: item issue -> merge\n")
        self.assertEqual(outcome(policy, SMALL), "accepted")
        bad_facts = [{"paths": "src/a.go"}, {"paths": []}, {"paths": [""]}, {"tested": "false"},
                     {"lines": -1}, {"lines": True}, {"item": "pr"}, {"special": None}]
        for change in bad_facts:
            with self.subTest(facts=change):
                self.assertEqual(outcome(policy, dict(SMALL, **change)), "refused")

        def with_when(**when):
            cls = dict(policy["classes"][0], when=dict(policy["classes"][0]["when"], **when))
            return dict(policy, classes=[cls])
        bad_policies = {
            "enabled no": dict(policy, enabled="no"),
            "level production": dict(policy, classes=[dict(policy["classes"][0], level="production")]),
            "a list": [policy],
            "protected a string": dict(policy, protected="token/**"),
            "max-lines a string": with_when(**{"max-lines": "150"}),
            "max-lines NaN": with_when(**{"max-lines": float("nan")}),
            "max-lines a boolean": with_when(**{"max-lines": True}),
            "tested a string": with_when(tested="yes"),
            "unknown condition": with_when(reviewed=True),
            "protected without unprotected": dict(policy, protected=["token/**"]),
            "mode production": dict(policy, mode="production"),
        }
        for name, bad in bad_policies.items():
            with self.subTest(policy=name):
                self.assertEqual(outcome(bad, SMALL), "refused")

    def test_first_matching_class_wins(self):
        policy = fp.parse(live(doc_example()))
        result = fp.classify(policy, SMALL)
        self.assertEqual((result["class"], result["level"]), ("fix-small", "merge"))
        lines = live(doc_example()).splitlines()
        small = next(i for i, l in enumerate(lines) if l.startswith("- class fix-small:"))
        broad = next(i for i, l in enumerate(lines) if l.startswith("- class fix:"))
        lines[small], lines[broad] = lines[broad], lines[small]
        result = fp.classify(fp.parse("\n".join(lines) + "\n"), SMALL)
        self.assertEqual((result["class"], result["level"]), ("fix", "pr"))

    def test_a_class_counts_only_for_its_item_kind(self):
        policy = fp.parse(BASE + "- mode: live\n- class plans: item plan -> merge\n- class fixes: item issue -> pr\n")
        self.assertEqual(fp.classify(policy, SMALL)["class"], "fixes")
        self.assertEqual(fp.classify(policy, dict(SMALL, item="plan"))["class"], "plans")

    def test_no_class_is_pr(self):
        result = fp.classify(fp.parse(BASE + "- mode: live\n"), SMALL)
        self.assertEqual((result["class"], result["level"]), ("default", "pr"))
        disabled = fp.parse("## Factory\n- enabled: no\n- mode: live\n- class any: item issue -> merge\n")
        result = fp.classify(disabled, SMALL)
        self.assertEqual((result["level"], result["effective"]), ("pr", "pr"))
        self.assertEqual(fp.classify(fp.parse(""), SMALL)["level"], "pr")

    def test_conditions(self):
        policy = fp.parse(live(doc_example()))
        for field, value in (("lines", 151), ("binary", True), ("tested", False), ("paths", ["token/token.go"])):
            with self.subTest(field=field):
                self.assertEqual(fp.classify(policy, dict(SMALL, **{field: value}))["class"], "fix")
        self.assertEqual(fp.classify(policy, dict(SMALL, lines=150))["class"], "fix-small")

    def test_non_issue_items_are_pr(self):
        policy = fp.parse(BASE + "- mode: live\n- class p: item plan -> merge\n- class v: item prove -> merge\n")
        result = fp.classify(policy, dict(SMALL, item="plan"))
        self.assertEqual((result["class"], result["level"]), ("p", "pr"))
        self.assertEqual(fp.classify(policy, dict(SMALL, item="prove"))["level"], "pr")

    def test_shadow_mode(self):
        result = fp.classify(fp.parse(doc_example()), SMALL)
        self.assertEqual((result["level"], result["effective"]), ("merge", "pr"))
        no_mode = doc_example().replace("- mode: shadow\n", "")
        self.assertEqual(fp.classify(fp.parse(no_mode), SMALL)["effective"], "pr")
        result = fp.classify(fp.parse(live(doc_example())), SMALL)
        self.assertEqual(result["effective"], result["level"])

    def test_read_rules_at_ref(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        with tempfile.TemporaryDirectory() as repo:
            git(repo, "init", "-q")
            Path(repo, "CLAUDE.md").write_text(BASE + "- mode: live\n", encoding="utf-8")
            Path(repo, "AGENTS.md").write_text("## Factory\n- enabled: no\n", encoding="utf-8")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "rules")
            git(repo, "branch", "-M", "main")
            Path(repo, "CLAUDE.md").write_text("## Factory\n- enabled: no\n", encoding="utf-8")
            source, text = fp.read_rules(repo, "main")
            policy = fp.parse(text)
            self.assertEqual((source, policy["enabled"], policy["mode"]), ("CLAUDE.md", True, "live"))
            Path(repo, "CLAUDE.md").write_text("# no section\n", encoding="utf-8")
            git(repo, "commit", "-qam", "drop")
            self.assertEqual(fp.read_rules(repo, "main"), ("AGENTS.md", "## Factory\n- enabled: no\n"))
            git(repo, "rm", "-q", "AGENTS.md")
            git(repo, "commit", "-qm", "none")
            self.assertIsNone(fp.read_rules(repo, "main"))
            with self.assertRaises(fp.RefError):
                fp.read_rules(repo, "nope")

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp, "bad.md")
            bad.write_text("## Factory\n- enabled: maybe\n", encoding="utf-8")
            good = Path(tmp, "good.md")
            good.write_text(doc_example(), encoding="utf-8")
            none = Path(tmp, "none.md")
            none.write_text("# nothing\n", encoding="utf-8")
            policy = Path(tmp, "policy.json")
            policy.write_text(json.dumps(fp.parse(doc_example())), encoding="utf-8")
            facts = Path(tmp, "facts.json")
            facts.write_text(json.dumps(SMALL), encoding="utf-8")
            broken = Path(tmp, "broken.json")
            broken.write_text(json.dumps({"item": "issue"}), encoding="utf-8")

            def run(argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        code = fp.main(argv)
                    except Exception as exc:  # an escaped exception is a wrong exit, not a crash
                        code = repr(exc)
                return code, out.getvalue(), err.getvalue()

            code, _, err = run(["parse", "--file", str(bad)])
            self.assertEqual(code, 2)
            self.assertIn("line 2: enabled is yes or no", err)
            code, out, _ = run(["parse", "--file", str(good)])
            self.assertEqual((code, json.loads(out)["mode"]), (0, "shadow"))
            code, out, _ = run(["parse", "--file", str(none)])
            self.assertEqual((code, out), (0, json.dumps({"enabled": False, "reason": "no ## Factory section"},
                                                          indent=2, sort_keys=True) + "\n"))
            code, out, _ = run(["classify", "--policy", str(policy), "--facts", str(facts)])
            self.assertEqual(code, 0)
            self.assertEqual(sorted(json.loads(out)), ["always-protected", "class", "effective", "level"])
            code, _, err = run(["classify", "--policy", str(policy), "--facts", str(broken)])
            self.assertEqual(code, 2)
            self.assertIn("malformed", err)
            if shutil.which("git") is not None:
                git(tmp, "init", "-q")
                code, _, err = run(["parse", "--repo-dir", tmp, "--ref", "nope"])
                self.assertEqual(code, 4)
                self.assertIn("ref not found: nope", err)
                Path(tmp, "AGENTS.md").write_text(doc_example(), encoding="utf-8")
                git(tmp, "add", "AGENTS.md")
                git(tmp, "commit", "-qm", "rules")
                code, out, _ = run(["parse", "--repo-dir", tmp, "--ref", "HEAD"])
                self.assertEqual((code, json.loads(out)["source"]), (0, "AGENTS.md"))


if __name__ == "__main__":
    unittest.main()
