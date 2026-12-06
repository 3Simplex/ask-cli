---
when_to_read: "Wiring a context provider or using {template} substitution / refresh modes."
related: ["agents.md", "states.md"]
---
# Context Providers

Context providers are resolved at runtime and referenced in descriptions and
system prompts via `{name}` template syntax. They are declared in
`assets/agents/*.json` or per-state in `states.json`.

```json
{
  "context_providers": {
    "dir": {
      "command": "pwd",
      "refresh": "always"
    }
  }
}
```

## Refresh Modes

- `always`: run every turn
- `first_turn`: run only on the first turn
- `state_change`: run when the state changes
- `["state1", "state2"]`: run only in the listed states (best used in `agent.json`)

## Placement

Context providers can be placed in either the `system` prompt or the `context` window.

```json
{
  "context_providers": {
    "git_status": {
      "command": "git status",
      "refresh": "always",
      "placement": "context"
    }
  }
}
```

- `system`: (Default) Injected directly into the system prompt via `{name}` template substitution.
- `context`: Injected into the conversation as a synthetic `context_snapshot` tool call/output (for `/responses` API) or folded into the user message (for `/chat/completions` API). This preserves the KV prefix cache for the system prompt.

## Output Limits

You can limit the maximum number of characters returned by a context provider using `max_chars`.

```json
{
  "context_providers": {
    "dir": {
      "command": "find . -type f",
      "max_chars": 5000
    }
  }
}
```

If the output exceeds `max_chars`, it will be truncated and appended with `\n[TRUNCATED: X chars omitted]`.
