"""Offline tests for the turn-based tool TTL extension."""
import asyncio
import json
import os
import unittest
from dataclasses import asdict
from pathlib import Path

import ask
from assets.agent import Agent
from assets.context import AskContext
from assets.core.blocks import ContentBlock, tick_turn_blocks
from assets.core.registry import TOOL_REGISTRY


PROBE_TOOL = "_ttl_probe_tool"
REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"


class _StubCtx:
    def __init__(self, model="test-model"):
        self.base_dir = REPO_ASSETS
        self.config = {"model": model}
        self.active_routine = None

    def get_token_budget(self):
        return 4000


def _make_agent(states, state_name, profile_tools, profile_ext=None):
    a = Agent.__new__(Agent)
    a.name = "ttl_test"
    a.state_name = state_name
    a.states = states
    a.dynamic_states = {}
    a.profile = {"tools": list(profile_tools)}
    if profile_ext is not None:
        a.profile["extensions"] = profile_ext
    a.ctx = _StubCtx()
    a.tombstoned_states = {}
    return a


class ToolTtlExtensionTests(unittest.TestCase):
    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        self._saved = TOOL_REGISTRY.get(PROBE_TOOL)
        self.seen_args = None
        self.calls = 0

        async def _probe(ctx, agent, args, internal_msgs=None):
            self.calls += 1
            self.seen_args = dict(args)
            return f"probe:{args.get('target', '')}"

        TOOL_REGISTRY[PROBE_TOOL] = {
            "handler": _probe,
            "schema": {
                "type": "function",
                "function": {
                    "name": PROBE_TOOL,
                    "description": "ttl test probe",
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

    def test_default_exclude_is_empty_and_explicit_exclude_works(self):
        agent = _make_agent(
            {
                "action": {"allowed_tools": [PROBE_TOOL, "gc", "set_state"]},
                "idle": {"allowed_tools": ["set_state"]},
            },
            "action",
            [PROBE_TOOL, "gc", "set_state"],
            profile_ext=["ttl"],
        )
        p_action = asyncio.run(agent.get_api_payload(
            [{"role": "system", "content": "Base"}],
            {},
            interactive=True,
        ))
        tools_by_name = {t["function"]["name"]: t["function"] for t in p_action["tools"]}
        probe_params = tools_by_name[PROBE_TOOL]["parameters"]
        self.assertIn("ttl", probe_params["properties"])
        self.assertEqual(probe_params["properties"]["ttl"]["type"], "integer")
        self.assertEqual(probe_params["properties"]["ttl"]["minimum"], 0)
        self.assertNotIn("ttl", probe_params["required"])
        self.assertIn("ttl", tools_by_name["gc"]["parameters"]["properties"])
        self.assertIn("ttl", tools_by_name["set_state"]["parameters"]["properties"])
        self.assertIn("Output Retention (`ttl`)", p_action["messages"][0]["content"])

        agent_excl = _make_agent(
            {"action": {"allowed_tools": [PROBE_TOOL, "gc", "set_state"]}},
            "action",
            [PROBE_TOOL, "gc", "set_state"],
            profile_ext={"ttl": {"tools": "*", "exclude": ["gc", "set_state"]}},
        )
        p_excl = asyncio.run(agent_excl.get_api_payload(
            [{"role": "system", "content": "Base"}],
            {},
            interactive=True,
        ))
        excl_tools = {t["function"]["name"]: t["function"] for t in p_excl["tools"]}
        self.assertIn("ttl", excl_tools[PROBE_TOOL]["parameters"]["properties"])
        self.assertNotIn("ttl", excl_tools["gc"]["parameters"]["properties"])
        self.assertNotIn("ttl", excl_tools["set_state"]["parameters"]["properties"])

        p_non_interactive = asyncio.run(agent.get_api_payload(
            [{"role": "system", "content": "Base"}],
            {},
            interactive=False,
        ))
        self.assertNotIn("Output Retention (`ttl`)", p_non_interactive["messages"][0]["content"])

        agent_disabled = _make_agent(
            {"idle": {"allowed_tools": ["set_state"]}},
            "idle",
            ["set_state"],
            profile_ext={"ttl": {"tools": []}},
        )
        p_idle = asyncio.run(agent_disabled.get_api_payload(
            [{"role": "system", "content": "Base"}],
            {},
            interactive=True,
        ))
        self.assertNotIn("Output Retention (`ttl`)", p_idle["messages"][0]["content"])

    def test_bundled_agents_disable_ttl_extension_by_default(self):
        ctx = _StubCtx()
        for agent_name in ("ask", "dev", "linux"):
            agent = Agent(ctx, agent_name)
            self.assertEqual(agent.profile["extensions"]["ttl"]["tools"], [])

    def test_omitted_or_blank_ttl_strips_arg_without_attaching_blocks(self):
        agent = _make_agent({"action": {"allowed_tools": [PROBE_TOOL]}}, "action", [PROBE_TOOL], profile_ext=["ttl"])
        for raw in (None, "", "none"):
            args = {"target": "a.txt"} if raw is None else {"target": "a.txt", "ttl": raw}
            tc = {"id": "call_1", "function": {"name": PROBE_TOOL, "arguments": json.dumps(args)}}
            msg = asyncio.run(ask._run_tool(tc, None, agent, []))
            self.assertEqual(self.seen_args, {"target": "a.txt"})
            self.assertNotIn("blocks", msg)

    def test_invalid_ttl_aborts_before_running_tool(self):
        agent = _make_agent({"action": {"allowed_tools": [PROBE_TOOL]}}, "action", [PROBE_TOOL], profile_ext=["ttl"])
        for bad in (-1, -2, "abc", True):
            tc = {"id": "call_bad", "function": {"name": PROBE_TOOL, "arguments": json.dumps({"target": "a.txt", "ttl": bad})}}
            msg = asyncio.run(ask._run_tool(tc, None, agent, []))
            self.assertEqual(self.calls, 0)
            self.assertTrue(msg["content"].startswith("Tool Execution Error:"))

    def test_ttl_zero_expires_immediately(self):
        agent = _make_agent({"action": {"allowed_tools": [PROBE_TOOL]}}, "action", [PROBE_TOOL], profile_ext=["ttl"])
        tc = {"id": "call_zero", "function": {"name": PROBE_TOOL, "arguments": json.dumps({"target": "tmp.txt", "ttl": 0})}}
        tool_msg = asyncio.run(ask._run_tool(tc, None, agent, []))
        self.assertEqual(tool_msg["blocks"][0]["ttl"], 0)
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 0)
        self.assertTrue(tool_msg["blocks"][0]["expired"])

        history = [
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_zero", "function": {"name": PROBE_TOOL}}]},
            tool_msg,
        ]
        p = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p["messages"][1]["content"], "[Output expired]")

    def test_turn_ttl_expires_after_n_visible_turns_and_keeps_pairing(self):
        agent = _make_agent({"action": {"allowed_tools": [PROBE_TOOL]}}, "action", [PROBE_TOOL], profile_ext=["ttl"])
        tc = {"id": "call_ttl_2", "function": {"name": PROBE_TOOL, "arguments": json.dumps({"target": "log.txt", "ttl": 2})}}
        tool_msg = asyncio.run(ask._run_tool(tc, None, agent, []))
        self.assertEqual(self.seen_args, {"target": "log.txt"})
        self.assertEqual(tool_msg["blocks"][0]["ttl"], 2)
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 2)

        history = [
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_ttl_2", "function": {"name": PROBE_TOOL}}]},
            tool_msg,
        ]

        p1 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p1["messages"][1]["content"], "probe:log.txt")
        tick_turn_blocks(history, "action")
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 1)
        self.assertFalse(tool_msg["blocks"][0]["expired"])

        p2 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p2["messages"][1]["content"], "probe:log.txt")
        tick_turn_blocks(history, "action")
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 0)
        self.assertTrue(tool_msg["blocks"][0]["expired"])

        p3 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(len(p3["messages"]), 2)
        self.assertEqual(p3["messages"][1]["role"], "tool")
        self.assertEqual(p3["messages"][1]["content"], "[Output expired]")

    def test_turn_ttl_expires_even_when_state_opts_out_and_ignores_scratch(self):
        agent = _make_agent(
            {
                "action": {"allowed_tools": [PROBE_TOOL, "set_state"]},
                "review": {"allowed_tools": ["set_state"], "extensions": {"ttl": False}},
            },
            "action",
            [PROBE_TOOL, "set_state"],
            profile_ext=["ttl"],
        )
        tc = {"id": "call_optout", "function": {"name": PROBE_TOOL, "arguments": json.dumps({"target": "x", "ttl": "1"})}}
        tool_msg = asyncio.run(ask._run_tool(tc, None, agent, []))
        scratch_msg = {
            "id": "ast_2",
            "role": "assistant",
            "content": "<scratch>keep</scratch>ok",
            "blocks": [
                {"type": "scratch", "content": "keep", "ttl": "state_exit", "origin_state": "review", "expired": False},
                {"type": "text", "content": "ok", "origin_state": "review"},
            ],
        }
        history = [
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_optout", "function": {"name": PROBE_TOOL}}]},
            tool_msg,
            scratch_msg,
        ]
        agent.state_name = "review"
        tick_turn_blocks(history, "review")
        self.assertTrue(tool_msg["blocks"][0]["expired"])
        self.assertFalse(scratch_msg["blocks"][0]["expired"])

    def test_composes_with_scope_to_states_without_ticking_while_deferred(self):
        agent = _make_agent(
            {
                "action": {"allowed_tools": [PROBE_TOOL, "set_state"]},
                "review": {"allowed_tools": ["set_state"]},
            },
            "action",
            [PROBE_TOOL, "set_state"],
            profile_ext={"scope_to_states": {"tools": [PROBE_TOOL]}, "ttl": {"tools": [PROBE_TOOL]}},
        )
        tc = {
            "id": "call_combo",
            "function": {
                "name": PROBE_TOOL,
                "arguments": json.dumps({"target": "diff.txt", "scope_to_states": ["review"], "ttl": 1}),
            },
        }
        tool_msg = asyncio.run(ask._run_tool(tc, None, agent, []))
        self.assertEqual(self.seen_args, {"target": "diff.txt"})
        history = [
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_combo", "function": {"name": PROBE_TOOL}}]},
            tool_msg,
        ]

        p_action = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertIn("Output deferred to state: review", p_action["messages"][1]["content"])
        tick_turn_blocks(history, "action")
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 1)
        self.assertFalse(tool_msg["blocks"][0]["expired"])

        agent.state_name = "review"
        p_review_1 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p_review_1["messages"][1]["content"], "probe:diff.txt")
        tick_turn_blocks(history, "review")
        self.assertTrue(tool_msg["blocks"][0]["expired"])

        p_review_2 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p_review_2["messages"][1]["content"], "[Output expired]")

    def test_measure_tokens_reflects_expired_blocks(self):
        ctx = AskContext.__new__(AskContext)
        ctx.config = {"model": "test"}
        ctx.current_tokens = 0
        big_text = "x" * 3500
        block = ContentBlock(type="tool_result", content=big_text, ttl=1)
        history = [
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_big", "function": {"name": PROBE_TOOL}}]},
            {"id": "tool_1", "role": "tool", "tool_call_id": "call_big", "content": big_text, "blocks": [asdict(block)]},
        ]
        before = asyncio.run(ctx.measure_tokens(history, state_name="action"))
        tick_turn_blocks(history, "action")
        after = asyncio.run(ctx.measure_tokens(history, state_name="action"))
        self.assertGreater(before, 900)
        self.assertLess(after, 20)

    def test_content_block_post_init_and_tick_fallback_seed_remaining_turns(self):
        block = ContentBlock(ttl=3)
        self.assertEqual(block.remaining_turns, 3)
        self.assertEqual(asdict(block)["remaining_turns"], 3)
        self.assertTrue(ContentBlock(ttl=0).expired)
        self.assertEqual(ContentBlock(ttl=0).remaining_turns, 0)
        self.assertIsNone(ContentBlock(ttl="state_exit").remaining_turns)
        self.assertIsNone(ContentBlock(ttl=True).remaining_turns)

        history = [{
            "id": "tool_raw",
            "role": "tool",
            "tool_call_id": "c1",
            "content": "raw",
            "blocks": [{"type": "tool_result", "content": "raw", "ttl": 2}],
        }]
        tick_turn_blocks(history, "action")
        self.assertEqual(history[0]["blocks"][0]["remaining_turns"], 1)
        tick_turn_blocks(history, "action")
        self.assertEqual(history[0]["blocks"][0]["remaining_turns"], 0)
        self.assertTrue(history[0]["blocks"][0]["expired"])

    def test_composes_with_scope_to_states_when_ttl_is_declared_first(self):
        agent = _make_agent(
            {"action": {"allowed_tools": [PROBE_TOOL]}, "review": {"allowed_tools": []}},
            "action",
            [PROBE_TOOL],
            profile_ext={"ttl": {"tools": [PROBE_TOOL]}, "scope_to_states": {"tools": [PROBE_TOOL]}},
        )
        tc = {
            "id": "call_rev_order",
            "function": {
                "name": PROBE_TOOL,
                "arguments": json.dumps({"target": "x.py", "scope_to_states": ["review"], "ttl": 1}),
            },
        }
        msg = asyncio.run(ask._run_tool(tc, None, agent, []))
        blk = msg["blocks"][0]
        self.assertEqual(blk["states"], ["review"])
        self.assertEqual(blk["ttl"], 1)
        self.assertEqual(blk["remaining_turns"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
