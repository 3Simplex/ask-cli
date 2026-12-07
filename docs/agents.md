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

## `reasoning_options` (Reasoning-Level Overlay)

Reasoning levels are model-owned: the matched model profile (`assets/models/*.json`)
decides which levels exist and how they map to the wire. An agent profile may refine
that per key with `"reasoning_options"` — the model profile is the authority, the agent
overlay adjusts it for this agent's tasks:

```json
{
  "name": "my-agent",
  "reasoning_options": {
    "levels": ["none", "medium", "high"],
    "default": "medium",
    "descriptions": {
      "high": "Reserve for multi-file refactors or subtle debugging."
    }
  }
}
```

- `levels`: **subtractive filter** — only levels the current model also offers survive
  (the agent cannot add capability). An entry the model does not offer is dropped with a
  note; an empty intersection falls back to the model's full list with a note. This
  matters because the same agent runs against situational models: keep `levels` to
  levels every model you use in practice supports (all shipped models offer
  `none`/`medium`/`high`; `low` is the one that varies).
- `default`: the resolved default for states that omit `reasoning`, winning over the
  model profile's `options.reasoning_default`. A value the current model does not
  offer is substituted with the nearest offered level (never `none`).
- `descriptions`: per-level "when to use" text overlaid on the model profile's
  `options.reasoning_descriptions`; keys must be offered levels (invalid keys are
  ignored with a note). Presented to the agent through the `create_state` tool schema.

Resolution happens every turn against the currently matched model, so one agent profile
stays valid across backends and thread resume; invalid or unsupported declarations
degrade with a note rather than failing the run (see `docs/states.md` for the full
chain). Evaluator `reasoning_intent` values are code-declared and deliberately bypass
this overlay.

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
