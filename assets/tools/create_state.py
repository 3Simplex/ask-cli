"""Dynamic state creation tool.

Allows the agent to define task-specific states at runtime with custom
context_providers, allowed_tools, system_prompt, and cognitive reasoning intent.
"""

from assets.core.blocks import expire_state_blocks
from assets.core.registry import ask_tool
from assets.core.validation import validate_context_providers, parse_ttl_override_entry

@ask_tool(
    name="create_state",
    description="Create a dynamic state at runtime with custom context, tools, and prompt. The state persists for the current session. Use this to create highly specialized modes of operation for specific tasks.",
    schema_properties={
        "name": {
            "type": "string",
            "description": "Name of the new state. A good name is concise and describes the state's specific purpose. An existing dynamic state with the same name will be overwritten."
        },
        "allowed_tools": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Must be a subset of your agent's total profile tools (not limited to tools currently active in this state). Include 'set_state' to allow transitions out of this state. Customize the toolset to the specific task."
        },
        "description": {
            "type": "string",
            "description": "A brief description of what this state is for, when and why to use it. This appears in your state directory and serves as the routing signal for state transitions."
        },
        "context_providers": {
            "type": "object",
            "description": "Optional runtime context providers (omit when no providers are needed; defaults to none). Each provider can be:\n"
                        "- Shell command: {\"command\": \"shell cmd\", \"refresh\": \"always|state_change\", \"placement\": \"context|system\", \"cache_ttl\": <int>, \"max_chars\": <int>}\n"
                        "- HTTP API: {\"type\": \"api\", \"url\": \"https://...\", \"method\": \"GET\", \"refresh\": \"always|state_change\", \"placement\": \"context|system\", \"cache_ttl\": <int>}\n"
                        "Note: Shell commands run in CWD. Per-provider defaults when omitted: refresh='first_turn', cache_ttl=0 (no caching), and placement='context' when refresh='always' or unreferenced in system_prompt (static references can use 'state_change' + 'system'). Context snapshots are harness-managed and have no expiration ttl. Optionally include a time based refresh cache_ttl: int value."
        },
        "reasoning": {
            "type": "string",
            "enum": ["none", "low", "medium", "high"],
            "description": "Optional cognitive reasoning effort needed for this state (defaults to 'none' if omitted). 'none' disables thinking and uses the model's non-thinking sampling defaults; 'low' to 'high' increase reasoning effort for analysis or planning. Model sampling parameters are configured automatically by the harness."
        },
        "system_prompt": {
            "type": "string",
            "description": "The exact operational instructions for this state. Every declared context_provider MUST be referenced using {variable_name} syntax. Providers supply the raw context; the prompt directs how to interpret it without duplicating effort."
        }
    },
    required=["name", "allowed_tools", "description", "system_prompt"],
)
async def create_state_handler(ctx, agent, args, internal_msgs=None):
    name = args.get("name", "")
    if not name:
        return "Error: No state name provided."

    # Validate: name must not conflict with a predefined (static) state.
    # Re-creating an existing DYNAMIC name is an in-place replace handled by the
    # single agent.dynamic_states[name] = state_config write below.
    static_states = set(agent.states.keys())
    if name in static_states:
        return f"Error: State '{name}' conflicts with a static state."

    # Validate against the agent's overall profile tools, NOT the current state's active tools
    agent_tools = set(agent.profile.get("tools", []))
    raw_allowed_tools = args.get("allowed_tools", [])
    if raw_allowed_tools is None:
        raw_allowed_tools = []
    if not isinstance(raw_allowed_tools, list) or not all(isinstance(t, str) for t in raw_allowed_tools):
        return "Error: allowed_tools must be a list of tool name strings."
    requested_tools = set(raw_allowed_tools)
    if not requested_tools.issubset(agent_tools):
        missing = requested_tools - agent_tools
        return f"Error: Tools {missing} are not available to this agent's profile."

    # Validate and normalize context_providers using shared utility
    providers, providers_note = validate_context_providers(
        args.get("context_providers"), "context_providers"
    )

    raw_reasoning = args.get("reasoning")
    reasoning_val = raw_reasoning.strip() if isinstance(raw_reasoning, str) and raw_reasoning.strip() else None
    # Build the state config without model-specific floats or token budgets
    state_config = {
        "allowed_tools": list(raw_allowed_tools),
        "system_prompt": args.get("system_prompt", ""),
        "context_providers": providers,
        "description": args.get("description", ""),
    }
    # An omitted reasoning is NOT baked in: the agent turn loop resolves it at turn
    # time against the currently matched model (agent default -> model default ->
    # heuristic, with substitution for unsupported levels). Baking a concrete value
    # here would go stale when a thread resumes under a different model.
    if reasoning_val is not None:
        state_config["reasoning"] = reasoning_val

    ttl_note = ""
    raw_ttl_override = args.get("ttl_override")
    if raw_ttl_override is not None:
        if not getattr(agent, "dynamic_ttl_override_enabled", lambda: False)():
            ttl_note = "Note: ttl_override was ignored because dynamic_states.ttl_override is disabled on this agent profile."
        elif not isinstance(raw_ttl_override, dict):
            ttl_note = (
                f"Note: ttl_override arrived as {type(raw_ttl_override).__name__} and was ignored."
            )
        else:
            valid_ttl_targets = {"reasoning", "tool_result"} | agent_tools
            clean_ttl = {}
            ignored_ttl_keys = []
            for k, v in raw_ttl_override.items():
                if not isinstance(k, str) or not k:
                    continue
                if k not in valid_ttl_targets:
                    ignored_ttl_keys.append(k)
                    continue
                ttl_val, prio = parse_ttl_override_entry(v, default_priority=2)
                if isinstance(v, (list, tuple, dict)):
                    clean_ttl[k] = [ttl_val, prio]
                else:
                    clean_ttl[k] = ttl_val
            if clean_ttl:
                state_config["ttl_override"] = clean_ttl
            if ignored_ttl_keys:
                ttl_note = (
                    f"Note: ttl_override keys {ignored_ttl_keys} were ignored "
                    "(only 'reasoning', 'tool_result', and toolkit tools are valid; "
                    "context_providers and context_snapshots are harness-managed)."
                )

    if name in agent.dynamic_states:
        expire_state_blocks(internal_msgs, name, include_scoped_tools=True)
        prev_cfg = agent.dynamic_states.get(name)
        ctx_cache = getattr(agent, "_context_cache", None)
        if isinstance(ctx_cache, dict) and isinstance(prev_cfg, dict):
            prev_providers = prev_cfg.get("context_providers")
            raw_cmds = getattr(agent, "_raw_commands", None) or {}
            state_cmds = getattr(agent, "_state_commands", None) or {}
            static_keys = set(raw_cmds)
            for s_map in state_cmds.values():
                if isinstance(s_map, dict):
                    static_keys.update(s_map)
            if isinstance(prev_providers, dict):
                for key in prev_providers:
                    if key not in static_keys or key in providers:
                        ctx_cache.pop(key, None)

    # Store it in dynamic states
    agent.dynamic_states[name] = state_config

    journal = getattr(ctx, "journal", None)
    if journal:
        journal.record("DYNAMIC_STATE_CREATED", {
            "name": name, "allowed_tools": state_config["allowed_tools"], "reasoning": state_config.get("reasoning"), "turn": getattr(agent, "_turn_count", 0)
        })

    reasoning_echo = state_config["reasoning"] if "reasoning" in state_config else "(default)"
    return (
        f"SUCCESS: Created dynamic state '{name}'.\n"
        f"  Tools: {state_config['allowed_tools']}\n"
        f"  Reasoning: {reasoning_echo}\n"
        f"  Description: {state_config['description']}"
        + (f"\n  {providers_note}" if providers_note else "")
        + (f"\n  {ttl_note}" if ttl_note else "")
    )
