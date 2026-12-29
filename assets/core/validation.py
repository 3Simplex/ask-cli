"""Shared validation utilities for context_providers and other LLM-authored inputs.

These helpers exist because LLM-authored arguments frequently arrive as the
wrong type (e.g. context_providers: "" instead of {}). Downstream code uses
{**x} merging which raises TypeError on any non-mapping. Centralizing the
coercion + clear error reporting keeps every boundary consistent.
"""
import math
from typing import Any, Dict, List, Optional, Tuple, Union


def parse_cache_ttl(raw: Any) -> Tuple[Optional[Union[int, float]], bool]:
    """Parse an optional non-negative numeric cache_ttl (seconds).

    Returns (parsed_value_or_None, is_valid). None input is treated as unset (None, True).
    Booleans, non-finite floats, negative values, and non-numeric strings are invalid.
    """
    if raw is None:
        return None, True
    if isinstance(raw, bool):
        return None, False
    if isinstance(raw, int):
        return (raw, True) if raw >= 0 else (None, False)
    if isinstance(raw, float):
        return (raw, True) if (math.isfinite(raw) and raw >= 0) else (None, False)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None, False
        try:
            num: Union[int, float] = int(cleaned)
        except ValueError:
            try:
                num = float(cleaned)
            except ValueError:
                return None, False
            if not math.isfinite(num):
                return None, False
        return (num, True) if num >= 0 else (None, False)
    return None, False


def coerce_cache_ttl(raw: Any) -> Union[int, float]:
    """Coerce a cache_ttl value into a safe non-negative number (0 if unset/invalid)."""
    val, ok = parse_cache_ttl(raw)
    return val if (ok and val is not None) else 0


def validate_context_providers(value: Any, source: str = "context_providers") -> Tuple[Dict, str]:
    """Validate and normalize a context_providers argument.

    Returns (normalized_dict, note).
    - If value is None, returns ({}, "").
    - If value is a non-mapping (e.g. empty string ""), returns ({}, note)
      where note explains the correction so callers can surface it.
    - If value is a dict, returns a normalized copy where non-dict entries are
      dropped and each provider's cache_ttl is validated/coerced to a number.

    The note is empty when no correction was needed.
    """
    if value is None:
        return {}, ""

    if not isinstance(value, dict):
        # Non-mapping (string, list, int, etc.) — normalize to {} with a note
        note = (
            f"Note: {source} arrived as {type(value).__name__} and was ignored; "
            "omit the key (do not pass an empty string) when no providers are needed."
        )
        return {}, note

    normalized: Dict[str, Dict[str, Any]] = {}
    notes: List[str] = []
    for k, cfg in value.items():
        if not isinstance(k, str) or not k:
            notes.append(f"ignored invalid provider key {k!r}")
            continue
        if not isinstance(cfg, dict):
            notes.append(f"ignored provider '{k}' (expected object, got {type(cfg).__name__})")
            continue

        entry = dict(cfg)
        if "cache_ttl" in entry:
            raw_ttl = entry["cache_ttl"]
            parsed_ttl, ok = parse_cache_ttl(raw_ttl)
            if not ok:
                entry.pop("cache_ttl")
                notes.append(f"ignored invalid cache_ttl on '{k}' (expected non-negative int)")
            elif parsed_ttl is None:
                entry.pop("cache_ttl")
            else:
                entry["cache_ttl"] = parsed_ttl
                if isinstance(raw_ttl, str):
                    notes.append(f"coerced cache_ttl on '{k}' from str to {type(parsed_ttl).__name__}")
        if "placement" in entry:
            raw_place = entry["placement"]
            if isinstance(raw_place, str) and raw_place.strip().lower() in ("system", "context"):
                entry["placement"] = raw_place.strip().lower()
            else:
                entry.pop("placement")
                notes.append(f"ignored invalid placement on '{k}' (expected 'system' or 'context')")
        if "max_chars" in entry:
            raw_mc = entry["max_chars"]
            if isinstance(raw_mc, bool) or not isinstance(raw_mc, int) or raw_mc <= 0:
                entry.pop("max_chars")
                notes.append(f"ignored invalid max_chars on '{k}' (expected positive int)")
        if "ttl" in entry:
            entry.pop("ttl")
            notes.append(
                f"ignored unsupported 'ttl' on '{k}' (context_providers are harness-managed and do not use expiration ttl)"
            )
        normalized[k] = entry

    note = f"Note: {source}: {'; '.join(notes)}." if notes else ""
    return normalized, note


