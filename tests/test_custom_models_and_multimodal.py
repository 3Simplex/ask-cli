"""Offline tests for custom model profiles, unclosed reasoning->tool_call splitting, and multimodal support."""
import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from rich.console import Console

import ask
from assets.agent import Agent, scrub_hallucinated_ids
from assets.context import AskContext
from assets.core.blocks import ContentBlock, tick_turn_blocks
from assets.core.eval_runner import dispatch_evaluator
from assets.core.models import ModelResolver
from assets.core.registry import EVAL_REGISTRY


REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeResponse:
    def __init__(self, payload, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeTtyStdin:
    def isatty(self):
        return True


class CustomModelsAndUnclosedReasoningTests(unittest.TestCase):
    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        self._orig_custom_models = os.environ.get("ASK_CUSTOM_MODELS_DIR")
        self._orig_home = os.environ.get("HOME")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self._tmp.name)
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        os.environ["HOME"] = str(self.tmp_home)
        os.environ.pop("ASK_CUSTOM_MODELS_DIR", None)

    def tearDown(self):
        if self._orig_assets is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)
        if self._orig_custom_models is not None:
            os.environ["ASK_CUSTOM_MODELS_DIR"] = self._orig_custom_models
        else:
            os.environ.pop("ASK_CUSTOM_MODELS_DIR", None)
        if self._orig_home is not None:
            os.environ["HOME"] = self._orig_home
        else:
            os.environ.pop("HOME", None)
        self._tmp.cleanup()

    def test_custom_models_dir_and_config_override_shadow_builtin(self):
        custom_dir = self.tmp_home / "my_custom_models"
        custom_dir.mkdir(parents=True)
        (custom_dir / "qwen.json").write_text(json.dumps({
            "name": "qwen",
            "match": ["*qwen3*"],
            "supports_thinking": True,
            "options": {"reasoning": ["none", "high"]},
            "multimodal": {"image": "on", "video": "off"},
            "sampling": {"none": {"temperature": 0.1, "top_p": 0.5}},
        }))

        data_dir = self.tmp_home / ".local" / "share" / "ask"
        data_dir.mkdir(parents=True)
        (data_dir / "config.json").write_text(json.dumps({
            "providers": {},
            "custom_models_dir": str(custom_dir),
        }))

        prof = ModelResolver.get_profile("oakmindai_Qwen3.8-Flash-Next")
        self.assertEqual(prof["multimodal"]["image"], "on")
        self.assertEqual(prof["multimodal"]["video"], "off")
        spec = ModelResolver.resolve("oakmindai_Qwen3.8-Flash-Next", reasoning_intent="none")
        self.assertEqual(spec.temperature, 0.1)
        self.assertEqual(spec.multimodal["image"], "on")

    def test_unclosed_reasoning_ending_in_tool_call_closes_and_executes(self):
        data_dir = self.tmp_home / ".local" / "share" / "ask"
        (data_dir / "threads").mkdir(parents=True, exist_ok=True)
        (data_dir / "config.json").write_text(json.dumps({
            "providers": {},
            "active_provider": "",
            "api_base": "http://localhost:1/v1",
            "api_key": "",
            "model": "qwen3-test",
        }))
        responses = [
            _FakeResponse({"choices": [{"message": {
                "role": "assistant",
                "content": "",
                "reasoning_content": (
                    "Planning next step.\n\n"
                    "<tool_call>\n<function=set_state>\n<parameter=state>\nidle\n</parameter>\n</function>\n</tool_call>"
                ),
            }}]}),
            _FakeResponse({"choices": [{"message": {
                "role": "assistant",
                "content": "State is now idle.",
            }}]}),
        ]
        orig_get, orig_post = requests.get, requests.post
        try:
            requests.get = lambda url, **kwargs: _FakeResponse({"data": []})
            requests.post = lambda url, **kwargs: responses.pop(0)
            quiet = Console(file=io.StringIO(), force_terminal=False)
            with (
                patch.object(sys, "argv", ["ask.py", "-i", "-a", "ask", "go"]),
                patch.object(sys, "stdin", _FakeTtyStdin()),
                patch.object(ask, "console", quiet),
            ):
                asyncio.run(ask.main())

            thread_file = max((data_dir / "threads").glob("*.json"))
            saved = json.loads(thread_file.read_text())
            self.assertEqual(saved["state"], "idle")
            first_ast = next(m for m in saved["messages"] if m["role"] == "assistant")
            r_block = next(b for b in first_ast["blocks"] if b["type"] == "reasoning")
            self.assertTrue(r_block["content"].endswith("</think>"))
            self.assertNotIn("<tool_call>", r_block["content"])
            self.assertEqual(first_ast["tool_calls"][0]["function"]["name"], "set_state")
        finally:
            requests.get, requests.post = orig_get, orig_post


