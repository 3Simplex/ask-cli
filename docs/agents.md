---
when_to_read: "Defining or editing an agent profile in assets/agents/*.json."
related: ["states.md", "context-providers.md", "tools.md"]
---
# Agent Profiles

An agent is defined by three components:

1. **Profile** (`assets/agents/<name>.json`) — name, description, context_providers, states, tools
2. **States** (`assets/states/<name>/states.json`) — see `docs/states.md`
3. **Tools** (`assets/tools/*.py`) — see `docs/tools.md`

## Create a Profile

Create `assets/agents/your-agent.json`:

```json
{
  "name": "my-agent",
  "description": "You are... {my_var}",
  "context_providers": {
    "my_var": {
      "command": "echo my_var is the output of this command.",
      "refresh": "always"
    }
  },
  "states": ["template_state", "planning", "action", "review"],
  "tools": ["your-tool", "run", "read", "search", "gc", "set_state"]
}
```

The `description` may reference context providers via `{name}` template syntax
(see `docs/context-providers.md`).

## `ttl_override` & Dynamic State Toggle

Profiles may define `"ttl_override"` for `"reasoning"`, `"tool_result"` (catch-all
for tools), or specific tool names. Values may be:

- `null` (keep forever) or `0` (expire immediately at end of turn) or integer `>= 1`
- `[ttl, priority]` (or `{"ttl": ..., "priority": ...}`), where **lower priority wins**
  (defaults: extension=`1`, state=`2`, agent=`3`; ties prefer extension > state > agent,
  then specific tool key > `"tool_result"`).

`"dynamic_states": {"ttl_override": true|false}` controls whether dynamic states
created via `create_state` may declare their own `ttl_override` map.

## Custom Agent Overrides (`~/.local/share/ask`)

To customize or add an agent without editing the repository, place files in
`~/.local/share/ask/agents/<name>/agent.json` (or `<name>.json`) and/or
`~/.local/share/ask/agents/<name>/states.json` (overrideable via
`custom_agents_dir` in `config.json`). Each file is preferred over the built-in
default of the same name (missing files fall back per-file to built-in assets).

Custom model profiles live in `~/.local/share/ask/models/<name>.json`
(overrideable via `custom_models_dir` in `config.json`) and take precedence over
built-in `assets/models/*.json`.

## Run It

```bash
ask --agent your-agent "hello"
```

<!-- BEGIN GENERATED: agents — do not edit, produced by generate_docs.py -->

| Agent | States | Tools |
| --- | --- | --- |
| ask | idle, planning, action, review, prune | run, search, read, gc, set_state |
| dev | initialization, cleanup | run, read, set_state, search, create_state, delete_state, gc |
| linux | reflex, planning, action, learning | run, search, read, gc, set_state |
<!-- END GENERATED -->

<!-- BEGIN GENERATED: states — do not edit, produced by generate_docs.py -->

| Agent | State |
| --- | --- |
| ask | action |
| ask | idle |
| ask | planning |
| ask | prune |
| ask | review |
| dev | cleanup |
| dev | initialization |
| linux | action |
| linux | learning |
| linux | planning |
| linux | reflex |
<!-- END GENERATED -->
