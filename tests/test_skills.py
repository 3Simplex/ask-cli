"""Skills system slice 1: frontmatter parsing, structural validation,
discovery (single-file + folder), override resolution with staleness
warnings, catalog contents, and content hashing.

Contract source: .scratch/skills-design.md (§2 format, §3 storage/overrides,
§14 scanner responsibilities). Tests are offline and inject their own skills
roots; the ShippedExamples class is the one fixture that scans the real
assets/skills/ examples shipped with this slice.
"""
import os
import tempfile
import unittest
from pathlib import Path

from assets.core import defaults, skills
from assets.core.skills import (
    content_hash,
    default_custom_dir,
    parse_frontmatter,
    parse_semver,
    scan_skills,
)


def skill_file(name, version="1.0.0", author="Tester", authored="2026-12-07", lic="MIT"):
    """A valid single-file skill in the agreed format (folded description)."""
    desc = f"Use when the task needs thing {name}. Not for unrelated tasks."
    return (
        "---\n"
        f"name: {name}\n"
        "description: >\n"
        f"  {desc}\n"
        f"version: {version}\n"
        f"author: {author}\n"
        f"authored: {authored}\n"
        f"license: {lic}\n"
        "---\n"
        f"# Body for {name}\n"
    )


class FrontmatterParse(unittest.TestCase):
    def test_all_six_fields_and_folded_description(self):
        fields, err = parse_frontmatter(skill_file("demo", version="2.3.4"))
        self.assertIsNone(err)
        self.assertEqual(fields["name"], "demo")
        self.assertEqual(fields["description"],
                         "Use when the task needs thing demo. Not for unrelated tasks.")
        self.assertEqual(fields["version"], "2.3.4")
        self.assertEqual(fields["author"], "Tester")
        self.assertEqual(fields["authored"], "2026-12-07")
        self.assertEqual(fields["license"], "MIT")

    def test_folded_block_blank_line_folds_to_newline(self):
        text = "---\ndescription: >\n  first para.\n\n  second para.\n---\n"
        fields, err = parse_frontmatter(text)
        self.assertIsNone(err)
        self.assertEqual(fields["description"], "first para.\nsecond para.")

    def test_missing_opening_fence(self):
        _, err = parse_frontmatter("# just markdown\n")
        self.assertIsNotNone(err)
        self.assertIn("opening", err)

    def test_missing_closing_fence(self):
        _, err = parse_frontmatter("---\nname: x\n")
        self.assertIsNotNone(err)
        self.assertIn("closing", err)

    def test_malformed_line_reported(self):
        _, err = parse_frontmatter("---\nname x\n---\n")
        self.assertIsNotNone(err)
        self.assertIn("malformed", err)

    def test_quoted_values_unquoted(self):
        fields, err = parse_frontmatter('---\nname: "demo"\n---\n')
        self.assertIsNone(err)
        self.assertEqual(fields["name"], "demo")

    def test_comments_and_blank_lines_skipped(self):
        text = "---\n# a comment\n\nname: demo\n---\n"
        fields, err = parse_frontmatter(text)
        self.assertIsNone(err)
        self.assertEqual(fields["name"], "demo")


class SemverParse(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_semver("1.2.3"), (1, 2, 3))
        self.assertEqual(parse_semver("0.0.1"), (0, 0, 1))
        self.assertEqual(parse_semver("10.20.30"), (10, 20, 30))

    def test_invalid(self):
        for bad in ("1.2", "1.2.3.4", "v1.2.3", "abc", "1.2.x", "", "1.2.3-rc1"):
            self.assertIsNone(parse_semver(bad), bad)


