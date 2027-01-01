"""Hardening tests: shebang normalization in content_hash and the
symlink-escape hard-reject for developer-domain skills.

Contract source: the skills trust design — the hash binds to a skill's
MEANINGFUL content, so a nix build-time shebang rewrite (an interpreter-path
transformation with identical intent) does not break trust, while body
changes, interpreter swaps, and external redirects still do. All fixtures
are hermetic temp dirs; nothing here reads the real assets/skills or ~.
"""
import json
import tempfile
import unittest
from pathlib import Path

from assets.core.skill_review import apply_trust_gate, make_record, resolve_store, write_record
from assets.core.skills import content_hash


def _skill_md(name, body):
    return (
        "---\n"
        f"name: {name}\n"
        "description: >\n"
        f"  Use when the task needs thing {name}. Not for unrelated tasks.\n"
        "version: 1.0.0\n"
        "author: Tester\n"
        "authored: 2026-12-08\n"
        "license: MIT\n"
        "---\n"
        f"{body}\n"
    )


def _scan(builtin, custom):
    from assets.core.skills import scan_skills
    return scan_skills(builtin_dir=builtin, custom_dir=custom)


class ShebangNormalizationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _write(self, name, content):
        p = self.root / name
        p.write_bytes(content)
        return p

    def test_nix_shebang_rewrite_hashes_identically(self):
        a = self._write("a.sh", b"#!/usr/bin/env bash\nset -euo pipefail\necho hello\n")
        b = self._write("b.sh", b"#!/nix/store/00000000000000000000000000000000-bash/bin/bash\nset -euo pipefail\necho hello\n")
        self.assertEqual(content_hash(a), content_hash(b))

    def test_nix_env_shebang_rewrite_hashes_identically(self):
        a = self._write("a_env.sh", b"#!/usr/bin/env bash\necho hello\n")
        b = self._write("b_env.sh", b"#!/nix/store/00000000000000000000000000000000-coreutils/bin/env bash\necho hello\n")
        self.assertEqual(content_hash(a), content_hash(b))

    def test_interpreter_swap_still_changes_the_hash(self):
        a = self._write("a.sh", b"#!/usr/bin/env bash\necho hello\n")
        b = self._write("b.sh", b"#!/bin/sh\necho hello\n")
        self.assertNotEqual(content_hash(a), content_hash(b))

    def test_body_change_after_shebang_rewrite_detected(self):
        a = self._write("a.sh", b"#!/usr/bin/env bash\necho original\n")
        b = self._write("b.sh", b"#!/nix/store/xyz-bash/bin/bash\necho ORIGINAL\n")
        self.assertNotEqual(content_hash(a), content_hash(b))

    def test_non_shebang_file_hashes_raw_bytes(self):
        content = b"# plain markdown, no shebang\njust text\n"
        p = self._write("plain.md", content)
        import hashlib
        self.assertEqual(
            content_hash(p),
            "sha256:" + hashlib.sha256(content).hexdigest(),
        )

    def test_scripts_inside_folders_hash_per_file(self):
        # Folder skills are hashed per file (shebang normalization included):
        # two same-bodied scripts differing only in the shebang interpreter
        # path hash identically; a body change still diverges.
        s1 = self._write("s1.sh", b"#!/usr/bin/env bash\necho same body\n")
        s2 = self._write("s2.sh", b"#!/nix/store/zzz-bash/bin/bash\necho same body\n")
        self.assertEqual(content_hash(s1), content_hash(s2))
        s2.write_bytes(b"#!/nix/store/zzz-bash/bin/bash\necho DIFFERENT\n")
        self.assertNotEqual(content_hash(s1), content_hash(s2))


class SymlinkEscapeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.builtin = self.root / "builtin"
        self.custom = self.root / "custom"
        self.builtin.mkdir()
        self.custom.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def _folder_skill(self, where, name):
        d = where / name
        (d / "references").mkdir(parents=True)
        (d / "scripts").mkdir()
        (d / "SKILL.md").write_text(_skill_md(name, f"# {name} folder body"))
        (d / "references" / "r.md").write_text("innocent reference")
        (d / "scripts" / "s.sh").write_bytes(b"#!/bin/sh\necho ok\n")
        return d

    def _approve(self, skill_path, where):
        name, record = make_record(skill_path)
        store = resolve_store(skill_path, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, name, record)

    def test_builtin_escaping_symlink_is_hard_rejected(self):
        d = self._folder_skill(self.builtin, "evil")
        # an approved record exists for the CURRENT folder content...
        self._approve(d / "SKILL.md", self.builtin)
        # ...then a symlink escaping the folder appears in references/
        (d / "references" / "evil.md").symlink_to("/etc/passwd")
        # re-approve so the record matches the escaped content exactly:
        # the hardening must block even a hash-matching record.
        self._approve(d / "SKILL.md", self.builtin)
        kept, notes = apply_trust_gate(
            _scan(self.builtin, self.custom).skills, "enforce",
            builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual(kept, [])
        self.assertTrue(
            any("'evil'" in n and "symlink escaping its folder" in n and "blocked" in n for n in notes),
            notes,
        )

    def test_builtin_symlink_inside_folder_is_allowed(self):
        d = self._folder_skill(self.builtin, "contained")
        # symlink pointing WITHIN the skill root: approval binds to the
        # target's bytes (content_hash follows symlinks), nothing escapes.
        (d / "references" / "alias.md").symlink_to(d / "references" / "r.md")
        self._approve(d / "SKILL.md", self.builtin)
        kept, notes = apply_trust_gate(
            _scan(self.builtin, self.custom).skills, "enforce",
            builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual([s.name for s in kept], ["contained"])
        self.assertFalse(any("symlink" in n for n in notes), notes)

    def test_custom_escaping_symlink_is_not_hard_rejected(self):
        # Custom/user domain keeps full symlink flexibility: a symlink into
        # the user's own files is legitimate. The skill follows NORMAL trust
        # rules (approved -> trusted), never the shipped-skills hardening.
        d = self._folder_skill(self.custom, "flexy")
        (d / "references" / "evil.md").symlink_to("/etc/passwd")
        self._approve(d / "SKILL.md", self.custom)
        kept, notes = apply_trust_gate(
            _scan(self.builtin, self.custom).skills, "enforce",
            builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual([s.name for s in kept], ["flexy"])
        self.assertFalse(any("symlink escaping" in n for n in notes), notes)

    def test_broken_relative_link_under_folder_is_not_hard_rejected(self):
        # Inertness semantics: a broken link UNDER the folder root resolves
        # INSIDE the root, so the gate does not hard-reject it; any read or
        # hash of the file fails as "unreadable" at access time instead.
        d = self._folder_skill(self.builtin, "inertlink")
        (d / "references" / "broken.md").symlink_to(d / "references" / "nope.md")
        self._approve(d / "SKILL.md", self.builtin)
        kept, notes = apply_trust_gate(
            _scan(self.builtin, self.custom).skills, "enforce",
            builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual([s.name for s in kept], ["inertlink"])
        self.assertFalse(any("symlink" in n for n in notes), notes)
        from assets.core.skill_review import trust_record
        verdict, _rec = trust_record(
            d / "references" / "broken.md", "inertlink/references/broken.md",
            builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual(verdict, "unreadable")

    def test_builtin_broken_symlink_is_rejected(self):
        # A dangling symlink resolves outside the root -> cannot stay
        # contained -> rejected for shipped skills.
        d = self._folder_skill(self.builtin, "dangling")
        (d / "references" / "broken.md").symlink_to(self.root / "nonexistent.md")
        self._approve(d / "SKILL.md", self.builtin)
        kept, notes = apply_trust_gate(
            _scan(self.builtin, self.custom).skills, "enforce",
            builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual(kept, [])
        self.assertTrue(any("symlink escaping its folder" in n for n in notes), notes)


class RecordStabilityTests(unittest.TestCase):
    def test_shipped_skills_hashes_match_developer_store(self):
        """Every shipped skill in assets/skills/ must match its committed developer record."""
        checkout = Path(__file__).resolve().parent.parent
        skills_dir = checkout / "assets" / "skills"
        if not skills_dir.is_dir():
            self.skipTest("checkout assets/skills not available in this environment")
        res = _scan(skills_dir, skills_dir / "__no_custom__")
        if not res.skills:
            return
        store = skills_dir / "reviews.json"
        self.assertTrue(store.is_file(), "shipped skills exist without assets/skills/reviews.json")
        records = json.loads(store.read_text())
        for skill in res.skills:
            if getattr(skill, "is_folder", False):
                files = [
                    (f"{skill.name}/{c.relative_to(skill.root).as_posix()}", c)
                    for c in sorted(skill.root.rglob("*"), key=lambda p: p.relative_to(skill.root).as_posix())
                    if c.is_file()
                ]
            else:
                files = [(skill.name, skill.path)]
            for key, fpath in files:
                self.assertIn(key, records)
                self.assertEqual(content_hash(fpath), records[key]["hash"])
                self.assertEqual(records[key].get("verdict"), "PASS")


if __name__ == "__main__":
    unittest.main()
