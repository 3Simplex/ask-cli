from dataclasses import asdict

from assets.core.blocks import ContentBlock
from assets.core.registry import ask_extension
from assets.extensions.base import BaseToolExtension


def _parse_ttl_turns(raw_ttl):
    """Parse an optional positive integer turn count from LLM tool arguments."""
    if raw_ttl is None:
        return None
    if isinstance(raw_ttl, bool):
        raise ValueError("Invalid ttl: expected an integer >= 1, got boolean.")
    if isinstance(raw_ttl, int):
        turns = raw_ttl
    elif isinstance(raw_ttl, float) and raw_ttl.is_integer():
        turns = int(raw_ttl)
    elif isinstance(raw_ttl, str):
        cleaned = raw_ttl.strip()
        if not cleaned or cleaned.lower() in ("none", "null"):
            return None
        try:
            turns = int(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid ttl '{raw_ttl}': expected an integer >= 1.") from exc
    else:
        raise ValueError(f"Invalid ttl '{raw_ttl}': expected an integer >= 1.")

    if turns < 1:
        raise ValueError(f"Invalid ttl '{raw_ttl}': must be >= 1.")
    return turns


@ask_extension(
    name="ttl",
    description="Adds optional ttl parameter to targeted tools so outputs expire after N turns.",
)
class TtlExtension(BaseToolExtension):

    default_exclude = {"set_state", "gc", "create_state", "delete_state"}

    def prompt_instructions(self, agent, state_cfg, tools_whitelist, interactive=False):
        if not interactive:
            return ""
        if not any(self.applies_to_tool(t, agent, state_cfg) for t in tools_whitelist):
            return ""
        return (
            "- Expiring Tool Results (`ttl`): Pass optional integer `ttl` (>= 1) on a tool call to expire "
            "that call's result message after N turns in which it is visible (e.g., `ttl=1` for read-once results). "
            "Expired results appear as `[Output expired]`."
        )

    def transform_tool_schema(self, tool_name, schema, agent, state_cfg):
        if not self.applies_to_tool(tool_name, agent, state_cfg):
            return schema
        params = schema.setdefault("function", {}).setdefault("parameters", {})
        props = params.setdefault("properties", {})
        props["ttl"] = {
            "type": "integer",
            "minimum": 1,
            "description": "Optional number of turns (integer >= 1) to keep this tool result message visible before expiring it (e.g. 1 for read-once). Omit to keep indefinitely.",
        }
        return schema

    async def wrap_tool_call(self, tool_name, args, ctx, agent, internal_msgs, call_next):
        state_cfg = agent.dynamic_states.get(agent.state_name) or agent.states.get(agent.state_name, {})
        if not self.applies_to_tool(tool_name, agent, state_cfg):
            return await call_next(args)

        origin_state = getattr(agent, "state_name", None)
        ttl_turns = _parse_ttl_turns(args.pop("ttl", None))

        ret_msg = await call_next(args)

        if ttl_turns is not None:
            if "blocks" in ret_msg and isinstance(ret_msg["blocks"], list):
                for b in ret_msg["blocks"]:
                    b["ttl"] = ttl_turns
                    b["remaining_turns"] = ttl_turns
            else:
                ret_msg["blocks"] = [asdict(ContentBlock(
                    type="tool_result",
                    content=ret_msg.get("content", ""),
                    ttl=ttl_turns,
                    remaining_turns=ttl_turns,
                    origin_state=origin_state,
                    extension=self.name,
                ))]
        return ret_msg
