---
when_to_read: "Adding or configuring optional turn/tool extensions in assets/extensions/ or agent/state profiles."
related: ["agents.md", "states.md", "tools.md"]
---
# Extensions

Extensions are optional turn-lifecycle and cross-cutting tool plugins registered
via `@ask_extension` in `assets/extensions/` (auto-discovered on startup).

Unlike `@ask_tool` (JSON tool calls) or `@ask_evaluator` (gates), extensions
hook into prompt instructions, tool schema augmentation, tool execution
middleware (`wrap_tool_call`), assistant reply parsing, and console display.

## Declaring Extensions in Profiles

Declare `"extensions"` in `assets/agents/<name>.json` and optionally override or
disable (`false`) per state in `assets/states/<name>/states.json`:

```json
{
  "extensions": {
    "scratch": {},
    "scope_to_states": {
      "tools": ["run", "read", "search"]
    },
    "ttl": {
      "tools": []
    }
  }
}
```

- **List shorthand:** `"extensions": ["scratch"]` enables extensions with empty `{}` config.
- **State override:** State config merges over agent config; `"scratch": false` disables it in that state.
- **Tool targeting (`BaseToolExtension`):** `"tools"` accepts a list of tool names or `"*"` (with optional `"exclude"`).
  Built-in agent profiles ship with `"ttl": {"tools": []}` (disabled by default; enable in custom agent overrides as needed).

## Block Lifecycles

Extensions persist per-message state inside `msg["blocks"]` (`assets/core/blocks.py`):

- **`scratch`:** Inline `<scratch>...</scratch>` tags are stripped from console display (`format_display`), kept visible only in `origin_state`, and permanently expired (`expired: true`) when leaving that state or when a dynamic state is deleted or overwritten (`create_state`).
- **`scope_to_states`:** Adds an optional `scope_to_states` list parameter to targeted tools. Outside listed states, tool messages stay paired in history as `[Output deferred to state: <states>]`; deleting or overwriting a dynamic state prunes that state from `states` (expiring the block if none remain).
- **`ttl`:** Adds an optional integer `ttl >= 0` parameter to targeted tools (`0` expires immediately at turn end; `N >= 1` counts down only on visible turns and pauses while deferred by `scope_to_states`). Explicit extension `ttl` defaults to priority `1` (winning over unprioritized state/agent `ttl_override` rules). The skills extension's `declaration_ttl` is the exception: it counts **user turns** (one per user message, ticking before the agent loop) rather than assistant messages, so a loaded skill declaration survives a whole tool-heavy turn — see `docs/skills.md`.
- **`skills`:** Injects the skill catalog into the system prompt and gates `skill://` targets on `read`/`run` via per-file trust records (see `docs/skills.md`). Loaded `skill://` reads default to `declaration_ttl` (`3` turns), reset TTL in place if re-read while active and unchanged, and support `"skills_only"` / `"grant"` mutation per agent or state.

## Creating an Extension

Subclass `BaseExtension` or `BaseToolExtension` from `assets.extensions.base`
and decorate with `@ask_extension(name=..., description=...)`.

<!-- BEGIN GENERATED: extensions — do not edit, produced by generate_docs.py -->

| Extension | Purpose |
| --- | --- |
| scope_to_states | Adds optional scope_to_states parameter to targeted tools so outputs are deferred outside listed states. |
| scratch | Ephemeral <scratch>...</scratch> working memory scoped to the current state and hidden from user output. |
| skills | Injects the skill catalog into the system prompt and gates skill:// reads and script runs via per-file trust records. |
| ttl | Adds optional ttl parameter to targeted tools so outputs expire after N turns. |
<!-- END GENERATED -->
