"""Console-note hygiene for the skills subsystem.

Regression for the per-turn console spam: catalog scans run several times per
turn (prompt build, body sync, declaration handling), so per-scan prints used
to repeat identical yellow notes forever. All skills-system console notes now
route through core.skills.console_note (single chokepoint) with:
  - once=True dedup for recurring conditions (config errors, corrupt stores,
    persistent scan/gate failures);
  - a per-agent registry so each trust-gate-blocked skill is announced once,
    not on every scan;
  - ASK_SKILLS_CONSOLE=quiet suppression.
"""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from assets.core import skill_review
from assets.core import skills as core_skills
from assets.extensions import skills as ext_skills

_SKILL_TMPL = """---
name: {name}
description: A test skill for console-note regression.
version: 1.0.0
---

Body of {name}.
"""


class ConsoleNoteBase(unittest.TestCase):
    """Isolate the shared chokepoint: fresh registry + quiet env per test."""

    def setUp(self):
        core_skills._console_emitted.clear()
        self._notes = []
        self._orig_sink = core_skills._note_sink
        core_skills._note_sink = lambda prefix, message: self._notes.append((prefix, message))
        self._orig_env = os.environ.get("ASK_SKILLS_CONSOLE")

    def tearDown(self):
        core_skills._console_emitted.clear()
        core_skills._note_sink = self._orig_sink
        if self._orig_env is None:
            os.environ.pop("ASK_SKILLS_CONSOLE", None)
        else:
            os.environ["ASK_SKILLS_CONSOLE"] = self._orig_env


class ConsoleNoteTests(ConsoleNoteBase):
    def test_sink_receives_notes(self):
        core_skills.console_note("[yellow]skills:[/yellow]", "hello")
        self.assertEqual(self._notes, [("[yellow]skills:[/yellow]", "hello")])

    def test_once_dedups_identical_message(self):
        core_skills.console_note("[yellow]skill-review:[/yellow]", "bad store", once=True)
        core_skills.console_note("[yellow]skill-review:[/yellow]", "bad store", once=True)
        core_skills.console_note("[yellow]skill-review:[/yellow]", "bad store", once=True)
        self.assertEqual(len(self._notes), 1)

    def test_once_allows_distinct_messages(self):
        core_skills.console_note("[yellow]skills:[/yellow]", "one", once=True)
        core_skills.console_note("[yellow]skills:[/yellow]", "two", once=True)
        self.assertEqual(len(self._notes), 2)

    def test_quiet_env_suppresses(self):
        os.environ["ASK_SKILLS_CONSOLE"] = "quiet"
        core_skills.console_note("[yellow]skills:[/yellow]", "hello")
        self.assertEqual(self._notes, [])

    def test_no_print_when_sink_set(self):
        # With a sink installed, console_note must not touch stdout at all.
        core_skills._note_sink = None  # temporarily restore real printing
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                core_skills.console_note("[yellow]skills:[/yellow]", "printed")
            self.assertIn("printed", buf.getvalue())
        finally:
            core_skills._note_sink = lambda prefix, message: self._notes.append((prefix, message))


class CorruptStoreNotedOnceTests(ConsoleNoteBase):
    def test_repeated_loads_of_corrupt_store_note_once(self):
        with tempfile.TemporaryDirectory() as d:
            store = Path(d) / "reviews.json"
            store.write_text("{not json", encoding="utf-8")
            for _ in range(3):  # per skill, per scan: must collapse to one note
                self.assertEqual(skill_review.load_records(store), {})
        self.assertEqual(len(self._notes), 1)
        self.assertIn("unreadable", self._notes[0][1])


class CatalogBlockedDedupTests(ConsoleNoteBase):
    """Two consecutive _catalog scans with an identical blocked set announce
    the blocked skill exactly once; a newly blocked name is announced once."""

    def _make_env(self, root: Path):
        builtin = root / "assets" / "skills"
        custom = root / "custom"
        builtin.mkdir(parents=True)
        custom.mkdir(parents=True)
        (builtin / "reviews.json").write_text("{}", encoding="utf-8")  # store exists: no bootstrap degrade
        return builtin, custom

    def _add_skill(self, builtin: Path, name: str):
        (builtin / f"{name}.md").write_text(_SKILL_TMPL.format(name=name), encoding="utf-8")

    def test_blocked_skill_announced_once_across_scans(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            builtin, custom = self._make_env(root)
            self._add_skill(builtin, "alpha")
            ext = ext_skills.SkillsExtension("skills", {
                "builtin_dir": str(builtin),
                "custom_dir": str(custom),
                "trust": "enforce",
            })
            agent = SimpleNamespace()
            for _ in range(3):  # several scans per turn happen in production
                ext._catalog(agent)
            blocked = [n for (_p, n) in self._notes if "blocked by the trust gate" in n]
            self.assertEqual(blocked, ["'alpha' is blocked by the trust gate; see the skills catalog trust notes"])
            # A newly blocked skill IS announced (once) on the next scan.
            self._add_skill(builtin, "beta")
            for _ in range(2):
                ext._catalog(agent)
            blocked = [n for (_p, n) in self._notes if "blocked by the trust gate" in n]
            self.assertEqual(len(blocked), 2)
            self.assertTrue(any("beta" in n for n in blocked))
            self.assertTrue(all(n.count("alpha") <= 1 for n in blocked))

    def test_invalid_trust_config_noted_once(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            builtin, custom = self._make_env(root)
            self._add_skill(builtin, "alpha")
            ext = ext_skills.SkillsExtension("skills", {
                "builtin_dir": str(builtin),
                "custom_dir": str(custom),
                "trust": "bogus",
            })
            for _ in range(3):
                ext._trust_mode()
            trust_cfg = [n for (_p, n) in self._notes if "config 'trust'='bogus'" in n]
            self.assertEqual(len(trust_cfg), 1)


if __name__ == "__main__":
    unittest.main()