def strip_model_private_args(args: Any) -> Any:
    """Drop leading-underscore keys from model-authored tool arguments.

    Underscore-prefixed keys are harness plumbing (e.g. sandbox bind mounts
    delivered out-of-band by assets/core/binds.py). The dispatch boundary
    strips the whole class rather than an enumerated denylist, so the next
    private key added to the args channel cannot silently become forgeable.
    Non-mapping input is returned unchanged (downstream error handling owns
    that case).
    """
    if not isinstance(args, dict):
        return args
    return {k: val for k, val in args.items()
            if not (isinstance(k, str) and k.startswith("_"))}


def safe_merge_mappings(*mappings: Any) -> Dict:
    """Merge multiple mappings safely, coercing any non-mapping to {}.

    This is the defensive wrapper for {**a, **b, **c} patterns that would
    otherwise raise TypeError on a stray empty string.
    """
    result = {}
    for m in mappings:
        if isinstance(m, dict):
            result.update(m)
    return result


def normalize_extensions(value: Any) -> Dict[str, Optional[Dict[str, Any]]]:
    """Normalize an agent or state 'extensions' declaration into {name: cfg_or_None}.

    Supports:
    - None -> {}
    - list of extension names (e.g. ["scratch"]) -> {"scratch": {}}
    - dict of name -> config dict | True | False | None
      (False or None explicitly disables an inherited extension in a state)
    """
    if value is None:
        return {}
    if isinstance(value, list):
        return {item: {} for item in value if isinstance(item, str) and item}
    if isinstance(value, dict):
        out: Dict[str, Optional[Dict[str, Any]]] = {}
        for k, v in value.items():
            if not isinstance(k, str) or not k:
                continue
            if v is False or v is None:
                out[k] = None
            elif isinstance(v, dict):
                out[k] = dict(v)
            elif v is True:
                out[k] = {}
        return out
    return {}


def coerce_ttl_turns(raw: Any) -> Optional[int]:
    """Normalise a profile/state-supplied ttl entry to a non-negative turn count.

    Returns None (= keep forever) for null, absent, bool, strings (including
    'state_exit', which is reserved for scratch), negative ints, or malformed values.
    0 means immediate expiry at the end of the turn.
    """
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if raw >= 0 else None


def parse_ttl_override_entry(raw: Any, default_priority: int) -> Tuple[Optional[int], int]:
    """Parse a ttl_override value into (ttl_or_None, priority).

    Supports scalar (int | None), [ttl, priority], or {"ttl": ..., "priority": ...}.
    Lower priority integers win. Invalid priorities fall back to default_priority.
    """
    if isinstance(raw, (list, tuple)):
        ttl_raw = raw[0] if len(raw) > 0 else None
        prio_raw = raw[1] if len(raw) > 1 else default_priority
        prio = prio_raw if (isinstance(prio_raw, int) and not isinstance(prio_raw, bool)) else default_priority
        return coerce_ttl_turns(ttl_raw), prio
    if isinstance(raw, dict):
        ttl_raw = raw.get("ttl")
        prio_raw = raw.get("priority", default_priority)
        prio = prio_raw if (isinstance(prio_raw, int) and not isinstance(prio_raw, bool)) else default_priority
        return coerce_ttl_turns(ttl_raw), prio
    return coerce_ttl_turns(raw), default_priority


# --- Reasoning-level helpers (model-profile reasoning metadata) ---

CANONICAL_REASONING_LEVELS = ("none", "low", "medium", "high")


def _reasoning_rank(level: Any) -> int:
    """Ladder rank for distance math; unknown levels rank above all canonical ones."""
    try:
        return CANONICAL_REASONING_LEVELS.index(level)
    except ValueError:
        return len(CANONICAL_REASONING_LEVELS)


def canonical_reasoning_levels(raw: Any) -> List[str]:
    """Coerce a raw reasoning-level list into unique, ladder-ordered levels.

    Canonical levels (none < low < medium < high) keep ladder order regardless of
    declaration order; non-canonical string levels are preserved after the
    canonical ones in first-seen order. Non-string and empty entries are dropped.
    """
    if not isinstance(raw, (list, tuple)):
        return []
    seen: List[str] = []
    for item in raw:
        if isinstance(item, str) and item and item not in seen:
            seen.append(item)
    canon = [level for level in CANONICAL_REASONING_LEVELS if level in seen]
    extra = [level for level in seen if level not in CANONICAL_REASONING_LEVELS]
    return canon + extra


def nearest_reasoning_level(level: Any, available: List[str], exclude_none: bool = True) -> Optional[str]:
    """Closest supported level to `level` along the canonical ladder; ties prefer the
    higher rung. With exclude_none (default) the result is never 'none' — 'none' is
    never a substitution target, so a missing level never silently disables reasoning.
    Returns None when no candidate remains.
    """
    candidates = [l for l in available if l and (l != "none" or not exclude_none)]
    if not candidates:
        return None
    target = _reasoning_rank(level)
    return min(candidates, key=lambda l: (abs(_reasoning_rank(l) - target), -_reasoning_rank(l)))
