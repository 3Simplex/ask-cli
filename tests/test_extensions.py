"""Offline tests for declarative agent and tool extensions."""
import asyncio
import json
import os
import unittest
from pathlib import Path

import ask
from assets.agent import Agent
from assets.core.registry import TOOL_REGISTRY
from assets.tools.create_state import create_state_handler
from assets.tools.delete_state import delete_state_handler


PROBE_TOOL = "_ext_probe_tool"


class _StubCtx:
    def __init__(self, model="test-model"):
        self.base_dir = Path(__file__).resolve().parent.parent / "assets"
        self.config = {"model": model}
        self.active_routine = None

    def get_token_budget(self):
        return 4000


def _make_agent(states, state_name, profile_tools, profile_ext=None, dynamic_states=None):
    a = Agent.__new__(Agent)
    a.name = "ext_test"
    a.state_name = state_name
    a.states = states
    a.dynamic_states = dynamic_states or {}
    a.profile = {"tools": list(profile_tools)}
    if profile_ext is not None:
        a.profile["extensions"] = profile_ext
    a.ctx = _StubCtx()
    a.tombstoned_states = {}
    return a


class ExtensionResolutionTests(unittest.TestCase):
    def test_agent_and_state_merge_and_opt_out(self):
        states = {
            "planning": {"allowed_tools": ["read", "set_state"]},
            "idle": {"allowed_tools": ["set_state"], "extensions": {"scratch": False}},
            "custom": {
                "allowed_tools": ["read", "set_state"],
                "extensions": {"scope_to_states": {"tools": ["read"]}},
            },
        }
        agent = _make_agent(
            states,
            "planning",
            ["read", "run", "set_state"],
            profile_ext={"scratch": {}, "scope_to_states": {"tools": ["run"]}},
        )
        self.assertEqual([e.name for e in agent.get_active_extensions()], ["scratch", "scope_to_states"])

        agent.state_name = "idle"
        self.assertEqual([e.name for e in agent.get_active_extensions()], ["scope_to_states"])

        agent.state_name = "custom"
        exts = {e.name: e for e in agent.get_active_extensions()}
        self.assertEqual(exts["scope_to_states"].config["tools"], ["read"])

    def test_list_shorthand_and_absent_extensions(self):
        a_none = _make_agent({"s": {"allowed_tools": ["set_state"]}}, "s", ["set_state"])
        self.assertEqual(a_none.get_active_extensions(), [])

        a_list = _make_agent({"s": {"allowed_tools": ["set_state"]}}, "s", ["set_state"], profile_ext=["scratch"])
        self.assertEqual([e.name for e in a_list.get_active_extensions()], ["scratch"])


