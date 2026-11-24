"""
Dynamic state deletion tool.

Allows the agent to clean up dynamic states it created at runtime.
"""
from assets.core.blocks import expire_state_blocks
from assets.core.registry import ask_tool

@ask_tool(
    name="delete_state",
    description="Delete a dynamic state created at runtime.",
    schema_properties={
        "name": {"type": "string", "description": "Name of the dynamic state to delete"}
    }
)
async def delete_state_handler(ctx, agent, args, internal_msgs=None):
    name = args.get("name", "")
    if not name:
        return "Error: No state name provided."

    if name in agent.states:
        return f"Error: State '{name}' is a static state. Cannot delete."

    if name in agent.dynamic_states:
        state_cfg = agent.dynamic_states.pop(name)
        expire_state_blocks(internal_msgs, name, include_scoped_tools=True)
        agent.tombstoned_states[name] = {
            "config": state_cfg,
            "deleted_at_turn": getattr(agent, "_turn_count", 0),
            "deleted_at_state": getattr(agent, "state_name", "unknown")
        }
        journal = getattr(ctx, "journal", None)
        if journal:
            journal.record("DYNAMIC_STATE_DELETED", {"name": name, "turn": getattr(agent, "_turn_count", 0), "state": agent.state_name})
        return f"SUCCESS: Deleted dynamic state '{name}'."

    return f"Error: Dynamic state '{name}' not found."
