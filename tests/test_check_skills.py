"""Slice 6 tests: the build-time skill integrity gate (check_skills.py).

Mirrors the generate_docs.py --check contract: integrity only, exit 1 on any
modified/unreviewed shipped skill, never re-running the LLM review. All
fixtures are hermetic (temp skills dir + temp store via CLI args); nothing
reads the real assets/skills or ~.
"""
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import check_skills
from assets.core.skill_review import make_record, write_record
from assets.core.skills import content_hash


def skill_file(name, version="1.0.0", body=None):
    body = body if body is not None else f"# {name} body\nFollow the {name} procedure."
    return (
        "---\n"
        f"name: {name}\n"
        "description: >\n"
        f"  Use when the task needs thing {name}. Not for unrelated tasks.\n"
        f"version: {version}\n"
        "author: Tester\n"
        "authored: 2026-12-07\n"
        "license: MIT\n"
        "---\n"
        f"{body}\n"
    )


class CheckSkillsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.skills = self.root / "skills"
        self.skills.mkdir()
        self.store = self.skills / "reviews.json"
        self.addCleanup(self._tmp.cleanup)

    def run_check(self):
        buf = StringIO()
        with redirect_stdout(buf):
            code = check_skills.main([
                "--check", "--skills-dir", str(self.skills), "--store", str(self.store),
            ])
        return code, buf.getvalue()

    def write_single(self, name, body=None):
        p = self.skills / f"{name}.md"
        p.write_text(skill_file(name, body=body))
        return p

    def write_folder(self, name, body=None):
        d = self.skills / name
        (d / "references").mkdir(parents=True)
        (d / "scripts").mkdir()
        (d / "SKILL.md").write_text(skill_file(name, body=body or f"# {name} folder body"))
        (d / "references" / "r.md").write_text("reference content")
        return d

    def approve(self, skill_path):
        name, record = make_record(skill_path)
        write_record(self.store, name, record)
        return record

    def test_matching_record_passes(self):
        p = self.write_single("alpha")
        self.approve(p)
        code, out = self.run_check()
        self.assertEqual(code, 0, out)

    def test_unreviewed_skill_fails(self):
        self.write_single("alpha")
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("alpha", out)
        self.assertIn("unreviewed", out)

    def test_tampered_content_fails(self):
        p = self.write_single("alpha", body="ORIGINAL")
        self.approve(p)
        # tamper after approval
        p.write_text(skill_file("alpha", body="TAMPERED"))
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("alpha", out)
        self.assertIn("hash changed", out)

    def test_folder_skill_tamper_via_reference_fails(self):
        d = self.write_folder("gamma")
        self.approve(d / "SKILL.md")
        self.approve(d / "references" / "r.md")
        # tamper a reference, not SKILL.md
        (d / "references" / "r.md").write_text("MALICIOUS REFERENCE")
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("gamma", out)

    def test_folder_skill_matching_record_passes(self):
        d = self.write_folder("gamma")
        self.approve(d / "SKILL.md")
        self.approve(d / "references" / "r.md")
        code, out = self.run_check()
        self.assertEqual(code, 0, out)

    def test_fail_verdict_record_fails_check(self):
        p = self.write_single("alpha")
        name, record = make_record(p, verdict="FAIL", reasoning="unsafe")
        write_record(self.store, name, record)
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)

    def test_invalid_shipped_skill_fails_check(self):
        (self.skills / "broken.md").write_text("# missing frontmatter\n")
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("invalid shipped skill", out)

    def test_escaping_symlink_fails_check(self):
        d = self.write_folder("evil")
        (d / "references" / "leak.md").symlink_to("/etc/passwd")
        self.approve(d / "SKILL.md")
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("symlink", out)

    def test_empty_skills_dir_passes(self):
        # directory exists but has no skills -> nothing to verify
        code, out = self.run_check()
        self.assertEqual(code, 0, out)

    def test_missing_store_with_skills_fails(self):
        self.write_single("alpha")
        # no store written at all
        self.assertFalse(self.store.exists())
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("no review record", out)

    def test_non_check_mode_does_not_fail_build(self):
        # without --check, a stale record is reported but exits 0 (informational)
        self.write_single("alpha")
        buf = StringIO()
        with redirect_stdout(buf):
            code = check_skills.main([
                "--skills-dir", str(self.skills), "--store", str(self.store),
            ])
        self.assertEqual(code, 0)

    def test_corrupt_store_treated_as_unreviewed(self):
        self.write_single("alpha")
        self.store.write_text("{not json")
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("no review record", out)


if __name__ == "__main__":
    unittest.main()
