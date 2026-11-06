import unittest
import asyncio
from assets.agent import Agent
from assets.core.blocks import ContentBlock, asdict

class _StubCtx:
    def __init__(self):
        self.config = {"model": "test"}
        self.active_routine = None
    def get_token_budget(self):
        return 4000

class ScopedToolMaskGate(unittest.TestCase):
    def test_scoped_tool_envelope_never_dropped(self):
        agent = Agent.__new__(Agent)
        agent.name = "test"
        agent.state_name = "action"
        agent.states = {"action": {}, "review": {}}
        agent.dynamic_states = {}
        agent.profile = {"tools": []}
        agent.ctx = _StubCtx()

        block = asdict(ContentBlock(type="tool_result", content="Heavy Diff Log", states=["review"]))
        msgs = [
            {"id": "ast_1", "role": "assistant", "content": "Running test", "tool_calls": [{"id": "call_1", "function": {"name": "run"}}]},
            {"id": "tool_1", "role": "tool", "tool_call_id": "call_1", "content": "Heavy Diff Log", "blocks": [block]}
        ]

        # 1. In action state -> Tool message is kept, but content is masked
        p1 = asyncio.run(agent.get_api_payload(msgs, {}))
        wire1 = p1["messages"]
        self.assertEqual(len(wire1), 2)
        self.assertEqual(wire1[1]["role"], "tool")
        self.assertIn("Output deferred to state: review", wire1[1]["content"])
        self.assertNotIn("Heavy Diff Log", wire1[1]["content"])

        # 2. In review state -> Tool message content is revealed
        agent.state_name = "review"
        p2 = asyncio.run(agent.get_api_payload(msgs, {}))
        wire2 = p2["messages"]
        self.assertEqual(len(wire2), 2)
        self.assertEqual(wire2[1]["content"], "Heavy Diff Log")

if __name__ == "__main__":
    unittest.main(verbosity=2)
