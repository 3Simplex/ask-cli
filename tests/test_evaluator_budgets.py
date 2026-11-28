"""Offline tests for per-reasoning budgets, soft timers, webhook alerts, and profile retry."""
import asyncio
import importlib
import io
import json
import os
import pkgutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from rich.console import Console

import ask
from assets.apis.gemini import GeminiDriver
from assets.apis.openai_compatible import OpenAiCompatibleDriver
from assets.apis.routers.llama_cpp import LlamaCppDriver
from assets.context import AskContext
from assets.core.eval_runner import dispatch_evaluator
from assets.core.models import GenerationSpec, ModelResolver


REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"


def _load_evaluators():
    eval_dir = REPO_ASSETS / "evaluators"
    for _, module_name, _ in pkgutil.iter_modules([str(eval_dir)]):
        importlib.import_module(f"assets.evaluators.{module_name}")


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _InteractiveFakeCtx:
    def __init__(self, model, custom_models_dir, answers=None, webhook_url=""):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.data_dir = tmp
        self.audit_dir = tmp
        self.custom_models_dir = custom_models_dir
        self.ui_lock = asyncio.Lock()
        self.driver = None
        self.config = {
            "model": model,
            "api_base": "http://localhost:1/v1",
            "api_key": "",
            "timeout": 600000,
            "webhook_url": webhook_url,
            "evaluators": {},
        }
        self._answers = list(answers or [])

    async def async_prompt_user(self, prompt_text: str) -> str:
        return self._answers.pop(0) if self._answers else ""

    def cleanup(self):
        self._tmp.cleanup()


class EvaluatorBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _load_evaluators()

    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        self._orig_custom = os.environ.get("ASK_CUSTOM_MODELS_DIR")
        self._orig_post = requests.post
        self._tmp = tempfile.TemporaryDirectory()
        self.custom_dir = Path(self._tmp.name) / "models"
        self.custom_dir.mkdir(parents=True, exist_ok=True)
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        os.environ["ASK_CUSTOM_MODELS_DIR"] = str(self.custom_dir)
        self._ctxs = []

    def tearDown(self):
        requests.post = self._orig_post
        for ctx in self._ctxs:
            ctx.cleanup()
        self._tmp.cleanup()
        if self._orig_assets is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)
        if self._orig_custom is not None:
            os.environ["ASK_CUSTOM_MODELS_DIR"] = self._orig_custom
        else:
            os.environ.pop("ASK_CUSTOM_MODELS_DIR", None)

    def test_effort_map_budgets_and_null_omits_wire_max_tokens(self):
        spec_qwen = ModelResolver.resolve("qwen3-test", reasoning_intent="high", remaining_tokens=None)
        self.assertEqual(spec_qwen.max_tokens, 32768)
        self.assertEqual(spec_qwen.soft_timeout, 300.0)
        self.assertEqual(spec_qwen.reasoning_effort, "xhigh")

        spec_def = ModelResolver.resolve("unknown-model", reasoning_intent="medium", remaining_tokens=None)
        self.assertEqual(spec_def.max_tokens, 4096)
        self.assertEqual(spec_def.soft_timeout, 30.0)

        # Null budget omits max_tokens on base/router drivers and safely clamps on Gemini/OpenAI
        unbounded = GenerationSpec(max_tokens=None)
        router_drv = LlamaCppDriver("llama-cpp", {})
        self.assertNotIn("max_tokens", router_drv.format_completion_payload([], unbounded))

        gem_drv = GeminiDriver("gemini", {"max_output_tokens": 8192})
        self.assertEqual(gem_drv.format_completion_payload([], unbounded)["max_tokens"], 8192)

        oai_drv = OpenAiCompatibleDriver("openai-compatible", {})
        self.assertNotIn("max_tokens", oai_drv.format_completion_payload([], unbounded))

    def test_specificity_and_budget_hit_creates_then_updates_custom_profile(self):
        # Seed a broad custom qwen profile to verify an exact per-model profile wins
        (self.custom_dir / "qwen.json").write_text(json.dumps({
            "name": "qwen",
            "match": ["*qwen3*"],
            "supports_thinking": True,
            "options": {"reasoning": ["none", "low", "medium", "high"]},
            "effort_map": {"medium": {"effort": "medium", "max_tokens": 2048, "timeout": 120}},
        }))

        seen_max = []
        responses = [
            _FakeResponse({"choices": [{"finish_reason": "length", "message": {"content": "", "reasoning_content": "Thinking truncated..."}}]}),
            _FakeResponse({"choices": [{"finish_reason": "length", "message": {"content": "", "reasoning_content": "Still truncated..."}}]}),
            _FakeResponse({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"passed": True, "reasoning": "ok"})}}]}),
        ]

        def _fake_post(url, json=None, **kwargs):
            seen_max.append(json.get("max_tokens"))
            return responses.pop(0)

        requests.post = _fake_post
        # 1st hit: built-in fallback or custom match -> user enters 16384; 2nd hit -> user enters "none"
        model_id = "oakmindai_Qwen3.8-Flash-Next-NVFP4-FTW"
        ctx = _InteractiveFakeCtx(model_id, self.custom_dir, answers=["16384", "none"])
        self._ctxs.append(ctx)

        res = asyncio.run(dispatch_evaluator(ctx, "security_watcher", {"command": "ls"}))
        self.assertTrue(res.passed)
        self.assertEqual(seen_max, [2048, 16384, None])

        # Verify custom profile exists and was updated with null for medium
        saved_prof = ModelResolver.get_profile(model_id, custom_models_dir=self.custom_dir)
        self.assertIsNone(saved_prof["effort_map"]["medium"]["max_tokens"])

        # Verify cloning a built-in profile creates a model-specific custom file without clobbering default.json
        custom_path = ModelResolver.save_budget_override(
            "brand-new-model", "none", 12345, custom_models_dir=self.custom_dir
        )
        self.assertEqual(custom_path.name, "brand-new-model.json")
        brand_prof, _, is_custom = ModelResolver.get_profile_with_source("brand-new-model", custom_models_dir=self.custom_dir)
        self.assertTrue(is_custom)
        self.assertEqual(brand_prof["match"], ["brand-new-model"])
        self.assertEqual(brand_prof["effort_map"]["none"]["max_tokens"], 12345)

    def test_soft_timer_fires_webhook_without_aborting_slow_call(self):
        (self.custom_dir / "slow-model.json").write_text(json.dumps({
            "name": "slow-model",
            "match": ["slow-model"],
            "supports_thinking": True,
            "options": {"reasoning": ["none", "medium"]},
            "effort_map": {
                "medium": {"effort": "medium", "max_tokens": 8192, "timeout": 0.05},
            },
        }))

        webhook_calls = []

        def _fake_post(url, json=None, **kwargs):
            if "discord.test" in url:
                webhook_calls.append(json)
                return _FakeResponse({})
            time.sleep(0.15)
            return _FakeResponse({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": "<think>internal note</think>{\"passed\": true, \"reasoning\": \"safe\"}"},
                }]
            })

        requests.post = _fake_post
        ctx = _InteractiveFakeCtx(
            "slow-model",
            self.custom_dir,
            webhook_url="https://discord.test/webhook",
        )
        self._ctxs.append(ctx)

        res = asyncio.run(dispatch_evaluator(ctx, "security_watcher", {"command": "echo hi"}))
        self.assertTrue(res.passed, res.reasoning)
        self.assertEqual(len(webhook_calls), 1)
        self.assertIn("exceeded soft timer", webhook_calls[0]["content"])

    def test_agent_turn_hits_soft_timer_and_retries_budget_on_length(self):
        with tempfile.TemporaryDirectory() as tmp_home_str:
            tmp_home = Path(tmp_home_str)
            data_dir = tmp_home / ".local" / "share" / "ask"
            (data_dir / "threads").mkdir(parents=True, exist_ok=True)
            (data_dir / "config.json").write_text(json.dumps({
                "providers": {},
                "active_provider": "",
                "api_base": "http://localhost:1/v1",
                "api_key": "",
                "model": "agent-budget-model",
                "custom_models_dir": str(self.custom_dir),
                "webhook_url": "https://discord.test/agent-hook",
            }))
            (self.custom_dir / "agent-budget-model.json").write_text(json.dumps({
                "name": "agent-budget-model",
                "match": ["agent-budget-model"],
                "supports_thinking": True,
                "options": {"reasoning": ["none", "low", "medium", "high"]},
                "effort_map": {
                    "none": {"effort": "none", "max_tokens": 400, "timeout": 0.05},
                },
            }))

            seen_max = []
            webhook_calls = []

            def _fake_post(url, json=None, **kwargs):
                if "discord.test" in url:
                    webhook_calls.append(json)
                    return _FakeResponse({})
                seen_max.append(json.get("max_tokens"))
                if len(seen_max) == 1:
                    time.sleep(0.12)
                    return _FakeResponse({"choices": [{"finish_reason": "length", "message": {"role": "assistant", "content": "", "reasoning_content": "Cut off"}}]})
                return _FakeResponse({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Done after bump."}}]})

            orig_home = os.environ.get("HOME")
            orig_get = requests.get
            try:
                os.environ["HOME"] = str(tmp_home)
                requests.get = lambda url, **kwargs: _FakeResponse({"data": []})
                requests.post = _fake_post
                quiet = Console(file=io.StringIO(), force_terminal=False)
                fake_tty = type("_Tty", (), {"isatty": lambda self: True})()
                with (
                    patch.object(sys, "argv", ["ask.py", "-a", "dev", "hello"]),
                    patch.object(sys, "stdin", fake_tty),
                    patch.object(ask, "console", quiet),
                    patch.object(AskContext, "async_prompt_user", return_value="4096"),
                ):
                    asyncio.run(ask.main())
            finally:
                requests.get = orig_get
                if orig_home is not None:
                    os.environ["HOME"] = orig_home
                else:
                    os.environ.pop("HOME", None)

            self.assertEqual(seen_max, [400, 4096])
            self.assertEqual(len(webhook_calls), 1)
            self.assertIn("agent:dev", webhook_calls[0]["content"])
            saved = json.loads((self.custom_dir / "agent-budget-model.json").read_text())
            self.assertEqual(saved["effort_map"]["none"]["max_tokens"], 4096)


if __name__ == "__main__":
    unittest.main(verbosity=2)
