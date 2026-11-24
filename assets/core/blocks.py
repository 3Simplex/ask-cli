"""Typed Content Block Subsystem.

Defines schemas for multi-part messages with per-block scopes and lifecycles (TTL).
"""
from dataclasses import dataclass, asdict
from typing import List, Optional, Dict, Any, Union

@dataclass
class ContentBlock:
    type: str = "text"                      # "text", "scratch", "tool_result", "reasoning"
    content: Any = ""
    states: Optional[List[str]] = None      # Specific states where this block is visible
    ttl: Optional[Union[str, int]] = None   # e.g., "state_exit" or integer turn count
    origin_state: Optional[str] = None     # State where this block was authored
    extension: Optional[str] = None         # Originating extension name
    visible_to_user: bool = True            # Controls user-facing rendering
    expired: bool = False                   # Set permanently on state exit or deletion
    remaining_turns: Optional[int] = None   # Countdown for turn-based TTLs

    def __post_init__(self) -> None:
        if isinstance(self.ttl, int) and not isinstance(self.ttl, bool):
            if self.remaining_turns is None:
                self.remaining_turns = self.ttl
            if self.remaining_turns <= 0:
                self.expired = True

def expire_state_blocks(internal_msgs: Optional[List[Dict[str, Any]]], state_name: str, include_scoped_tools: bool = False) -> None:
    """Permanently expire state_exit blocks from state_name (and optionally tool scopes on state deletion/overwrite)."""
    if not internal_msgs or not state_name:
        return
    for m in internal_msgs:
        for b in m.get("blocks") or []:
            if b.get("ttl") == "state_exit" and b.get("origin_state") == state_name:
                b["expired"] = True
            elif include_scoped_tools and b.get("states") is not None:
                if state_name in b["states"]:
                    b["states"] = [s for s in b["states"] if s != state_name]
                    if not b["states"]:
                        b["expired"] = True

def tick_turn_blocks(internal_msgs: Optional[List[Dict[str, Any]]], current_state: str) -> None:
    """Decrement turn-based TTL blocks visible in current_state and expire at 0."""
    if not internal_msgs:
        return
    for m in internal_msgs:
        for b in m.get("blocks") or []:
            if b.get("expired"):
                continue
            rem = b.get("remaining_turns")
            if rem is None:
                raw_ttl = b.get("ttl")
                if isinstance(raw_ttl, int) and not isinstance(raw_ttl, bool):
                    rem = raw_ttl
                else:
                    continue
            allowed_states = b.get("states")
            if allowed_states is not None and current_state not in allowed_states:
                continue
            rem -= 1
            b["remaining_turns"] = rem
            if rem <= 0:
                b["expired"] = True

def project_blocks_for_state(blocks: List[Dict[str, Any]], current_state: str, is_tool_msg: bool = False) -> Union[str, List[Dict[str, Any]]]:
    """Project a message's blocks into visible text (or multimodal parts list) for the active state."""
    visible = []
    for b in blocks:
        if b.get("type") == "reasoning":
            continue

        if b.get("expired"):
            if is_tool_msg:
                visible.append("[Output expired]")
            continue

        allowed_states = b.get("states")
        if allowed_states is not None and current_state not in allowed_states:
            if is_tool_msg:
                # Mask out-of-state tool content; do not vanish the envelope
                visible.append(f"[Output deferred to state: {', '.join(allowed_states) or 'none'}]")
            continue

        if b.get("ttl") == "state_exit" and b.get("origin_state") != current_state:
            continue

        visible.append(b.get("content", ""))

    if any(isinstance(item, (list, dict)) for item in visible):
        parts: List[Dict[str, Any]] = []
        for item in visible:
            if isinstance(item, list):
                for sub in item:
                    if isinstance(sub, dict):
                        parts.append(sub)
                    elif isinstance(sub, str) and sub:
                        parts.append({"type": "text", "text": sub})
            elif isinstance(item, dict):
                parts.append(item)
            elif isinstance(item, str) and item:
                parts.append({"type": "text", "text": item})
        return parts

    return "".join(item for item in visible if isinstance(item, str))


def project_reasoning_for_state(blocks: List[Dict[str, Any]], current_state: str) -> str:
    """Project live, in-state reasoning blocks for wire replay."""
    parts = []
    for b in blocks:
        if b.get("type") != "reasoning":
            continue
        if b.get("expired"):
            continue
        allowed_states = b.get("states")
        if allowed_states is not None and current_state not in allowed_states:
            continue
        if b.get("ttl") == "state_exit" and b.get("origin_state") != current_state:
            continue
        if b.get("content"):
            parts.append(b["content"])
    return "".join(parts)
