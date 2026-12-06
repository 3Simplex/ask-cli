"""
PRODUCTION SEAM VALIDATION GATE (tests/test_production_seams.py)
================================================================
End-to-end offline integration gates for the core agent harness seams:
  1. The Agent Turn-Loop Seam: Verifies that agent._resolve_context() and
     agent.get_api_payload() execute cleanly across state transitions,
     including dynamic states created with malformed/empty provider arguments.
  2. The Wire Dialect Seam: Verifies that GenerationSpec serializes through
     actual driver instances (OpenAI strict vs Router dialects) without
     AttributeErrors or contract leaks.
  3. The Declarative Profile Seam: Verifies capability resolution against
     real profile files in assets/models/.

Fast and completely OFFLINE (no live servers or network calls).
"""

import asyncio
import os
import unittest
from pathlib import Path

from assets.agent import Agent
from assets.core.models import ModelResolver
from assets.tools.create_state import create_state_handler
from assets.core.registry import TOOL_REGISTRY
from assets.apis.openai_compatible import OpenAiCompatibleDriver
from assets.apis.routers.freetoken import FreeTokenDriver
from assets.apis.routers.llama_cpp import LlamaCppDriver


class _FakeCtx:
    """Minimal runtime harness context providing real asset resolution."""
    def __init__(self, model="oakmindai_Qwen3.8-Flash-Next"):
        self.base_dir = Path(__file__).resolve().parent.parent / "assets"
        self.config = {
            "model": model,
            "api_base": "http://localhost:8000/v1",
            "api_key": "",
            "timeout": 120000,
        }
        self.active_routine = None
        self.current_tokens = 500
        self.max_tokens = 81920
        self.driver = None

    def get_token_budget(self, max_tokens=None):
        return 40000


