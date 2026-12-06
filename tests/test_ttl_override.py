"""Offline tests for ttl_override resolution, priorities, dynamic toggle, and reasoning/tool lifecycle."""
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
from assets.core.blocks import tick_turn_blocks
from assets.core.registry import TOOL_REGISTRY
from assets.tools.create_state import create_state_handler


REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"
PROBE_TOOL = "_ttl_override_probe"


class _StubCtx:
    def __init__(self, model="oakmindai_Qwen3.8-Flash-Next"):
        self.base_dir = REPO_ASSETS
        self.config = {"model": model}
        self.active_routine = None

    def get_token_budget(self):
        return 4000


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


def _stub_agent(profile_ttl=None, state_ttl=None, dynamic_ttl=None, dyn_enabled=False, ext=None, state_name="action"):
    a = Agent.__new__(Agent)
    a.name = "override_test"
    a.state_name = state_name
    a.states = {
        "action": {"allowed_tools": [PROBE_TOOL, "read", "create_state", "set_state"]},
        "review": {"allowed_tools": ["set_state"]},
    }
    if state_ttl is not None:
        a.states["action"]["ttl_override"] = state_ttl
    a.dynamic_states = {}
    if dynamic_ttl is not None:
        a.dynamic_states[state_name] = {
            "allowed_tools": [PROBE_TOOL, "read", "set_state"],
            "ttl_override": dynamic_ttl,
        }
    a.profile = {
        "tools": [PROBE_TOOL, "read", "create_state", "set_state"],
        "dynamic_states": {"ttl_override": dyn_enabled},
    }
    if profile_ttl is not None:
        a.profile["ttl_override"] = profile_ttl
    if ext is not None:
        a.profile["extensions"] = ext
    a.ctx = _StubCtx()
    a.tombstoned_states = {}
    return a