class ScratchExtensionTests(unittest.TestCase):
    def test_scratch_disabled_leaves_text_and_prompt_untouched(self):
        agent = _make_agent({"planning": {"allowed_tools": ["set_state"]}}, "planning", ["set_state"])
        msg = {"role": "assistant", "content": "<scratch>raw</scratch>Visible"}
        for ext in agent.get_active_extensions():
            ext.on_assistant_message(msg, agent)
        self.assertNotIn("blocks", msg)

        payload = asyncio.run(agent.get_api_payload(
            [{"role": "system", "content": "Base"}, {"role": "user", "content": "hi"}],
            {},
            interactive=True,
        ))
        self.assertNotIn("<scratch>", payload["messages"][0]["content"])
        self.assertNotIn("ACTIVE EXTENSIONS", payload["messages"][0]["content"])

    def test_scratch_parses_hides_display_and_drops_on_exit_even_when_target_opts_out(self):
        states = {
            "planning": {"allowed_tools": ["set_state"]},
            "action": {"allowed_tools": ["set_state"], "extensions": {"scratch": False}},
        }
        agent = _make_agent(states, "planning", ["set_state"], profile_ext=["scratch"])

        raw = "<SCRATCH>private\nthought</SCRATCH>Public reply"
        msg = {"id": "ast_1", "role": "assistant", "content": raw}
        exts = agent.get_active_extensions()
        for ext in exts:
            ext.on_assistant_message(msg, agent)

        display = msg["content"]
        for ext in exts:
            display = ext.format_display(display, msg, agent)
        self.assertEqual(display, "Public reply")

        # Visible in planning
        p1 = asyncio.run(agent.get_api_payload([{"role": "system", "content": "Base"}, msg], {}, interactive=True))
        self.assertIn("<scratch>", p1["messages"][0]["content"])
        self.assertIn("private\nthought", p1["messages"][1]["content"])

        # Hidden in action even though action disables scratch extension
        agent.state_name = "action"
        p2 = asyncio.run(agent.get_api_payload([{"role": "system", "content": "Base"}, msg], {}, interactive=True))
        self.assertNotIn("<scratch>", p2["messages"][0]["content"])
        self.assertEqual(p2["messages"][1]["content"], "Public reply")

    def test_state_exit_scratch_does_not_resurrect_on_reentry_or_recreation(self):
        states = {
            "initialization": {"allowed_tools": ["create_state", "set_state"]},
            "cleanup": {"allowed_tools": ["delete_state", "set_state"]},
        }
        agent = _make_agent(
            states,
            "initialization",
            ["run", "create_state", "delete_state", "set_state"],
            profile_ext={"scratch": {}, "scope_to_states": {"tools": ["run"]}},
        )
        agent._turn_count = 1
        agent._last_state = None
        history = [{"id": "sys", "role": "system", "content": "Base"}]

        res = asyncio.run(create_state_handler(None, agent, {
            "name": "ephemeral",
            "allowed_tools": ["run", "set_state"],
            "description": "temp",
            "context_providers": {},
            "reasoning": "none",
            "system_prompt": "Test",
        }, history))
        self.assertIn("SUCCESS", res)
        self.assertTrue(asyncio.run(agent.transition_to("ephemeral", history))[0])

        ast_msg = {"id": "ast_1", "role": "assistant", "content": "<scratch>SECRET_OLD</scratch>Done"}
        for ext in agent.get_active_extensions():
            ext.on_assistant_message(ast_msg, agent)
        history.append(ast_msg)

        # Exit to cleanup and delete the state
        self.assertTrue(asyncio.run(agent.transition_to("cleanup", history))[0])
        del_res = asyncio.run(delete_state_handler(None, agent, {"name": "ephemeral"}, history))
        self.assertIn("SUCCESS", del_res)

        # Recreate a state with the exact same name and enter it
        self.assertTrue(asyncio.run(agent.transition_to("initialization", history))[0])
        res2 = asyncio.run(create_state_handler(None, agent, {
            "name": "ephemeral",
            "allowed_tools": ["run", "set_state"],
            "description": "recreated",
            "context_providers": {},
            "reasoning": "none",
            "system_prompt": "New",
        }, history))
        self.assertIn("SUCCESS", res2)
        self.assertTrue(asyncio.run(agent.transition_to("ephemeral", history))[0])

        payload = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        joined = "\n".join(m.get("content", "") for m in payload["messages"])
        self.assertNotIn("SECRET_OLD", joined)

    def test_unknown_tool_error_lists_permitted_tools(self):
        agent = _make_agent(
            {"work": {"allowed_tools": ["run", "set_state"]}},
            "work",
            ["run", "set_state"],
            profile_ext=["scratch"],
        )
        tc = {"id": "call_bad_1", "function": {"name": "scratch", "arguments": "{}"}}
        msg = asyncio.run(ask._run_tool(tc, None, agent, []))
        self.assertTrue(msg["content"].startswith("Unknown tool"))
        self.assertIn("run", msg["content"])
        self.assertIn("set_state", msg["content"])

    def test_explicit_tools_list_ignores_wildcard_default_exclude(self):
        agent = _make_agent(
            {"prune": {"allowed_tools": ["gc", "set_state"]}},
            "prune",
            ["gc", "set_state"],
            profile_ext={"scope_to_states": {"tools": ["gc"]}},
        )
        payload = asyncio.run(agent.get_api_payload(
            [{"role": "system", "content": "Base"}],
            {},
            interactive=True,
        ))
        tools_by_name = {t["function"]["name"]: t["function"] for t in payload["tools"]}
        self.assertIn("scope_to_states", tools_by_name["gc"]["parameters"]["properties"])
        self.assertNotIn("scope_to_states", tools_by_name["set_state"]["parameters"]["properties"])


