"""Skills extension: catalog injection + <skillset> declaration handling (slice 2).

Design: .scratch/skills-design.md — §6 (catalog & discovery), §7 (activation
loop), §9 (declaration TTL). Slice 2 covers catalog injection, declaration
parsing/validation/journaling, declaration TTL via the shared block
machinery, and console display. Skill BODY auto-injection, tier placement,
and silent body projection (§8) are slice 3 — this extension never injects
bodies; the catalog's paths enable the existing `read` ad-hoc load path.

Declaration lifecycle: the model ends a turn with `<skillset>name, name
</skillset>`. Each declaration span becomes a block with an integer TTL
(default 3 turns, configurable via {"declaration_ttl": N}). The shared
tick_turn_blocks / project_blocks_for_state machinery is already generic
(it ticks ANY block with an int ttl and silently drops expired non-tool
blocks), so no changes to blocks.py or ask.py were needed. Expired
declarations leave no tombstone (design §8/§9): skill content is
re-loadable via the catalog, so silent removal is safe here where it would
not be for unique tool results.

Caching: get_active_extensions() re-instantiates extensions on every call,
so instance-level caches would not survive between hooks. The catalog scan
cache therefore lives on the agent object, keyed on the active state name
(design §6: catalog is stable within a state; rescan only on transition).
"""

import re
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from assets.core.blocks import ContentBlock
from assets.core.registry import ask_extension
from assets.core.skills import scan_skills
from assets.extensions.base import BaseExtension

_SPAN_RE = re.compile(r"<skillset>(.*?)</skillset>", re.IGNORECASE | re.DOTALL)
_DEFAULT_DECLARATION_TTL = 3

_PROTOCOL_LINE = (
    "A skill's instructions are not active until loaded. If a task matches a "
    "skill's description, load it first, then follow it."
)


def _declaration_ttl(config: dict) -> int:
    """Coerce the declaration_ttl config entry; anything invalid falls back to 3."""
    raw = config.get("declaration_ttl", _DEFAULT_DECLARATION_TTL)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return _DEFAULT_DECLARATION_TTL
    return raw


def _dedupe(items: List[str]) -> List[str]:
    seen = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _console_note(message: str) -> None:
    """Best-effort console note; display problems must never fail a turn."""
    try:
        from rich.console import Console
        Console().print(f"[yellow]skills:[/yellow] {message}")
    except Exception:
        pass


