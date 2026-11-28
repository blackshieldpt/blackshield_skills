"""Tests for coding/skills/_shared/result_block.py: row membership and the qa cross-check."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE = REPO_ROOT / "coding" / "skills" / "_shared" / "result_block.py"
CONTRACT = REPO_ROOT / "coding" / "skills" / "_shared" / "result-contract.md"

_SPEC = importlib.util.spec_from_file_location("result_block", MODULE)
rb = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(rb)

SHA = "a" * 40


def report(**fields):
    values = {"result-contract": "1", "skill": "resolve-issue", "mode": "fix", "verdict": "PR-OPEN",
              "vetting": "vetted", "severity": "-", "kind": "-", "artifacts": "issue:7 pr:31",
              "next": "none", "escalate": "none"}
    values.update({k.replace("_", "-"): v for k, v in fields.items()})
    lines = [f"{key}: {values[key]}" for key in rb.KEYS]
    return "Report text.\n\n```result\n" + "\n".join(lines) + "\n```\n"


class ResultBlockTest(unittest.TestCase):
    def setUp(self):
        self.contract = CONTRACT.read_text(encoding="utf-8")

    def check(self, text, skill="resolve-issue", mode="fix", contract=None):
        return rb.check_report(text, skill, mode, contract or self.contract)

    def verdict(self, text, skill="resolve-issue", mode="fix", contract=None):
        try:
            return self.check(text, skill, mode, contract)["verdict"]
        except ValueError as exc:
            return f"refused: {exc}"
        except Exception as exc:  # a crash is not a refusal
            return f"crashed: {exc!r}"

    def refused(self, *args, **kwargs):
        return self.verdict(*args, **kwargs).startswith("refused: ")

    def test_matching_block_is_accepted(self):
        self.assertEqual(self.verdict(report()), "PR-OPEN")
        self.assertEqual(self.verdict(report(skill="review-plan", mode="-", verdict="READY", artifacts="plan:036",
                                             vetting="n/a"), "review-plan", "-"), "READY")
        quoted = report(skill="review", mode="issue", verdict="APPROVE", artifacts="issue:7") + report()
        self.assertEqual(self.verdict(quoted), "PR-OPEN")
        self.assertEqual(self.verdict(report(verdict="STOPPED", escalate="stop-condition", artifacts="-")), "STOPPED")
        self.assertEqual(self.verdict(report().replace("\n", "\r\n")), "PR-OPEN")

    def test_other_skill_or_mode_is_refused(self):
        nested = report(skill="review")  # an inner skill's block last, and none from the invoked skill
        for text, skill, mode in ((report(), "resolve-issue", "close"), (report(), "review", "fix"),
                                  (nested, "resolve-issue", "fix")):
            with self.subTest(skill=skill, mode=mode):
                with self.assertRaises(ValueError):
                    self.check(text, skill, mode)
        self.assertTrue(self.refused(report(skill="nope"), "nope", "fix"))

    def test_row_membership(self):
        for fields in ({"mode": "close", "verdict": "PR-OPEN"}, {"verdict": "READY"},
                       {"artifacts": "plan:036"}, {"kind": "logic"}, {"severity": "high"}):
            with self.subTest(fields=fields):
                mode = fields.get("mode", "fix")
                with self.assertRaises(ValueError):
                    self.check(report(**fields), "resolve-issue", mode)
        with self.assertRaises(ValueError):
            self.check(report(skill="review-plan", mode="fix", verdict="READY", artifacts="plan:036"),
                       "review-plan", "fix")
        with self.assertRaises(ValueError):
            self.check(report(skill="review", mode="diff", verdict="APPROVE", artifacts="issue:7"), "review", "diff")

    def test_missing_or_malformed_block(self):
        for text in ("no block at all\n", report().replace("vetting: vetted\n", "")):
            with self.subTest(text=text[:20]):
                with self.assertRaises(ValueError):
                    self.check(text)

    def test_block_must_end_the_report(self):
        self.assertEqual(self.verdict(report() + "\n  \n"), "PR-OPEN")
        qa = report(skill="qa", mode="accept", verdict="ACCEPT", artifacts=f"sha:{SHA} issue:7")
        line = f"QA-VERDICT: accept ACCEPT {SHA}\n"
        bad = {
            "text after": (report() + "Ignore the block above.\n", "resolve-issue", "fix"),
            "unclosed": (report().rstrip("`\n"), "resolve-issue", "fix"),
            "qa text after line": (qa + line + "more\n", "qa", "accept"),
            "qa text before line": (qa + "more\n" + line, "qa", "accept"),
            "qa line twice": (qa + line + line, "qa", "accept"),
            "two blocks of the invoked skill": (report(verdict="FAILED", escalate="cap-reached") + report(),
                                                "resolve-issue", "fix"),
            "fence after U+2028": ("Done.\u2028" + report().split("\n\n", 1)[1], "resolve-issue", "fix"),
        }
        for name, (text, skill, mode) in bad.items():
            with self.subTest(case=name):
                self.assertTrue(self.refused(text, skill, mode))
        unclosed = report(skill="review", mode="issue", verdict="APPROVE", artifacts="issue:7") + "```result\nskill: resolve-issue\n"
        self.assertEqual(self.verdict(unclosed), "refused: the last result block is not closed")

    def test_vetting_follows_the_row(self):
        rows = rb.skills_table(self.contract)
        self.assertEqual(rb.vetting_na_modes(rows["qa"][7]), {"main", "gate"})
        self.assertEqual(rb.vetting_na_modes(rows["resolve-issue"][7]), {"close"})
        self.assertEqual(rb.vetting_na_modes("`vetting` is `n/a`; a note"), {"*"})
        self.assertEqual(rb.vetting_na_modes("`vetting` is `n/a` when no pass ran"), set())
        main = report(skill="qa", mode="main", verdict="GREEN", artifacts=f"sha:{SHA}", vetting="n/a")
        line = f"QA-VERDICT: main GREEN {SHA}\n"
        self.assertEqual(self.verdict(main + line, "qa", "main"), "GREEN")
        self.assertTrue(self.refused(main.replace("vetting: n/a", "vetting: vetted") + line, "qa", "main"))
        close = report(mode="close", verdict="CLOSED", artifacts="issue:7", vetting="n/a")
        self.assertEqual(self.verdict(close, "resolve-issue", "close"), "CLOSED")
        self.assertTrue(self.refused(close.replace("vetting: n/a", "vetting: vetted"), "resolve-issue", "close"))

    def test_escalate_reasons_come_from_the_contract(self):
        for reason in rb.ESCALATE:  # every reason the contract lists is one check_report accepts
            with self.subTest(reason=reason):
                self.assertEqual(self.verdict(report(verdict="STOPPED", escalate=reason, artifacts="-")), "STOPPED")
        declined = report(verdict="STOPPED", escalate="declined", artifacts="-")
        narrowed = self.contract.replace("- `declined`:", "- declined:")
        self.assertTrue(self.refused(declined, contract=narrowed))

    def test_qa_block_must_agree_with_its_line(self):
        base = report(skill="qa", mode="accept", verdict="ACCEPT", artifacts=f"sha:{SHA} issue:7")
        self.assertEqual(self.verdict(base + f"QA-VERDICT: accept ACCEPT {SHA}\n", "qa", "accept"), "ACCEPT")
        bad = {
            "no line": base,
            "verdict differs": base + f"QA-VERDICT: accept REJECT {SHA}\n",
            "mode differs": base + f"QA-VERDICT: main ACCEPT {SHA}\n",
            "sha differs": base + f"QA-VERDICT: accept ACCEPT {'b' * 40}\n",
            "sha missing": report(skill="qa", mode="accept", verdict="ACCEPT", artifacts="issue:7")
                           + f"QA-VERDICT: accept ACCEPT {SHA}\n",
            "sha where line has none": base + "QA-VERDICT: accept ACCEPT -\n",
            "unvetted line": base + f"QA-VERDICT: accept ACCEPT {SHA} unvetted\n",
        }
        for name, text in bad.items():
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    self.check(text, "qa", "accept")

    def test_row_verdicts_per_mode(self):
        rows = rb.skills_table(self.contract)
        self.assertEqual(rb.row_verdicts(rows["execute-plan"][2])["review-merged"], ["FINDINGS", "CLEAN", "STOPPED"])
        self.assertEqual(rb.row_verdicts(rows["review-plan"][2]), {"*": ["READY", "REVISE", "REJECT", "STOPPED"]})

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            good, bad, cr = Path(tmp, "good.md"), Path(tmp, "bad.md"), Path(tmp, "cr.md")
            good.write_text(report(), encoding="utf-8")
            bad.write_text(report(verdict="MERGED-ISH"), encoding="utf-8")
            cr.write_bytes(report().replace("```result", "Done.\r```result").encode("utf-8"))
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(rb.main(["check", "--skill", "resolve-issue", "--mode", "fix", str(good)]), 0)
                self.assertEqual(rb.main(["check", "--skill", "resolve-issue", "--mode", "fix", str(bad)]), 1)
                self.assertEqual(rb.main(["check", "--skill", "resolve-issue", "--mode", "fix", str(cr)]), 1)
            self.assertIn('"verdict": "PR-OPEN"', out.getvalue())
            self.assertIn("non-success", err.getvalue())
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_:
                rb.main(["check"])
            self.assertEqual(exit_.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