class TtlOverridePriorityTests(unittest.TestCase):
    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        self._saved = TOOL_REGISTRY.get(PROBE_TOOL)

        async def _probe(ctx, agent, args, internal_msgs=None):
            return f"ok:{args.get('target', '')}"

        TOOL_REGISTRY[PROBE_TOOL] = {
            "handler": _probe,
            "schema": {
                "type": "function",
                "function": {
                    "name": PROBE_TOOL,
                    "description": "ttl_override probe",
                    "parameters": {
                        "type": "object",
                        "properties": {"target": {"type": "string"}},
                        "required": ["target"],
                    },
                },
            },
        }

    def tearDown(self):
        if self._saved is None:
            TOOL_REGISTRY.pop(PROBE_TOOL, None)
        else:
            TOOL_REGISTRY[PROBE_TOOL] = self._saved
        if self._orig_assets is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)

    def test_default_priority_hierarchy_extension_state_agent(self):
        # extension[1] > state[2] > agent[3]
        agent = _stub_agent(profile_ttl={"read": 5}, state_ttl={"read": 3})
        self.assertEqual(agent.ttl_override("read"), 3)
        self.assertEqual(agent.ttl_override("read", extension_ttl=7), 7)
        self.assertIsNone(agent.ttl_override("unlisted"))

    def test_explicit_priority_and_tool_result_catchall(self):
        # [tool_result, 2, 2] vs [read, 5, 1] -> lower number (1) wins
        agent = _stub_agent(
            profile_ttl={"read": [5, 1]},
            state_ttl={"tool_result": [2, 2]},
        )
        self.assertEqual(agent.ttl_override("read"), 5)
        self.assertEqual(agent.ttl_override("run"), 2)

        # Unprioritized state catch-all (default prio 2) beats unprioritized agent specific null (default prio 3)
        agent2 = _stub_agent(
            profile_ttl={"read": None},
            state_ttl={"tool_result": 2},
        )
        self.assertEqual(agent2.ttl_override("read"), 2)

        # Same priority inside same layer: specific tool beats tool_result catch-all
        agent3 = _stub_agent(profile_ttl={"tool_result": 2, "read": None})
        self.assertIsNone(agent3.ttl_override("read"))
        self.assertEqual(agent3.ttl_override("run"), 2)

        # Explicit priority 0 beats extension default priority 1
        agent4 = _stub_agent(state_ttl={"read": [None, 0]})
        self.assertIsNone(agent4.ttl_override("read", extension_ttl=4))

    def test_state_exit_rejected_and_zero_preserved(self):
        agent = _stub_agent(profile_ttl={"read": "state_exit", "run": 0, "reasoning": 0})
        self.assertIsNone(agent.ttl_override("read"))
        self.assertEqual(agent.ttl_override("run"), 0)
        self.assertEqual(agent.ttl_override("reasoning"), 0)

    def test_dev_profile_reads_ttl_override_and_dynamic_toggle(self):
        dev = Agent(_StubCtx(), "dev")
        self.assertEqual(dev.ttl_override("reasoning"), 3)
        self.assertIsNone(dev.ttl_override("run"))
        self.assertTrue(dev.dynamic_ttl_override_enabled())

        ask_agent = Agent(_StubCtx(), "ask")
        self.assertIsNone(ask_agent.ttl_override("reasoning"))
        self.assertFalse(ask_agent.dynamic_ttl_override_enabled())

    def test_dynamic_state_ttl_override_toggle_gates_schema_and_runtime(self):
        # Enabled profile exposes ttl_override in create_state schema and honors it
        dev_stub = _stub_agent(dyn_enabled=True, state_name="action")
        p_dev = asyncio.run(dev_stub.get_api_payload([{"role": "system", "content": "Base"}], {}, interactive=True))
        cs_schema = next(t["function"] for t in p_dev["tools"] if t["function"]["name"] == "create_state")
        self.assertIn("ttl_override", cs_schema["parameters"]["properties"])

        res = asyncio.run(create_state_handler(None, dev_stub, {
            "name": "dyn_worker",
            "allowed_tools": [PROBE_TOOL, "set_state"],
            "description": "dyn",
            "reasoning": "none",
            "system_prompt": "Work {snap}",
            "context_providers": {
                "snap": {"command": "echo hi", "refresh": "always", "placement": "context", "ttl": 60}
            },
            "ttl_override": {"tool_result": 2, PROBE_TOOL: [4, 1], "snap": 5, "context_snapshot": 5},
        }))
        self.assertIn("SUCCESS", res)
        self.assertIn("ignored unsupported 'ttl'", res)
        self.assertIn("context_providers and context_snapshots are harness-managed", res)
        self.assertNotIn("ttl", dev_stub.dynamic_states["dyn_worker"]["context_providers"]["snap"])
        self.assertNotIn("snap", dev_stub.dynamic_states["dyn_worker"]["ttl_override"])
        self.assertNotIn("context_snapshot", dev_stub.dynamic_states["dyn_worker"]["ttl_override"])
        dev_stub.state_name = "dyn_worker"
        self.assertEqual(dev_stub.ttl_override(PROBE_TOOL), 4)
        self.assertEqual(dev_stub.ttl_override("other"), 2)
        # Dynamic state's ttl_override applies only while in that dynamic state
        dev_stub.state_name = "action"
        self.assertIsNone(dev_stub.ttl_override(PROBE_TOOL))
        self.assertIsNone(dev_stub.ttl_override("other"))
        # Even if a legacy thread injects ttl on a context_provider, sync_context_snapshots drops it
        dev_stub._context_placements = {"snap": "context"}
        dev_stub._context_configs = {"snap": {"refresh": "always", "placement": "context", "ttl": 60}}
        snap = dev_stub.sync_context_snapshots([], {"snap": "hi"})
        self.assertIsNone(snap["blocks"][0]["ttl"])

        # Disabled profile hides ttl_override from create_state schema and ignores dynamic ttl_override
        locked_stub = _stub_agent(
            profile_ttl={PROBE_TOOL: 5},
            dynamic_ttl={PROBE_TOOL: 1},
            dyn_enabled=False,
            state_name="dyn_locked",
        )
        locked_stub.state_name = "action"
        p_locked = asyncio.run(locked_stub.get_api_payload([{"role": "system", "content": "Base"}], {}, interactive=True))
        cs_locked = next(t["function"] for t in p_locked["tools"] if t["function"]["name"] == "create_state")
        self.assertNotIn("ttl_override", cs_locked["parameters"]["properties"])

        locked_stub.state_name = "dyn_locked"
        self.assertEqual(locked_stub.ttl_override(PROBE_TOOL), 5)

    def test_run_tool_applies_ttl_override_composing_with_scope_to_states(self):
        agent = _stub_agent(
            profile_ttl={PROBE_TOOL: 1},
            ext={"scope_to_states": {"tools": [PROBE_TOOL]}, "ttl": {"tools": []}},
        )
        tc = {
            "id": "call_ov_1",
            "function": {"name": PROBE_TOOL, "arguments": json.dumps({"target": "a.py", "scope_to_states": ["review"]})},
        }
        tool_msg = asyncio.run(ask._run_tool(tc, None, agent, []))
        self.assertEqual(tool_msg["blocks"][0]["states"], ["review"])
        self.assertEqual(tool_msg["blocks"][0]["ttl"], 1)
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 1)

        history = [
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_ov_1", "function": {"name": PROBE_TOOL}}]},
            tool_msg,
        ]
        # Paused while outside review
        p_action = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertIn("Output deferred to state: review", p_action["messages"][1]["content"])
        tick_turn_blocks(history, "action")
        self.assertFalse(tool_msg["blocks"][0]["expired"])

        # Expires after 1 visible turn in review
        agent.state_name = "review"
        p_rev = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p_rev["messages"][1]["content"], "ok:a.py")
        tick_turn_blocks(history, "review")
        self.assertTrue(tool_msg["blocks"][0]["expired"])

    def test_run_tool_zero_ttl_override_expires_immediately(self):
        agent = _stub_agent(profile_ttl={PROBE_TOOL: 0}, ext={"ttl": {"tools": []}})
        tc = {"id": "call_zero_ov", "function": {"name": PROBE_TOOL, "arguments": json.dumps({"target": "z.py"})}}
        tool_msg = asyncio.run(ask._run_tool(tc, None, agent, []))
        self.assertTrue(tool_msg["blocks"][0]["expired"])
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 0)


