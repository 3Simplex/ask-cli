from dataclasses import asdict

from assets.core.blocks import ContentBlock
from assets.core.registry import ask_extension
from assets.extensions.base import BaseToolExtension


@ask_extension(
    name="scope_to_states",
    description="Adds optional scope_to_states parameter to targeted tools so outputs are deferred outside listed states.",
)
class ScopeToStatesExtension(BaseToolExtension):

    default_exclude = {"set_state", "gc", "create_state", "delete_state"}

    def prompt_instructions(self, agent, state_cfg, tools_whitelist, interactive=False):
        if not interactive:
            return ""
        if not any(self.applies_to_tool(t, agent, state_cfg) for t in tools_whitelist):
            return ""
        return (
            "- State-Scoped Tool Results (`scope_to_states`): Restricting a call to specific states keeps its "
            "raw output masked as `[Output deferred to state: <states>]` in all other states—including the "
            "current state if omitted from the list. Include the current state when you need the output "
            "immediately before transitioning, and note that any `ttl` countdown pauses while masked."
        )

    def transform_tool_schema(self, tool_name, schema, agent, state_cfg):
        if not self.applies_to_tool(tool_name, agent, state_cfg):
            return schema
        available_states = list(agent.states.keys()) + list(agent.dynamic_states.keys())
        hint = f" (available states: {', '.join(available_states)})" if available_states else ""
        params = schema.setdefault("function", {}).setdefault("parameters", {})
        props = params.setdefault("properties", {})
        props["scope_to_states"] = {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                f"Optional list of states where this output will be visible{hint}. Outside those states "
                "(including immediately in the current state if omitted), the output appears as "
                "[Output deferred to state: <states>] and any ttl countdown pauses until entering a listed state. "
                "Omit to keep the output visible across all states."
            ),
        }
        return schema

    async def wrap_tool_call(self, tool_name, args, ctx, agent, internal_msgs, call_next):
        state_cfg = agent.dynamic_states.get(agent.state_name) or agent.states.get(agent.state_name, {})
        if not self.applies_to_tool(tool_name, agent, state_cfg):
            return await call_next(args)

        target_states = args.pop("scope_to_states", None)
        if isinstance(target_states, str):
            target_states = [target_states]
        if isinstance(target_states, list):
            target_states = [str(s) for s in target_states if s]

        ret_msg = await call_next(args)

        if target_states and isinstance(target_states, list):
            if "blocks" in ret_msg and isinstance(ret_msg["blocks"], list):
                for b in ret_msg["blocks"]:
                    b["states"] = target_states
            else:
                ret_msg["blocks"] = [asdict(ContentBlock(
                    type="tool_result",
                    content=ret_msg.get("content", ""),
                    states=target_states,
                    extension=self.name,
                ))]
        return ret_msg