class ScanFixture(unittest.TestCase):
    """Base with injected temp builtin/custom roots (no real assets, no ~)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.builtin = self.root / "builtin"
        self.custom = self.root / "custom"
        self.builtin.mkdir()
        self.custom.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def scan(self):
        return scan_skills(builtin_dir=self.builtin, custom_dir=self.custom)


class Discovery(ScanFixture):
    def test_single_file_form(self):
        (self.builtin / "alpha.md").write_text(skill_file("alpha"))
        res = self.scan()
        self.assertEqual([s.name for s in res.skills], ["alpha"])
        s = res.skills[0]
        self.assertEqual(s.source, "builtin")
        self.assertEqual(s.path, self.builtin / "alpha.md")
        self.assertFalse(s.is_folder)
        self.assertEqual(res.notes, [])

    def test_folder_form_with_references_and_scripts(self):
        d = self.custom / "gamma"
        d.mkdir()
        (d / "SKILL.md").write_text(skill_file("gamma"))
        (d / "references").mkdir()
        (d / "references" / "r.md").write_text("ref")
        (d / "scripts").mkdir()
        (d / "scripts" / "s.sh").write_text("#!/bin/sh\n")
        res = self.scan()
        self.assertEqual([s.name for s in res.skills], ["gamma"])
        s = res.skills[0]
        self.assertTrue(s.is_folder)
        self.assertEqual(s.root, d)
        self.assertEqual(s.path, d / "SKILL.md")
        self.assertEqual(s.source, "custom")

    def test_non_skill_entries_ignored(self):
        (self.builtin / "notes.txt").write_text("ignore me")
        (self.builtin / "loose-dir").mkdir()          # dir without SKILL.md
        (self.builtin / "reviews.json").write_text("{}")
        (self.builtin / "alpha.md").write_text(skill_file("alpha"))
        res = self.scan()
        self.assertEqual([s.name for s in res.skills], ["alpha"])
        self.assertEqual(res.notes, [])

    def test_duplicate_identity_first_wins_with_note(self):
        # foo.md and foo/SKILL.md collide on filesystem identity 'foo'.
        (self.builtin / "foo.md").write_text(skill_file("foo"))
        d = self.builtin / "foo"
        d.mkdir()
        (d / "SKILL.md").write_text(skill_file("foo"))
        res = self.scan()
        self.assertEqual(len(res.skills), 1)
        self.assertTrue(any("duplicate" in n for n in res.notes), res.notes)

    def test_missing_dirs_do_not_crash(self):
        res = scan_skills(builtin_dir=self.root / "nope", custom_dir=self.root / "also-nope")
        self.assertEqual(res.skills, [])
        self.assertEqual(res.notes, [])


class Validation(ScanFixture):
    def test_missing_required_field_excluded_with_note(self):
        text = skill_file("demo").replace(
            "description: >\n  Use when the task needs thing demo. Not for unrelated tasks.\n", "")
        (self.builtin / "demo.md").write_text(text)
        res = self.scan()
        self.assertEqual(res.skills, [])
        self.assertTrue(any("invalid" in n and "description" in n for n in res.notes), res.notes)

    def test_bad_semver_excluded_with_note(self):
        (self.builtin / "demo.md").write_text(skill_file("demo", version="1.0"))
        res = self.scan()
        self.assertEqual(res.skills, [])
        self.assertTrue(any("semver" in n for n in res.notes), res.notes)

    def test_name_mismatch_excluded_with_note(self):
        (self.builtin / "demo.md").write_text(skill_file("other"))
        res = self.scan()
        self.assertEqual(res.skills, [])
        self.assertTrue(any("does not match" in n for n in res.notes), res.notes)

    def test_folder_name_must_match_dir(self):
        d = self.builtin / "gamma"
        d.mkdir()
        (d / "SKILL.md").write_text(skill_file("other"))
        res = self.scan()
        self.assertEqual(res.skills, [])
        self.assertTrue(any("does not match" in n for n in res.notes), res.notes)

    def test_no_frontmatter_is_single_parse_note(self):
        (self.builtin / "demo.md").write_text("# just a body\n")
        res = self.scan()
        self.assertEqual(res.skills, [])
        fence_notes = [n for n in res.notes if "fence" in n]
        self.assertEqual(len(fence_notes), 1, res.notes)

    def test_optional_fields_may_be_omitted(self):
        (self.builtin / "demo.md").write_text(
            "---\nname: demo\ndescription: >\n  Use when X.\nversion: 0.1.0\n---\n# B\n")
        res = self.scan()
        self.assertEqual([s.name for s in res.skills], ["demo"])
        self.assertEqual(res.notes, [])
        s = res.skills[0]
        self.assertEqual((s.author, s.authored, s.license), ("", "", ""))


class OverrideResolution(ScanFixture):
    def test_custom_wins_per_name(self):
        (self.builtin / "a.md").write_text(skill_file("a", version="1.0.0"))
        (self.custom / "a.md").write_text(skill_file("a", version="2.0.0"))
        res = self.scan()
        self.assertEqual([s.name for s in res.skills], ["a"])
        s = res.skills[0]
        self.assertEqual(s.source, "custom")
        self.assertEqual(s.version, "2.0.0")

    def test_staleness_warning_when_builtin_newer(self):
        (self.builtin / "a.md").write_text(skill_file("a", version="2.0.0"))
        (self.custom / "a.md").write_text(skill_file("a", version="1.0.0"))
        res = self.scan()
        self.assertEqual(res.skills[0].source, "custom")  # custom still wins
        self.assertTrue(any("older than" in n for n in res.notes), res.notes)

    def test_no_staleness_warning_when_custom_newer_or_equal(self):
        (self.builtin / "a.md").write_text(skill_file("a", version="1.0.0"))
        (self.custom / "a.md").write_text(skill_file("a", version="1.0.0"))
        res = self.scan()
        self.assertFalse(any("older than" in n for n in res.notes), res.notes)
        (self.builtin / "a.md").write_text(skill_file("a", version="1.0.0"))
        (self.custom / "a.md").write_text(skill_file("a", version="1.1.0"))
        res = self.scan()
        self.assertFalse(any("older than" in n for n in res.notes), res.notes)

    def test_invalid_custom_override_keeps_builtin(self):
        (self.builtin / "a.md").write_text(skill_file("a"))
        (self.custom / "a.md").write_text("# broken override, no frontmatter\n")
        res = self.scan()
        self.assertEqual([s.name for s in res.skills], ["a"])
        self.assertEqual(res.skills[0].source, "builtin")
        self.assertTrue(any("keeping the built-in" in n for n in res.notes), res.notes)

    def test_invalid_builtin_yields_to_valid_custom(self):
        (self.builtin / "a.md").write_text(skill_file("a", version="1.0"))  # bad semver
        (self.custom / "a.md").write_text(skill_file("a", version="2.0.0"))
        res = self.scan()
        self.assertEqual([s.name for s in res.skills], ["a"])
        self.assertEqual(res.skills[0].source, "custom")
        self.assertTrue(any("invalid" in n for n in res.notes), res.notes)


class Catalog(ScanFixture):
    def test_sorted_by_name_with_expected_fields(self):
        for n in ("zeta", "alpha", "mid"):
            (self.builtin / f"{n}.md").write_text(skill_file(n))
        res = self.scan()
        self.assertEqual([s.name for s in res.skills], ["alpha", "mid", "zeta"])
        s = res.skills[0]
        self.assertEqual(s.description,
                         "Use when the task needs thing alpha. Not for unrelated tasks.")
        self.assertEqual(s.version, "1.0.0")
        self.assertEqual(s.source, "builtin")
        self.assertEqual(s.path, self.builtin / "alpha.md")


class ContentHash(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_format_and_determinism(self):
        f = self.root / "a.md"
        f.write_text("hello")
        h = content_hash(f)
        self.assertTrue(h.startswith("sha256:"))
        self.assertEqual(len(h), len("sha256:") + 64)
        self.assertEqual(h, content_hash(f))

    def test_file_content_sensitivity(self):
        f = self.root / "a.md"
        f.write_text("hello")
        h1 = content_hash(f)
        f.write_text("hello!")
        self.assertNotEqual(h1, content_hash(f))

    def test_folder_hash_covers_references_and_scripts(self):
        d = self.root / "skilldir"
        d.mkdir()
        (d / "SKILL.md").write_text("body")
        (d / "references").mkdir()
        (d / "references" / "r.md").write_text("ref")
        (d / "scripts").mkdir()
        (d / "scripts" / "s.sh").write_text("#!/bin/sh\n")
        h1 = content_hash(d)
        (d / "references" / "r.md").write_text("ref changed")
        self.assertNotEqual(h1, content_hash(d))
        h2 = content_hash(d)
        (d / "scripts" / "s.sh").write_text("#!/bin/sh\necho hi\n")
        self.assertNotEqual(h2, content_hash(d))

    def test_identical_folders_hash_equal(self):
        def build(name):
            d = self.root / name
            (d / "references").mkdir(parents=True)
            (d / "SKILL.md").write_text("body")
            (d / "references" / "r.md").write_text("ref")
            return d
        self.assertEqual(content_hash(build("one")), content_hash(build("two")))

    def test_missing_path_raises(self):
        with self.assertRaises(FileNotFoundError):
            content_hash(self.root / "nope")


class DefaultsAndResolution(unittest.TestCase):
    def test_custom_skills_dir_default(self):
        self.assertEqual(defaults.DEFAULTS["custom_skills_dir"], "~/.local/share/ask/skills")

    def test_default_custom_dir_expands(self):
        self.assertEqual(default_custom_dir(),
                         Path(os.path.expanduser("~/.local/share/ask/skills")))

    def test_builtin_dir_respects_env(self):
        saved = os.environ.get("ASK_ASSETS_DIR")
        os.environ["ASK_ASSETS_DIR"] = "/tmp/fake-assets"
        try:
            self.assertEqual(skills._default_builtin_dir(), Path("/tmp/fake-assets/skills"))
        finally:
            if saved is None:
                os.environ.pop("ASK_ASSETS_DIR", None)
            else:
                os.environ["ASK_ASSETS_DIR"] = saved

    def test_builtin_dir_checkout_fallback(self):
        saved = os.environ.pop("ASK_ASSETS_DIR", None)
        try:
            expected = Path(__file__).resolve().parent.parent / "assets" / "skills"
            self.assertEqual(skills._default_builtin_dir().resolve(), expected.resolve())
        finally:
            if saved is not None:
                os.environ["ASK_ASSETS_DIR"] = saved


class ShippedExamples(unittest.TestCase):
    """The example skills shipped in assets/skills/ must scan clean."""

    def test_examples_scan_valid(self):
        skills_dir = Path(__file__).resolve().parent.parent / "assets" / "skills"
        res = scan_skills(builtin_dir=skills_dir, custom_dir=skills_dir / "__no_custom__")
        self.assertEqual(res.notes, [])
        self.assertEqual([s.name for s in res.skills], ["nixos-generation", "python-interpreter"])
        by_name = {s.name: s for s in res.skills}
        single = by_name["python-interpreter"]
        self.assertFalse(single.is_folder)
        self.assertEqual(single.path, skills_dir / "python-interpreter.md")
        folder = by_name["nixos-generation"]
        self.assertTrue(folder.is_folder)
        self.assertEqual(folder.root, skills_dir / "nixos-generation")
        self.assertTrue((folder.root / "references" / "rollback.md").is_file())
        self.assertTrue((folder.root / "references" / "gc.md").is_file())
        self.assertTrue((folder.root / "scripts" / "list-generations.sh").is_file())
        # every shipped example carries the attribution fields
        for s in res.skills:
            self.assertEqual(s.author, "Clayton W.")
            self.assertEqual(s.license, "MIT")


if __name__ == "__main__":
    unittest.main()
