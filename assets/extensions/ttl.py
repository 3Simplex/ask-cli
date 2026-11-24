from dataclasses import asdict

from assets.core.blocks import ContentBlock
from assets.core.registry import ask_extension
from assets.extensions.base import BaseToolExtension


def _parse_ttl_turns(raw_ttl):
    """Parse an optional non-negative integer turn count from LLM tool arguments."""
    if raw_ttl is None:
        return None
    if isinstance(raw_ttl, bool):
        raise ValueError("Invalid ttl: expected an integer >= 0, got boolean.")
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
            raise ValueError(f"Invalid ttl '{raw_ttl}': expected an integer >= 0.") from exc
    else:
        raise ValueError(f"Invalid ttl '{raw_ttl}': expected an integer >= 0.")

    if turns < 0:
        raise ValueError(f"Invalid ttl '{raw_ttl}': must be >= 0.")
    return turns


@ask_extension(
    name="ttl",
    description="Adds optional ttl parameter to targeted tools so outputs expire after N turns.",
)
class TtlExtension(BaseToolExtension):

    default_exclude = set()

    def prompt_instructions(self, agent, state_cfg, tools_whitelist, interactive=False):
        if not interactive:
            return ""
        if not any(self.applies_to_tool(t, agent, state_cfg) for t in tools_whitelist):
            return ""
        return (
            "- Output Retention (`ttl`): Tool outputs remain in history unless given a finite `ttl` or "
            "removed with `gc`. An integer `ttl=N` (>= 1) keeps the output visible for N turns in states "
            "where it is shown, then permanently replaces it with `[Output expired]`; `ttl=0` expires "
            "immediately at the end of the turn before follow-up reads. Once expired, raw output cannot be "
            "recovered without re-running the call, so retain needed details in assistant text (note that "
            "`<scratch>` also expires on state exit) or re-fetch with an appropriate scope before expiry. "
            "When paired with `scope_to_states`, the `ttl` countdown pauses while masked as "
            "`[Output deferred to state: <states>]` and only ticks down in listed states."
        )

    def transform_tool_schema(self, tool_name, schema, agent, state_cfg):
        if not self.applies_to_tool(tool_name, agent, state_cfg):
            return schema
        params = schema.setdefault("function", {}).setdefault("parameters", {})
        props = params.setdefault("properties", {})
        props["ttl"] = {
            "type": "integer",
            "minimum": 0,
            "description": (
                "Optional turn retention lifetime for this output. Omit to retain indefinitely until pruned "
                "with gc (recommended whenever details may be referenced across follow-up steps or states). "
                "N >= 1 keeps the output visible for N turns in visible states before permanently becoming "
                "[Output expired], so synthesize needed facts into retained text or re-fetch before expiry. "
                "With scope_to_states, the countdown pauses while deferred outside listed states. "
                "0 expires the output immediately at the end of the turn without retaining it."
            ),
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
            ret_msg["_extension_ttl"] = ttl_turns
            if "blocks" in ret_msg and isinstance(ret_msg["blocks"], list):
                for b in ret_msg["blocks"]:
                    b["ttl"] = ttl_turns
                    b["remaining_turns"] = ttl_turns
                    b["expired"] = (ttl_turns == 0)
            else:
                ret_msg["blocks"] = [asdict(ContentBlock(
                    type="tool_result",
                    content=ret_msg.get("content", ""),
                    ttl=ttl_turns,
                    remaining_turns=ttl_turns,
                    origin_state=origin_state,
                    extension=self.name,
                    expired=(ttl_turns == 0),
                ))]
        return ret_msg
