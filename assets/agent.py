# agent.py
import re
import json
import time
import copy
import asyncio
import hashlib
import uuid
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from . import extensions as _extensions  # noqa: F401 - ensure EXTENSION_REGISTRY populated
from .core.registry import TOOL_REGISTRY, EXTENSION_REGISTRY
from .core.models import ModelResolver
from .core.validation import (
    validate_context_providers,
    safe_merge_mappings,
    normalize_extensions,
    coerce_ttl_turns,
    parse_ttl_override_entry,
    coerce_cache_ttl,
)
from .core.blocks import ContentBlock, project_blocks_for_state, project_reasoning_for_state, expire_state_blocks

# --- gc ID-hallucination scrub (whitelist form; gate mirrored at call sites) ---
_ID_BRACKETED = re.compile(r"\[(?P<tok>(?:usr|ast|msg)_[0-9a-f]{6}|sys)\] ?")
_ID_BARE = re.compile(r"(?<![0-9a-f_])(?:usr|ast|msg)_[0-9a-f]{6}(?![0-9a-f])")
_CODE_SPAN = re.compile(r"(```.*?```|`[^`\n]*`)", re.S)

def _scrub_segment(text, live_ids):
    def _bracket(m):
        return m.group(0) if m.group("tok") in live_ids else ""
    def _bare(m):
        return m.group(0) if m.group(0) in live_ids else ""
    text = _ID_BRACKETED.sub(_bracket, text)
    text = _ID_BARE.sub(_bare, text)
    return text

def scrub_hallucinated_ids(content, live_ids):
    """Strip ID-shaped tokens that are NOT in live_ids, outside code spans.
    A fabricated reference dies; a real one (matching a live message id) survives.
    Bracketed removal consumes one trailing space; bare removal leaves spacing."""
    if not content:
        return content
    if isinstance(content, list):
        cleaned = []
        for item in content:
            if isinstance(item, dict) and (item.get("type") == "text" or "text" in item) and isinstance(item.get("text"), str):
                cleaned.append({**item, "text": scrub_hallucinated_ids(item["text"], live_ids)})
            else:
                cleaned.append(item)
        return cleaned
    if not isinstance(content, str):
        return content
    parts = _CODE_SPAN.split(content)
    return "".join(
        p if i % 2 else _scrub_segment(p, live_ids)
        for i, p in enumerate(parts)
    )


