"""create_state must replace an existing dynamic state in place, never refuse,
and must never grow the tool contract."""
import asyncio, unittest
from dataclasses import asdict
from assets.agent import Agent
from assets.core.blocks import ContentBlock
from assets.extensions.scratch import parse_scratch_blocks
from assets.core.registry import TOOL_REGISTRY
from assets.tools.create_state import create_state_handler

class _FakeAgent:
    def __init__(self):
        self.states = {"dev": {"allowed_tools": ["set_state", "delete_state"]}}
        self.dynamic_states = {}
        self.profile = {"tools": ["run", "read", "set_state", "delete_state", "create_state"]}

def _args(name, **over):
    a = {"name": name, "allowed_tools": ["run", "set_state", "delete_state"],
         "description": "first", "context_providers": {},
         "reasoning": "none", "system_prompt": "PROMPT-V1"}
    a.update(over); return a

class CreateStateOverwrite(unittest.TestCase):
    def test_same_name_twice_replaces_in_place_without_schema_change(self):
        agent = _FakeAgent()
        props_before = sorted(TOOL_REGISTRY["create_state"]["schema"]["function"]["parameters"]["properties"])
        required_before = list(TOOL_REGISTRY["create_state"]["schema"]["function"]["parameters"]["required"])
        first = asyncio.run(create_state_handler(None, agent, _args("worker")))
        self.assertIn("SUCCESS", first)
        v1 = dict(agent.dynamic_states["worker"])
        second = asyncio.run(create_state_handler(None, agent, _args("worker", description="second", system_prompt="PROMPT-V2")))
        self.assertIn("SUCCESS", second)
        self.assertNotIn("already exists", second)
        self.assertEqual(list(agent.dynamic_states), ["worker"])
        self.assertEqual(agent.dynamic_states["worker"]["system_prompt"], "PROMPT-V2")
        self.assertEqual(agent.dynamic_states["worker"]["description"], "second")
        self.assertEqual(v1["system_prompt"], "PROMPT-V1")
        static = asyncio.run(create_state_handler(None, agent, _args("dev")))
        self.assertIn("conflicts with a static state", static)
        self.assertEqual(agent.states["dev"], {"allowed_tools": ["set_state", "delete_state"]})
        props_after = sorted(TOOL_REGISTRY["create_state"]["schema"]["function"]["parameters"]["properties"])
        required_after = list(TOOL_REGISTRY["create_state"]["schema"]["function"]["parameters"]["required"])
        self.assertEqual(props_before, props_after)
        self.assertEqual(required_before, required_after)
        self.assertNotIn("overwrite", [p.lower() for p in props_after])

    def test_optional_create_state_fields_and_defaults(self):
        schema_params = TOOL_REGISTRY["create_state"]["schema"]["function"]["parameters"]
        self.assertEqual(
            schema_params["required"],
            ["name", "allowed_tools", "description", "system_prompt"],
        )
        self.assertNotIn("context_providers", schema_params["required"])
        self.assertNotIn("reasoning", schema_params["required"])

        agent = _FakeAgent()
        res = asyncio.run(create_state_handler(None, agent, {
            "name": "minimal",
            "allowed_tools": ["set_state"],
            "description": "minimal state",
            "system_prompt": "Just act.",
        }))
        self.assertIn("SUCCESS", res)
        self.assertEqual(agent.dynamic_states["minimal"]["context_providers"], {})
        # An omitted reasoning is intentionally NOT baked in: the turn loop resolves
        # the default at turn time against the currently matched model (resume-safe).
        self.assertNotIn("reasoning", agent.dynamic_states["minimal"])
        self.assertIn("Reasoning: (default)", res)

    def test_inplace_overwrite_expires_scratch_and_prunes_scoped_tool_blocks(self):
        agent = Agent.__new__(Agent)
        agent.name = "overwrite_test"
        agent.state_name = "initialization"
        agent.states = {
            "initialization": {"allowed_tools": ["create_state", "set_state"]},
            "review": {"allowed_tools": ["set_state"]},
        }
        agent.dynamic_states = {}
        agent.tombstoned_states = {}
        agent.profile = {"tools": ["run", "create_state", "set_state"], "extensions": ["scratch"]}
        agent._turn_count = 0
        agent._last_state = None
        agent.ctx = type("_Ctx", (), {
            "config": {"model": "test-model"},
            "active_routine": None,
            "get_token_budget": lambda self: 4000,
        })()

        history = [{"id": "sys", "role": "system", "content": "Base"}]
        self.assertIn("SUCCESS", asyncio.run(create_state_handler(None, agent, _args("worker", allowed_tools=["run", "set_state"]), history)))
        self.assertTrue(asyncio.run(agent.transition_to("worker", history))[0])

        ast_msg = {
            "id": "ast_w1",
            "role": "assistant",
            "content": "<scratch>OLD_WORKER_SCRATCH</scratch>Worker v1 reply",
            "blocks": parse_scratch_blocks("<scratch>OLD_WORKER_SCRATCH</scratch>Worker v1 reply", "worker"),
            "tool_calls": [
                {"id": "call_only_w", "function": {"name": "run"}},
                {"id": "call_shared_wr", "function": {"name": "run"}},
            ],
        }
        tool_only_worker = {
            "id": "tool_only_w",
            "role": "tool",
            "tool_call_id": "call_only_w",
            "content": "EXCLUSIVE_TO_WORKER",
            "blocks": [asdict(ContentBlock(type="tool_result", content="EXCLUSIVE_TO_WORKER", states=["worker"]))],
        }
        tool_shared = {
            "id": "tool_shared_wr",
            "role": "tool",
            "tool_call_id": "call_shared_wr",
            "content": "SHARED_WORKER_REVIEW",
            "blocks": [asdict(ContentBlock(type="tool_result", content="SHARED_WORKER_REVIEW", states=["worker", "review"]))],
        }
        history.extend([ast_msg, tool_only_worker, tool_shared])

        self.assertTrue(asyncio.run(agent.transition_to("initialization", history))[0])
        self.assertIn("SUCCESS", asyncio.run(create_state_handler(
            None, agent, _args("worker", allowed_tools=["run", "set_state"], description="second", system_prompt="PROMPT-V2"), history
        )))
        self.assertTrue(ast_msg["blocks"][0]["expired"])
        self.assertEqual(tool_only_worker["blocks"][0]["states"], [])
        self.assertTrue(tool_only_worker["blocks"][0]["expired"])
        self.assertEqual(tool_shared["blocks"][0]["states"], ["review"])
        self.assertFalse(tool_shared["blocks"][0]["expired"])

        self.assertTrue(asyncio.run(agent.transition_to("worker", history))[0])
        p_worker = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        by_id = {m.get("id"): m for m in p_worker["messages"]}
        self.assertEqual(by_id["ast_w1"]["content"], "Worker v1 reply")
        self.assertEqual(by_id["tool_only_w"]["content"], "[Output expired]")
        self.assertEqual(by_id["tool_shared_wr"]["content"], "[Output deferred to state: review]")

        self.assertTrue(asyncio.run(agent.transition_to("review", history))[0])
        p_review = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        by_id_rev = {m.get("id"): m for m in p_review["messages"]}
        self.assertEqual(by_id_rev["tool_shared_wr"]["content"], "SHARED_WORKER_REVIEW")

if __name__ == "__main__":
    unittest.main(verbosity=2)
