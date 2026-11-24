"""Append-only audit ledger for agent sessions.

Records every state transition, tool call, evaluation, and message mutation
to a non-destructive .jsonl log.
"""
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

class EventJournal:
    def __init__(self, journal_path: Path):
        self.path = Path(journal_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, event_type: str, data: Dict[str, Any]):
        """Append an event to the journal with timestamp."""
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event_type,
            **data
        }
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
