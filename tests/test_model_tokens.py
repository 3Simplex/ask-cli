"""Offline tests for model-profile per-function tokens and fallback parsers."""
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
from assets.agent import Agent
from assets.core.models import ModelResolver
from assets.extensions.scratch import ScratchExtension


REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"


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


class ModelTokenParsingTests(unittest.TestCase):
    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        self._orig_custom_models = os.environ.get("ASK_CUSTOM_MODELS_DIR")
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        os.environ["ASK_CUSTOM_MODELS_DIR"] = ""

    def tearDown(self):
        if self._orig_assets is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)
        if self._orig_custom_models is not None:
            os.environ["ASK_CUSTOM_MODELS_DIR"] = self._orig_custom_models
        else:
            os.environ.pop("ASK_CUSTOM_MODELS_DIR", None)

    def test_normalize_pair_lists_single_dual_multi_and_open(self):
        self.assertEqual(
            ModelResolver.normalize_token_pairs([["<think>", "</think>"], ["<|t|>", "<|t|>"], ["<|p|>", None]]),
            [("<think>", "</think>"), ("<|t|>", "<|t|>"), ("<|p|>", None)],
        )
        self.assertEqual(ModelResolver.normalize_token_pairs("<|s|>"), [("<|s|>", "<|s|>")])
        self.assertEqual(ModelResolver.normalize_token_pairs(["<|s|>"]), [("<|s|>", "<|s|>")])

    def test_extract_inline_reasoning_and_dual_purpose_scratch(self):
        pairs = [("<think>", "</think>"), ("<|thought|>", "<|thought|>")]
        cleaned, spans = ModelResolver.extract_token_spans(
            "<think>step 1</think>Answer<|thought|>step 2<|thought|>",
            pairs,
        )
        self.assertEqual(cleaned, "Answer")
        self.assertEqual(spans, ["step 1", "step 2"])

        # Custom scratch token via model spec
        agent = Agent.__new__(Agent)
        agent.state_name = "planning"
        agent.ctx = type("_Ctx", (), {"config": {"model": "custom"}})()
        agent._last_spec = ModelResolver.resolve("default")
        agent._last_spec.tokens["scratch"] = [("<|note|>", "<|note|>")]
        ext = ScratchExtension("scratch", {})
        self.assertIn("<|note|>...<|note|>", ext.prompt_instructions(agent, {}, [], interactive=True))
        msg = {"role": "assistant", "content": "<|note|>secret<|note|>Visible"}
        ext.on_assistant_message(msg, agent)
        self.assertEqual(msg["blocks"][0]["type"], "scratch")
        self.assertEqual(msg["blocks"][0]["content"], "secret")
        self.assertEqual(ext.format_display(msg["content"], msg, agent), "Visible")

    def test_parse_tool_calls_json_and_qwen_xml(self):
        pairs = [("<tool_call>", "</tool_call>"), ("<|call|>", "<|/call|>")]
        raw = (
            "Checking file.\n"
            '<tool_call>{"name": "read", "arguments": {"target": "README.md"}}</tool_call>\n'
            "<|call|><function=run>\n<parameter=command>\nuname -sr\n</parameter>\n</function><|/call|>"
        )
        cleaned, calls = ModelResolver.parse_tool_calls(raw, pairs, fmt="auto")
        self.assertEqual(cleaned, "Checking file.")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["function"]["name"], "read")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"target": "README.md"})
        self.assertEqual(calls[1]["function"]["name"], "run")
        self.assertEqual(json.loads(calls[1]["function"]["arguments"]), {"command": "uname -sr"})

        # Malformed tag left intact
        bad_raw = "Literal <tool_call>not valid</tool_call> text"
        bad_clean, bad_calls = ModelResolver.parse_tool_calls(bad_raw, pairs, fmt="auto")
        self.assertEqual(bad_calls, [])
        self.assertEqual(bad_clean, bad_raw)

    def test_ask_main_parses_inline_reasoning_and_fallback_tool_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_home = Path(tmp)
            data_dir = tmp_home / ".local" / "share" / "ask"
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
                    "content": '<think>Need idle state.</think><tool_call>{"name": "set_state", "arguments": {"state": "idle"}}</tool_call>',
                }}]}),
                _FakeResponse({"choices": [{"message": {
                    "role": "assistant",
                    "content": "Now in idle.",
                }}]}),
            ]
            orig_home = os.environ.get("HOME")
            orig_get, orig_post = requests.get, requests.post
            try:
                os.environ["HOME"] = str(tmp_home)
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
                self.assertEqual(first_ast["blocks"][0]["type"], "reasoning")
                self.assertEqual(first_ast["blocks"][0]["content"], "Need idle state.")
                self.assertEqual(first_ast["tool_calls"][0]["function"]["name"], "set_state")
            finally:
                requests.get, requests.post = orig_get, orig_post
                if orig_home is not None:
                    os.environ["HOME"] = orig_home
                else:
                    os.environ.pop("HOME", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
