---
when_to_read: "Persisting or resuming a session, or using -c."
related: ["states.md", "config.md"]
---
# Sessions

Sessions are saved to `~/.local/share/ask/threads/*.json` (overrideable via `threads_dir`
in `config.json`), alongside append-only `.jsonl` audit journals:

```json
{
  "provider": "freetoken",
  "model": "selected_model_id",
  "state": "current_state",
  "messages": [...],
  "dynamic_states": {},
  "tombstoned_states": {},
  "media_permissions": {},
  "skill_sandbox_binds": {}
}
```

Resume a session with `ask -c LAST` or `ask -c <session_name>`. Attach media on the
CLI with repeatable `-m` / `--media <path_or_url>`; per-session `"auto"` multimodal
approvals are persisted in `"media_permissions"`, and `-s` custom-skill bind-mount
approvals are persisted in `"skill_sandbox_binds"` across `-c` resumes.
