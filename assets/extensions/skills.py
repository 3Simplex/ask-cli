"""Skills extension: catalog injection + <skillset> declaration handling (slice 2).

Design: .scratch/skills-design.md — §6 (catalog & discovery), §7 (activation
loop), §9 (declaration TTL). Slice 2 covers catalog injection, declaration
parsing/validation/journaling, declaration TTL via the shared block
machinery, and console display. Skill BODY injection happens on a <skillset>
declaration (task tier, sync_history). The "whitelist" config is an allow-list
filter over the catalog — it never injects bodies up front.

Declaration lifecycle: the model ends a turn with `<skillset>name, name
</skillset>`. ONLY a trailing span is a declaration — the span whose
closing tag is followed by nothing but whitespace (the protocol: "end
your reply with ..."). Spans anywhere else (prose examples, quoted
syntax, fenced code) are inert: never split out, never journaled, never
hidden from the user console. A trailing declaration span becomes a block
with an integer TTL (default 3 turns, configurable via
{"declaration_ttl": N}). The shared
tick_turn_blocks / project_blocks_for_state machinery is already generic
(it ticks ANY block with an int ttl and silently drops expired non-tool
blocks), so no changes to blocks.py or ask.py were needed. Expired
declarations leave no tombstone (design §8/§9): skill content is
re-loadable via the catalog, so silent removal is safe here where it would
not be for unique tool results.

Caching: get_active_extensions() re-instantiates extensions on every call,
so any cache lives on the agent object. The catalog cache keeps the returned
ScanResult OBJECT stable across turns with identical content (fingerprint
compare), preserving prompt-prefix stability — but a fresh scan runs every
call, so mid-session installs, approvals, and removals surface on the next
turn without a state transition (revised design: the original state-keyed
cache hid mid-session changes until a transition).

Slice 5 adds the RUNTIME TRUST GATE (design §11): after each scan, catalog
entries are checked against their trust-domain review stores (skill_review.
apply_trust_gate). Tampered content (hash differs from an approved record)
is always blocked; unapproved skills are blocked in "enforce" mode (the
default — "block by default for unhashed skills"), noted-and-allowed in
"warn" mode, and noted-and-allowed-in-lint mode in "lint" mode, where the
triggered skill_lint review at declaration time is enforceable: a FAIL
verdict drops the declared skill for that turn. The gate degrades to "lint"
while NO review stores exist yet (bootstrap), and it fails OPEN with a
console note if it ever crashes — consistent with the harness's
degrade-with-note philosophy. Blocked skills
vanish from the catalog entirely, so every downstream path (catalog
rendering, <skillset> validation, whitelist, body injection) treats them as
unknown names by construction.
"""

import re
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from assets.core.blocks import ContentBlock
from assets.core.registry import ask_extension
from assets.core.skill_review import DEFAULT_TRUST_MODE, TRUST_MODES, apply_trust_gate, trust_verdict
from assets.core.skills import ScanResult, console_note, scan_skills
from assets.extensions.base import BaseExtension

_OPEN_TAG = "<skillset>"
_CLOSE_TAG = "</skillset>"


class _TrailingSpanMatch:
    """Duck-type replacement for re.Match returned by _trailing_span."""
    __slots__ = ("_start", "_end", "_text", "_content")

    def __init__(self, start: int, end: int, text: str, content: str):
        self._start = start
        self._end = end
        self._text = text
        self._content = content

    def start(self):
        return self._start

    def end(self):
        return self._end

    def group(self, n):
        if n == 0:
            return self._text
        if n == 1:
            return self._content
        return None

    def __bool__(self):
        return True


def _trailing_span(text: str):
    """Return the trailing <skillset> span, or None.

    Finds the LAST <skillset> opening tag in the text (case-insensitive),
    then the first </skillset> after it. Qualifies as a declaration only
    when the closing tag is followed by nothing but whitespace. This
    avoids the previous finditer approach where a stray <skillset> in
    prose would pair with a distant </skillset>, swallowing all
    intervening text as skill names.
    """
    lower = text.lower()
    last_open = lower.rfind(_OPEN_TAG)
    if last_open == -1:
        return None
    close = lower.find(_CLOSE_TAG, last_open)
    if close == -1:
        return None
    end = close + len(_CLOSE_TAG)
    if text[end:].strip():
        return None
    content_start = last_open + len(_OPEN_TAG)
    content = text[content_start:close]
    return _TrailingSpanMatch(last_open, end, text[last_open:end], content)
