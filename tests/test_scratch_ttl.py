import unittest
import asyncio
from assets.agent import Agent
from assets.extensions.scratch import parse_scratch_blocks

class _StubCtx:
    def __init__(self):
        self.config = {"model": "test"}
        self.active_routine = None
    def get_token_budget(self):
        return 4000

class ScratchTtlGate(unittest.TestCase):
    def test_scratch_visible_in_origin_dropped_on_exit(self):
        agent = Agent.__new__(Agent)
        agent.name = "test"
        agent.state_name = "planning"
        agent.states = {"planning": {}, "action": {}}
        agent.dynamic_states = {}
        agent.profile = {"tools": []}
        agent.ctx = _StubCtx()

        raw = "<scratch>Pondering steps</scratch>Here is the plan."
        blocks = parse_scratch_blocks(raw, current_state="planning")
        msgs = [{"id": "ast_1", "role": "assistant", "content": raw, "blocks": blocks}]

        # 1. In planning state -> Scratch is visible
        payload_1 = asyncio.run(agent.get_api_payload(msgs, {}))
        self.assertIn("Pondering steps", payload_1["messages"][0]["content"])
        self.assertIn("Here is the plan.", payload_1["messages"][0]["content"])

        # 2. Transition to action -> Scratch drops from wire payload
        agent.state_name = "action"
        payload_2 = asyncio.run(agent.get_api_payload(msgs, {}))
        self.assertNotIn("Pondering steps", payload_2["messages"][0]["content"])
        self.assertEqual(payload_2["messages"][0]["content"], "Here is the plan.")

if __name__ == "__main__":
    unittest.main(verbosity=2)
