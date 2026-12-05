"""Reasoning-level metadata: model-profile defaults/descriptions, agent overlay,
subtractive level filters, and turn-time resolution (substitution, none-gating)."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from assets.core.models import ModelResolver
from assets.core.validation import canonical_reasoning_levels, nearest_reasoning_level
from assets.tools.create_state import create_state_handler


REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"


class _ReasoningEnv(unittest.TestCase):
    """Isolated env: repo assets, empty HOME, no custom model dir."""

    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        self._orig_custom_models = os.environ.get("ASK_CUSTOM_MODELS_DIR")
        self._orig_home = os.environ.get("HOME")
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        os.environ["HOME"] = str(self._tmp.name)
        os.environ.pop("ASK_CUSTOM_MODELS_DIR", None)

    def tearDown(self):
        self._tmp.cleanup()
        for key, val in (("ASK_ASSETS_DIR", self._orig_assets),
                         ("ASK_CUSTOM_MODELS_DIR", self._orig_custom_models),
                         ("HOME", self._orig_home)):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


class CanonicalLevelsTests(_ReasoningEnv):
    def test_dedupes_orders_canonical_preserves_unknowns(self):
        self.assertEqual(
            canonical_reasoning_levels(["high", "none", "none", "low", "x", ""]),
            ["none", "low", "high", "x"],
        )

    def test_non_list_is_empty(self):
        self.assertEqual(canonical_reasoning_levels("nope"), [])
        self.assertEqual(canonical_reasoning_levels(None), [])

    def test_nearest_prefers_higher_on_ties_and_never_none(self):
        self.assertEqual(nearest_reasoning_level("medium", ["none", "high"]), "high")
        self.assertEqual(nearest_reasoning_level("low", ["none", "medium", "high"]), "medium")
        self.assertEqual(nearest_reasoning_level("medium", ["low", "high"]), "high")  # tie -> higher
        self.assertEqual(nearest_reasoning_level("none", ["none", "low"]), "low")     # exclude none
        self.assertIsNone(nearest_reasoning_level("low", ["none"]))                    # no candidates


class ResolveReasoningMetadataTests(_ReasoningEnv):
    def test_plain_profile_matches_legacy_heuristic(self):
        r = ModelResolver.resolve_reasoning_metadata("qwen3")
        self.assertEqual(r["levels"], ["none", "low", "medium", "high"])
        self.assertEqual(r["default"], "none")  # heuristic: none offered
        self.assertEqual(r["descriptions"], {})
        self.assertEqual(r["notes"], [])

    def test_no_none_offered_defaults_to_first_level(self):
        r = ModelResolver.resolve_reasoning_metadata("qwen3", {"levels": ["medium", "high"]})
        self.assertEqual(r["levels"], ["medium", "high"])
        self.assertEqual(r["default"], "medium")

    def test_agent_default_override_wins(self):
        r = ModelResolver.resolve_reasoning_metadata("qwen3", {"default": "medium"})
        self.assertEqual(r["default"], "medium")

    def test_agent_default_unoffered_substitutes_never_none(self):
        # ternary-bonsai offers none/medium/high; 'low' is not offered.
        r = ModelResolver.resolve_reasoning_metadata("ternary-bonsai", {"default": "low"})
        self.assertEqual(r["default"], "medium")
        self.assertTrue(any("substituted" in n for n in r["notes"]), r["notes"])

    def test_subtractive_levels_filter(self):
        r = ModelResolver.resolve_reasoning_metadata("qwen3", {"levels": ["medium", "high"]})
        self.assertEqual(r["levels"], ["medium", "high"])

    def test_agent_level_unoffered_by_model_is_dropped_with_note(self):
        # ternary-bonsai offers none/medium/high; agent asks none/low/high.
        r = ModelResolver.resolve_reasoning_metadata("ternary-bonsai", {"levels": ["none", "low", "high"]})
        self.assertEqual(r["levels"], ["none", "high"])
        self.assertTrue(any("dropped" in n for n in r["notes"]), r["notes"])

    def test_empty_intersection_falls_back_to_model_levels(self):
        # ternary-bonsai offers none/medium/high; agent asks only 'low'.
        r = ModelResolver.resolve_reasoning_metadata("ternary-bonsai", {"levels": ["low"]})
        self.assertEqual(r["levels"], ["none", "medium", "high"])
        self.assertTrue(any("do not match" in n for n in r["notes"]), r["notes"])

    def test_descriptions_overlay_and_invalid_key_dropped(self):
        r = ModelResolver.resolve_reasoning_metadata(
            "qwen3",
            {"descriptions": {"high": "Deep analysis only.", "bogus": "ignored", "": "ignored"}},
        )
        self.assertEqual(r["descriptions"], {"high": "Deep analysis only."})
        self.assertTrue(any("invalid" in n for n in r["notes"]), r["notes"])

    def test_description_for_unoffered_level_is_ignored(self):
        # agent filter removes 'low', so a 'low' description no longer applies.
        r = ModelResolver.resolve_reasoning_metadata(
            "qwen3",
            {"levels": ["medium", "high"], "descriptions": {"low": "shallow"}},
        )
        self.assertNotIn("low", r["descriptions"])
        # Behavior contract: dropped + noted; exact wording varies by which overlay
        # declared the unoffered key (agent overlay filters eagerly, model overlay
        # filters at the final levels pass).
        self.assertTrue(
            any(("not offered" in n) or ("ignored" in n) for n in r["notes"]),
            r["notes"],
        )


class ResolveStateReasoningTests(_ReasoningEnv):
    def test_omitted_intent_uses_resolved_default(self):
        lvl, notes = ModelResolver.resolve_state_reasoning("qwen3", None, {})
        self.assertEqual(lvl, "none")
        self.assertEqual(notes, [])

    def test_supported_intent_passes_through(self):
        lvl, _ = ModelResolver.resolve_state_reasoning("qwen3", "high", {})
        self.assertEqual(lvl, "high")

    def test_unsupported_intent_substitutes_nearest_non_none(self):
        # ternary-bonsai has no 'low'; nearest non-none is 'medium'.
        lvl, notes = ModelResolver.resolve_state_reasoning("ternary-bonsai", "low", {}, state_name="planning")
        self.assertEqual(lvl, "medium")
        self.assertTrue(any("substituted" in n for n in notes), notes)

    def test_none_gate_closed_never_disables(self):
        # agent filter removes 'none'; an explicit 'none' request must not disable.
        lvl, notes = ModelResolver.resolve_state_reasoning(
            "qwen3", "none", {"levels": ["medium", "high"]}, state_name="x"
        )
        self.assertEqual(lvl, "medium")
        self.assertNotEqual(lvl, "none")
        self.assertTrue(any("substituted" in n for n in notes), notes)

    def test_agent_default_used_when_intent_omitted(self):
        lvl, _ = ModelResolver.resolve_state_reasoning("qwen3", None, {"default": "high"})
        self.assertEqual(lvl, "high")

    def test_empty_string_intent_treated_as_omitted(self):
        lvl, _ = ModelResolver.resolve_state_reasoning("qwen3", "   ", {})
        self.assertEqual(lvl, "none")


class CreateStateHandlerReasoningTests(_ReasoningEnv):
    def test_omitted_reasoning_is_not_baked_in(self):
        class _Agent:
            states = {"s": {}}
            dynamic_states = {}
            profile = {"tools": ["run", "set_state", "create_state"]}
            _turn_count = 0

        agent = _Agent()
        res = asyncio.run(create_state_handler(None, agent, {
            "name": "worker",
            "allowed_tools": ["run", "set_state"],
            "description": "d",
            "system_prompt": "p",
        }))
        self.assertIn("SUCCESS", res)
        self.assertNotIn("reasoning", agent.dynamic_states["worker"])
        self.assertIn("Reasoning: (default)", res)

    def test_explicit_reasoning_is_stored_verbatim(self):
        class _Agent:
            states = {"s": {}}
            dynamic_states = {}
            profile = {"tools": ["run", "set_state", "create_state"]}
            _turn_count = 0

        agent = _Agent()
        res = asyncio.run(create_state_handler(None, agent, {
            "name": "worker",
            "allowed_tools": ["run", "set_state"],
            "description": "d",
            "system_prompt": "p",
            "reasoning": "  medium  ",
        }))
        self.assertIn("SUCCESS", res)
        self.assertEqual(agent.dynamic_states["worker"]["reasoning"], "medium")
        self.assertIn("Reasoning: medium", res)


if __name__ == "__main__":
    unittest.main(verbosity=2)