class ReasoningActivePreservedTests(unittest.TestCase):
    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        self._orig_home = os.environ.get("HOME")
        self._orig_get = requests.get
        self._orig_post = requests.post
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self._tmp.name)
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        os.environ["HOME"] = str(self.tmp_home)
        data_dir = self.tmp_home / ".local" / "share" / "ask"
        (data_dir / "threads").mkdir(parents=True, exist_ok=True)
        (data_dir / "config.json").write_text(json.dumps({
            "providers": {},
            "active_provider": "",
            "api_base": "http://localhost:1/v1",
            "api_key": "",
            "model": "gemini-2.5-pro",
        }))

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
        self._tmp.cleanup()

    def test_active_unpreserved_reasoning_expires_immediately(self):
        # dev uses gemini-2.5-pro in initialization (thinking active, preserve_thinking absent)
        threads_dir = self.tmp_home / ".local" / "share" / "ask" / "threads"
        (threads_dir / "20260101_000000_init_probe.json").write_text(json.dumps({
            "provider": "",
            "model": "gemini-2.5-pro",
            "state": "initialization",
            "tokens": 10,
            "messages": [{"id": "sys", "role": "system", "content": "Base", "gc": False}],
            "dynamic_states": {},
            "tombstoned_states": {},
        }))
        requests.get = lambda url, **kwargs: _FakeResponse({"data": []})
        requests.post = lambda url, **kwargs: _FakeResponse({
            "choices": [{"message": {"role": "assistant", "content": "Ready", "reasoning_content": "Gemini thought"}}],
            "usage": {"total_tokens": 20},
        })
        quiet = Console(file=io.StringIO(), force_terminal=False)
        with (
            patch.object(sys, "argv", ["ask.py", "-a", "dev", "-c", "init_probe", "hello"]),
            patch.object(sys, "stdin", _FakeTtyStdin()),
            patch.object(ask, "console", quiet),
        ):
            asyncio.run(ask.main())

        thread_file = threads_dir / "20260101_000000_init_probe.json"
        saved = json.loads(thread_file.read_text())
        ast_msg = next(m for m in saved["messages"] if m["role"] == "assistant")
        r_block = next(b for b in ast_msg["blocks"] if b["type"] == "reasoning")
        self.assertTrue(r_block["expired"])
        self.assertEqual(r_block["ttl"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
