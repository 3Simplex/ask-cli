import re
from dataclasses import asdict
from typing import Any, Dict, List

from assets.core.blocks import ContentBlock
from assets.core.registry import ask_extension
from assets.extensions.base import BaseExtension

_SCRATCH_PATTERN = re.compile(r"<scratch>(.*?)</scratch>", re.DOTALL | re.IGNORECASE)


def parse_scratch_blocks(raw_text: str, current_state: str) -> List[Dict[str, Any]]:
    """Parse raw text for <scratch> tags, preserving whitespace and structure."""
    if not raw_text:
        return []

    spans = [(m.start(), m.end(), m.group(1)) for m in _SCRATCH_PATTERN.finditer(raw_text)]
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
            origin_state=current_state,
            extension="scratch",
            visible_to_user=False,
        )))
        last_idx = end

    if last_idx < len(raw_text):
        tail = raw_text[last_idx:]
        if tail:
            blocks.append(asdict(ContentBlock(type="text", content=tail, origin_state=current_state)))

    return blocks


@ask_extension(
    name="scratch",
    description="Ephemeral <scratch>...</scratch> working memory scoped to the current state and hidden from user output.",
)
class ScratchExtension(BaseExtension):

    def prompt_instructions(self, agent, state_cfg, tools_whitelist, interactive=False):
        if not interactive and not self.config.get("allow_non_interactive", False):
            return ""
        return (
            "- `<scratch>...</scratch>` (inline text tag, NOT a tool): Write `<scratch>...</scratch>` tags directly inside your text response. "
            "Content inside these tags is hidden from the user and expires permanently when leaving the current state. "
            "Never invoke `scratch` as a tool."
        )

    def on_assistant_message(self, msg, agent):
        if "blocks" in msg and isinstance(msg["blocks"], list):
            expanded = []
            for b in msg["blocks"]:
                if b.get("type") == "text":
                    expanded.extend(parse_scratch_blocks(b.get("content", ""), agent.state_name))
                else:
                    expanded.append(b)
            msg["blocks"] = expanded
            return

        raw = msg.get("content") or ""
        if raw:
            msg["blocks"] = parse_scratch_blocks(raw, agent.state_name)

    def format_display(self, text, msg, agent):
        return _SCRATCH_PATTERN.sub("", text)