class ProductionSeamGates(unittest.TestCase):

    def setUp(self):
        # Force working-tree profile directory so checkout tests are immune to store shadowing
        self._orig_assets_dir = os.environ.get("ASK_ASSETS_DIR")
        self._orig_custom_models = os.environ.get("ASK_CUSTOM_MODELS_DIR")
        os.environ["ASK_ASSETS_DIR"] = str(Path(__file__).resolve().parent.parent / "assets")
        os.environ["ASK_CUSTOM_MODELS_DIR"] = ""

    def tearDown(self):
        if self._orig_assets_dir is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets_dir
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)
        if self._orig_custom_models is not None:
            os.environ["ASK_CUSTOM_MODELS_DIR"] = self._orig_custom_models
        else:
            os.environ.pop("ASK_CUSTOM_MODELS_DIR", None)

    # =========================================================================
    # SEAM 1: Turn-Loop & Dynamic Context Seam
    # =========================================================================
    def test_dynamic_state_with_string_context_providers_does_not_crash(self):
        """Regression Gate: Models often emit 'context_providers': '' when told

        a state has no providers. Verifies this edge case does not crash
        _resolve_context() with TypeError: 'str' object is not a mapping.
        """
        ctx = _FakeCtx()
        agent = Agent(ctx, "dev")

        # Simulate the exact LLM argument payload that bricked the session
        args = {
            "name": "scrub_seam_test",
            "allowed_tools": ["set_state", "gc"],
            "description": "context cleanup replacement",
            "context_providers": "",  # String instead of dict
            "reasoning": "high",
            "system_prompt": "Clean stale context."
        }

        # 1. State creation
        create_res = asyncio.run(create_state_handler(ctx, agent, args))
        self.assertIn("SUCCESS", create_res)

        # 2. State transition
        ok, msg = asyncio.run(agent.transition_to("scrub_seam_test"))
        self.assertTrue(ok, f"Transition failed: {msg}")

        # 3. Context resolution (CRITICAL SEAM: must not raise TypeError)
        try:
            fresh_ctx = asyncio.run(agent._resolve_context())
        except TypeError as exc:
            self.fail(f"Production turn-loop broke: agent._resolve_context() crashed on malformed providers: {exc}")

        self.assertIsInstance(fresh_ctx, dict)
        self.assertIn("current_tokens", fresh_ctx)

        # 4. API Payload assembly
        payload = asyncio.run(agent.get_api_payload(
            messages=[
                {"id": "sys", "role": "system", "content": "You are dev."},
                {"id": "usr_1", "role": "user", "content": "Run scrub."}
            ],
            fresh_ctx=fresh_ctx,
            interactive=True
        ))
        self.assertIn("messages", payload)
        self.assertIn("tools", payload)
        self.assertEqual(payload["model"], ctx.config["model"])

    def test_dynamic_state_context_provider_cache_ttl_coercion(self):
        """Regression Gate: string/null/invalid cache_ttl values from LLM-authored

        context_providers must not raise TypeError on warm-cache turns in _resolve_context().
        """
        ctx = _FakeCtx()
        agent = Agent(ctx, "dev")

        # Decorator description specifies int without anchoring on a literal number
        cp_desc = TOOL_REGISTRY["create_state"]["schema"]["function"]["parameters"]["properties"]["context_providers"]["description"]
        self.assertIn("cache_ttl: int value", cp_desc)
        self.assertIn('"cache_ttl": <int>', cp_desc)

        # Non-list allowed_tools degrades to clean error instead of TypeError
        bad_tools_res = asyncio.run(create_state_handler(ctx, agent, {
            "name": "bad_tools_state",
            "allowed_tools": "set_state",
            "description": "invalid tools",
            "reasoning": "none",
            "system_prompt": "Hi",
        }))
        self.assertIn("Error:", bad_tools_res)

        args = {
            "name": "ttl_ctx_seam_test",
            "allowed_tools": ["set_state"],
            "description": "cache ttl normalization",
            "context_providers": {
                "cached_val": {"command": "echo ok", "refresh": "state_change", "cache_ttl": "3600"},
                "null_ttl": {"command": "echo ok2", "refresh": "state_change", "cache_ttl": None},
                "bad_ttl": {"command": "echo ok3", "refresh": "state_change", "cache_ttl": "abc"},
                "bool_ttl": {"command": "echo ok4", "refresh": "state_change", "cache_ttl": True},
                "bad_entry": "not-a-dict",
            },
            "reasoning": "none",
            "system_prompt": "{cached_val}",
        }

        create_res = asyncio.run(create_state_handler(ctx, agent, args))
        self.assertIn("SUCCESS", create_res)

        providers = agent.dynamic_states["ttl_ctx_seam_test"]["context_providers"]
        self.assertEqual(providers["cached_val"]["cache_ttl"], 3600)
        self.assertIs(type(providers["cached_val"]["cache_ttl"]), int)
        self.assertNotIn("cache_ttl", providers["null_ttl"])
        self.assertNotIn("cache_ttl", providers["bad_ttl"])
        self.assertNotIn("cache_ttl", providers["bool_ttl"])
        self.assertNotIn("bad_entry", providers)

        ok, msg = asyncio.run(agent.transition_to("ttl_ctx_seam_test"))
        self.assertTrue(ok, f"Transition failed: {msg}")

        # Turn 1 (cold cache) and Turn 2 (warm cache): must not raise TypeError
        first_ctx = asyncio.run(agent._resolve_context())
        second_ctx = asyncio.run(agent._resolve_context())
        self.assertEqual(first_ctx["cached_val"], "ok")
        self.assertEqual(second_ctx["cached_val"], "ok")

        # Overwriting the dynamic state evicts its cached provider values
        overwrite_res = asyncio.run(create_state_handler(ctx, agent, {
            "name": "ttl_ctx_seam_test",
            "allowed_tools": ["set_state"],
            "description": "cache ttl overwrite",
            "context_providers": {
                "cached_val": {"command": "echo ok_v2", "refresh": "state_change", "cache_ttl": 3600},
            },
            "reasoning": "none",
            "system_prompt": "{cached_val}",
        }))
        self.assertIn("SUCCESS", overwrite_res)
        third_ctx = asyncio.run(agent._resolve_context())
        self.assertEqual(third_ctx["cached_val"], "ok_v2")

        # Also guard pre-existing unnormalized state (e.g., resumed thread JSON)
        agent.dynamic_states["legacy_ttl_state"] = {
            "allowed_tools": ["set_state"],
            "context_providers": {
                "legacy_str": {"command": "echo legacy", "refresh": "state_change", "cache_ttl": "3600"},
                "legacy_neg": {"command": "echo neg", "refresh": "state_change", "cache_ttl": -5},
            },
            "reasoning": "none",
            "system_prompt": "{legacy_str}",
        }
        ok2, msg2 = asyncio.run(agent.transition_to("legacy_ttl_state"))
        self.assertTrue(ok2, f"Transition failed: {msg2}")
        asyncio.run(agent._resolve_context())
        warm_legacy = asyncio.run(agent._resolve_context())
        self.assertEqual(warm_legacy["legacy_str"], "legacy")
        self.assertEqual(warm_legacy["legacy_neg"], "neg")

    # =========================================================================
    # SEAM 2: Wire Dialect & Driver Serialization Seam
    # =========================================================================
    def test_wire_payload_serialization_strict_vs_routers(self):
        """Verifies driver.format_completion_payload() end-to-end.

        Strict OpenAI drivers MUST NOT leak router-specific keys.
        Router drivers MUST forward thinking kwargs and reasoning efforts.
        """
        ctx = _FakeCtx("oakmindai_Qwen3.8-Flash-Next")
        agent = Agent(ctx, "ask")
        fresh_ctx = asyncio.run(agent._resolve_context())

        # Test A: Router Driver (FreeToken defaults to stateless /responses)
        ctx.driver = FreeTokenDriver("freetoken", ctx.config, ctx=ctx)
        payload_ft = asyncio.run(agent.get_api_payload(
            messages=[{"id": "usr_1", "role": "user", "content": "hello"}],
            fresh_ctx=fresh_ctx,
            interactive=False
        ))
        self.assertIn("input", payload_ft)
        self.assertFalse(payload_ft["store"])
        self.assertIn("temperature", payload_ft)
        self.assertIn("max_output_tokens", payload_ft)
        self.assertNotIn("messages", payload_ft)

        # Test A2: FreeToken with explicit wire_api="chat_completions"
        ctx.driver = FreeTokenDriver("freetoken", {**ctx.config, "wire_api": "chat_completions"}, ctx=ctx)
        payload_ft_chat = asyncio.run(agent.get_api_payload(
            messages=[{"id": "usr_1", "role": "user", "content": "hello"}],
            fresh_ctx=fresh_ctx,
            interactive=False
        ))
        self.assertIn("messages", payload_ft_chat)
        self.assertIn("max_tokens", payload_ft_chat)

        # Test B: Strict OpenAI-Compatible Driver
        ctx.driver = OpenAiCompatibleDriver("openai-compatible", ctx.config, ctx=ctx)
        payload_strict = asyncio.run(agent.get_api_payload(
            messages=[{"id": "usr_1", "role": "user", "content": "hello"}],
            fresh_ctx=fresh_ctx,
            interactive=False
        ))
        self.assertNotIn("chat_template_kwargs", payload_strict)
        self.assertNotIn("reasoning_effort", payload_strict)
        self.assertNotIn("reasoning_budget", payload_strict)
        self.assertNotIn("presence_penalty", payload_strict)

        # Test C: Llama.cpp Router Driver
        ctx.driver = LlamaCppDriver("llama-cpp", ctx.config, ctx=ctx)
        payload_llama = asyncio.run(agent.get_api_payload(
            messages=[{"id": "usr_1", "role": "user", "content": "hello"}],
            fresh_ctx=fresh_ctx,
            interactive=False
        ))
        self.assertIn("messages", payload_llama)

    # =========================================================================
    # SEAM 3: Declarative Model Profile Resolution Seam
    # =========================================================================
    def test_declarative_profiles_end_to_end(self):
        """Ensures ModelResolver resolves specs from declarative profiles

        without hardcoded sniffers or crashing on unprofiled models.
        """
        # 1. Qwen thinking intent -> high effort
        spec_qwen = ModelResolver.resolve("oakmindai_Qwen3.8-Flash-Next", reasoning_intent="high")
        self.assertTrue(spec_qwen.supports_thinking)
        self.assertTrue(spec_qwen.thinking_enabled)
        self.assertEqual(spec_qwen.reasoning_effort, "xhigh")
        self.assertTrue(spec_qwen.template_kwargs.get("enable_thinking"))

        # 2. Qwen reflex intent -> presence penalty, thinking disabled
        spec_reflex = ModelResolver.resolve("oakmindai_Qwen3.8-Flash-Next", reasoning_intent="none")
        self.assertFalse(spec_reflex.thinking_enabled)
        self.assertEqual(spec_reflex.presence_penalty, 1.5)
        self.assertFalse(spec_reflex.template_kwargs.get("enable_thinking"))

        # 3. DeepSeek-R1 profile -> correctly loaded and mapped
        spec_ds = ModelResolver.resolve("deepseek-r1-70b", reasoning_intent="high")
        self.assertTrue(spec_ds.supports_thinking)
        self.assertTrue(spec_ds.thinking_enabled)
        self.assertEqual(spec_ds.reasoning_effort, "xhigh")

        # 4. Unknown model fallback -> default.json, thinking disabled
        spec_unknown = ModelResolver.resolve("unknown-custom-model", reasoning_intent="high")
        self.assertFalse(spec_unknown.supports_thinking)
        self.assertFalse(spec_unknown.thinking_enabled)
        self.assertEqual(spec_unknown.reasoning_effort, "none")


if __name__ == "__main__":
    unittest.main(verbosity=2)
