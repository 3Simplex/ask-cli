"""Offline tests for /responses wire translation and context_provider snapshot separation."""
import asyncio
import importlib
import io
import json
import os
import pkgutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from rich.console import Console

import ask
from assets.agent import Agent
from assets.apis.gemini import GeminiDriver
from assets.apis.routers.freetoken import FreeTokenDriver
from assets.core.eval_runner import dispatch_evaluator
from assets.core.models import ModelResolver
from assets.core.registry import EVAL_REGISTRY


REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"


def _load_evaluators():
    eval_dir = REPO_ASSETS / "evaluators"
    for _, module_name, _ in pkgutil.iter_modules([str(eval_dir)]):
        importlib.import_module(f"assets.evaluators.{module_name}")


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


class ResponsesAndContextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _load_evaluators()

    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        self._orig_home = os.environ.get("HOME")
        self._orig_custom_models = os.environ.get("ASK_CUSTOM_MODELS_DIR")
        self._orig_get = requests.get
        self._orig_post = requests.post
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self._tmp.name)
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        os.environ["HOME"] = str(self.tmp_home)
        os.environ["ASK_CUSTOM_MODELS_DIR"] = ""

    def tearDown(self):
        requests.get = self._orig_get
        requests.post = self._orig_post
        if self._orig_assets is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)
        if self._orig_home is not None:
            os.environ["HOME"] = self._orig_home
        else:
            os.environ.pop("HOME", None)
        if self._orig_custom_models is not None:
            os.environ["ASK_CUSTOM_MODELS_DIR"] = self._orig_custom_models
        else:
            os.environ.pop("ASK_CUSTOM_MODELS_DIR", None)
        self._tmp.cleanup()

    def test_context_providers_stay_out_of_system_dedup_append_only_and_skip_state_guard(self):
        ctx = type("_Ctx", (), {
            "base_dir": REPO_ASSETS,
            "data_dir": self.tmp_home,
            "audit_dir": self.tmp_home,
            "config": {"model": "qwen3-test", "api_base": "http://localhost:1/v1", "api_key": ""},
            "active_routine": None,
            "current_tokens": 100,
            "max_tokens": 8192,
            "get_token_budget": lambda self: 4000,
        })()
        ctx.driver = FreeTokenDriver("freetoken", ctx.config, ctx=ctx)

        agent = Agent(ctx, "ask")
        agent.state_name = "action"
        history = [
            {"id": "sys", "role": "system", "content": agent.profile["description"], "gc": False},
            {"id": "usr_1", "role": "user", "content": "Hello", "gc": False},
        ]

        fresh1 = {"docs_index": "DOC_INDEX", "date_info": "Mon T1", "current_tokens": "100", "max_context": "8192", "current_model": "qwen3-test"}
        agent._context_placements = {"docs_index": "system", "date_info": "context"}
        agent._context_configs = {"docs_index": {"refresh": "first_turn"}, "date_info": {"refresh": "always", "placement": "context"}}

        snap1 = agent.sync_context_snapshots(history, fresh1)
        self.assertIsNotNone(snap1)
        # Inserted before trailing user message so user query remains last
        self.assertEqual([m["role"] for m in history], ["system", "context", "user"])

        # Unchanged provider does not append a duplicate snapshot
        self.assertIsNone(agent.sync_context_snapshots(history, fresh1))

        # Changed provider appends at the end without relocating snap1
        history.append({"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "read", "arguments": "{}"}}]})
        history.append({"id": "t1", "role": "tool", "tool_call_id": "c1", "name": "read", "content": "ok"})
        fresh2 = {**fresh1, "date_info": "Mon T2"}
        snap2 = agent.sync_context_snapshots(history, fresh2)
        self.assertIsNotNone(snap2)
        self.assertEqual(history[1]["id"], snap1["id"])
        self.assertEqual(history[-1]["id"], snap2["id"])
        # Superseded date_info block in snap1 is expired and not re-injected on the wire
        self.assertTrue(snap1["blocks"][0]["expired"])
        self.assertIsNone(snap2["blocks"][0]["ttl"])

        # /responses payload keeps date_info out of instructions and emits only the live snapshot
        payload = asyncio.run(agent.get_api_payload(history, fresh2, interactive=True))
        self.assertIn("DOC_INDEX", payload["instructions"])
        self.assertNotIn("Mon T2", payload["instructions"])
        self.assertFalse(payload["store"])
        ctx_calls = [i for i in payload["input"] if i.get("type") == "function_call" and i.get("name") == "context_snapshot"]
        ctx_call_ids = {c.get("call_id") for c in ctx_calls}
        ctx_outputs = [i for i in payload["input"] if i.get("type") == "function_call_output" and i.get("call_id") in ctx_call_ids]
        self.assertEqual(len(ctx_calls), 1)
        self.assertEqual(len(ctx_outputs), 1)
        self.assertIn("Mon T2", str(ctx_outputs[0].get("output")))
        self.assertNotIn("Mon T1", str(ctx_outputs[0].get("output")))
        self.assertNotIn("Mon T1", json.dumps(payload["input"]))

        # gc ID injection must never tag synthetic context messages
        agent.state_name = "prune"
        injected = agent._inject_ids_inline([dict(snap1)])
        self.assertFalse(injected[0]["content"].startswith(f"[{snap1['id']}]"))

        # state_guard stateful window filters out synthetic_context snapshots
        captured_prompts = []

        def _fake_post(url, json=None, **kwargs):
            self.assertTrue(url.endswith("/responses"))
            captured_prompts.append(json["input"][0]["content"][0]["text"])
            return _FakeResponse({
                "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "{\"passed\": true, \"reasoning\": \"ok\"}"}]}],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            })

        requests.post = _fake_post
        self.assertIn("state_guard", EVAL_REGISTRY)
        res = asyncio.run(dispatch_evaluator(ctx, "state_guard", {"state": "prune"}, agent, history))
        self.assertTrue(res.passed, res.reasoning)
        self.assertNotIn("Mon T1", captured_prompts[0])
        self.assertNotIn("Mon T2", captured_prompts[0])

    def test_multi_provider_snapshot_filters_superseded_providers_and_ignores_ttl(self):
        ctx = type("_Ctx", (), {
            "base_dir": REPO_ASSETS,
            "config": {"model": "qwen3-test"},
            "active_routine": None,
            "current_tokens": 100,
            "max_tokens": 8192,
            "get_token_budget": lambda self: 4000,
        })()
        ctx.driver = FreeTokenDriver("freetoken", ctx.config, ctx=ctx)
        agent = Agent(ctx, "ask")
        agent.state_name = "action"
        agent._context_placements = {"static_p": "context", "volatile_p": "context"}
        agent._context_configs = {
            "static_p": {"refresh": "first_turn", "placement": "context"},
            "volatile_p": {"refresh": "always", "placement": "context", "ttl": 60},
        }
        history = [{"id": "sys", "role": "system", "content": "Base", "gc": False}]
        snap1 = agent.sync_context_snapshots(history, {"static_p": "KEEP", "volatile_p": "T1"})
        self.assertIsNone(snap1["blocks"][1]["ttl"])
        snap2 = agent.sync_context_snapshots(history, {"static_p": "KEEP", "volatile_p": "T2"})
        self.assertFalse(snap1["blocks"][0]["expired"])
        self.assertTrue(snap1["blocks"][1]["expired"])
        self.assertIsNotNone(snap2)

        payload = asyncio.run(agent.get_api_payload(history, {"static_p": "KEEP", "volatile_p": "T2"}, interactive=True))
        ctx_calls = [i for i in payload["input"] if i.get("type") == "function_call" and i.get("name") == "context_snapshot"]
        ctx_outputs = [i for i in payload["input"] if i.get("type") == "function_call_output"]
        self.assertEqual(len(ctx_calls), 2)
        self.assertEqual(json.loads(ctx_calls[0]["arguments"]), {"providers": ["static_p"]})
        self.assertNotIn("T1", ctx_outputs[0]["output"])
        self.assertIn("KEEP", ctx_outputs[0]["output"])
        self.assertEqual(json.loads(ctx_calls[1]["arguments"]), {"providers": ["volatile_p"]})
        self.assertIn("T2", ctx_outputs[1]["output"])

    def test_resolve_cmd_truncates_large_output(self):
        agent = Agent.__new__(Agent)
        agent.ctx = type("_Ctx", (), {"get_token_budget": lambda self: 400})()
        out = asyncio.run(agent._resolve_cmd(f'"{sys.executable}" -c \'print("x" * 5000)\'', max_chars=250))
        self.assertTrue(out.startswith("x" * 250))
        self.assertIn("TRUNCATED", out)

    def test_ask_main_roundtrips_freetoken_responses_api_end_to_end(self):
        data_dir = self.tmp_home / ".local" / "share" / "ask"
        (data_dir / "threads").mkdir(parents=True, exist_ok=True)
        (data_dir / "config.json").write_text(json.dumps({
            "active_provider": "freetoken",
            "providers": {
                "freetoken": {
                    "driver": "freetoken-router",
                    "wire_api": "responses",
                    "api_base": "http://localhost:8000/v1",
                    "api_key": "",
                }
            },
            "model": "qwen3-test",
        }))

        seen_urls = []
        seen_payloads = []
        responses = [
            _FakeResponse({
                "status": "completed",
                "output": [
                    {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "Need idle state."}]},
                    {"type": "function_call", "call_id": "call_resp_1", "name": "set_state", "arguments": json.dumps({"state": "idle"})},
                ],
                "usage": {"input_tokens": 100, "output_tokens": 20},
            }),
            _FakeResponse({
                "status": "completed",
                "output": [
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Switched to idle via /responses."}]},
                ],
                "usage": {"input_tokens": 130, "output_tokens": 10},
            }),
        ]

        def _fake_post(url, json=None, **kwargs):
            seen_urls.append(url)
            seen_payloads.append(json)
            return responses.pop(0)

        def _fake_get(url, **kwargs):
            if url.endswith("/engine/status"):
                return _FakeResponse({"running": True, "model": "qwen3-test", "port": 8000, "lastExitCode": 0})
            if url.endswith("/v1/models"):
                return _FakeResponse({"data": [{"id": "qwen3-test"}]})
            return _FakeResponse({"status": "ok"})

        requests.get = _fake_get
        requests.post = _fake_post

        quiet = Console(file=io.StringIO(), force_terminal=False)
        with (
            patch.object(sys, "argv", ["ask.py", "-i", "-a", "ask", "go"]),
            patch.object(sys, "stdin", _FakeTtyStdin()),
            patch.object(ask, "console", quiet),
        ):
            asyncio.run(ask.main())

        self.assertEqual(seen_urls, ["http://localhost:8000/v1/responses", "http://localhost:8000/v1/responses"])
        self.assertEqual(seen_payloads[0]["tools"][0]["name"], "set_state")
        self.assertNotIn("function", seen_payloads[0]["tools"][0])
        self.assertTrue(any(i.get("type") == "function_call_output" and i.get("call_id") == "call_resp_1" for i in seen_payloads[1]["input"]))

        thread_file = max((data_dir / "threads").glob("*.json"))
        saved = json.loads(thread_file.read_text())
        self.assertEqual(saved["state"], "idle")
        self.assertEqual(saved["tokens"], 140)
        self.assertIn("date_info", saved["context_hashes"])

    def test_gemini_stays_on_chat_completions_and_folds_context(self):
        drv = GeminiDriver("gemini", {"wire_api": "responses", "api_key": "k"})
        self.assertEqual(drv.get_wire_api(), "chat_completions")
        self.assertEqual(drv.endpoint_path(), "/chat/completions")
        self.assertFalse(drv.supports_synthetic_tool_context)

        agent = Agent.__new__(Agent)
        agent.name = "gem_test"
        agent.state_name = "action"
        agent.states = {"action": {"allowed_tools": ["set_state"]}}
        agent.dynamic_states = {}
        agent.profile = {"tools": ["set_state"]}
        agent._context_placements = {"date_info": "context"}
        agent.ctx = type("_Ctx", (), {
            "config": {"model": "gemini-2.5-flash"},
            "driver": drv,
            "get_token_budget": lambda self: 4000,
        })()

        msgs = [
            {"id": "sys", "role": "system", "content": "Base"},
            {"id": "ctx_1", "role": "context", "synthetic_context": True, "call_id": "call_ctx_1", "providers": ["date_info"], "content": "[date_info]\nMon"},
            {"id": "usr_1", "role": "user", "content": "Hi"},
        ]
        payload = asyncio.run(agent.get_api_payload(msgs, {"date_info": "Mon"}, interactive=True))
        self.assertIn("messages", payload)
        roles = [m["role"] for m in payload["messages"]]
        self.assertEqual(roles, ["system", "user"])
        self.assertIn("<acquired_context>", payload["messages"][1]["content"])
        self.assertNotIn("context_snapshot", json.dumps(payload["messages"]))

    def test_context_snapshot_tool_call_with_text_is_ignored_and_logged(self):
        data_dir = self.tmp_home / ".local" / "share" / "ask"
        (data_dir / "threads").mkdir(parents=True, exist_ok=True)
        (data_dir / "config.json").write_text(json.dumps({
            "active_provider": "freetoken",
            "providers": {
                "freetoken": {
                    "driver": "freetoken-router",
                    "wire_api": "responses",
                    "api_base": "http://localhost:8000/v1",
                    "api_key": "",
                }
            },
            "model": "qwen3-test",
        }))

        seen_payloads = []
        responses = [
            _FakeResponse({
                "status": "completed",
                "output": [
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Direct answer."}]},
                    {"type": "function_call", "call_id": "call_hallucinated_ctx", "name": "context_snapshot", "arguments": "{\"providers\": \"[\\\"date_info\\\"]\"}"},
                ],
                "usage": {"input_tokens": 100, "output_tokens": 25},
            }),
        ]

        def _fake_post(url, json=None, **kwargs):
            seen_payloads.append(json)
            return responses.pop(0)

        def _fake_get(url, **kwargs):
            if url.endswith("/engine/status"):
                return _FakeResponse({"running": True, "model": "qwen3-test", "port": 8000, "lastExitCode": 0})
            if url.endswith("/v1/models"):
                return _FakeResponse({"data": [{"id": "qwen3-test"}]})
            return _FakeResponse({"status": "ok"})

        requests.get = _fake_get
        requests.post = _fake_post

        quiet = Console(file=io.StringIO(), force_terminal=False)
        with (
            patch.object(sys, "argv", ["ask.py", "-i", "-a", "ask", "What do you know?"]),
            patch.object(sys, "stdin", _FakeTtyStdin()),
            patch.object(ask, "console", quiet),
        ):
            asyncio.run(ask.main())

        # No follow-up response is requested from the model
        self.assertEqual(len(seen_payloads), 1)

        thread_file = max((data_dir / "threads").glob("*.json"))
        saved = json.loads(thread_file.read_text())
        self.assertFalse(any(m.get("role") == "tool" for m in saved["messages"]))
        ast_msgs = [m for m in saved["messages"] if m.get("role") == "assistant"]
        self.assertEqual(len(ast_msgs), 1)
        self.assertEqual(ast_msgs[0]["content"], "Direct answer.")
        self.assertNotIn("tool_calls", ast_msgs[0])

        journal_file = thread_file.with_suffix(".jsonl")
        events = [json.loads(line) for line in journal_file.read_text().splitlines() if line.strip()]
        event_names = [e["event"] for e in events]
        self.assertIn("CONTEXT_SNAPSHOT_INJECTED", event_names)
        self.assertIn("TOOL_CALL_IGNORED", event_names)
        self.assertNotIn("TOOL_DISPATCH", event_names)
        self.assertNotIn("TOOL_RESULT", event_names)
        ignored_ev = next(e for e in events if e["event"] == "TOOL_CALL_IGNORED")
        self.assertEqual(ignored_ev["call_id"], "call_hallucinated_ctx")
        self.assertEqual(ignored_ev["tool"], "context_snapshot")
        reply_ev = next(e for e in events if e["event"] == "ASSISTANT_REPLY")
        self.assertEqual(reply_ev["tool_calls_count"], 0)
        self.assertEqual(reply_ev["ignored_tool_calls_count"], 1)

    def test_context_snapshot_tool_call_drops_empty_turn_and_keeps_sibling_tools(self):
        data_dir = self.tmp_home / ".local" / "share" / "ask"
        (data_dir / "threads").mkdir(parents=True, exist_ok=True)
        (data_dir / "config.json").write_text(json.dumps({
            "active_provider": "freetoken",
            "providers": {
                "freetoken": {
                    "driver": "freetoken-router",
                    "wire_api": "responses",
                    "api_base": "http://localhost:8000/v1",
                    "api_key": "",
                }
            },
            "model": "qwen3-test",
        }))

        seen_payloads = []
        responses = [
            _FakeResponse({
                "status": "completed",
                "output": [
                    {"type": "function_call", "call_id": "call_ignored_1", "name": "context_snapshot", "arguments": "{\"providers\": []}"},
                    {"type": "function_call", "call_id": "call_set_idle", "name": "set_state", "arguments": json.dumps({"state": "idle"})},
                ],
                "usage": {"input_tokens": 100, "output_tokens": 20},
            }),
            _FakeResponse({
                "status": "completed",
                "output": [
                    {"type": "function_call", "call_id": "call_ignored_only", "name": "context_snapshot", "arguments": "{\"providers\": []}"},
                ],
                "usage": {"input_tokens": 120, "output_tokens": 10},
            }),
        ]

        def _fake_post(url, json=None, **kwargs):
            seen_payloads.append(json)
            return responses.pop(0)

        def _fake_get(url, **kwargs):
            if url.endswith("/engine/status"):
                return _FakeResponse({"running": True, "model": "qwen3-test", "port": 8000, "lastExitCode": 0})
            if url.endswith("/v1/models"):
                return _FakeResponse({"data": [{"id": "qwen3-test"}]})
            return _FakeResponse({"status": "ok"})

        requests.get = _fake_get
        requests.post = _fake_post

        quiet = Console(file=io.StringIO(), force_terminal=False)
        with (
            patch.object(sys, "argv", ["ask.py", "-i", "-a", "ask", "go"]),
            patch.object(sys, "stdin", _FakeTtyStdin()),
            patch.object(ask, "console", quiet),
        ):
            asyncio.run(ask.main())

        self.assertEqual(len(seen_payloads), 2)
        self.assertNotIn("call_ignored_1", json.dumps(seen_payloads[1]["input"]))
        self.assertTrue(any(i.get("type") == "function_call_output" and i.get("call_id") == "call_set_idle" for i in seen_payloads[1]["input"]))

        thread_file = max((data_dir / "threads").glob("*.json"))
        saved = json.loads(thread_file.read_text())
        self.assertEqual(saved["state"], "idle")
        saved_dump = json.dumps(saved["messages"])
        self.assertNotIn("call_ignored_1", saved_dump)
        self.assertNotIn("call_ignored_only", saved_dump)
        # Empty turn with only an ignored context_snapshot call was not appended
        self.assertEqual([m["role"] for m in saved["messages"]], ["system", "context", "user", "assistant", "tool"])

        events = [json.loads(line) for line in thread_file.with_suffix(".jsonl").read_text().splitlines() if line.strip()]
        tool_results = [e for e in events if e["event"] == "TOOL_RESULT"]
        self.assertEqual(len(tool_results), 1)
        self.assertEqual(tool_results[0]["tool"], "set_state")
        self.assertEqual(tool_results[0]["status"], "ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