class Agent:
    def _truncate_provider_output(self, text: str, max_chars: Optional[int] = None) -> str:
        if isinstance(max_chars, int) and not isinstance(max_chars, bool) and max_chars > 0:
            cap = max_chars
        else:
            ctx = getattr(self, "ctx", None)
            budget = ctx.get_token_budget() if (ctx and hasattr(ctx, "get_token_budget")) else 8000
            cap = min(max(500, int(budget * 2.5)), 24000)
        if len(text) > cap:
            return text[:cap] + f"\n[TRUNCATED: {len(text) - cap} chars omitted]"
        return text

    async def _resolve_cmd(self, cmd: str, max_chars: Optional[int] = None) -> str:
        if not cmd: return ""
        try:
            result = await asyncio.to_thread(
                subprocess.check_output,
                cmd, shell=True, stderr=subprocess.DEVNULL, text=True, timeout=10
            )
            return self._truncate_provider_output(result.strip(), max_chars=max_chars)
        except Exception as e:
            return f"[cmd_error] {e}"

    async def _resolve_api(self, cfg: dict) -> str:
        import requests
        url = cfg.get("url", cfg.get("endpoint", ""))
        if not url: return ""
        max_chars = cfg.get("max_chars")

        # If it's a relative path, assume it's for the local LLM server
        if url.startswith("/"):
            # Strip /v1 if present so we can hit root endpoints like /props
            base_url = self.ctx.config.get("api_base", "").removesuffix("/v1")
            url = base_url + url

        method = cfg.get("method", "GET").upper()
        headers = cfg.get("headers", {})
        payload = cfg.get("payload")
        extract = cfg.get("extract", "")

        try:
            r = await asyncio.to_thread(
                requests.request, method, url, headers=headers, json=payload, timeout=5
            )
            r.raise_for_status()
            data = r.json()

            # Simple JSON path extractor (e.g., "data[0].id" or "default_generation_settings.n_ctx")
            if extract:
                parts = extract.replace('[', '.').replace(']', '').split('.')
                for part in parts:
                    if not part: continue
                    if isinstance(data, dict):
                        data = data.get(part)
                    elif isinstance(data, list):
                        try: data = data[int(part)]
                        except (ValueError, IndexError): return ""
                    else:
                        return ""

            out = str(data) if data is not None else ""
            return self._truncate_provider_output(out, max_chars=max_chars)
        except Exception as e:
            return f"[api_error] {e}"

    async def _resolve_context(self) -> dict:
        self._turn_count += 1
        now = time.time()
        resolved = {}

        dynamic_state_cfg = self.dynamic_states.get(self.state_name, {})

        # Validate and normalize context_providers using shared utility
        # This prevents TypeError: 'str' object is not a mapping when {**x} is used
        validated_dynamic_providers, _ = validate_context_providers(
            dynamic_state_cfg.get("context_providers")
        )

        # Provider tables may be absent OR present-but-not-a-mapping (an LLM-authored
        # dynamic state can carry context_providers: ""). Use safe_merge_mappings
        # which coerces any non-mapping to {} before merging.
        all_providers = safe_merge_mappings(
            self._raw_commands,
            self._state_commands.get(self.state_name, {}),
            validated_dynamic_providers
        )

        desc_template = str((getattr(self, "profile", None) or {}).get("description", ""))
        state_cfg = dynamic_state_cfg or (getattr(self, "states", None) or {}).get(self.state_name, {}) or {}
        state_template = str(state_cfg.get("system_prompt", ""))

        placements: Dict[str, str] = {}
        for key, cfg in all_providers.items():
            if not isinstance(cfg, dict):
                continue
            explicit = cfg.get("placement")
            if explicit in ("system", "context"):
                placements[key] = explicit
            elif cfg.get("refresh") == "always":
                placements[key] = "context"
            elif f"{{{key}}}" in desc_template or f"{{{key}}}" in state_template:
                placements[key] = "system"
            else:
                placements[key] = "context"

        async def resolve_one(key, cfg):
            if not isinstance(cfg, dict):
                return key, ""
            # Default to 'shell' if not specified for backward compatibility
            ptype = cfg.get("type", "shell")
            policy = cfg.get("refresh", "first_turn")
            ttl = coerce_cache_ttl(cfg.get("cache_ttl", 0))

            # 1. Check cache
            if key in self._context_cache:
                cached = self._context_cache[key]
                if ttl > 0 and now - cached["expires"] < ttl:
                    return key, cached["result"]

            # 2. Check policy
            should_run = False
            if isinstance(policy, str):
                should_run = (policy == "always") or \
                            (policy == "first_turn" and self._turn_count == 1) or \
                            (policy == "state_change" and self._last_state != self.state_name)
            elif isinstance(policy, list):
                should_run = (self.state_name in policy)

            # 3. Execute & cache
            if should_run:
                if ptype == "shell":
                    val = await self._resolve_cmd(cfg.get("command", ""), max_chars=cfg.get("max_chars"))
                elif ptype == "api":
                    val = await self._resolve_api(cfg)
                else:
                    val = f"[error] unknown provider type: {ptype}"

                self._context_cache[key] = {"result": val, "expires": now}
                return key, val
            return key, self._context_cache.get(key, {}).get("result", "")

        tasks = [resolve_one(k, v) for k, v in all_providers.items()]
        results = await asyncio.gather(*tasks)

        # Build the final dict and inject in-memory runtime variables
        self._context_placements = placements
        self._context_configs = all_providers
        final_context = {k: v for k, v in results}
        final_context["current_tokens"] = str(getattr(self.ctx, "current_tokens", 0))
        final_context["max_context"] = str(getattr(self.ctx, "max_tokens", 8192))
        final_context["current_model"] = str(self.ctx.config.get("model", "unknown"))

        return final_context

    def sync_context_snapshots(self, internal_msgs: Optional[list], fresh_ctx: Optional[dict]) -> Optional[Dict[str, Any]]:
        """Append a single coalesced context snapshot for any changed context-placed provider.

        Unchanged providers age naturally in place (preserving KV prefix cache).
        """
        if internal_msgs is None or not isinstance(fresh_ctx, dict):
            return None

        placements = getattr(self, "_context_placements", None) or {}
        configs = getattr(self, "_context_configs", None) or {}
        hashes = getattr(self, "_last_context_hashes", None)
        if hashes is None:
            hashes = {}
            self._last_context_hashes = hashes

        changed: Dict[str, str] = {}
        new_hashes: Dict[str, str] = {}
        for key, place in placements.items():
            if place != "context" or key not in fresh_ctx:
                continue
            val = str(fresh_ctx.get(key, ""))
            digest = hashlib.sha256(val.encode("utf-8", errors="replace")).hexdigest()
            if hashes.get(key) != digest:
                changed[key] = val
                new_hashes[key] = digest

        if not changed:
            return None

        hashes.update(new_hashes)
        for prev in internal_msgs:
            if prev.get("gc") or prev.get("tombstone") or prev.get("role") != "context":
                continue
            prev_providers = prev.get("providers") or []
            for blk in prev.get("blocks") or []:
                if blk.get("expired"):
                    continue
                blk_provider = blk.get("provider")
                if not blk_provider:
                    content = blk.get("content")
                    if isinstance(content, str) and content.startswith("["):
                        header = content.split("\n", 1)[0]
                        if header.endswith("]"):
                            blk_provider = header[1:-1]
                    if not blk_provider and len(prev_providers) == 1:
                        blk_provider = prev_providers[0]
                if blk_provider in changed:
                    blk["expired"] = True

        blocks = []
        sections = []
        for key, val in changed.items():
            section = f"[{key}]\n{val}"
            sections.append(section)
            blocks.append({
                "type": "tool_result",
                "provider": key,
                "content": section + "\n\n",
                "states": None,
                "ttl": None,
                "origin_state": getattr(self, "state_name", "none"),
                "extension": "context_provider",
                "visible_to_user": False,
                "expired": False,
                "remaining_turns": None,
            })

        snapshot_msg = {
            "id": f"ctx_{uuid.uuid4().hex[:6]}",
            "role": "context",
            "synthetic_context": True,
            "call_id": f"call_ctx_{uuid.uuid4().hex[:8]}",
            "providers": list(changed.keys()),
            "origin_state": getattr(self, "state_name", "none"),
            "gc": False,
            "content": "\n\n".join(sections),
            "blocks": blocks,
        }

        # Keep an unanswered user query as the final prompt turn when entering from user input
        if internal_msgs and internal_msgs[-1].get("role") == "user":
            internal_msgs.insert(len(internal_msgs) - 1, snapshot_msg)
        else:
            internal_msgs.append(snapshot_msg)
        journal = getattr(getattr(self, "ctx", None), "journal", None)
        if journal:
            journal.record("CONTEXT_SNAPSHOT_INJECTED", {
                "id": snapshot_msg["id"],
                "call_id": snapshot_msg["call_id"],
                "providers": snapshot_msg["providers"],
                "content_chars": len(snapshot_msg["content"]),
                "state": getattr(self, "state_name", "none"),
                "turn": getattr(self, "_turn_count", 0),
            })
        return snapshot_msg

    def gc_active(self) -> bool:
        """True iff the active state grants the gc tool (static or dynamic)."""
        all_states = {**self.states, **self.dynamic_states}
        cfg = all_states.get(self.state_name) or {}
        return "gc" in cfg.get("allowed_tools", [])

    def is_tool_allowed(self, tool_name: str) -> bool:
        """Effective per-state tool whitelist: the single source of truth.

        Mirrors get_api_payload's assembly rule: an uninitialized agent may
        only set_state; otherwise the active state's allowed_tools (dynamic
        shadows static) intersected with the agent profile's tools."
        """
        if self.state_name not in self.states and self.state_name not in self.dynamic_states:
            if tool_name == "set_state":
                return True
            state_cfg = {"reasoning": "none"}
        else:
            active = self.dynamic_states.get(self.state_name) or self.states.get(self.state_name) or {}
            if tool_name in active.get("allowed_tools", []) and tool_name in self.profile.get("tools", []):
                return True
            state_cfg = active
        for ext in self.get_active_extensions(state_cfg):
            if tool_name in ext.granted_tools(self, state_cfg):
                return True
        return False

    def dynamic_ttl_override_enabled(self) -> bool:
        """True iff the agent profile permits dynamic states to define ttl_override."""
        profile = getattr(self, "profile", None) or {}
        dyn = profile.get("dynamic_states")
        if isinstance(dyn, dict):
            return bool(dyn.get("ttl_override", False))
        return False

    def ttl_override(
        self,
        target: str,
        extension_ttl: Optional[int] = None,
        extension_priority: int = 1,
    ) -> Optional[int]:
        """Resolve effective turn-based TTL for 'reasoning' or a tool name.

        Candidates are ranked by (priority, source_rank, specificity) — lower wins:
          - Default priorities: extension=1, state=2, agent=3.
          - source_rank: extension=0, state=1, agent=2.
          - specificity: exact target key=0, 'tool_result' catch-all=1 (non-reasoning only).
        """
        candidates = []
        if extension_ttl is not None and not isinstance(extension_ttl, bool) and isinstance(extension_ttl, int) and extension_ttl >= 0:
            candidates.append((extension_priority, 0, 0, extension_ttl))

        profile = getattr(self, "profile", None) or {}
        state_cfg = None
        is_dynamic_state = False
        state_name = getattr(self, "state_name", None)
        if state_name:
            states = getattr(self, "states", None) or {}
            dynamic_states = getattr(self, "dynamic_states", None) or {}
            if state_name in dynamic_states:
                state_cfg = dynamic_states.get(state_name) or {}
                is_dynamic_state = True
            else:
                state_cfg = states.get(state_name) or {}

        if state_cfg and (not is_dynamic_state or self.dynamic_ttl_override_enabled()):
            state_map = safe_merge_mappings(state_cfg.get("ttl_override"))
            if target in state_map:
                ttl_val, prio = parse_ttl_override_entry(state_map[target], default_priority=2)
                candidates.append((prio, 1, 0, ttl_val))
            if target != "reasoning" and "tool_result" in state_map:
                ttl_val, prio = parse_ttl_override_entry(state_map["tool_result"], default_priority=2)
                candidates.append((prio, 1, 1, ttl_val))

        profile_map = safe_merge_mappings(profile.get("ttl_override"))
        if target in profile_map:
            ttl_val, prio = parse_ttl_override_entry(profile_map[target], default_priority=3)
            candidates.append((prio, 2, 0, ttl_val))
        if target != "reasoning" and "tool_result" in profile_map:
            ttl_val, prio = parse_ttl_override_entry(profile_map["tool_result"], default_priority=3)
            candidates.append((prio, 2, 1, ttl_val))

        if not candidates:
            return None
        _, _, _, winning_ttl = min(candidates, key=lambda c: (c[0], c[1], c[2]))
        return winning_ttl

    def get_active_extensions(self, state_cfg: Dict[str, Any] = None) -> list:
        """Resolve active extension instances from agent profile + active state."""
        profile = getattr(self, "profile", None) or {}
        if state_cfg is None:
            states = getattr(self, "states", None) or {}
            dynamic_states = getattr(self, "dynamic_states", None) or {}
            state_name = getattr(self, "state_name", "none")
            state_cfg = dynamic_states.get(state_name) or states.get(state_name) or {}

        merged = {}
        for ext_name, ext_cfg in normalize_extensions(profile.get("extensions")).items():
            if ext_cfg is not None:
                merged[ext_name] = ext_cfg

        state_raw = state_cfg.get("extensions") if isinstance(state_cfg, dict) else None
        for ext_name, ext_cfg in normalize_extensions(state_raw).items():
            if ext_cfg is None:
                merged.pop(ext_name, None)
            elif ext_name in merged:
                merged[ext_name] = {**merged[ext_name], **ext_cfg}
            else:
                merged[ext_name] = ext_cfg

        instances = []
        for ext_name, ext_cfg in merged.items():
            entry = EXTENSION_REGISTRY.get(ext_name)
            if entry:
                instances.append(entry["extension_class"](ext_name, ext_cfg))
        return instances

    def _inject_ids_inline(self, messages):
        """Prepend message IDs inline to each message's content when gc is available.
        This gives the agent direct, unambiguous references to messages by ID.
        """
        all_states = {**self.states, **self.dynamic_states}
        if self.state_name not in all_states:
            return messages
        state_cfg = all_states[self.state_name]
        if "gc" not in state_cfg.get("allowed_tools", []):
            return messages

        for m in messages:
             if m.get("gc") or m.get("synthetic_context") or m.get("role") == "context":
                 continue
             mid = m.get("id")
             content = m.get("content")
             if not mid or not content:
                 continue
             if isinstance(content, list):
                 injected = False
                 for item in content:
                     if isinstance(item, dict) and (item.get("type") == "text" or "text" in item) and isinstance(item.get("text"), str):
                         item["text"] = f"[{mid}] {item['text']}"
                         injected = True
                         break
                 if not injected:
                     content.insert(0, {"type": "text", "text": f"[{mid}] "})
             elif isinstance(content, str):
                 m["content"] = f"[{mid}] {content}"
        return messages

    def __init__(self, ctx, agent_name="ask"):
        from rich.console import Console
        self.ctx = ctx
        data_dir = getattr(ctx, "data_dir", None)
        custom_agents_dir = getattr(ctx, "custom_agents_dir", None)
        if custom_agents_dir is None and data_dir is not None:
            custom_agents_dir = Path(data_dir) / "agents"

        def _resolve_paths(name: str):
            custom_dir = (Path(custom_agents_dir) / name) if custom_agents_dir else None
            if custom_dir:
                p_agent = custom_dir / "agent.json"
                p_named = custom_dir / f"{name}.json"
                custom_profile = p_agent if p_agent.exists() else (p_named if p_named.exists() else None)
            else:
                custom_profile = None
            builtin_profile = ctx.base_dir / "agents" / f"{name}.json"
            p_path = custom_profile if custom_profile is not None else builtin_profile

            custom_states = (custom_dir / "states.json") if custom_dir else None
            builtin_states = ctx.base_dir / "states" / name / "states.json"
            s_path = custom_states if (custom_states and custom_states.exists()) else builtin_states
            return p_path, s_path

        profile_path, states_path = _resolve_paths(agent_name)
        if not profile_path.exists():
            Console().print(f"[bold yellow]Warning: Agent profile '{agent_name}' not found. Falling back to 'ask'.[/bold yellow]")
            agent_name = "ask"
            profile_path, states_path = _resolve_paths(agent_name)

        self.name = agent_name
        self.state_name = "none" # Default to 'none' for a fresh initialization
        self._last_state = None
        self._turn_count = 0
        self._context_cache = {}
        self._last_context_hashes = {}
        self._context_placements = {}
        self._context_configs = {}

        with open(profile_path) as f:
            self.profile = json.load(f)
        if states_path.exists():
            with open(states_path) as f:
                self.states = json.load(f)
        else:
            self.states = {}

        self.context = {}
        if self.ctx.active_routine:
            self.context["active_routine"] = self.ctx.active_routine

        self._raw_commands = self.profile.get("context_providers", self.profile.get("context_commands", {}))
        self._state_commands = {
            name: cfg.get("context_providers", cfg.get("context_commands", {}))
            for name, cfg in self.states.items()
        }

        # Dynamic states: created at runtime by the agent
        self.dynamic_states = {}
        self.tombstoned_states = {}

    def _resolve_model_meta(self) -> dict:
        """Best-effort model capability map (cached, offline-safe, no hot-path I/O).

        Prefers the on-disk model directory (config.models_dir / model) via the
        pure ModelResolver.inspect(); when it is not resolvable (e.g. remote
        OpenAI endpoints) neutral defaults are used so the plain dialect wins.
        Server context is folded from the already-known ctx.max_tokens.
        """
        cache = getattr(self, "_model_meta_cache", None)
        if cache is None:
            cache = {}
            self._model_meta_cache = cache

        model = ((self.ctx.config.get("model") if self.ctx else None) or "")
        if model in cache:
            return cache[model]

        base = ModelResolver.default_metadata()
        try:
            import os
            from pathlib import Path
            driver_cfg = getattr(self.ctx.driver, "config", {}) if self.ctx else {}
            models_dir = driver_cfg.get("models_dir") or (self.ctx.config.get("models_dir") if self.ctx else "")
            if models_dir and model:
                candidate = Path(os.path.expanduser(models_dir)) / model
                if candidate.is_dir():
                    base = ModelResolver.inspect(candidate)
                else:
                    cand_alias = Path(os.path.expanduser(models_dir)) / model.replace(":", "_")
                    if cand_alias.is_dir():
                        base = ModelResolver.inspect(cand_alias)
        except Exception:
            pass

        try:
            if self.ctx and getattr(self.ctx, "max_tokens", 0):
                base = ModelResolver.merge_server_metadata(base, n_ctx=self.ctx.max_tokens)
        except Exception:
            pass

        cache[model] = base
        return base

    async def get_api_payload(self, messages, fresh_ctx, interactive=False):
        # 1. Deepcopy so we don't pollute internal_msgs permanently
        messages = copy.deepcopy(messages)

        # Filter tombstoned/gc messages
        active_msgs = [m for m in messages if not m.get("gc") and not m.get("tombstone")]

        # Bidirectional Tool-Call Pairing Invariant (Prevents OpenAI 400 Bad Request)
        live_parent_call_ids = {
            tc.get("id") for m in active_msgs
            if m.get("role") == "assistant" and "tool_calls" in m
            for tc in m.get("tool_calls", []) if tc.get("id")
        }
        live_tool_resp_ids = {
            m.get("tool_call_id") for m in active_msgs
            if m.get("role") == "tool" and m.get("tool_call_id")
        }
        valid_call_ids = live_parent_call_ids & live_tool_resp_ids

        paired_msgs = []
        for m in active_msgs:
            role = m.get("role")
            if role == "assistant" and "tool_calls" in m:
                valid_calls = [tc for tc in m["tool_calls"] if tc.get("id") in valid_call_ids]
                if valid_calls:
                    m["tool_calls"] = valid_calls
                    paired_msgs.append(m)
                elif m.get("content"):
                    m.pop("tool_calls", None)
                    paired_msgs.append(m)
                # Drop assistant message if it has no content and all tool calls were orphaned
            elif role == "tool":
                if m.get("tool_call_id") in valid_call_ids:
                    paired_msgs.append(m)
            else:
                paired_msgs.append(m)

        messages = paired_msgs

        placements = getattr(self, "_context_placements", None) or {}
        sys_ctx = dict(fresh_ctx)
        for key, place in placements.items():
            if place == "context" and key in sys_ctx:
                sys_ctx[key] = f"[Provided in context snapshot: {key}]"

        def _safe_format(text, ctx_data):
            def _repl(m):
                k = m.group(1)
                return str(ctx_data[k]) if k in ctx_data else m.group(0)
            return re.sub(r"\{([a-zA-Z0-9_.-]+)\}", _repl, str(text))

        def _apply_templates(target, ctx_data):
            if isinstance(target, dict):
                return {k: (_apply_templates(v, ctx_data) if isinstance(v, (dict, list)) else
                            _safe_format(v, ctx_data) if isinstance(v, str) else v)
                        for k, v in target.items()}
            elif isinstance(target, list):
                return [_apply_templates(i, ctx_data) for i in target]
            return target

        # If uninitialized, strictly limit tools to 'set_state'
        if self.state_name not in self.states and self.state_name not in self.dynamic_states:
            tools_whitelist = ["set_state"]
            state_prompt = "You are currently uninitialized (state: 'none')."
            templated_state = {"reasoning": "none"}
        else:
            raw_state = self.dynamic_states.get(self.state_name) or self.states.get(self.state_name, {})
            templated_state = _apply_templates(raw_state, sys_ctx)
            state_tools = templated_state.get("allowed_tools", [])
            agent_whitelist = self.profile.get("tools", [])
            tools_whitelist = [t for t in state_tools if t in agent_whitelist]
            state_prompt = templated_state.get("system_prompt", "")

        active_extensions = self.get_active_extensions(templated_state)
        if interactive:
            for ext in active_extensions:
                for granted in ext.granted_tools(self, templated_state):
                    if granted in TOOL_REGISTRY and granted not in tools_whitelist:
                        tools_whitelist.append(granted)

        # Turn the state's cognitive intent ("reasoning": none|low|medium|high) into a
        # driver-agnostic GenerationSpec. The matched model profile is the sole authority
        # for sampling (temperature, top_p, presence_penalty) and template kwargs; no
        # per-state sampling value is passed to resolve(). Drivers serialize the spec in
        # their own dialect, so no raw budget/intent key ever reaches an engine.
        # Resolution happens at turn time against the currently matched model: an omitted
        # intent falls back to the agent/model resolved default, and a declared level the
        # current model does not offer is substituted with the nearest offered level
        # (never 'none') — so one agent stays valid across backends and thread resume.
        model_name = (self.ctx.config.get("model") if self.ctx else "") or ""
        custom_models_dir = getattr(self.ctx, "custom_models_dir", None) if self.ctx else None
        model_meta = self._resolve_model_meta()
        reasoning_intent, r_notes = ModelResolver.resolve_state_reasoning(
            model_name=model_name,
            state_reasoning=templated_state.get("reasoning"),
            reasoning_options=self.profile.get("reasoning_options"),
            model_meta=model_meta,
            custom_models_dir=custom_models_dir,
            state_name=self.state_name,
        )
        for note in r_notes:
            journal = getattr(getattr(self, "ctx", None), "journal", None)
            if journal:
                journal.record("REASONING_LEVEL_ADJUSTED", {"state": self.state_name, "note": note, "turn": getattr(self, "_turn_count", 0)})
            try:
                from rich.console import Console
                Console().print(f"[yellow]reasoning:[/yellow] {note}")
            except Exception:
                pass
        spec = ModelResolver.resolve(
            model_target=model_name,
            reasoning_intent=reasoning_intent,
            remaining_tokens=(self.ctx.get_token_budget() if getattr(self.ctx, "get_token_budget", None) else 2048),
            safety_buffer=0,
            model_meta=model_meta,
            custom_models_dir=custom_models_dir,
        )
        self._last_spec = spec

        # Dynamic Block Projection: Filter blocks based on active state & TTL
        projected = []
        for m in messages:
            if "blocks" in m and isinstance(m["blocks"], list):
                is_tool = (m.get("role") == "tool")
                visible_text = project_blocks_for_state(m["blocks"], self.state_name, is_tool_msg=is_tool)
                reasoning_text = (
                    project_reasoning_for_state(m["blocks"], self.state_name)
                    if (m.get("role") == "assistant" and spec.supports_thinking)
                    else ""
                )
                if not visible_text and not reasoning_text and not m.get("tool_calls") and not is_tool:
                    continue
                if m.get("role") == "context" and isinstance(m.get("providers"), list):
                    live_providers = []
                    for idx, b in enumerate(m["blocks"]):
                        if b.get("expired"):
                            continue
                        allowed_states = b.get("states")
                        if allowed_states is not None and self.state_name not in allowed_states:
                            continue
                        if b.get("ttl") == "state_exit" and b.get("origin_state") != self.state_name:
                            continue
                        p_name = b.get("provider")
                        if not p_name:
                            b_content = b.get("content")
                            if isinstance(b_content, str) and b_content.startswith("["):
                                header = b_content.split("\n", 1)[0]
                                if header.endswith("]"):
                                    p_name = header[1:-1]
                            if not p_name and len(m["blocks"]) == len(m["providers"]):
                                p_name = m["providers"][idx]
                        if p_name and p_name not in live_providers:
                            live_providers.append(p_name)
                    m["providers"] = live_providers
                m["content"] = visible_text
                if reasoning_text:
                    m["reasoning_content"] = reasoning_text
                else:
                    m.pop("reasoning_content", None)
            elif not spec.supports_thinking:
                m.pop("reasoning_content", None)
            projected.append(m)

        messages = projected

        ext_notes = [
            note.strip()
            for ext in active_extensions
            if (note := ext.prompt_instructions(self, templated_state, tools_whitelist, interactive=interactive))
            and note.strip()
        ]
        ext_section = ("### ACTIVE EXTENSIONS (Syntax & Tool Modifiers — NOT callable tools) ###\n" + "\n".join(ext_notes) + "\n\n") if ext_notes else ""

        # Inject instructions into the system message dynamically
        system_msg_index = next((i for i, m in enumerate(messages) if m["role"] == "system"), None)
        if system_msg_index is not None:
            # 2. Strip previous instructions BEFORE format_map to avoid KeyErrors from injected code/JSON
            raw_content = messages[system_msg_index]["content"]
            clean_base_raw = raw_content.split("### STATE ARCHITECTURE")[0].split("### ACTIVE EXTENSIONS")[0].strip()

            # 3. Format safely on the clean template
            clean_base = _safe_format(clean_base_raw, sys_ctx)

            # ONLY inject the tool glossary if interactive mode is ON
            if interactive:
                # 1. Build a dynamic map of all states (static + dynamic)
                state_directory = []
                for s_name, s_cfg in self.states.items():
                    s_tools = [t for t in s_cfg.get("allowed_tools", []) if t in self.profile.get("tools", [])]
                    s_desc = s_cfg.get("description", "No description provided.")
                    state_directory.append(f"  - {s_name.upper()}: {s_tools}\n    Purpose: {s_desc}")

                # Dynamic states
                for s_name, s_cfg in self.dynamic_states.items():
                    s_tools = [t for t in s_cfg.get("allowed_tools", []) if t in self.profile.get("tools", [])]
                    s_desc = s_cfg.get("description", "No description provided.")
                    state_directory.append(f"  - {s_name.upper()} (DYNAMIC): {s_tools}\n    Purpose: {s_desc}")

                state_directory_str = "\n".join(state_directory)

                # 2. Build a Tool Glossary so it knows what all tools do
                tool_glossary = []
                glossary_tools = list(self.profile.get("tools", []))
                for t_name in tools_whitelist:
                    if t_name not in glossary_tools:
                        glossary_tools.append(t_name)
                for t_name in glossary_tools:
                    if t_name in TOOL_REGISTRY:
                        fn_schema = TOOL_REGISTRY[t_name]["schema"]["function"]
                        t_desc = fn_schema.get("description", "")
                        tool_glossary.append(f"  - {t_name}: {t_desc}")
                        if t_name not in tools_whitelist:
                            params = fn_schema.get("parameters") or {}
                            props = params.get("properties") or {}
                            req_set = set(params.get("required") or [])
                            for p_name, p_cfg in props.items():
                                p_type = p_cfg.get("type", "any")
                                if p_type == "array" and isinstance(p_cfg.get("items"), dict) and p_cfg["items"].get("type"):
                                    p_type = f"array[{p_cfg['items']['type']}]"
                                if "enum" in p_cfg:
                                    p_type = f"{p_type}: {', '.join(map(str, p_cfg['enum']))}"
                                req_flag = "required" if p_name in req_set else "optional"
                                p_desc = p_cfg.get("description", "").strip()
                                p_line = f"      * {p_name} ({p_type}, {req_flag})"
                                if p_desc:
                                    p_line += f": {p_desc.replace(chr(10), chr(10) + '        ')}"
                                tool_glossary.append(p_line)
                tool_glossary_str = "\n".join(tool_glossary)

                instructions = (f"\n\n### STATE ARCHITECTURE & CAPABILITIES ###\n"
                                f"You operate using distinct compute states. You must use the 'set_state' tool to switch between them to access different tools.\n"
                                f"{state_directory_str}\n\n"
                                f"{ext_section}"
                                f"### TOOL GLOSSARY ###\n"
                                f"{tool_glossary_str}\n\n"
                                f"[CURRENT COMPUTE STATE: {self.state_name.upper()}]\n"
                                f"Tools currently available to you: {tools_whitelist}\n"
                                f"State Instructions: {state_prompt}")

                messages[system_msg_index]["content"] = clean_base + "\n" + instructions
            else:
                # If non-interactive, leave tools out of the prompt entirely
                messages[system_msg_index]["content"] = (clean_base + "\n\n" + ext_section.rstrip()) if ext_section else clean_base

        tools = []
        if interactive:
            for name, entry in [
                (t_name, TOOL_REGISTRY[t_name])
                for t_name in dict.fromkeys(tools_whitelist)
                if t_name in TOOL_REGISTRY
            ]:
                if name in tools_whitelist:
                    # Deep copy the schema so we don't pollute the global registry
                    schema = copy.deepcopy(entry["schema"])

                    # DYNAMIC OVERRIDE: Inject this agent's specific states into the set_state tool
                    if name == "set_state":
                        available_states = list(self.states.keys()) + list(self.dynamic_states.keys())
                        base_desc = schema["function"].get("description", "").strip()
                        avail_note = f"Available states in this session: {', '.join(available_states)}."
                        schema["function"]["description"] = (
                            f"{base_desc} {avail_note}".strip()
                            if base_desc
                            else f"Change compute state. {avail_note}"
                        )
                        schema["function"]["parameters"]["properties"]["state"]["enum"] = available_states

                    # DYNAMIC OVERRIDE: Defang hypnotic trap by injecting total agent profile tools & model reasoning options
                    if name == "create_state":
                        agent_tools = list(self.profile.get("tools", []))
                        props = schema["function"]["parameters"]["properties"]
                        props["allowed_tools"]["items"]["enum"] = agent_tools
                        base_tools_desc = props["allowed_tools"].get("description", "").strip()
                        toolkit_note = f"Available profile toolkit: {', '.join(agent_tools)}."
                        props["allowed_tools"]["description"] = (
                            f"{base_tools_desc} {toolkit_note}".strip()
                            if base_tools_desc
                            else (
                                f"Must be a subset of your agent's total profile toolkit: {', '.join(agent_tools)}. "
                                "Include 'set_state' to allow transitions out of this state."
                            )
                        )
                        model_name = (self.ctx.config.get("model") if self.ctx else "") or ""
                        r_meta = ModelResolver.resolve_reasoning_metadata(
                            model_name,
                            reasoning_options=self.profile.get("reasoning_options"),
                            model_meta=self._resolve_model_meta(),
                            custom_models_dir=custom_models_dir,
                        )
                        reasoning_opts = r_meta["levels"]
                        default_r = r_meta["default"]
                        props["reasoning"]["enum"] = reasoning_opts
                        level_desc = "; ".join(
                            f"'{lvl}': {r_meta['descriptions'][lvl]}"
                            for lvl in reasoning_opts if lvl in r_meta["descriptions"]
                        )
                        base_r_desc = props["reasoning"].get("description", "").strip()
                        runtime_r_clause = f"(defaults to '{default_r}' if omitted; allowed: {', '.join(reasoning_opts)})"
                        if base_r_desc:
                            if re.search(r"\(defaults to '[^']*' if omitted\)", base_r_desc):
                                r_desc = re.sub(
                                    r"\(defaults to '[^']*' if omitted\)",
                                    runtime_r_clause,
                                    base_r_desc,
                                    count=1,
                                )
                            else:
                                r_desc = f"{base_r_desc} Defaults to '{default_r}' if omitted; allowed: {', '.join(reasoning_opts)}."
                            if "none" not in reasoning_opts:
                                r_desc = re.sub(r"'none' disables thinking[^;]*;\s*", "", r_desc)
                        else:
                            if "none" in reasoning_opts:
                                r_desc = (
                                    f"Optional cognitive reasoning effort for this state {runtime_r_clause}. "
                                    "'none' disables thinking and uses the model's non-thinking sampling defaults; "
                                    "higher levels increase reasoning effort automatically."
                                )
                            else:
                                r_desc = (
                                    f"Optional cognitive reasoning effort for this state {runtime_r_clause}. "
                                    "Higher levels increase reasoning effort automatically."
                                )
                        if level_desc:
                            r_desc = f"{r_desc} When to use each level: {level_desc}."
                        props["reasoning"]["description"] = r_desc
                        if self.dynamic_ttl_override_enabled():
                            props["ttl_override"] = {
                                "type": "object",
                                "description": (
                                    "Optional per-target TTL overrides active only while in this dynamic state "
                                    "(omit to inherit agent defaults). Keys may be 'reasoning', 'tool_result' "
                                    "(catch-all), or toolkit tool names — never context_providers or context_snapshots; "
                                    "values may be integer >= 0 (0 expires immediately at turn end), null, or [ttl, priority]."
                                ),
                            }

                    for ext in active_extensions:
                        schema = ext.transform_tool_schema(name, schema, self, templated_state)

                    tools.append(schema)

        # Inject IDs inline into messages (for gc tool)
        messages = self._inject_ids_inline(messages)

        def _fold_context_into_users(msgs):
            pending = []
            out = []
            for msg in msgs:
                if msg.get("role") == "context":
                    txt = str(msg.get("content") or "").strip()
                    if txt:
                        pending.append(txt)
                    continue
                out.append(msg)
            if not pending:
                return out
            block_text = "<acquired_context>\n" + "\n\n".join(pending) + "\n</acquired_context>"
            last_user_idx = next((i for i in range(len(out) - 1, -1, -1) if out[i].get("role") == "user"), None)
            if last_user_idx is not None:
                u_msg = out[last_user_idx]
                u_content = u_msg.get("content", "")
                if isinstance(u_content, list):
                    u_msg["content"] = list(u_content) + [{"type": "text", "text": block_text}]
                elif isinstance(u_content, str) and u_content:
                    u_msg["content"] = f"{u_content}\n\n{block_text}"
                else:
                    u_msg["content"] = block_text
            else:
                out.append({"role": "user", "content": block_text})
            return out

        driver = getattr(self.ctx, "driver", None)
        wire_api = driver.get_wire_api() if (driver and hasattr(driver, "get_wire_api")) else "chat_completions"
        supports_syn_tool = bool(getattr(driver, "supports_synthetic_tool_context", True)) if driver else True
        if not (interactive and supports_syn_tool):
            messages = _fold_context_into_users(messages)

        if driver is not None and wire_api == "responses" and hasattr(driver, "format_responses_payload"):
            payload = driver.format_responses_payload(messages, spec, tools=tools or None)
        else:
            expanded = []
            for msg in messages:
                if msg.get("role") == "context":
                    call_id = msg.get("call_id") or f"call_ctx_{len(expanded)}"
                    expanded.append({
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": "context_snapshot",
                                "arguments": json.dumps({"providers": msg.get("providers") or []}),
                            },
                        }],
                    })
                    expanded.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": "context_snapshot",
                        "content": str(msg.get("content") or "").strip(),
                    })
                else:
                    expanded.append(msg)
            messages = expanded
            if driver is not None:
                payload = driver.format_completion_payload(messages, spec)
            else:
                payload = {
                    "messages": messages,
                    "model": model_name,
                    "temperature": spec.temperature,
                    "top_p": spec.top_p,
                    "max_tokens": spec.max_tokens,
                }
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"

        return payload

    async def transition_to(self, new_state: str, internal_msgs=None) -> tuple[bool, str]:
        journal = getattr(self.ctx, "journal", None)
        current_turn = getattr(self, "_turn_count", 0)

        # Check dynamic states first
        if new_state in self.dynamic_states:
            state_cfg = self.dynamic_states[new_state]
            # Check for evaluator guards in dynamic states
            evaluators = state_cfg.get("evaluators", [])

            if evaluators:
                from assets.core.eval_runner import dispatch_evaluator
                for eval_name in evaluators:
                    result = await dispatch_evaluator(self.ctx, eval_name, {"state": new_state}, self, internal_msgs)
                    if not result.passed:
                        if journal:
                            journal.record("STATE_TRANSITION_BLOCKED", {
                                "from": self.state_name, "to": new_state, "evaluator": eval_name, "reason": result.reasoning, "turn": current_turn
                            })
                        return False, f"Blocked by {eval_name}: {result.reasoning}"

            old_state = self.state_name
            self._last_state = self.state_name
            self.state_name = new_state
            if old_state != new_state:
                expire_state_blocks(internal_msgs, old_state, include_scoped_tools=False)
            if journal:
                journal.record("STATE_TRANSITION", {"from": old_state, "to": new_state, "type": "dynamic", "turn": current_turn})
            return True, "OK"

        # Check static states
        if new_state in self.states:
            state_cfg = self.states[new_state]
            evaluators = state_cfg.get("evaluators", [])

            if evaluators:
                from assets.core.eval_runner import dispatch_evaluator
                for eval_name in evaluators:
                    result = await dispatch_evaluator(self.ctx, eval_name, {"state": new_state}, self, internal_msgs)
                    if not result.passed:
                        if journal:
                            journal.record("STATE_TRANSITION_BLOCKED", {
                                "from": self.state_name, "to": new_state, "evaluator": eval_name, "reason": result.reasoning, "turn": current_turn
                            })
                        return False, f"Blocked by {eval_name}: {result.reasoning}"

            old_state = self.state_name
            self._last_state = self.state_name
            self.state_name = new_state
            if old_state != new_state:
                expire_state_blocks(internal_msgs, old_state, include_scoped_tools=False)
            if journal:
                journal.record("STATE_TRANSITION", {"from": old_state, "to": new_state, "type": "static", "turn": current_turn})
            return True, "OK"

        return False, f"Invalid state '{new_state}'. Valid states: {', '.join(self.states.keys())} + dynamic states."

    def get_all_states(self) -> dict:
        """Return all states (static + dynamic) for serialization."""
        return {**self.states, **self.dynamic_states}