class MultimodalSupportTests(unittest.TestCase):
    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        self._orig_custom_models = os.environ.get("ASK_CUSTOM_MODELS_DIR")
        self._orig_home = os.environ.get("HOME")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self._tmp.name)
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        os.environ["HOME"] = str(self.tmp_home)
        os.environ.pop("ASK_CUSTOM_MODELS_DIR", None)

        data_dir = self.tmp_home / ".local" / "share" / "ask"
        (data_dir / "threads").mkdir(parents=True, exist_ok=True)
        (data_dir / "config.json").write_text(json.dumps({
            "providers": {},
            "active_provider": "",
            "api_base": "http://localhost:1/v1",
            "api_key": "",
            "model": "qwen3-test",
        }))
        self.img_path = self.tmp_home / "sample.png"
        self.img_path.write_bytes(_TINY_PNG)

    def tearDown(self):
        if self._orig_assets is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)
        if self._orig_custom_models is not None:
            os.environ["ASK_CUSTOM_MODELS_DIR"] = self._orig_custom_models
        else:
            os.environ.pop("ASK_CUSTOM_MODELS_DIR", None)
        if self._orig_home is not None:
            os.environ["HOME"] = self._orig_home
        else:
            os.environ.pop("HOME", None)
        self._tmp.cleanup()

    def test_multimodal_toggles_on_off_and_auto_session_prompt(self):
        ctx = AskContext()
        # deepseek-r1 has image: off
        ok_off, msg_off = asyncio.run(ctx.check_media_permission("image", "x.png", model_name="deepseek-r1"))
        self.assertFalse(ok_off)
        self.assertIn("disabled ('off')", msg_off)

        # qwen3-test has image: auto -> prompts once per session
        prompts = []

        async def _fake_prompt(text):
            prompts.append(text)
            return "y"

        ctx.async_prompt_user = _fake_prompt
        ok1, _ = asyncio.run(ctx.check_media_permission("image", "a.png", model_name="qwen3-test"))
        ok2, _ = asyncio.run(ctx.check_media_permission("image", "b.png", model_name="qwen3-test"))
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(len(prompts), 1)

    def test_cli_media_flag_and_harness_safety(self):
        captured = []
        orig_get, orig_post = requests.get, requests.post
        try:
            requests.get = lambda url, **kwargs: _FakeResponse({"data": []})

            def _post(url, **kwargs):
                captured.append(kwargs["json"])
                return _FakeResponse({"choices": [{"message": {"role": "assistant", "content": "A 1x1 PNG."}}]})

            requests.post = _post
            quiet = Console(file=io.StringIO(), force_terminal=False)
            with (
                patch.object(sys, "argv", ["ask.py", "-a", "ask", "-m", str(self.img_path), "Inspect"]),
                patch.object(sys, "stdin", _FakeTtyStdin()),
                patch.object(ask, "console", quiet),
                patch.object(AskContext, "async_prompt_user", return_value="y"),
            ):
                asyncio.run(ask.main())

            self.assertEqual(len(captured), 1)
            user_msg = next(m for m in captured[0]["messages"] if m["role"] == "user")
            self.assertIsInstance(user_msg["content"], list)
            self.assertEqual(user_msg["content"][0], {"type": "text", "text": "Inspect"})
            self.assertEqual(user_msg["content"][1]["type"], "image_url")
            self.assertTrue(user_msg["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))
        finally:
            requests.get, requests.post = orig_get, orig_post

        # Verify scrub_hallucinated_ids, _inject_ids_inline, and measure_tokens handle multimodal lists safely
        live = {"usr_111111"}
        mm_content = [
            {"type": "text", "text": "See [usr_dead00] and [usr_111111]"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + ("A" * 50000)}},
        ]
        scrubbed = scrub_hallucinated_ids(mm_content, live)
        self.assertEqual(scrubbed[0]["text"], "See and [usr_111111]")
        self.assertEqual(scrubbed[1], mm_content[1])

        ctx = AskContext()
        tokens = asyncio.run(ctx.measure_tokens([{"id": "usr_111111", "role": "user", "content": mm_content}]))
        self.assertLess(tokens, 1000)

        # Read tool on image produces multimodal tool_result and expires cleanly via TTL
        agent = Agent(ctx, "ask")
        agent.state_name = "action"
        agent.profile["ttl_override"] = {"read": 1}
        ctx.media_permissions["image"] = True
        tc = {"id": "call_img", "function": {"name": "read", "arguments": json.dumps({"target": str(self.img_path)})}}
        tool_msg = asyncio.run(ask._run_tool(tc, ctx, agent, []))
        self.assertIsInstance(tool_msg["content"], list)
        self.assertEqual(tool_msg["blocks"][0]["ttl"], 1)
        history = [
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_img", "function": {"name": "read"}}]},
            tool_msg,
        ]
        p1 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertIsInstance(p1["messages"][1]["content"], list)
        tick_turn_blocks(history, "action")
        p2 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p2["messages"][1]["content"], "[Output expired]")


if __name__ == "__main__":
    unittest.main(verbosity=2)
