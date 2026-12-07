"""Model metadata resolution via declarative profiles and file inspection."""

import os
import copy
import re
import json
import uuid
import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from .validation import CANONICAL_REASONING_LEVELS, canonical_reasoning_levels, nearest_reasoning_level


@dataclass
class GenerationSpec:
    """Driver-agnostic description of a single completion request."""
    temperature: float = 0.7
    top_p: float = 0.95
    max_tokens: Optional[int] = 1024
    soft_timeout: Optional[float] = None
    thinking_enabled: bool = False
    supports_thinking: bool = False
    reasoning_effort: str = "none"
    reasoning_intent: str = "none"
    template_kwargs: Dict[str, Any] = field(default_factory=dict)
    presence_penalty: Optional[float] = None
    tokens: Dict[str, List[Tuple[str, Optional[str]]]] = field(default_factory=dict)
    tool_call_format: str = "auto"
    multimodal: Dict[str, str] = field(default_factory=dict)


class ModelResolver:
    """Loads declarative model profiles from assets/models/ and resolves generation specs."""

    @staticmethod
    def _get_profiles_dir() -> Path:
        if path := os.environ.get("ASK_ASSETS_DIR"):
            return Path(path) / "models"
        return Path(__file__).parent.parent / "models"

    @staticmethod
    def _get_user_profiles_dir(custom_models_dir: Optional[Path] = None) -> Optional[Path]:
        if custom_models_dir is not None:
            return Path(os.path.expanduser(str(custom_models_dir)))
        env_dir = os.environ.get("ASK_CUSTOM_MODELS_DIR")
        if env_dir is not None:
            return Path(os.path.expanduser(env_dir)) if env_dir.strip() else None
        cfg_path = Path.home() / ".local" / "share" / "ask" / "config.json"
        if cfg_path.exists():
            try:
                cfg = json.loads(cfg_path.read_text())
                raw = cfg.get("custom_models_dir")
                if isinstance(raw, str) and raw.strip():
                    return Path(os.path.expanduser(raw.strip()))
            except Exception:
                pass
        return Path.home() / ".local" / "share" / "ask" / "models"

    @classmethod
    def load_profiles_with_source(cls, custom_models_dir: Optional[Path] = None) -> List[Tuple[Dict[str, Any], Optional[Path], bool]]:
        """Load profiles with (profile, path, is_custom), preferring custom user directory."""
        profiles: List[Tuple[Dict[str, Any], Optional[Path], bool]] = []
        seen_names = set()

        u_dir = cls._get_user_profiles_dir(custom_models_dir)
        if u_dir and u_dir.exists():
            for f in sorted(u_dir.glob("*.json")):
                try:
                    prof = json.loads(f.read_text())
                    name = prof.get("name") or f.stem
                    prof.setdefault("name", name)
                    profiles.append((prof, f, True))
                    seen_names.add(name)
                except Exception:
                    pass

        p_dir = cls._get_profiles_dir()
        if p_dir.exists():
            for f in sorted(p_dir.glob("*.json")):
                try:
                    prof = json.loads(f.read_text())
                    name = prof.get("name") or f.stem
                    if name in seen_names:
                        continue
                    profiles.append((prof, f, False))
                except Exception:
                    pass
        return profiles

    @classmethod
    def load_profiles(cls, custom_models_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
        """Load profiles, preferring custom user directory over built-in assets/models/."""
        return [prof for prof, _, _ in cls.load_profiles_with_source(custom_models_dir=custom_models_dir)]

    @classmethod
    def get_profile_with_source(
        cls, model_name: str, custom_models_dir: Optional[Path] = None
    ) -> Tuple[Dict[str, Any], Optional[Path], bool]:
        """Match a model name against profile patterns, returning (profile, path, is_custom)."""
        profiles = cls.load_profiles_with_source(custom_models_dir=custom_models_dir)
        model_clean = (model_name or "").lower()

        # 1. Match specific profiles first; custom always precedes built-in,
        #    and exact/more-specific patterns beat broad wildcards.
        matches = []
        for idx, (prof, path, is_custom) in enumerate(profiles):
            if prof.get("name") == "default":
                continue
            for pattern in prof.get("match", []):
                if fnmatch.fnmatch(model_clean, pattern.lower()):
                    is_exact = 1 if not any(ch in pattern for ch in "*?[") else 0
                    literal_len = len(pattern.replace("*", "").replace("?", ""))
                    matches.append(((1 if is_custom else 0, is_exact, literal_len, -idx), prof, path, is_custom))
                    break
        if matches:
            _, prof, path, is_custom = max(matches, key=lambda item: item[0])
            return prof, path, is_custom

        # 2. Fallback to default profile
        for prof, path, is_custom in profiles:
            if prof.get("name") == "default":
                return prof, path, is_custom

        # 3. Hardcoded fallback if no profiles exist
        return {
            "name": "fallback",
            "supports_thinking": False,
            "options": {"reasoning": ["none"]},
            "sampling": {"default": {"temperature": 0.2, "top_p": 0.9}}
        }, None, False

    @classmethod
    def get_profile(cls, model_name: str, custom_models_dir: Optional[Path] = None) -> Dict[str, Any]:
        """Match a model name against profile patterns, falling back to default.json."""
        return cls.get_profile_with_source(model_name, custom_models_dir=custom_models_dir)[0]

    @staticmethod
    def _resolve_effort_entry(
        profile: Dict[str, Any], intent: str
    ) -> Tuple[Optional[str], bool, Optional[int], Optional[float]]:
        """Extract (wire_effort, has_max_tokens, max_tokens, soft_timeout) from profile.effort_map."""
        effort_map = profile.get("effort_map")
        if not isinstance(effort_map, dict) or not effort_map:
            return None, False, None, None

        raw = effort_map.get(intent)
        effort: Optional[str] = None
        if isinstance(raw, str) and raw:
            effort = raw
        elif isinstance(raw, dict):
            raw_effort = raw.get("effort")
            if isinstance(raw_effort, str) and raw_effort:
                effort = raw_effort

        budget_entry = raw if intent in effort_map else effort_map.get("none")
        if isinstance(budget_entry, dict):
            has_max = "max_tokens" in budget_entry
            raw_max = budget_entry.get("max_tokens")
            if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max > 0:
                max_tok: Optional[int] = raw_max
            else:
                max_tok = None
            raw_to = budget_entry.get("timeout")
            if isinstance(raw_to, (int, float)) and not isinstance(raw_to, bool) and raw_to > 0:
                soft_to: Optional[float] = float(raw_to)
            else:
                soft_to = None
            return effort, has_max, max_tok, soft_to

        return effort, False, None, None

    @classmethod
    def save_budget_override(
        cls,
        model_name: str,
        reasoning_intent: str,
        new_budget: Optional[int],
        custom_models_dir: Optional[Path] = None,
    ) -> Path:
        """Persist a per-reasoning token budget to a custom model profile."""
        u_dir = cls._get_user_profiles_dir(custom_models_dir) or (Path.home() / ".local" / "share" / "ask" / "models")
        u_dir.mkdir(parents=True, exist_ok=True)

        prof, source_path, is_custom = cls.get_profile_with_source(
            model_name, custom_models_dir=custom_models_dir
        )
        updated = copy.deepcopy(prof)

        if is_custom and source_path is not None:
            target_path = source_path
        else:
            clean_id = (model_name or "custom-model").strip()
            safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", clean_id).strip("._") or "custom-model"
            target_path = u_dir / f"{safe_stem}.json"
            if target_path.exists():
                try:
                    updated = json.loads(target_path.read_text())
                except Exception:
                    pass
            updated["name"] = clean_id
            updated["match"] = [clean_id] if model_name else ["*"]
            updated.pop("_provisional", None)

        intent = reasoning_intent or "none"
        effort_map = updated.setdefault("effort_map", {})
        existing = effort_map.get(intent)
        if isinstance(existing, dict):
            existing["max_tokens"] = new_budget
        else:
            if isinstance(existing, str) and existing:
                effort_val = existing
            elif updated.get("supports_thinking", False):
                effort_val = "xhigh" if (intent == "high" and "xhigh" in updated.get("options", {}).get("reasoning", [])) else intent
            else:
                effort_val = "none"
            effort_map[intent] = {
                "effort": effort_val,
                "max_tokens": new_budget,
                "timeout": None,
            }

        target_path.write_text(json.dumps(updated, indent=2) + "\n")
        return target_path

    @staticmethod
    def default_metadata() -> Dict[str, Any]:
        """Baseline metadata used when a model dir / server reports nothing."""
        return {
            "context_length": 8192,
            "supports_thinking": False,
            "thinking_kwargs": [],
            "reasoning_effort_levels": [],
        }

    @staticmethod
    def merge_server_metadata(base_meta: Dict[str, Any], props: Optional[Dict[str, Any]] = None,
                              n_ctx: Optional[int] = None, n_ctx_train: Optional[int] = None
                              ) -> Dict[str, Any]:
        """Fold server-reported context info into metadata (PURE, no I/O)."""
        merged = dict(base_meta)
        merged.setdefault("thinking_kwargs", [])
        merged.setdefault("reasoning_effort_levels", [])
        if props:
            gen = props.get("default_generation_settings", props)
            if isinstance(gen, dict):
                n_ctx = n_ctx or gen.get("n_ctx")
        for candidate in (n_ctx, n_ctx_train):
            try:
                if candidate and int(candidate) > 0:
                    merged["context_length"] = int(candidate)
                    break
            except (TypeError, ValueError):
                continue
        return merged

    @staticmethod
    def normalize_token_pairs(raw: Any) -> List[Tuple[str, Optional[str]]]:
        """Normalize a token definition into a list of (start, end) delimiter pairs.

        Supports:
        - Pair-lists: [["<think>", "</think>"], ["<|t|>", "<|t|>"], ["<p>", None]]
        - Flat pair: ["<think>", "</think>"] or ["<p>", None]
        - Single dual-purpose token: "<|scratch|>" or ["<|scratch|>"]
        - Dict entries: [{"start": "<a>", "end": "</a>"}]
        """
        if not raw:
            return []
        if isinstance(raw, str):
            return [(raw, raw)]
        if isinstance(raw, dict):
            start = raw.get("start")
            if not isinstance(start, str) or not start:
                return []
            end = raw.get("end", start) if "end" in raw else start
            if end is not None and not isinstance(end, str):
                end = None
            return [(start, end)]
        if not isinstance(raw, (list, tuple)):
            return []
        if len(raw) == 2 and isinstance(raw[0], str) and (raw[1] is None or isinstance(raw[1], str)):
            return [(raw[0], raw[1])] if raw[0] else []

        pairs: List[Tuple[str, Optional[str]]] = []
        for item in raw:
            if isinstance(item, str):
                if item:
                    pairs.append((item, item))
            elif isinstance(item, dict):
                start = item.get("start")
                if isinstance(start, str) and start:
                    end = item.get("end", start) if "end" in item else start
                    if end is not None and not isinstance(end, str):
                        end = None
                    pairs.append((start, end))
            elif isinstance(item, (list, tuple)) and item:
                start = item[0]
                if not isinstance(start, str) or not start:
                    continue
                if len(item) == 1:
                    pairs.append((start, start))
                else:
                    end = item[1]
                    if end is not None and not isinstance(end, str):
                        end = None
                    pairs.append((start, end))
        return pairs

    @classmethod
    def get_tokens(
        cls,
        model_name: str,
        function: str,
        default: Any = None,
        custom_models_dir: Optional[Path] = None,
    ) -> List[Tuple[str, Optional[str]]]:
        """Return normalized delimiter pair-list for a named function on model_name."""
        profile = cls.get_profile(model_name, custom_models_dir=custom_models_dir)
        tokens_cfg = profile.get("tokens")
        if isinstance(tokens_cfg, dict) and function in tokens_cfg:
            return cls.normalize_token_pairs(tokens_cfg[function])
        if default is not None:
            return cls.normalize_token_pairs(default)
        return []

    @classmethod
    def get_all_tokens(cls, model_name: str, custom_models_dir: Optional[Path] = None) -> Dict[str, List[Tuple[str, Optional[str]]]]:
        """Return all per-function token pair-lists declared by the matched model profile."""
        profile = cls.get_profile(model_name, custom_models_dir=custom_models_dir)
        tokens_cfg = profile.get("tokens")
        if not isinstance(tokens_cfg, dict):
            return {}
        return {
            k: cls.normalize_token_pairs(v)
            for k, v in tokens_cfg.items()
            if isinstance(k, str) and k
        }

    @classmethod
    def get_multimodal_modes(cls, model_name: str, custom_models_dir: Optional[Path] = None) -> Dict[str, str]:
        """Return normalized per-modality toggles ('on' | 'off' | 'auto')."""
        profile = cls.get_profile(model_name, custom_models_dir=custom_models_dir)
        raw = profile.get("multimodal")
        modes: Dict[str, str] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if not isinstance(k, str) or not k:
                    continue
                mode = str(v).strip().lower()
                modes[k] = mode if mode in ("on", "off", "auto") else "auto"
        return modes

    @classmethod
    def get_multimodal_mode(cls, model_name: str, media_type: str, custom_models_dir: Optional[Path] = None) -> str:
        return cls.get_multimodal_modes(model_name, custom_models_dir=custom_models_dir).get(media_type, "auto")

    @staticmethod
    def iter_token_spans(
        text: str,
        pairs: List[Tuple[str, Optional[str]]],
        case_insensitive: bool = False,
    ) -> List[Tuple[int, int, str]]:
        """Find non-overlapping delimiter spans in document order: (start, end, inner_text)."""
        if not text or not pairs:
            return []
        indexed = [(idx, start, end) for idx, (start, end) in enumerate(pairs) if start]
        if not indexed:
            return []
        indexed.sort(key=lambda item: (-len(item[1]), item[0]))
        branches = []
        for idx, start, end in indexed:
            if end is None:
                branches.append(rf"{re.escape(start)}(?P<g_{idx}>.*)")
            else:
                branches.append(rf"{re.escape(start)}(?P<g_{idx}>.*?){re.escape(end)}")
        flags = re.DOTALL | (re.IGNORECASE if case_insensitive else 0)
        pattern = re.compile("|".join(branches), flags)
        spans: List[Tuple[int, int, str]] = []
        for m in pattern.finditer(text):
            inner = ""
            for k, v in m.groupdict().items():
                if v is not None:
                    inner = v
                    break
            spans.append((m.start(), m.end(), inner))
        return spans

    @classmethod
    def extract_token_spans(
        cls,
        text: str,
        pairs: List[Tuple[str, Optional[str]]],
        case_insensitive: bool = False,
    ) -> Tuple[str, List[str]]:
        """Strip matched delimiter spans from text and return (cleaned_text, extracted_inners)."""
        spans = cls.iter_token_spans(text, pairs, case_insensitive=case_insensitive)
        if not spans:
            return text, []
        parts: List[str] = []
        extracted: List[str] = []
        last_idx = 0
        for start, end, inner in spans:
            if start > last_idx:
                parts.append(text[last_idx:start])
            extracted.append(inner)
            last_idx = end
        if last_idx < len(text):
            parts.append(text[last_idx:])
        return "".join(parts), extracted

    @staticmethod
    def _parse_single_tool_call_payload(inner: str, fmt: str = "auto") -> List[Tuple[str, Dict[str, Any]]]:
        """Parse inner payload of a tool_call delimiter block into [(name, args_dict)]."""
        body = (inner or "").strip()
        if not body:
            return []
        fence = re.match(r"^```(?:json|xml)?\s*(.*?)\s*```$", body, re.DOTALL | re.IGNORECASE)
        if fence:
            body = fence.group(1).strip()

        def _from_json_obj(obj: Any) -> Optional[Tuple[str, Dict[str, Any]]]:
            if not isinstance(obj, dict):
                return None
            name = obj.get("name")
            if not isinstance(name, str) or not name.strip():
                return None
            raw_args = obj["arguments"] if "arguments" in obj else obj.get("parameters", {})
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except Exception:
                    raw_args = {}
            if not isinstance(raw_args, dict):
                raw_args = {}
            return name.strip(), raw_args

        if fmt in ("auto", "json"):
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    call = _from_json_obj(parsed)
                    if call:
                        return [call]
                elif isinstance(parsed, list):
                    calls = [c for item in parsed if (c := _from_json_obj(item)) is not None]
                    if calls:
                        return calls
            except Exception:
                pass

        if fmt in ("auto", "xml"):
            fn_pattern = re.compile(
                r'''<function(?:=([^\s>]+)|\s+name=["']([^"']+)["'])>(.*?)</function>''',
                re.DOTALL | re.IGNORECASE,
            )
            param_pattern = re.compile(
                r'''<parameter(?:=([^\s>]+)|\s+name=["']([^"']+)["'])>(.*?)</parameter>''',
                re.DOTALL | re.IGNORECASE,
            )
            xml_calls: List[Tuple[str, Dict[str, Any]]] = []
            for fn_m in fn_pattern.finditer(body):
                fn_name = (fn_m.group(1) or fn_m.group(2) or "").strip()
                if not fn_name:
                    continue
                params: Dict[str, Any] = {}
                for p_m in param_pattern.finditer(fn_m.group(3)):
                    p_name = (p_m.group(1) or p_m.group(2) or "").strip()
                    if not p_name:
                        continue
                    val = p_m.group(3)
                    if val.startswith("\r\n"):
                        val = val[2:]
                    elif val.startswith("\n"):
                        val = val[1:]
                    if val.endswith("\r\n"):
                        val = val[:-2]
                    elif val.endswith("\n"):
                        val = val[:-1]
                    stripped = val.strip()
                    parsed_val: Any = val
                    if stripped and (
                        stripped.startswith(("{", "["))
                        or stripped in ("true", "false", "null")
                        or re.fullmatch(r"-?\d+(?:\.\d+)?", stripped)
                    ):
                        try:
                            parsed_val = json.loads(stripped)
                        except Exception:
                            parsed_val = val
                    params[p_name] = parsed_val
                xml_calls.append((fn_name, params))
            if xml_calls:
                return xml_calls

        return []

    @classmethod
    def parse_tool_calls(
        cls,
        text: str,
        pairs: List[Tuple[str, Optional[str]]],
        fmt: str = "auto",
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """Extract fallback tool calls wrapped in delimiter pairs into OpenAI tool_calls dicts."""
        spans = cls.iter_token_spans(text, pairs, case_insensitive=False)
        if not spans:
            return text, []
        parts: List[str] = []
        parsed_calls: List[Dict[str, Any]] = []
        last_idx = 0
        removed_any = False
        for start, end, inner in spans:
            calls = cls._parse_single_tool_call_payload(inner, fmt=fmt)
            if calls:
                if start > last_idx:
                    parts.append(text[last_idx:start])
                for fn_name, args_dict in calls:
                    parsed_calls.append({
                        "id": f"call_{uuid.uuid4().hex[:6]}",
                        "type": "function",
                        "function": {
                            "name": fn_name,
                            "arguments": json.dumps(args_dict),
                        },
                    })
                last_idx = end
                removed_any = True
        if not removed_any:
            return text, []
        if last_idx < len(text):
            parts.append(text[last_idx:])
        return "".join(parts).strip(), parsed_calls

    @classmethod
    def extract_trailing_tool_calls_from_reasoning(
        cls,
        reasoning_text: str,
        tool_pairs: List[Tuple[str, Optional[str]]],
        reasoning_pairs: List[Tuple[str, Optional[str]]],
        fmt: str = "auto",
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """If an unclosed reasoning block ends in functional tool call(s), split them out
        and append the closing reasoning token to the reasoning content."""
        if not reasoning_text or not tool_pairs:
            return reasoning_text, []
        trimmed = reasoning_text.rstrip()
        spans = cls.iter_token_spans(trimmed, tool_pairs, case_insensitive=False)
        if not spans:
            return reasoning_text, []

        # Require the reasoning text to end in functional tool call(s) (no trailing prose)
        cursor = len(trimmed)
        trailing_spans: List[Tuple[int, int, List[Tuple[str, Dict[str, Any]]]]] = []
        for start, end, inner in reversed(spans):
            if trimmed[end:cursor].strip():
                break
            calls = cls._parse_single_tool_call_payload(inner, fmt=fmt)
            if not calls:
                break
            trailing_spans.append((start, end, calls))
            cursor = start

        if not trailing_spans:
            return reasoning_text, []

        trailing_spans.reverse()
        parsed_calls: List[Dict[str, Any]] = []
        for _, _, calls in trailing_spans:
            for fn_name, args_dict in calls:
                parsed_calls.append({
                    "id": f"call_{uuid.uuid4().hex[:6]}",
                    "type": "function",
                    "function": {
                        "name": fn_name,
                        "arguments": json.dumps(args_dict),
                    },
                })

        prefix = trimmed[:trailing_spans[0][0]].rstrip()
        close_tok = next((end for _, end in (reasoning_pairs or []) if end), "")
        if close_tok and not prefix.endswith(close_tok):
            closed_reasoning = f"{prefix}\n{close_tok}" if prefix else close_tok
        else:
            closed_reasoning = prefix
        return closed_reasoning, parsed_calls

    @staticmethod
    def inspect(model_dir: Path) -> Dict[str, Any]:
        """Extract parameters from on-disk model files if present."""
        model_dir = Path(model_dir)
        result = {
            "context_length": 8192,
            "supports_thinking": False,
            "thinking_kwargs": [],
            "reasoning_effort_levels": []
        }

        cfg_path = model_dir / "config.json"
        if cfg_path.exists():
            try:
                cfg = json.loads(cfg_path.read_text())
                result["context_length"] = cfg.get("max_position_embeddings") or cfg.get("context_length", 8192)
            except Exception:
                pass

        tmpl = ""
        tok_path = model_dir / "tokenizer_config.json"
        if tok_path.exists():
            try:
                tok = json.loads(tok_path.read_text())
                tmpl = tok.get("chat_template", "")
            except Exception:
                pass
        jinja_path = model_dir / "chat_template.jinja"
        if jinja_path.exists():
            try:
                tmpl = jinja_path.read_text()
            except Exception:
                pass

        if tmpl:
            if "<think>" in tmpl or "enable_thinking" in tmpl or "reasoning_effort" in tmpl:
                result["supports_thinking"] = True
            if "enable_thinking" in tmpl:
                result["thinking_kwargs"].append("enable_thinking")
            if "preserve_thinking" in tmpl:
                result["thinking_kwargs"].append("preserve_thinking")

            efforts = set(re.findall(r'''reasoning_effort\s*==\s*['"]([^'"]+)['"]''', tmpl))
            result["reasoning_effort_levels"] = sorted(list(efforts))

        return result

    @classmethod
    def resolve(
        cls,
        model_target: Any,
        reasoning_intent: Optional[str] = None,
        remaining_tokens: Optional[int] = 2048,
        safety_buffer: int = 1000,
        model_meta: Optional[Dict[str, Any]] = None,
        custom_models_dir: Optional[Path] = None,
    ) -> GenerationSpec:
        """Resolve a model profile and cognitive intent into a GenerationSpec."""
        if isinstance(model_target, dict):
            meta = model_target
            model_name = str(meta.get("model", "") or "")
        else:
            model_name = str(model_target or "")
            meta = model_meta or {}

        profile = cls.get_profile(model_name, custom_models_dir=custom_models_dir)
        intent = reasoning_intent or "none"
        effort_val, has_profile_max, profile_max_tokens, soft_timeout = cls._resolve_effort_entry(profile, intent)

        if has_profile_max:
            if profile_max_tokens is None:
                max_tokens: Optional[int] = None
            elif remaining_tokens is not None:
                ceiling = max(256, int(remaining_tokens) - int(safety_buffer))
                max_tokens = min(profile_max_tokens, ceiling)
            else:
                max_tokens = profile_max_tokens
        elif remaining_tokens is not None:
            max_tokens = max(256, int(remaining_tokens) - int(safety_buffer))
        else:
            max_tokens = None

        supports_thinking = bool(profile.get("supports_thinking", False) or meta.get("supports_thinking", False))
        thinking_enabled = supports_thinking and (intent != "none")

        sampling = profile.get("sampling", {})
        template_kwargs = {}
        reasoning_effort = "none"
        presence_penalty = None

        levels = meta.get("reasoning_effort_levels") or profile.get("options", {}).get("reasoning", [])
        supported_kwargs = meta.get("thinking_kwargs") or list(profile.get("thinking_kwargs", {}).get("enable", {}).keys())

        if thinking_enabled:
            s_cfg = sampling.get("thinking", {"temperature": 1.0, "top_p": 0.95})
            if profile.get("thinking_kwargs", {}).get("enable"):
                template_kwargs = dict(profile["thinking_kwargs"]["enable"])
            else:
                template_kwargs = {}
                if "enable_thinking" in supported_kwargs:
                    template_kwargs["enable_thinking"] = True
                if "preserve_thinking" in supported_kwargs:
                    template_kwargs["preserve_thinking"] = True

            if effort_val:
                reasoning_effort = effort_val
            elif intent == "high" and "xhigh" in levels:
                reasoning_effort = "xhigh"
            elif intent in levels:
                reasoning_effort = intent
            elif "medium" in levels:
                reasoning_effort = "medium"
            else:
                reasoning_effort = "low"
        else:
            s_cfg = sampling.get("none", sampling.get("default", {"temperature": 0.7, "top_p": 0.8}))
            if supports_thinking:
                if profile.get("thinking_kwargs", {}).get("disable"):
                    template_kwargs = dict(profile["thinking_kwargs"]["disable"])
                elif "enable_thinking" in supported_kwargs or supports_thinking:
                    template_kwargs = {"enable_thinking": False}
            presence_penalty = s_cfg.get("presence_penalty")

        raw_tokens = profile.get("tokens")
        tokens = (
            {k: cls.normalize_token_pairs(v) for k, v in raw_tokens.items() if isinstance(k, str) and k}
            if isinstance(raw_tokens, dict)
            else {}
        )
        tool_call_format = str(profile.get("tool_call_format", "auto") or "auto")
        multimodal = cls.get_multimodal_modes(model_name, custom_models_dir=custom_models_dir)

        return GenerationSpec(
            temperature=s_cfg.get("temperature", 0.7),
            top_p=s_cfg.get("top_p", 0.95),
            max_tokens=max_tokens,
            soft_timeout=soft_timeout,
            thinking_enabled=thinking_enabled,
            supports_thinking=supports_thinking,
            reasoning_effort=reasoning_effort,
            reasoning_intent=intent,
            template_kwargs=template_kwargs,
            presence_penalty=presence_penalty,
            tokens=tokens,
            tool_call_format=tool_call_format,
            multimodal=multimodal,
        )

    # --- Reasoning metadata resolution (levels / default / descriptions) ---
    #
    # The matched model profile is the capability authority: options.reasoning lists
    # the levels it accepts, options.reasoning_default declares the default intent,
    # and options.reasoning_descriptions explains when to use each level. An agent
    # profile's reasoning_options overlays per key (levels = subtractive filter,
    # default = override, descriptions = per-level overlay). Declared-but-unsupported
    # values are substituted with the nearest offered level (never 'none'), so a
    # missing option never silently disables reasoning. All resolution happens at
    # turn time against the currently matched model, keeping one agent valid across
    # backends and thread resume.

    @classmethod
    def resolve_reasoning_metadata(
        cls,
        model_name: str,
        reasoning_options: Optional[Dict[str, Any]] = None,
        model_meta: Optional[Dict[str, Any]] = None,
        custom_models_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Resolve effective reasoning metadata for the matched model + agent overlay.

        Returns {"levels": [...], "default": str, "descriptions": {level: text}, "notes": [...]}.
        Notes explain every dropped/substituted declaration; nothing raises.
        """
        profile = cls.get_profile(model_name, custom_models_dir=custom_models_dir)
        opts = reasoning_options if isinstance(reasoning_options, dict) else {}
        notes: List[str] = []

        raw_model_levels = (model_meta or {}).get("reasoning_effort_levels") or profile.get("options", {}).get("reasoning")
        if not isinstance(raw_model_levels, (list, tuple)):
            raw_model_levels = ["none", "low", "medium", "high"]
        model_levels = canonical_reasoning_levels(raw_model_levels) or ["none"]

        # levels: agent overlay is subtractive — the model decides capability, the
        # agent profile can only narrow what it exposes (empty intersection falls back).
        levels = model_levels
        raw_agent_levels = opts.get("levels")
        if raw_agent_levels is not None:
            agent_levels = canonical_reasoning_levels(raw_agent_levels)
            if not agent_levels:
                notes.append("ignored invalid reasoning_options.levels (expected list of level names); using model levels")
            else:
                filtered = [l for l in model_levels if l in set(agent_levels)]
                if not filtered:
                    notes.append(f"reasoning_options.levels {agent_levels} do not match model levels {model_levels}; using model levels")
                else:
                    unmatched = [l for l in agent_levels if l not in model_levels]
                    if unmatched:
                        notes.append(f"reasoning_options.levels entries not offered by the current model were dropped: {unmatched}")
                    levels = filtered

        # default: agent override wins; declared-but-unoffered substitutes to the
        # nearest offered level (never 'none'). Model default is only consulted when
        # the agent declares none; an invalid model default degrades to the heuristic.
        def _heuristic(model_levels_in: List[str]) -> str:
            return "none" if "none" in model_levels_in else model_levels_in[0]

        default: Optional[str] = None
        agent_default = opts.get("default")
        if isinstance(agent_default, str) and agent_default in levels:
            default = agent_default
        elif isinstance(agent_default, str) and agent_default.strip():
            sub = nearest_reasoning_level(agent_default, levels)
            if sub:
                notes.append(f"reasoning_options.default '{agent_default}' is not offered by the current model; substituted '{sub}'")
                default = sub
            else:
                notes.append(f"reasoning_options.default '{agent_default}' is not offered and cannot be substituted; using fallback default")
        if default is None:
            model_default = profile.get("options", {}).get("reasoning_default")
            if isinstance(model_default, str) and model_default in levels:
                default = model_default
            else:
                if model_default is not None:
                    notes.append(f"model profile 'reasoning_default' value {model_default!r} is not an offered level; ignored")
                default = _heuristic(levels)

        # descriptions: model map validated against the model's levels, agent map
        # overlaid per level and restricted to the effective levels.
        descriptions: Dict[str, str] = {}
        model_desc = profile.get("options", {}).get("reasoning_descriptions")
        if isinstance(model_desc, dict):
            for k, v in model_desc.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip() and k in model_levels:
                    descriptions[k] = v
                else:
                    notes.append(f"ignored invalid model profile 'reasoning_descriptions' entry for level {k!r}")
        agent_desc = opts.get("descriptions")
        if isinstance(agent_desc, dict):
            for k, v in agent_desc.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip() and k in levels:
                    descriptions[k] = v
                else:
                    notes.append(f"ignored invalid reasoning_options.descriptions entry for level {k!r}")
        final_desc: Dict[str, str] = {}
        for k, v in descriptions.items():
            if k in levels:
                final_desc[k] = v
            else:
                notes.append(f"reasoning description for level {k!r} ignored (level not offered)")
        descriptions = {l: final_desc[l] for l in levels if l in final_desc}

        return {"levels": levels, "default": default, "descriptions": descriptions, "notes": notes}

    @classmethod
    def resolve_state_reasoning(
        cls,
        model_name: str,
        state_reasoning: Any = None,
        reasoning_options: Optional[Dict[str, Any]] = None,
        model_meta: Optional[Dict[str, Any]] = None,
        custom_models_dir: Optional[Path] = None,
        state_name: Optional[str] = None,
    ) -> Tuple[str, List[str]]:
        """Resolve a state's declared reasoning intent against the effective levels.

        Omitted intents fall back to the resolved default. A declared level the
        current model does not offer is substituted with the nearest offered level
        (never 'none'), so reasoning is never silently disabled. Returns (level, notes).
        """
        meta = cls.resolve_reasoning_metadata(
            model_name,
            reasoning_options=reasoning_options,
            model_meta=model_meta,
            custom_models_dir=custom_models_dir,
        )
        notes = list(meta["notes"])
        levels = meta["levels"]
        default = meta["default"]
        label = f"state '{state_name}'" if state_name else "state"

        if state_reasoning is None or (isinstance(state_reasoning, str) and not state_reasoning.strip()):
            return default, notes
        # Known vocabulary: canonical levels (offered or not) plus any custom levels
        # the model declares. A canonical level the current model does not offer is a
        # SUBSTITUTION case (nearest offered level, never 'none'); something outside
        # the vocabulary entirely falls back to the default.
        known = set(CANONICAL_REASONING_LEVELS) | set(levels)
        if not isinstance(state_reasoning, str) or state_reasoning.strip() not in known:
            notes.append(f"{label} reasoning {state_reasoning!r} is not an offered level; using default '{default}'")
            return default, notes

        requested = state_reasoning.strip()
        if requested in levels:
            return requested, notes
        sub = nearest_reasoning_level(requested, levels)
        if sub is None:
            notes.append(f"{label} reasoning '{requested}' is not offered and cannot be substituted; using default '{default}'")
            return default, notes
        notes.append(f"{label} reasoning '{requested}' is not offered by model '{model_name}'; substituted '{sub}'")
        return sub, notes
