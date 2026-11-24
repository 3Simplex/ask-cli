"""Shared validation utilities for context_providers and other LLM-authored inputs.

These helpers exist because LLM-authored arguments frequently arrive as the
wrong type (e.g. context_providers: "" instead of {}). Downstream code uses
{**x} merging which raises TypeError on any non-mapping. Centralizing the
coercion + clear error reporting keeps every boundary consistent.
"""
from typing import Any, Dict, Optional, Tuple


def validate_context_providers(value: Any, source: str = "context_providers") -> Tuple[Dict, str]:
    """Validate and normalize a context_providers argument.

    Returns (normalized_dict, note).
    - If value is None or already a dict, returns it as-is (dict copy).
    - If value is a non-mapping (e.g. empty string ""), returns ({}, note)
      where note explains the correction so callers can surface it.
    - If value is a dict, returns a shallow copy to prevent mutation of the
      caller's structure.

    The note is empty when no correction was needed.
    """
    if value is None:
        return {}, ""

    if isinstance(value, dict):
        return dict(value), ""

    # Non-mapping (string, list, int, etc.) — normalize to {} with a note
    note = (
        f"Note: {source} arrived as {type(value).__name__} and was ignored; "
        "omit the key (do not pass an empty string) when no providers are needed."
    )
    return {}, note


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
