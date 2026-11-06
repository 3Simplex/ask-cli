import unittest
import asyncio
from assets.agent import Agent

class _StubCtx:
    def __init__(self):
        self.config = {"model": "test"}
        self.active_routine = None
    def get_token_budget(self):
        return 4000

class TombstonePairingGate(unittest.TestCase):
    def setUp(self):
        self.agent = Agent.__new__(Agent)
        self.agent.name = "test"
        self.agent.state_name = "action"
        self.agent.states = {"action": {"allowed_tools": ["run"]}}
        self.agent.dynamic_states = {}
        self.agent.profile = {"tools": ["run"]}
        self.agent.ctx = _StubCtx()
        self.fresh_ctx = {}

    def test_gc_of_tool_response_prunes_assistant_tool_call(self):
        # Case A: Tool response was GC'd, assistant message survives
        msgs = [
            {"id": "ast_1", "role": "assistant", "content": "Running cmd", "tool_calls": [{"id": "call_1", "function": {"name": "run"}}]},
            {"id": "tool_1", "role": "tool", "tool_call_id": "call_1", "content": "done", "gc": True, "tombstone": {"turn": 1}}
        ]
        payload = asyncio.run(self.agent.get_api_payload(msgs, self.fresh_ctx))
        wire = payload["messages"]
        self.assertEqual(len(wire), 1)
        self.assertNotIn("tool_calls", wire[0])
        self.assertEqual(wire[0]["content"], "Running cmd")

    def test_gc_of_assistant_prunes_orphan_tool_response(self):
        # Case B: Assistant message was GC'd, tool response survives
        msgs = [
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_1", "function": {"name": "run"}}], "gc": True},
            {"id": "tool_1", "role": "tool", "tool_call_id": "call_1", "content": "done"}
        ]
        payload = asyncio.run(self.agent.get_api_payload(msgs, self.fresh_ctx))
        wire = payload["messages"]
        self.assertEqual(len(wire), 0)

    def test_live_pairs_preserved(self):
        # Case C: Both survive
        msgs = [
            {"id": "ast_1", "role": "assistant", "content": "Run", "tool_calls": [{"id": "call_1", "function": {"name": "run"}}]},
            {"id": "tool_1", "role": "tool", "tool_call_id": "call_1", "content": "output"}
        ]
        payload = asyncio.run(self.agent.get_api_payload(msgs, self.fresh_ctx))
        wire = payload["messages"]
        self.assertEqual(len(wire), 2)
        self.assertEqual(wire[0]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(wire[1]["tool_call_id"], "call_1")

if __name__ == "__main__":
    unittest.main(verbosity=2)