@ask_extension(
    name="skills",
    description=(
        "Injects the skill catalog into the system prompt and parses "
        "<skillset> declarations with a turn-based TTL."
    ),
)
class SkillsExtension(BaseExtension):

    @property
    def declaration_ttl(self) -> int:
        return _declaration_ttl(self.config)

    # --- catalog (cached on the agent, keyed on the active state) ---

    def _catalog(self, agent) -> Tuple[Optional[Any], Optional[str]]:
        """Return (ScanResult|None, error|None), rescanning only on state change."""
        state = getattr(agent, "state_name", None)
        cache = getattr(agent, "_skills_catalog_cache", None)
        if isinstance(cache, dict) and cache.get("state") == state:
            return cache.get("result"), cache.get("error")

        builtin = self.config.get("builtin_dir")
        custom = self.config.get("custom_dir")
        error = None
        result = None
        try:
            result = scan_skills(
                builtin_dir=Path(builtin) if isinstance(builtin, str) else None,
                custom_dir=Path(custom) if isinstance(custom, str) else None,
            )
        except Exception as exc:  # degrade with a note, never raise into the loop
            error = str(exc)
            _console_note(f"catalog scan failed: {error}")
        agent._skills_catalog_cache = {"state": state, "result": result, "error": error}
        return result, error

    # --- system prompt injection ---

    def prompt_instructions(self, agent, state_cfg, tools_whitelist, interactive=False):
        if not interactive:
            return ""
        result, error = self._catalog(agent)
        if result is None:
            return ""
        entries = [s for s in result.skills if s.valid]
        notes = list(result.notes)
        if not entries:
            if not notes:
                return ""
            return f"- `skills`: catalog is empty; scan notes: {'; '.join(notes[:5])}"

        lines = ["- `skills` (situational capabilities — NOT callable tools):"]
        for skill in entries:
            description = " ".join(skill.description.split())  # one line per entry
            lines.append(f"  - `{skill.name}` v{skill.version} ({skill.source}): {description}")
            lines.append(f"    Path: {skill.path}")
        lines.append(f"  {_PROTOCOL_LINE}")
        lines.append(
            f"To activate skills for the next turn(s), end your reply with "
            f"`<skillset>name, name</skillset>` — comma-separated names from the "
            f"catalog above. Declarations expire after {self.declaration_ttl} turns; "
            f"re-declare each turn you need them."
        )
        if notes:
            lines.append(f"  Scan notes: {'; '.join(notes[:5])}")
        return "\n".join(lines)

    # --- declaration handling ---

    def on_assistant_message(self, msg, agent):
        try:
            self._handle_declaration(msg, agent)
        except Exception as exc:
            _console_note(f"declaration handling failed: {exc}")

    def _handle_declaration(self, msg, agent):
        raw = msg.get("content") or ""
        blocks = msg.get("blocks") if isinstance(msg.get("blocks"), list) else None

        if blocks is not None:
            # Another extension (e.g. scratch) already structured this message:
            # split skillset spans out of text blocks, only when present.
            expanded = []
            changed = False
            for block in blocks:
                if (isinstance(block, dict) and block.get("type") == "text"
                        and _SPAN_RE.search(block.get("content") or "")):
                    expanded.extend(self._split_spans(block.get("content") or "", agent))
                    changed = True
                else:
                    expanded.append(block)
            if changed:
                msg["blocks"] = expanded
            return

        if not raw or not _SPAN_RE.search(raw):
            return  # inert: no declaration, message untouched

        msg["blocks"] = self._split_spans(raw, agent)

    def _split_spans(self, text: str, agent) -> List[Dict[str, Any]]:
        """Split raw text into text blocks and skillset declaration blocks."""
        result, _error = self._catalog(agent)
        catalog_names = {s.name for s in result.skills if s.valid} if result is not None else None

        all_valid: List[str] = []
        all_invalid: List[str] = []
        blocks: List[Dict[str, Any]] = []
        last_idx = 0
        for match in _SPAN_RE.finditer(text):
            if match.start() > last_idx:
                prose = text[last_idx:match.start()]
                if prose:
                    blocks.append(asdict(ContentBlock(
                        type="text", content=prose,
                        origin_state=getattr(agent, "state_name", None),
                    )))
            names = _dedupe(re.split(r"[,\s]+", match.group(1)))
            if catalog_names is None:
                # Catalog unavailable: accept names unvalidated rather than
                # drop everything the model declared.
                valid, invalid = list(names), []
            else:
                valid = [n for n in names if n in catalog_names]
                invalid = [n for n in names if n not in catalog_names]
            all_valid.extend(valid)
            all_invalid.extend(invalid)

            block = asdict(ContentBlock(
                type="skillset",
                content=match.group(0),  # raw span: faithful record for wire replay
                ttl=self.declaration_ttl,
                origin_state=getattr(agent, "state_name", None),
                extension="skills",
                visible_to_user=False,
            ))
            block["skill_names"] = valid          # harness metadata; projection ignores it
            block["declared_turn"] = getattr(agent, "_turn_count", 0)
            blocks.append(block)
            agent._active_skillset_block = block  # tracked for the CLI display line
            last_idx = match.end()
        if last_idx < len(text):
            tail = text[last_idx:]
            if tail:
                blocks.append(asdict(ContentBlock(
                    type="text", content=tail,
                    origin_state=getattr(agent, "state_name", None),
                )))

        ctx = getattr(agent, "ctx", None)
        journal = getattr(ctx, "journal", None)
        if journal:
            journal.record("SKILL_DECLARED", {
                "names": all_valid,
                "invalid": all_invalid,
                "turn": getattr(agent, "_turn_count", 0),
                "state": getattr(agent, "state_name", None),
            })
        if all_invalid:
            _console_note(
                "declared name(s) "
                f"{sorted(set(all_invalid))} are not in the skill catalog "
                "and were dropped from the active set"
            )
        return blocks

    # --- console display ---

    def format_display(self, text, msg, agent):
        cleaned = _SPAN_RE.sub("", text or "")  # raw tags never reach the user console
        block = getattr(agent, "_active_skillset_block", None)
        if isinstance(block, dict) and not block.get("expired"):
            # Backstop against gc-frozen blocks (a gc'd declaring message stops
            # being ticked): also require the declaration to be within the TTL
            # window measured in turns.
            declared_turn = block.get("declared_turn", 0)
            if getattr(agent, "_turn_count", 0) - declared_turn <= self.declaration_ttl:
                names = block.get("skill_names") or []
                if names:
                    cleaned = cleaned.rstrip() + f"\n\n*▸ active skillset: {', '.join(names)}*"
        return cleaned
