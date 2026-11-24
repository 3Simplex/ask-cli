"""Offline tests for reasoning block persistence, ttl=1 replay, and expiration."""
import asyncio
import os
import unittest
from dataclasses import asdict
from pathlib import Path

from assets.agent import Agent
from assets.context import AskContext
from assets.core.blocks import ContentBlock, project_blocks_for_state, tick_turn_blocks


class _StubCtx:
    def __init__(self, model="oakmindai_Qwen3.8-Flash-Next"):
        self.base_dir = Path(__file__).resolve().parent.parent / "assets"
        self.config = {"model": model}
        self.active_routine = None

    def get_token_budget(self):
        return 4000


class ReasoningBlockTests(unittest.TestCase):
    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        os.environ["ASK_ASSETS_DIR"] = str(Path(__file__).resolve().parent.parent / "assets")

    def tearDown(self):
        if self._orig_assets is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)

    def _make_agent(self, model="oakmindai_Qwen3.8-Flash-Next", state_name="initialization"):
        agent = Agent.__new__(Agent)
        agent.name = "reasoning_test"
        agent.state_name = state_name
        agent.states = {
            "initialization": {"allowed_tools": ["create_state", "set_state"], "reasoning": "low"},
            "idle": {"allowed_tools": ["set_state"], "reasoning": "none"},
        }
        agent.dynamic_states = {}
        agent.profile = {"tools": ["create_state", "set_state"]}
        agent.ctx = _StubCtx(model=model)
        return agent

    def test_reasoning_never_leaks_into_content_and_expires_after_one_turn(self):
        agent = self._make_agent()
        blocks = [
            asdict(ContentBlock(
                type="reasoning",
                content="Step 1: inspect docs.",
                ttl=1,
                origin_state="initialization",
                visible_to_user=False,
            )),
            asdict(ContentBlock(
                type="text",
                content="Creating state.",
                origin_state="initialization",
            )),
        ]
        history = [
            {"id": "sys", "role": "system", "content": "Base"},
            {"id": "ast_1", "role": "assistant", "content": "Creating state.", "blocks": blocks},
        ]

        self.assertEqual(project_blocks_for_state(blocks, "initialization"), "Creating state.")

        # Next API call receives reasoning_content separately from content
        p1 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p1["messages"][1]["content"], "Creating state.")
        self.assertEqual(p1["messages"][1]["reasoning_content"], "Step 1: inspect docs.")

        # After 1 turn tick, reasoning expires and is omitted from future API calls
        tick_turn_blocks(history, "initialization")
        self.assertTrue(blocks[0]["expired"])
        p2 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(p2["messages"][1]["content"], "Creating state.")
        self.assertNotIn("reasoning_content", p2["messages"][1])
        self.assertNotIn("Output expired", p2["messages"][1]["content"])
        # Audit block remains on history
        self.assertEqual(history[1]["blocks"][0]["content"], "Step 1: inspect docs.")

    def test_empty_content_with_live_reasoning_survives_then_drops_on_expiry(self):
        agent = self._make_agent()
        blocks = [
            asdict(ContentBlock(
                type="reasoning",
                content="Only thinking was produced.",
                ttl=1,
                origin_state="initialization",
                visible_to_user=False,
            )),
        ]
        history = [
            {"id": "sys", "role": "system", "content": "Base"},
            {"id": "ast_1", "role": "assistant", "content": "", "blocks": blocks},
        ]

        p1 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(len(p1["messages"]), 2)
        self.assertEqual(p1["messages"][1]["reasoning_content"], "Only thinking was produced.")

        tick_turn_blocks(history, "initialization")
        p2 = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(len(p2["messages"]), 1)

    def test_measure_tokens_counts_live_reasoning_and_drops_expired(self):
        ctx = AskContext.__new__(AskContext)
        ctx.config = {"model": "test"}
        ctx.current_tokens = 0
        big_reasoning = "r" * 3500
        history = [{
            "id": "ast_1",
            "role": "assistant",
            "content": "ok",
            "blocks": [
                asdict(ContentBlock(type="reasoning", content=big_reasoning, ttl=1, visible_to_user=False)),
                asdict(ContentBlock(type="text", content="ok")),
            ],
        }]
        before = asyncio.run(ctx.measure_tokens(history, state_name="initialization"))
        tick_turn_blocks(history, "initialization")
        after = asyncio.run(ctx.measure_tokens(history, state_name="initialization"))
        self.assertGreater(before, 900)
        self.assertLess(after, 20)


if __name__ == "__main__":
    unittest.main(verbosity=2)