_DEFAULT_DECLARATION_TTL = 3
_ACTIVE_HEADING = "### ACTIVE SKILLS (task tier — loaded for the current declaration; follow these) ###"

_PROTOCOL_LINE = (
    "A skill's instructions are not active until loaded. If a task matches a "
    "skill's description, load it first, then follow it."
)
_WHITELIST_MODES = ("hide", "visible")
_DEFAULT_WHITELIST_MODE = "hide"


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


def _strip_frontmatter(text: str) -> str:
    """Remove the leading `---` fence block; return the body.

    Local to the extension module on purpose: assets/core/skills.py stays
    untouched (its parse_frontmatter governs STRUCTURE; this only cuts the
    fence for BODY rendering). Tolerant: a file without a frontmatter fence
    is returned as-is (the scanner would have rejected it anyway).
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "\n".join(lines[i + 1:])
    return text


def _load_body(skill, agent=None) -> Tuple[str, Optional[str]]:
    """Read a skill's body (frontmatter stripped). Returns (body, error|None)."""
    if not skill.path:
        return "", "no file path"
    try:
        text = Path(skill.path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return "", str(exc)
    body = _strip_frontmatter(text).strip()
    if agent is not None and hasattr(agent, "_truncate_provider_output"):
        try:
            body = agent._truncate_provider_output(body)
        except Exception:
            pass
    return body, None


def _console_note(message: str, *, once: bool = False) -> None:
    """Best-effort console note; display problems must never fail a turn.

    Routed through core.skills.console_note (the subsystem's single chokepoint:
    quiet gate + once-dedup registry). Pass once=True for conditions that
    recur on every scan/call (invalid config, persistent scan/gate failures)
    so they surface once per process instead of once per turn.
    """
    console_note("[yellow]skills:[/yellow]", message, once=once)


def _skillset_spinner_suffix(internal_msgs) -> str:
    """Console spinner suffix for the skills whose bodies are actually loaded.

    Reflects the live skills body snapshot (what is on the wire this turn),
    NOT the declaration tag: a declared skill whose body did not load (it
    left the catalog, or its body is unreadable/empty) is omitted, so the
    spinner never claims a skill is active once its body has dropped.
    Returns e.g. " | Skillset [hf-cli, nixos-clayton]" when bodies are
    loaded, or "" when nothing is (no empty brackets). Derived from
    the history blocks on every call — never from an instance attribute —
    because extensions are re-instantiated on every get_active_extensions
    call (module docstring: any cache lives on the agent object).
    """
    snapshot = SkillsExtension._live_snapshot(internal_msgs or [])
    if snapshot is None:
        return ""
    names = snapshot.get("loaded_names")
    if names is None:
        # Snapshots written before loaded_names was tracked: fall back to
        # the declared set so a resumed session keeps showing its skillset.
        names = snapshot.get("skill_names")
    names = _dedupe(names or [])
    if not names:
        return ""
    # The spinner text is a rich renderable: escape the brackets, or rich
    # swallows "[hf-cli, nixos-clayton]" as a markup style tag (lowercase
    # names match the tag pattern) and the list vanishes from the console.
    from rich.markup import escape
    return escape(" | Skillset [" + ", ".join(names) + "]")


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

    def _trust_mode(self) -> str:
        """Coerce the "trust" config entry; invalid values fall back to enforce."""
        raw = str(self.config.get("trust", DEFAULT_TRUST_MODE)).strip().lower()
        if raw not in TRUST_MODES:
            _console_note(f"config 'trust'='{raw}' invalid; using '{DEFAULT_TRUST_MODE}'", once=True)
            return DEFAULT_TRUST_MODE
        return raw

    # --- catalog (cached on the agent, keyed on the active state) ---

    @staticmethod
    def _result_fingerprint(result) -> Tuple:
        """Comparable identity of a ScanResult: catalog entries + notes.

        Two scans with the same fingerprint render identical prompt sections,
        so the cached object can be returned unchanged (prompt-prefix stable)
        even though a fresh scan ran.
        """
        skills_fp = tuple(
            (s.name, s.version, s.source, str(s.path), s.valid, tuple(s.errors))
            for s in result.skills
        )
        return (skills_fp, tuple(result.notes))

    def _catalog(self, agent) -> Tuple[Optional[Any], Optional[str]]:
        """Return (ScanResult|None, error|None) from a FRESH scan each call.

        Scans are cheap (a few small file reads plus per-skill hashing in the
        gate), so the cache no longer gates WHETHER to scan — it only keeps
        the returned object stable: when a fresh scan fingerprints IDENTICAL
        to the cached result, the cached object is returned so the rendered
        catalog (and therefore the prompt prefix) is byte-stable across turns.
        When it differs — a skill was installed, approved, removed, or tampered
        with mid-session — the fresh result is adopted, so mid-session changes
        surface on the next turn WITHOUT requiring a state transition (the old
        state-keyed cache hid them until a transition; that was Bug 1).

        A failed scan is never cached as a hit: the next call retries instead
        of poisoning the state.
        """
        builtin = self.config.get("builtin_dir")
        custom = self.config.get("custom_dir")
        # Blocked-name notification registry (lives on the agent object, like
        # the catalog cache: extensions are re-instantiated every call).
        # _catalog runs a FRESH scan on every call -- several times per turn
        # (prompt build, body sync, declaration handling) -- so console-
        # notifying every blocked skill on every scan repeated identical
        # yellow lines forever. Each blocked name is announced the first
        # time it appears; the authoritative per-turn view stays the trust
        # notes injected into the system prompt.
        notified = getattr(agent, "_skills_blocked_notified", None)
        if not isinstance(notified, set):
            notified = set()
            agent._skills_blocked_notified = notified
        error = None
        result = None
        try:
            result = scan_skills(
                builtin_dir=Path(builtin) if isinstance(builtin, str) else None,
                custom_dir=Path(custom) if isinstance(custom, str) else None,
            )
        except Exception as exc:  # degrade with a note, never raise into the loop
            error = str(exc)
            _console_note(f"catalog scan failed: {error}", once=True)
        if result is not None:
            try:
                pre_names = {s.name for s in result.skills}
                kept, gate_notes = apply_trust_gate(
                    result.skills,
                    self._trust_mode(),
                    builtin_dir=Path(builtin) if isinstance(builtin, str) else None,
                    custom_dir=Path(custom) if isinstance(custom, str) else None,
                )
                result.skills = kept
                result.notes.extend(gate_notes)
                # High-signal only: console-notify BLOCKED skills (tamper or
                # unapproved-under-enforce); advisory notes stay catalog-only.
                # Newly blocked names only -- a persistently blocked skill is
                # announced once, not on every scan.
                blocked_now = pre_names - {s.name for s in kept}
                for blocked in sorted(blocked_now - notified):
                    _console_note(f"'{blocked}' is blocked by the trust gate; see the skills catalog trust notes")
                notified.update(blocked_now)
            except Exception as exc:  # a gate crash must never fail a run: fail OPEN
                _console_note(f"trust gate failed open (catalog unfiltered): {exc}", once=True)
        if result is not None:
            wl_result, wl_declarable, wl_notes = self._apply_whitelist(result)
            if wl_result is not None:
                result = wl_result
            agent._skills_declarable_names = wl_declarable
            if wl_notes:
                result.notes.extend(wl_notes)

        fp = self._result_fingerprint(result) if result is not None else None
        cache = getattr(agent, "_skills_catalog_cache", None)
        if (result is not None and isinstance(cache, dict)
                and cache.get("result") is not None and cache.get("fp") == fp):
            return cache["result"], cache["error"]  # identical: keep the stable object
        agent._skills_catalog_cache = {"fp": fp, "result": result, "error": error}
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
        trust_notes = [n for n in notes if n.startswith("[trust]")]
        whitelist_notes = [n for n in notes if n.startswith("[whitelist]")]
        scan_notes = [n for n in notes if not n.startswith("[trust]") and not n.startswith("[whitelist]")]
        if not entries:
            head = "- `skills`: catalog is empty"
            if scan_notes:
                head += f"; scan notes: {'; '.join(scan_notes[:5])}"
            tail = []
            if trust_notes:
                tail.append("  Trust notes: " + "; ".join(trust_notes))
            if whitelist_notes:
                tail.append("  Whitelist notes: " + "; ".join(whitelist_notes[:5]))
            return "\n".join([head] + tail) if (trust_notes or scan_notes or whitelist_notes) else ""

        lines = ["- `skills` (situational capabilities — NOT callable tools):"]
        for skill in entries:
            description = " ".join(skill.description.split())  # one line per entry
            lines.append(f"  - `{skill.name}` v{skill.version} ({skill.source}): {description}")
        if trust_notes:
            lines.append("  Trust notes: " + "; ".join(trust_notes))
        lines.append(f"  {_PROTOCOL_LINE}")
        lines.append(
            f"To activate skills, end your reply with "
            f"`<skillset>name, name</skillset>` — comma-separated names from the "
            f"catalog above. A declaration prepares the named skills for the "
            f"next turn: their instructions load with that turn. The "
            f"declaration itself stays visible for {self.declaration_ttl} "
            f"turns, but it grants the skills only for the turn immediately "
            f"after it. Nothing carries a skill forward: if a skill is needed "
            f"on a later turn, declare it again on each turn. Skill "
            f"instructions are never active from memory alone — if you are "
            f"not sure a skill is declared, declare it again or ask."
        )
        if whitelist_notes:
            lines.append("  Whitelist notes: " + "; ".join(whitelist_notes[:5]))
        if scan_notes:
            lines.append(f"  Scan notes: {'; '.join(scan_notes[:5])}")
        return "\n".join(lines)

    def _whitelist_mode(self) -> str:
        raw = str(self.config.get("whitelist_mode", _DEFAULT_WHITELIST_MODE)).strip().lower()
        if raw not in _WHITELIST_MODES:
            _console_note(f"config 'whitelist_mode'='{raw}' invalid; using '{_DEFAULT_WHITELIST_MODE}'", once=True)
            return _DEFAULT_WHITELIST_MODE
        return raw

    def _apply_whitelist(self, result) -> Tuple[Optional[Any], Optional[set], List[str]]:
        """Narrow the catalog to a whitelist. Returns (filtered|None, declarable|None, notes).

        Entries are skill names or directory paths (catalog skills under the
        dir are matched at any depth). An ABSENT or EMPTY whitelist → no
        filtering. A NON-EMPTY whitelist that matches nothing is an allow-list
        that permits nothing: it DENIES every skill (fail CLOSED), in both
        "hide" and "visible" modes — never the unfiltered catalog. Unknown
        names are noted and skipped. "hide" drops the rest entirely; "visible"
        keeps them in the catalog but NOT declarable.
        Trust-gate filtering runs BEFORE this.
        """
        raw = self.config.get("whitelist")
        if raw is None:
            return None, None, []
        if not isinstance(raw, list) or not all(isinstance(e, str) and e.strip() for e in raw):
            _console_note("config 'whitelist' must be a list of names/paths; ignoring", once=True)
            return None, None, []
        mode = self._whitelist_mode()
        allow: set = set()
        notes: List[str] = []
        for entry in _dedupe([e.strip() for e in raw]):
            if not self._expand_whitelist_entry(entry, result.skills, allow):
                notes.append(f"[whitelist] '{entry}' matched no skills (skipped)")
                # User-facing wire: the miss is otherwise MODEL-ONLY (catalog
                # note), so a typo'd name silently yielded an empty/short
                # catalog with no console signal. Announce once per process
                # (same dedupe registry as config-error/blocked-skill notes).
                # A miss skips ONLY its own entry: other entries still match
                # and are listed as usual (partial match never closes the
                # catalog; only an all-miss whitelist denies everything).
                _console_note(
                    f"whitelist entry '{entry}' matched no skills "
                    "(typo, or the skill is missing/blocked/invalid); "
                    "matched entries are unaffected",
                    once=True,
                )
        # An EMPTY configured list is the documented "no filtering" case.
        # (An absent list already returned above; malformed lists returned too.)
        if not raw:
            return None, None, notes
        # From here a NON-EMPTY whitelist was configured. If nothing matched,
        # that allow-list permits nothing: fall through to deny everything
        # rather than failing open to the unfiltered catalog.
        if mode == "visible":
            vis = sorted(s.name for s in result.skills if s.name not in allow)
            if vis:
                notes.append("[whitelist] " + ", ".join(vis) + " shown but not declarable")
            return None, allow, notes
        kept = [s for s in result.skills if s.name in allow]
        return ScanResult(skills=kept, notes=list(result.notes)), None, notes

    def _expand_whitelist_entry(self, entry: str, catalog_skills, allow: set) -> bool:
        """Add catalog skills under `entry` (dir/file) or matching `entry` (bare name).

        Returns False when the entry matched nothing (bare name with no catalog
        entry of that name) so the caller can note it instead of silently
        letting an empty allow-set through.
        """
        p = Path(entry).expanduser().resolve()
        if p.is_dir():
            matched = False
            for s in catalog_skills:
                if s.path and Path(s.path).resolve().is_relative_to(p):
                    allow.add(s.name)
                    matched = True
            return matched
        if p.is_file():
            for s in catalog_skills:
                if s.path and Path(s.path).resolve() == p.resolve():
                    allow.add(s.name)
                    return True
            return False
        catalog_names = {s.name for s in catalog_skills}
        if entry in catalog_names:
            allow.add(entry)
            return True
        return False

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
            # Another extension (e.g. scratch) already structured this message.
            # Only the LAST non-empty text block can carry the trailing
            # declaration (a declaration ends the reply); spans anywhere else
            # are inert prose and the message is left untouched.
            last_text_idx = None
            for i, block in enumerate(blocks):
                if (isinstance(block, dict) and block.get("type") == "text"
                        and (block.get("content") or "").strip()):
                    last_text_idx = i
            if last_text_idx is None:
                return
            content = blocks[last_text_idx].get("content") or ""
            if not _trailing_span(content):
                return  # inert: no trailing declaration
            blocks[last_text_idx:last_text_idx + 1] = self._split_spans(content, agent)
            msg["blocks"] = blocks
            return

        if not raw or not _trailing_span(raw):
            return  # inert: no trailing declaration, message untouched

        msg["blocks"] = self._split_spans(raw, agent)

    def _split_spans(self, text: str, agent) -> List[Dict[str, Any]]:
        """Split text into prose plus a single trailing declaration block.

        Callers verify _trailing_span(text) first; the raw span is kept as a
        faithful record for wire replay.
        """
        match = _trailing_span(text)
        if match is None:  # defensive: callers check first
            return [asdict(ContentBlock(
                type="text", content=text,
                origin_state=getattr(agent, "state_name", None),
            ))]

        result, _error = self._catalog(agent)
        catalog_names = {s.name for s in result.skills if s.valid} if result is not None else None
        declarable = getattr(agent, "_skills_declarable_names", None)
        check_set = declarable if declarable is not None else catalog_names

        names = _dedupe(re.split(r"[,\s]+", match.group(1)))
        if check_set is None:
            # Catalog unavailable: accept names unvalidated rather than
            # drop everything the model declared.
            valid, invalid = list(names), []
        else:
            valid = [n for n in names if n in check_set]
            invalid = [n for n in names if n not in check_set]

        blocks: List[Dict[str, Any]] = []
        prose = text[:match.start()]
        if prose:
            blocks.append(asdict(ContentBlock(
                type="text", content=prose,
                origin_state=getattr(agent, "state_name", None),
            )))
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

        ctx = getattr(agent, "ctx", None)
        journal = getattr(ctx, "journal", None)
        if journal:
            journal.record("SKILL_DECLARED", {
                "names": valid,
                "invalid": invalid,
                "turn": getattr(agent, "_turn_count", 0),
                "state": getattr(agent, "state_name", None),
            })
        if invalid:
            _console_note(
                "declared name(s) "
                f"{sorted(set(invalid))} are not in the skill catalog "
                "and were dropped from the active set"
            )
        return blocks

    async def on_assistant_message_async(self, msg, agent):
        """Async post-processor: triggered review for declared untrusted skills.

        Runs skill_lint (skill_hash records PASS) for each declared name that
        is catalog-visible but not yet trusted. Advisory modes (warn) keep
        the declaration regardless of the verdict; enforce mode never reaches
        here (unapproved skills were already blocked from the catalog); in
        "lint" mode a FAIL verdict drops the declared name from the live
        skillset block for this turn (see _drop_declared_skill).
        """
        blocks = msg.get("blocks")
        if not isinstance(blocks, list):
            return
        skillset = next((b for b in blocks if b.get("type") == "skillset"), None)
        if not skillset:
            return
        names = skillset.get("skill_names") or []
        if not names:
            return
        result, _error = self._catalog(agent)
        if result is None:
            return
        for name in names:
            await self._maybe_trigger_review(name, result, agent, skillset)

    async def _maybe_trigger_review(self, name, result, agent, skillset=None):
        """Run skill_lint for a declared catalog-visible unreviewed skill.

        Promote-only in advisory modes; enforceable under trust="lint"
        (FAIL drops the declaration this turn)."""
        entry = next((s for s in result.skills if s.name == name), None)
        if entry is None:
            return
        builtin = self.config.get("builtin_dir")
        custom = self.config.get("custom_dir")
        target = entry.root if getattr(entry, "is_folder", False) else entry.path
        verdict = trust_verdict(target, name, builtin_dir=Path(builtin) if isinstance(builtin, str) else None,
                                 custom_dir=Path(custom) if isinstance(custom, str) else None)
        if verdict == "trusted":
            return
        ctx = getattr(agent, "ctx", None)
        if ctx is None or getattr(ctx, "driver", None) is None:
            return  # nothing to review against (no model wired)
        from assets.core.eval_runner import dispatch_evaluator
        try:
            res = await dispatch_evaluator(ctx, "skill_lint", {"skill_path": str(target)}, agent=agent)
        except Exception as exc:
            _console_note(f"triggered review for '{name}' failed: {exc}")
            return
        if res.status == "PASS":
            _console_note(f"'{name}' passed triggered review and is now trusted")
        elif self._trust_mode() == "lint":
            self._drop_declared_skill(name, res, agent, skillset)
        else:
            _console_note(f"'{name}' did not pass triggered review ({res.reasoning}); stays advisory-only")

    def _drop_declared_skill(self, name, res, agent, skillset) -> None:
        """trust="lint" enforcement: remove one FAILED name from the live
        skillset block. Mutates the block's harness metadata (skill_names)
        only — its raw "content" span stays the faithful record of what the
        agent declared (wire replay). The body snapshot for this turn is
        reconciled away on the next sync_history pass (the latest declaration
        no longer lists the name); a console note + journal event make the
        drop visible and durable."""
        if skillset is None:
            return
        names = skillset.get("skill_names") or []
        if name not in names:
            return
        skillset["skill_names"] = [n for n in names if n != name]
        _console_note(
            f"'{name}' failed triggered skill_lint ({res.reasoning}); dropped from the active skillset"
        )
        journal = getattr(getattr(agent, "ctx", None), "journal", None)
        if journal:
            try:
                journal.record("SKILL_LINT_DROPPED", {
                    "name": name,
                    "reasoning": str(getattr(res, "reasoning", "") or ""),
                    "turn": getattr(agent, "_turn_count", 0),
                    "state": getattr(agent, "state_name", None),
                })
            except Exception:
                pass

    # --- console display ---

    def format_display(self, text, msg, agent):
        text = text or ""
        # Only the trailing declaration span is hidden from the console (the
        # active-set line below replaces it); spans mid-prose are the agent
        # explaining the syntax and stay visible.
        match = _trailing_span(text)
        cleaned = (text[:match.start()] + text[match.end():]).rstrip() if match else text
        block = getattr(agent, "_active_skillset_block", None)
        if isinstance(block, dict) and not block.get("expired"):
            # Backstop against gc-frozen blocks (a gc'd declaring message stops
            # being ticked): also require the declaration to be within the TTL
            # window measured in turns.
            declared_turn = block.get("declared_turn", 0)
            if getattr(agent, "_turn_count", 0) - declared_turn <= self.declaration_ttl:
                names = block.get("skill_names") or []
                if names:
                    cleaned = cleaned.rstrip() + f"\n\n*▸ activate skillset: {', '.join(names)}*"
        return cleaned

    # --- task-tier body injection (sync_history hook) ---

    def sync_history(self, internal_msgs, agent):
        """Reconcile the task-tier body snapshot with the latest live declaration.

        Called once per turn (ask.py, right after sync_context_snapshots).
        Single source of truth = the history blocks: the active set is the
        names of the LATEST non-expired <skillset> declaration block — never
        an instance attribute (extensions are re-instantiated on every
        get_active_extensions call).
        """
        try:
            self._sync_bodies(internal_msgs, agent)
        except Exception as exc:
            _console_note(f"body sync failed: {exc}")

    @staticmethod
    def _latest_declaration_names(internal_msgs) -> List[str]:
        """Names from the latest non-expired skillset block (reverse scan)."""
        for m in reversed(internal_msgs):
            if m.get("gc") or m.get("tombstone"):
                continue
            blocks = m.get("blocks")
            if not isinstance(blocks, list):
                continue
            for b in reversed(blocks):
                if isinstance(b, dict) and b.get("type") == "skillset" and not b.get("expired"):
                    names = b.get("skill_names")
                    return list(names) if isinstance(names, list) else []
        return []

    @staticmethod
    def _live_snapshot(internal_msgs):
        """The current skills body snapshot message, if any is live on the wire."""
        for m in internal_msgs:
            if (m.get("role") == "context" and m.get("extension") == "skills"
                    and not m.get("gc") and not m.get("tombstone")
                    and any(isinstance(b, dict) and not b.get("expired")
                            for b in m.get("blocks") or [])):
                return m
        return None

    def _sync_bodies(self, internal_msgs, agent):
        if not isinstance(internal_msgs, list):
            return
        names = _dedupe(self._latest_declaration_names(internal_msgs))
        snapshot = self._live_snapshot(internal_msgs)
        journal = getattr(getattr(agent, "ctx", None), "journal", None)

        # Empty active set (no live declaration, or an empty declaration):
        # SILENT removal — expire the snapshot's blocks so projection drops the
        # message from the wire with no tombstone and no marker text (§8).
        if not names:
            if snapshot is not None:
                for b in snapshot.get("blocks") or []:
                    if isinstance(b, dict):
                        b["expired"] = True
                if journal:
                    journal.record("SKILL_BODIES_REMOVED", {
                        "names": snapshot.get("skill_names") or [],
                        "turn": getattr(agent, "_turn_count", 0),
                        "state": getattr(agent, "state_name", None),
                    })
            return

        result, _error = self._catalog(agent)
        if result is None:
            # Catalog unavailable: leave history untouched (the last good
            # snapshot stays) rather than replacing bodies with notes.
            return
        catalog = {s.name: s for s in result.skills}
        sections = [_ACTIVE_HEADING]
        notes: List[str] = []
        loaded_names: List[str] = []
        for name in names:
            entry = catalog.get(name)
            if entry is None:
                notes.append(f"'{name}' is not in the skill catalog (skipped)")
                continue
            body, err = _load_body(entry, agent)
            if err:
                notes.append(f"'{name}' body unreadable: {err} (skipped)")
                continue
            if not body.strip():
                notes.append(f"'{name}' has an empty body (skipped)")
                continue
            sections.append(f"#### {name}\n{body.strip()}")
            loaded_names.append(name)
        if notes:
            sections.append("Notes: " + "; ".join(notes))
        content = "\n\n".join(sections)

        if snapshot is not None:
            if snapshot.get("content") == content:
                return  # unchanged set -> wire untouched (prefix cache preserved)
            for b in snapshot.get("blocks") or []:
                if isinstance(b, dict):
                    b["expired"] = True

        block = {
            "type": "tool_result",
            "content": content,
            "states": None,
            "ttl": None,
            "origin_state": getattr(agent, "state_name", "none"),
            "extension": "skills",
            "visible_to_user": False,
            "expired": False,
            "remaining_turns": None,
        }
        snapshot_msg = {
            "id": f"skl_{uuid.uuid4().hex[:6]}",
            "role": "context",
            "synthetic_context": True,
            "call_id": f"call_skl_{uuid.uuid4().hex[:8]}",
            "extension": "skills",
            "skill_names": names,
            "loaded_names": loaded_names,
            "origin_state": getattr(agent, "state_name", "none"),
            "gc": False,
            "content": content,
            "blocks": [block],
        }
        # Mirror sync_context_snapshots' insertion rule: keep an unanswered
        # user query as the final prompt turn.
        if internal_msgs and internal_msgs[-1].get("role") == "user":
            internal_msgs.insert(len(internal_msgs) - 1, snapshot_msg)
        else:
            internal_msgs.append(snapshot_msg)
        if journal:
            journal.record("SKILL_ACTIVATED", {
                "names": names,
                "replacement": snapshot is not None,
                "content_chars": len(content),
                "turn": getattr(agent, "_turn_count", 0),
                "state": getattr(agent, "state_name", None),
            })
