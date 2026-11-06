import unittest
import asyncio
import tempfile
import json
from pathlib import Path
from assets.core.journal import EventJournal

class EventJournalGate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_journal_append_and_structure(self):
        j_path = self.tmp_dir / "test_session.jsonl"
        journal = EventJournal(j_path)

        journal.record("SESSION_INIT", {"agent": "dev"})
        journal.record("STATE_TRANSITION", {"from": "planning", "to": "action", "turn": 1})
        journal.record("GC_TOMBSTONE", {"ids": ["msg_1"], "count": 1, "turn": 2, "state": "action"})

        lines = [json.loads(line) for line in j_path.read_text().strip().split("\n")]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["event"], "SESSION_INIT")
        self.assertEqual(lines[1]["event"], "STATE_TRANSITION")
        self.assertEqual(lines[1]["turn"], 1)
        self.assertEqual(lines[2]["event"], "GC_TOMBSTONE")
        self.assertEqual(lines[2]["ids"], ["msg_1"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