class ScopeToStatesExtensionTests(unittest.TestCase):
    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        os.environ["ASK_ASSETS_DIR"] = str(Path(__file__).resolve().parent.parent / "assets")
        self._saved = TOOL_REGISTRY.get(PROBE_TOOL)
        self.seen_args = None

        async def _probe(ctx, agent, args, internal_msgs=None):
            self.seen_args = dict(args)
            return f"probe:{args.get('target', '')}"

        TOOL_REGISTRY[PROBE_TOOL] = {
            "handler": _probe,
            "schema": {
                "type": "function",
                "function": {
                    "name": PROBE_TOOL,
                    "description": "test probe",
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

    def test_schema_augments_only_targeted_tools_as_optional(self):
        states = {
            "action": {"allowed_tools": [PROBE_TOOL, "gc", "set_state"]},
            "review": {"allowed_tools": ["set_state"]},
        }
        agent = _make_agent(
            states,
            "action",
            [PROBE_TOOL, "gc", "set_state"],
            profile_ext={"scope_to_states": {"tools": [PROBE_TOOL]}},
        )
        payload = asyncio.run(agent.get_api_payload(
            [{"role": "system", "content": "Base"}, {"role": "user", "content": "go"}],
            {},
            interactive=True,
        ))
        tools_by_name = {t["function"]["name"]: t["function"] for t in payload["tools"]}

        probe_params = tools_by_name[PROBE_TOOL]["parameters"]
        self.assertIn("scope_to_states", probe_params["properties"])
        self.assertNotIn("scope_to_states", probe_params["required"])

        self.assertNotIn("scope_to_states", tools_by_name["gc"]["parameters"]["properties"])
        self.assertNotIn("scope_to_states", tools_by_name["set_state"]["parameters"]["properties"])

    def test_middleware_strips_arg_and_scopes_output_for_pure_tool(self):
        states = {
            "action": {"allowed_tools": [PROBE_TOOL, "set_state"]},
            "review": {"allowed_tools": ["set_state"], "extensions": {"scope_to_states": False}},
        }
        agent = _make_agent(
            states,
            "action",
            [PROBE_TOOL, "set_state"],
            profile_ext={"scope_to_states": {"tools": [PROBE_TOOL]}},
        )

        tc = {
            "id": "call_scope_1",
            "function": {
                "name": PROBE_TOOL,
                "arguments": json.dumps({"target": "docs/index.md", "scope_to_states": ["review"]}),
            },
        }
        tool_msg = asyncio.run(ask._run_tool(tc, None, agent, []))

        # Underlying tool never saw scope_to_states
        self.assertEqual(self.seen_args, {"target": "docs/index.md"})
        self.assertEqual(tool_msg["content"], "probe:docs/index.md")

        history = [
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_scope_1", "function": {"name": PROBE_TOOL}}]},
            tool_msg,
        ]
        # Masked in action
        p_action = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertIn("Output deferred to state: review", p_action["messages"][1]["content"])
        self.assertNotIn("probe:docs/index.md", p_action["messages"][1]["content"])

        # Revealed in review (even when review disables scope_to_states)
        agent.state_name = "review"
        p_review = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p_review["messages"][1]["content"], "probe:docs/index.md")


if __name__ == "__main__":
    unittest.main(verbosity=2)
