"""Typed Content Block Subsystem.

Defines schemas for multi-part messages with per-block scopes and lifecycles (TTL).
"""
import re
from dataclasses import dataclass, asdict
from typing import List, Optional, Dict, Any

_SCRATCH_PATTERN = re.compile(r"<scratch>(.*?)</scratch>", re.DOTALL | re.IGNORECASE)

@dataclass
class ContentBlock:
    type: str = "text"                      # "text", "scratch", "tool_result"
    content: str = ""
    states: Optional[List[str]] = None      # Specific states where this block is visible
    ttl: Optional[str] = None               # e.g., "state_exit"
    origin_state: Optional[str] = None     # State where this block was authored

def parse_content_blocks(raw_text: str, current_state: str) -> List[Dict[str, Any]]:
    """Parse raw text for <scratch> tags, preserving whitespace and structure."""
    if not raw_text:
        return []

    spans = []
    for m in _SCRATCH_PATTERN.finditer(raw_text):
        spans.append((m.start(), m.end(), m.group(1)))

    if not spans:
        return [asdict(ContentBlock(type="text", content=raw_text, origin_state=current_state))]

    blocks = []
    last_idx = 0
    for start, end, scratch_text in spans:
        if start > last_idx:
            prose = raw_text[last_idx:start]
            if prose:
                blocks.append(asdict(ContentBlock(type="text", content=prose, origin_state=current_state)))

        blocks.append(asdict(ContentBlock(
            type="scratch",
            content=scratch_text,
            ttl="state_exit",
            origin_state=current_state
        )))
        last_idx = end

    if last_idx < len(raw_text):
        tail = raw_text[last_idx:]
        if tail:
            blocks.append(asdict(ContentBlock(type="text", content=tail, origin_state=current_state)))

    return blocks

def project_blocks_for_state(blocks: List[Dict[str, Any]], current_state: str, is_tool_msg: bool = False) -> str:
    """Project a message's blocks into visible text for the active state."""
    visible = []
    for b in blocks:
        allowed_states = b.get("states")
        if allowed_states and current_state not in allowed_states:
            if is_tool_msg:
                # Mask out-of-state tool content; do not vanish the envelope
                visible.append(f"[Output deferred to state: {', '.join(allowed_states)}]")
            continue

        if b.get("ttl") == "state_exit" and b.get("origin_state") != current_state:
            continue

        visible.append(b.get("content", ""))

    return "".join(visible)
