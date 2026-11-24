from dataclasses import asdict
from typing import Any, Dict, List, Optional, Tuple

from assets.core.blocks import ContentBlock
from assets.core.models import ModelResolver
from assets.core.registry import ask_extension
from assets.extensions.base import BaseExtension

_DEFAULT_SCRATCH_PAIRS: List[Tuple[str, Optional[str]]] = [("<scratch>", "</scratch>")]


def parse_scratch_blocks(
    raw_text: str,
    current_state: str,
    token_pairs: Optional[List[Tuple[str, Optional[str]]]] = None,
) -> List[Dict[str, Any]]:
    """Parse raw text for configured scratch delimiter pairs, preserving whitespace and structure."""
    if not raw_text:
        return []

    pairs = _DEFAULT_SCRATCH_PAIRS if token_pairs is None else token_pairs
    spans = ModelResolver.iter_token_spans(raw_text, pairs, case_insensitive=True)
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

    @staticmethod
    def _resolve_scratch_pairs(agent) -> List[Tuple[str, Optional[str]]]:
        last_spec = getattr(agent, "_last_spec", None)
        spec_tokens = getattr(last_spec, "tokens", None) if last_spec is not None else None
        if isinstance(spec_tokens, dict) and "scratch" in spec_tokens:
            return spec_tokens["scratch"]
        ctx = getattr(agent, "ctx", None)
        cfg = getattr(ctx, "config", None) if ctx is not None else None
        model_name = cfg.get("model", "") if isinstance(cfg, dict) else ""
        custom_models_dir = getattr(ctx, "custom_models_dir", None) if ctx is not None else None
        return ModelResolver.get_tokens(model_name, "scratch", default=_DEFAULT_SCRATCH_PAIRS, custom_models_dir=custom_models_dir)

    def prompt_instructions(self, agent, state_cfg, tools_whitelist, interactive=False):
        if not interactive and not self.config.get("allow_non_interactive", False):
            return ""
        pairs = self._resolve_scratch_pairs(agent)
        if not pairs:
            return ""
        start, end = pairs[0]
        tag_syntax = f"{start}...{end}" if end else f"{start}..."
        return (
            f"- `{tag_syntax}` (inline text tag, NOT a tool): Write `{tag_syntax}` tags directly inside your text response. "
            "Content inside these tags is hidden from the user and expires permanently when leaving the current state. "
            "Never invoke `scratch` as a tool."
        )

    def on_assistant_message(self, msg, agent):
        pairs = self._resolve_scratch_pairs(agent)
        if "blocks" in msg and isinstance(msg["blocks"], list):
            expanded = []
            for b in msg["blocks"]:
                if b.get("type") == "text":
                    expanded.extend(parse_scratch_blocks(b.get("content", ""), agent.state_name, token_pairs=pairs))
                else:
                    expanded.append(b)
            msg["blocks"] = expanded
            return

        raw = msg.get("content") or ""
        if raw:
            msg["blocks"] = parse_scratch_blocks(raw, agent.state_name, token_pairs=pairs)

    def format_display(self, text, msg, agent):
        pairs = self._resolve_scratch_pairs(agent)
        cleaned, _ = ModelResolver.extract_token_spans(text, pairs, case_insensitive=True)
        return cleaned
