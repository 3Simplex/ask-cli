---
when_to_read: "Defining states, transitions, or gating a transition with an evaluator."
related: ["agents.md", "evaluators.md", "extensions.md"]
---
# States

States live in `assets/states/<agent>/states.json` and drive execution: each state
controls the system prompt, available tools, and a **cognitive reasoning intent**
(`none` | `low` | `medium` | `high`). The intent is capability-independent: the matched
model profile under `assets/models/*.json` decides what it means on the wire, so one
state definition works across every backend.

```json
{
  "planning": {
    "description": "Use planning to accomplish goals.",
    "system_prompt": "Use deep reasoning to create or refine a step-by-step plan of actions.",
    "allowed_tools": ["read", "search", "set_state"],
    "reasoning": "high"
  },
  "action": {
    "description": "Use action to follow the plan.",
    "system_prompt": "Take steps to follow the plan, change to review after a step is complete.",
    "allowed_tools": ["run", "search", "read", "set_state"],
    "reasoning": "low"
  },
  "prune": {
    "description": "Use prune to prevent oom by cleaning the history.",
    "system_prompt": "Either use the 'gc' tool on stale messages or get out using 'set_state'.",
    "allowed_tools": ["gc", "set_state"],
    "reasoning": "none",
    "evaluators": ["state_guard"]
  }
}
```

## State Keys

- `system_prompt`: instructions while in this state (may include `{context}` refs)
- `description`: presented in the `set_state` tool list — explain purpose and transition requirements
- `allowed_tools`: which tools are available here
- `reasoning`: cognitive intent for the state — one of the levels the matched model
  profile offers. Omitted or unsupported values are resolved at turn time against the
  currently matched model, in this order: agent profile `reasoning_options.default`
  (if offered) → model profile `options.reasoning_default` (if valid) → heuristic
  (`none` when offered, else the first level). A declared level the current model does
  not offer is **substituted** with the nearest offered level (ties prefer the higher
  rung) and is never substituted to `none`, so a missing option never silently disables
  reasoning; each adjustment prints a console note and journals `REASONING_LEVEL_ADJUSTED`.
  The model profile translates the intent: `supports_thinking` gates whether
  thinking turns on at all, `effort_map` picks the wire effort label, and `sampling.thinking`
  vs `sampling.none` supplies temperature/top_p/presence_penalty. `effort_map` also
  carries per-intent token budgets (`max_tokens`) and soft-timer thresholds (`timeout`).
  Resolution is per-turn, so a state definition stays valid across backends and thread
  resume (dynamic states are stored with an omitted `reasoning` intentionally absent,
  never baked in).
- `temperature`: accepted for backward shape-compatibility but **no longer governs the wire
  value**. Sampling is profile-owned (`assets/models/*.json`, resolved by
  `assets/core/models.py`); a per-state `temperature` is never passed to the resolver
  and should not be relied upon.
- `context_providers`: optional per-state context (see `docs/context-providers.md`)
- `evaluators`: optional list gating entry into this state (see `docs/evaluators.md`)
- `extensions`: optional per-state extension overrides or opt-outs (e.g., `{"scratch": false}`; see `docs/extensions.md`)
- `ttl_override`: optional per-state TTL overrides (`"reasoning"`, `"tool_result"` catch-all,
  or specific tool names) using `int >= 0` (`0` expires immediately at end of turn),
  `null` (keep forever), or `[ttl, priority]`. State entries default to priority `2`
  (between extension=`1` and agent=`3`; lower priority integer wins). `"state_exit"` is
  reserved for `<scratch>` only. Dynamic states may also supply `ttl_override` when
  `"dynamic_states": {"ttl_override": true}` is enabled on the agent profile.
  Active reasoning that is not preserved by the model profile expires immediately.

## Model Profiles (`assets/models/*.json`)

Model capabilities and delimiters are resolved declaratively via `ModelResolver`
(`assets/core/models.py`), preferring user profiles in `~/.local/share/ask/models/`
(overrideable via `custom_models_dir` in `config.json`) over built-in `assets/models/*.json`:

- `effort_map`: maps each reasoning intent (`none`, `low`, `medium`, `high`) to
  `{"effort": "<wire_label>", "max_tokens": <int|null>, "timeout": <seconds|null>}`
  (plain string effort labels are also accepted).
  - `max_tokens`: per-intent completion token budget (clamped to remaining context
    room when `ctx.get_token_budget()` is available). Setting `null` removes the
    artificial budget: base/router drivers omit `max_tokens` from the payload,
    while Gemini/OpenRouter drivers clamp only to their output ceiling.
  - `timeout`: non-blocking **soft timer** in seconds (`null` disables). Exceeding
    it during an agent turn or evaluator call prints a console warning and fires a
    Discord webhook alert (`alert_webhook_url` or `webhook_url`) without stopping
    the running generation.
  - **Budget-exhaustion retry:** On `finish_reason == "length"` in either agent
    turns or evaluators, the truncated output is saved under
    `~/.local/share/ask/eval_debug/` and the user is prompted for a new budget
    (`int`, or `'none'`/`'null'` for unlimited). Confirming updates the active
    custom profile (or clones the matched built-in profile into a model-specific
    file in `custom_models_dir`) and retries immediately. Custom profiles always
    precede built-ins, with exact/more-specific `match` patterns preferred over broad wildcards.
- `options.reasoning`: the levels this model accepts (the capability authority; the
  `create_state` tool enum mirrors it after the agent overlay).
- `options.reasoning_default`: the default reasoning intent when a state (or a
  `create_state` call) omits one. Only consulted when the agent profile declares no
  `reasoning_options.default`; an invalid value is ignored with a note.
- `options.reasoning_descriptions`: `{level: text}` explaining when to use each level.
  Keys must be levels the profile offers (invalid entries are ignored with a note);
  text is concatenated into the `create_state` tool schema so the agent can choose
  deliberately — keep entries concise. Overlaid per level by the agent profile's
  `reasoning_options.descriptions` (see `docs/agents.md`).
- `tokens`: per-function delimiter pair-lists (`"reasoning"`, `"tool_call"`, `"scratch"`),
  supporting multiple tag formats per function, dual-purpose single tokens
  (`["<|tag|>", "<|tag|>"]`), or open-ended prefixes (`["<|tag|>", null]`).
  - `scratch` uses the active model's `"scratch"` pairs (defaulting to `[["<scratch>", "</scratch>"]]`).
  - If an unclosed reasoning block ends in a functional `tool_call`, `ask.py` closes the
    reasoning block by appending its closing token (e.g. `</think>`) and extracts the
    tool call(s) into `tool_calls`.
- `tool_call_format`: fallback inner payload parser (`"auto"` | `"json"` | `"xml"`),
  supporting JSON call objects/arrays and Qwen XML `<function=...><parameter=...>` blocks.
- `multimodal`: per-modality toggles (`"image"`, `"video"`, `"audio"`) set to:
  - `"on"`: always allowed without prompting
  - `"off"`: blocked with an error
  - `"auto"`: prompts the user once per session and persists the choice in the thread file
