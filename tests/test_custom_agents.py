"""Offline tests for custom ~/.local/share/ask/agents/<name>/ agent & state overrides."""
import json
import tempfile
import unittest
from pathlib import Path

from assets.agent import Agent


REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"


class _CtxWithData:
    def __init__(self, data_dir: Path):
        self.base_dir = REPO_ASSETS
        self.data_dir = data_dir
        self.config = {"model": "test-model"}
        self.active_routine = None


class _CtxWithoutData:
    def __init__(self):
        self.base_dir = REPO_ASSETS
        self.config = {"model": "test-model"}
        self.active_routine = None


class CustomAgentOverrideTests(unittest.TestCase):
    def test_custom_overrides_builtin_and_partial_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            custom_dev = data_dir / "agents" / "dev"
            custom_dev.mkdir(parents=True)
            # Override only agent.json, keep built-in dev states.json
            (custom_dev / "agent.json").write_text(json.dumps({
                "name": "dev",
                "description": "Custom Dev",
                "states": ["initialization", "cleanup"],
                "tools": ["run", "set_state"],
                "ttl_override": {"reasoning": 9},
                "extensions": {"ttl": {"tools": ["run"]}},
            }))
            a = Agent(_CtxWithData(data_dir), "dev")
            self.assertEqual(a.profile["description"], "Custom Dev")
            self.assertEqual(a.ttl_override("reasoning"), 9)
            self.assertIn("initialization", a.states)
            self.assertIn("cleanup", a.states)

            # Override only states.json for ask, keep built-in ask.json
            custom_ask = data_dir / "agents" / "ask"
            custom_ask.mkdir(parents=True)
            (custom_ask / "states.json").write_text(json.dumps({
                "idle": {"allowed_tools": ["set_state"], "ttl_override": {"tool_result": 4}},
            }))
            b = Agent(_CtxWithData(data_dir), "ask")
            self.assertEqual(b.profile["name"], "ask")
            self.assertEqual(list(b.states.keys()), ["idle"])

    def test_brand_new_custom_agent_with_and_without_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            solo_dir = data_dir / "agents" / "solo"
            solo_dir.mkdir(parents=True)
            (solo_dir / "agent.json").write_text(json.dumps({
                "name": "solo",
                "description": "No states file",
                "states": [],
                "tools": ["set_state"],
            }))
            solo = Agent(_CtxWithData(data_dir), "solo")
            self.assertEqual(solo.name, "solo")
            self.assertEqual(solo.states, {})

            # Unknown agent falls back to custom ask if customized
            custom_ask = data_dir / "agents" / "ask"
            custom_ask.mkdir(parents=True)
            (custom_ask / "agent.json").write_text(json.dumps({
                "name": "ask",
                "description": "Custom Ask Fallback",
                "states": ["idle"],
                "tools": ["set_state"],
            }))
            fb = Agent(_CtxWithData(data_dir), "nonexistent")
            self.assertEqual(fb.name, "ask")
            self.assertEqual(fb.profile["description"], "Custom Ask Fallback")

    def test_custom_named_json_fallback_in_agent_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            custom_dev = data_dir / "agents" / "dev"
            custom_dev.mkdir(parents=True)
            # Named dev.json instead of agent.json still overrides built-in dev.json
            (custom_dev / "dev.json").write_text(json.dumps({
                "name": "dev",
                "description": "Named Dev Override",
                "states": ["initialization", "cleanup"],
                "tools": ["set_state", "create_state"],
                "ttl_override": {"set_state": 3, "create_state": 3},
            }))
            a = Agent(_CtxWithData(data_dir), "dev")
            self.assertEqual(a.profile["description"], "Named Dev Override")
            self.assertEqual(a.ttl_override("set_state"), 3)
            self.assertEqual(a.ttl_override("create_state"), 3)

    def test_missing_data_dir_remains_hermetic(self):
        a = Agent(_CtxWithoutData(), "dev")
        self.assertEqual(a.ttl_override("reasoning"), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
