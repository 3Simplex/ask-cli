"""Skills tool extension: catalog injection + gated `skill://` access on `read` and `run`.

Exposes a concise catalog of situational skills in the system prompt and
augments `read` and `run` as a BaseToolExtension:
  - `read(target="skill://<name>")` loads a skill's entry file (SKILL.md or <name>.md).
  - `read(target="skill://<name>/references/<file>")` reads a companion reference file.
  - `run(command="skill://<name>/scripts/<script> [args...]")` executes a bundled script.

Plain `read(<path>)` and `run(<cmd>)` remain untouched so agents (such as `dev`)
can still inspect and edit files on disk as normal data. Each `skill://` file is
validated at most once per content hash against its trust-domain `reviews.json`
store (with lazy triggered `skill_lint` in `lint`/`warn` modes) and never follows
paths outside the skill folder.
"""

import os
import shlex
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from assets.core.blocks import ContentBlock
from assets.core.binds import skill_binds
from assets.core import defaults
from assets.core.registry import ask_extension
from assets.core.skill_review import (
    DEFAULT_TRUST_MODE,
    STORE_FILENAME,
    TRUST_MODES,
    _contained_within,
    _resolve_developer_base,
    apply_trust_gate,
    plan_interpreter,
    prune_stale_records,
    record_key,
    resolve_store,
    trust_record,
)
from assets.core.skills import (
    SKILL_EOF_MARKER,
    ScanResult,
    _default_builtin_dir,
    console_note,
    content_hash,
    default_custom_dir,
    scan_skills,
)
from assets.extensions.base import BaseToolExtension

_SKILL_SCHEME = "skill://"
_DEFAULT_DECLARATION_TTL = 3
_PROTOCOL_LINE = (
    "A skill's instructions are not active until loaded. If a task matches a "
    "skill's description, load it first, then follow it."
)
_WHITELIST_MODES = ("hide", "visible")
_DEFAULT_WHITELIST_MODE = "hide"
_SHELL_META_TOKENS = ("&&", "||", ";", "|", "`", "$(", ">", "<", "\n", "\r")


def _declaration_ttl(config: dict) -> int:
    """Coerce the declaration_ttl config entry; anything invalid falls back to 3."""
    raw = config.get("declaration_ttl", _DEFAULT_DECLARATION_TTL)
    if raw is None:
        return None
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


def _format_entry_body(skill_name: str, raw_text: str, ttl: Optional[int] = None) -> str:
    body = _strip_frontmatter(raw_text).strip()
    lines = body.splitlines()
    if lines and lines[-1].strip() == SKILL_EOF_MARKER:
        body = "\n".join(lines[:-1]).rstrip()
    hdr = f"=== ACTIVE SKILL: {skill_name} (ttl: {ttl} user turn(s)) ===" if ttl is not None else f"=== ACTIVE SKILL: {skill_name} ==="
    return f"{hdr}\n{body}" if body else hdr


def _console_note(message: str, *, once: bool = False) -> None:
    """Best-effort console note; display problems must never fail a turn.

    Routed through core.skills.console_note (the subsystem's single chokepoint:
    quiet gate + once-dedup registry). Pass once=True for conditions that
    recur on every scan/call (invalid config, persistent scan/gate failures)
    so they surface once per process instead of once per turn.
    """
    console_note("[yellow]skills:[/yellow]", message, once=once)


# Prune-on-scan guard: stale review records are housekeeping, so pruning runs
# at most ONCE PER PROCESS, on the first successful catalog scan. Extensions
# are re-instantiated every call, so the flag must be module-level.
_SKILLS_PRUNE_DONE = False


def _reset_prune_flag() -> None:
    """Reset the once-per-process prune flag (test seam only)."""
    global _SKILLS_PRUNE_DONE
    _SKILLS_PRUNE_DONE = False


def _active_skills_spinner_suffix(internal_msgs) -> str:
    """Console spinner suffix listing live loaded skills and remaining turns."""
    items = []
    for m in internal_msgs or []:
        if m.get("gc") or m.get("tombstone") or m.get("role") != "tool":
            continue
        for b in m.get("blocks") or []:
            if isinstance(b, dict) and b.get("extension") == "skills" and not b.get("expired"):
                sname = b.get("skill_target") or b.get("skill_name")
                rem = b.get("remaining_turns")
                if sname:
                    items.append(f"{sname}: {rem}t" if rem is not None else sname)
    if not items:
        return ""
    from rich.markup import escape
    return escape(" | Skills [" + ", ".join(items) + "]")


@ask_extension(
    name="skills",
    description="Injects the skill catalog into the system prompt and gates skill:// reads and script runs via per-file trust records.",
)
class SkillsExtension(BaseToolExtension):

    default_exclude = set()
    _TARGET_TOOLS = {"read", "run"}

    @staticmethod
    def _is_natively_allowed(tool_name: str, agent, state_cfg=None) -> bool:
        states = getattr(agent, "states", None) or {}
        dynamic_states = getattr(agent, "dynamic_states", None) or {}
        state_name = getattr(agent, "state_name", "none")
        if state_name not in states and state_name not in dynamic_states:
            return False
        cfg = state_cfg if isinstance(state_cfg, dict) else (dynamic_states.get(state_name) or states.get(state_name) or {})
        profile_tools = (getattr(agent, "profile", None) or {}).get("tools", [])
        return tool_name in cfg.get("allowed_tools", []) and tool_name in profile_tools

    def _configured_tool_policy(self, tool_name: str) -> Tuple[str, bool]:
        """Return (mode: 'off'|'augment'|'skills_only', explicit_grant: bool)."""
        if tool_name not in self._TARGET_TOOLS:
            return "off", False
        exclude = set(self.config.get("exclude") or [])
        if tool_name in exclude:
            return "off", False

        tools_cfg = self.config.get("tools", "*")
        explicit_grant = False
        if isinstance(tools_cfg, dict):
            raw = str(tools_cfg.get(tool_name, "off")).strip().lower()
            if raw == "grant_skills_only":
                mode = "skills_only"
                explicit_grant = True
            elif raw in ("augment", "skills_only"):
                mode = raw
            else:
                mode = "off"
        elif tools_cfg == "*" or (isinstance(tools_cfg, list) and tool_name in tools_cfg):
            mode = "augment"
        else:
            mode = "off"

        if mode == "off":
            return "off", False

        so_cfg = self.config.get("skills_only")
        if so_cfg is True or (isinstance(so_cfg, list) and tool_name in so_cfg):
            mode = "skills_only"

        grant_cfg = self.config.get("grant", self.config.get("grant_skills_only"))
        if (
            grant_cfg is True
            or (isinstance(grant_cfg, str) and grant_cfg.strip() == tool_name)
            or (isinstance(grant_cfg, list) and tool_name in grant_cfg)
        ):
            explicit_grant = True
        return mode, explicit_grant

    def _effective_tool_mode(self, tool_name: str, agent, state_cfg=None) -> str:
        mode, explicit_grant = self._configured_tool_policy(tool_name)
        if mode == "off":
            return "off"
        if self._is_natively_allowed(tool_name, agent, state_cfg):
            return mode
        return "skills_only" if explicit_grant else "off"

    def granted_tools(self, agent, state_cfg) -> List[str]:
        granted = []
        for t in ("read", "run"):
            mode, explicit_grant = self._configured_tool_policy(t)
            if mode != "off" and explicit_grant and not self._is_natively_allowed(t, agent, state_cfg):
                granted.append(t)
        return granted

    def applies_to_tool(self, tool_name, agent, state_cfg=None) -> bool:
        return self._effective_tool_mode(tool_name, agent, state_cfg) != "off"

    @property
    def declaration_ttl(self) -> Optional[int]:
        return _declaration_ttl(self.config)

    def _trust_mode(self) -> str:
        """Coerce the "trust" config entry; invalid values fall back to enforce."""
        raw = str(self.config.get("trust", DEFAULT_TRUST_MODE)).strip().lower()
        if raw not in TRUST_MODES:
            _console_note(f"config 'trust'='{raw}' invalid; using '{DEFAULT_TRUST_MODE}'", once=True)
            return DEFAULT_TRUST_MODE
        return raw

    def _builtin_dir(self) -> Optional[Path]:
        builtin = self.config.get("builtin_dir")
        if isinstance(builtin, str) and builtin.strip():
            return Path(os.path.expanduser(builtin.strip()))
        return None

    def _custom_dir(self, agent=None) -> Optional[Path]:
        custom = self.config.get("custom_dir")
        if isinstance(custom, str) and custom.strip():
            return Path(os.path.expanduser(custom.strip()))
        ctx = getattr(agent, "ctx", None)
        if ctx is not None:
            ctx_dir = getattr(ctx, "custom_skills_dir", None)
            if ctx_dir is not None:
                return Path(os.path.expanduser(str(ctx_dir)))
            cfg = getattr(ctx, "config", None)
            if isinstance(cfg, dict) and isinstance(cfg.get("custom_skills_dir"), str) and cfg["custom_skills_dir"].strip():
                return Path(os.path.expanduser(cfg["custom_skills_dir"].strip()))
        return None

    def _maybe_prune_stores(self, agent, result) -> None:
        """Once per process, drop review records whose keyed file is deleted.

        Housekeeping only, not correctness: a record for a deleted skill is
        inert (the file is not in the catalog and the gate keys lookups by
        catalog skills), so pruning runs on the FIRST successful catalog scan
        of the session and never again. Stores are derived exactly the way the
        trust gate resolves them — per catalog skill PLUS each scanned dir's
        own store (a dir whose skills were ALL deleted contributes no catalog
        entries, yet its records are still stale). Best-effort by contract:
        a prune failure must never fail a turn, so it is noted once and
        swallowed. The audit log is append-only and never touched here.
        """
        global _SKILLS_PRUNE_DONE
        if _SKILLS_PRUNE_DONE:
            return
        _SKILLS_PRUNE_DONE = True  # set BEFORE the work: one attempt per process
        builtin_dir = self._builtin_dir()
        custom_dir = self._custom_dir(agent)
        try:
            stores = set()
            for s in result.skills:
                target = s.root if getattr(s, "is_folder", False) else s.path
                stores.add(resolve_store(target, builtin_dir=builtin_dir, custom_dir=custom_dir))
            for d in (
                builtin_dir if builtin_dir is not None else _default_builtin_dir(),
                custom_dir if custom_dir is not None else default_custom_dir(),
            ):
                stores.add(Path(os.path.expanduser(str(d))) / STORE_FILENAME)
            dropped: List[str] = []
            for store in sorted(stores):
                dropped.extend(prune_stale_records(store, builtin_dir=builtin_dir, custom_dir=custom_dir))
            if dropped:
                _console_note(f"pruned {len(dropped)} stale review record(s): {', '.join(sorted(dropped))}")
        except Exception as exc:  # housekeeping must never fail a turn
            _console_note(f"stale-record prune skipped: {exc}", once=True)

    # --- catalog (cached on the agent, keyed on the active state) ---

    @staticmethod
    def _result_fingerprint(result) -> Tuple:
        """Comparable identity of a ScanResult: catalog entries + notes.

        Two scans with the same fingerprint render identical prompt sections,
        so the cached object can be returned unchanged (prompt-prefix stable)
        even though a fresh scan ran.
        """
        skills_fp = tuple(
            (s.name, s.version, s.description, s.source, str(s.path), s.valid, tuple(s.errors), getattr(s, "trust_status", ""))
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
        builtin_dir = self._builtin_dir()
        custom_dir = self._custom_dir(agent)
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
            result = scan_skills(builtin_dir=builtin_dir, custom_dir=custom_dir)
        except Exception as exc:  # degrade with a note, never raise into the loop
            error = str(exc)
            _console_note(f"catalog scan failed: {error}", once=True)
        if result is not None:
            # Housekeeping before the gate reads the stores (once per process).
            self._maybe_prune_stores(agent, result)
            try:
                pre_names = {s.name for s in result.skills}
                kept, gate_notes = apply_trust_gate(
                    result.skills,
                    self._trust_mode(),
                    builtin_dir=builtin_dir,
                    custom_dir=custom_dir,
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
        else:
            agent._skills_declarable_names = None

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
        any_enabled = any(self._configured_tool_policy(t)[0] != "off" for t in ("read", "run"))
        if not any_enabled:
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
            t_status = getattr(skill, "trust_status", "")
            badge = f" [{t_status}]" if t_status else ""
            lines.append(f"  - `{skill.name}` v{skill.version} ({skill.source}){badge}: {description}")
        if trust_notes:
            lines.append("  Trust notes: " + "; ".join(trust_notes))
        lines.append(f"  {_PROTOCOL_LINE}")
        usage_parts = []
        read_mode = self._effective_tool_mode("read", agent, state_cfg) if "read" in tools_whitelist else "off"
        run_mode = self._effective_tool_mode("run", agent, state_cfg) if "run" in tools_whitelist else "off"
        if read_mode != "off":
            desc = (
                'load a skill with `read(target="skill://<name>")` and read folder references with '
                '`read(target="skill://<name>/references/<file>")`'
            )
            if read_mode == "skills_only":
                desc += " (`read` is skills-only in this state)"
            usage_parts.append(desc)
        if run_mode != "off":
            desc = 'execute bundled scripts with `run(command="skill://<name>/scripts/<script> [args...]")`'
            if run_mode == "skills_only":
                desc += " (`run` is skills-only in this state)"
            usage_parts.append(desc)
        if usage_parts:
            suffix = ""  # bind: skills_only mode skips the augment override below
            if read_mode == "augment" or run_mode == "augment":
                suffix = " Plain filesystem `read`/`run` remain normal data/command operations."
            lines.append("  Usage: " + "; ".join(usage_parts) + "." + suffix)
            if read_mode != "off" and self.declaration_ttl is not None:
                lines.append(
                    f"  Retention: loaded skill/reference reads stay visible for {self.declaration_ttl} "
                    f"USER turn(s) (one user message through the agent's full reply to it, however many "
                    f"assistant messages and tool calls that reply contains) before becoming "
                    "`[Output expired]`; retain key facts or re-read via `skill://` if needed later."
                )
        else:
            lines.append(
                '  Usage: skills are loaded via `read(target="skill://<name>")` (and `run(command="skill://<name>/scripts/<script>")` for scripts). '
                "Transition to or create a state with `read` (and `run` for scripts) to use them."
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
        if isinstance(raw, str) and raw.strip() == "*":
            return None, None, []
        if not isinstance(raw, list) or not all(isinstance(e, str) and e.strip() for e in raw):
            _console_note("config 'whitelist' must be '*' or a list of names/paths; ignoring", once=True)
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
                notes.append("[whitelist] " + ", ".join(vis) + " shown but not usable")
            return None, allow, notes
        kept = [s for s in result.skills if s.name in allow]
        return ScanResult(skills=kept, notes=list(result.notes)), None, notes

    def _expand_whitelist_entry(self, entry: str, catalog_skills, allow: set) -> bool:
        """Add catalog skills under `entry` (dir/file) or matching `entry` (bare name).

        Returns False when the entry matched nothing (bare name with no catalog
        entry of that name) so the caller can note it instead of silently
        letting an empty allow-set through.
        """
        if entry == "*":
            allow.update(s.name for s in catalog_skills)
            return True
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

    @staticmethod
    def _is_masked_by_sandbox(path: Path) -> bool:
        for candidate in (Path(os.path.abspath(str(path))), path.resolve()):
            for masked in (Path("/home"), Path("/root"), Path("/tmp")):
                if candidate == masked or candidate.is_relative_to(masked):
                    return True
        return False

    # --- tool schema & middleware ---

    def transform_tool_schema(self, tool_name, schema, agent, state_cfg):
        mode = self._effective_tool_mode(tool_name, agent, state_cfg)
        if mode == "off":
            return schema
        fn = schema.setdefault("function", {})
        props = fn.setdefault("parameters", {}).setdefault("properties", {})
        if tool_name == "read" and "target" in props:
            if mode == "skills_only":
                fn["description"] = "Load an approved skill or skill reference via 'skill://' URI. General filesystem and URL reads are disabled."
                props["target"]["description"] = "A skill URI: 'skill://<name>' or 'skill://<name>/references/<file>'."
            else:
                props["target"]["description"] = (
                    props["target"].get("description", "").rstrip(".")
                    + "; or 'skill://<name>' / 'skill://<name>/references/<file>' to load an approved skill or reference."
                )
        elif tool_name == "run" and "command" in props:
            if mode == "skills_only":
                fn["description"] = "Execute an approved bundled skill script via 'skill://' URI. Arbitrary shell commands are disabled."
                props["command"]["description"] = "A skill script command: 'skill://<name>/scripts/<script> [args...]' (no shell chaining)."
            else:
                props["command"]["description"] = (
                    props["command"].get("description", "").rstrip(".")
                    + "; or 'skill://<name>/scripts/<script> [args...]' to run a bundled skill script (no shell chaining)."
                )
        return schema

    def _resolve_skill_target(self, uri: str, agent, require_folder_file: bool = False) -> Tuple[Optional[Any], Optional[Path], Optional[str]]:
        spec = uri[len(_SKILL_SCHEME):].strip("/")
        if not spec:
            return None, None, "Error: Missing skill name in 'skill://' target."
        parts = spec.split("/", 1)
        skill_name = parts[0]
        rel_path = parts[1] if len(parts) > 1 else ""

        result, _error = self._catalog(agent)
        if result is None:
            return None, None, "Error: Skill catalog is unavailable."
        entry = next((s for s in result.skills if s.valid and s.name == skill_name), None)
        declarable = getattr(agent, "_skills_declarable_names", None)
        if entry is None or (declarable is not None and skill_name not in declarable):
            return None, None, f"Error: Skill '{skill_name}' is not available in the active skill catalog."

        if not entry.is_folder:
            if require_folder_file:
                return None, None, f"Error: Skill '{skill_name}' is a single-file skill and has no scripts."
            if rel_path and rel_path != entry.path.name:
                return None, None, f"Error: Single-file skill '{skill_name}' has no companion path '{rel_path}'."
            return entry, entry.path, None

        if not rel_path or rel_path == "SKILL.md":
            if require_folder_file:
                return None, None, f"Error: Specify a script path (e.g. 'skill://{skill_name}/scripts/<script>')."
            return entry, entry.path, None

        rel = Path(rel_path)
        if rel.is_absolute() or ".." in rel.parts:
            return None, None, f"Error: Invalid skill companion path '{rel_path}'."

        candidate = entry.root / rel
        if not candidate.exists() or not candidate.is_file():
            return None, None, f"Error: Skill file '{skill_name}/{rel_path}' does not exist."
        builtin_dir = self._builtin_dir()
        if _resolve_developer_base(entry.root, builtin_dir) is not None and not _contained_within(entry.root, candidate):
            return None, None, f"Error: Skill file '{skill_name}/{rel_path}' escapes its skill directory."
        return entry, candidate, None

    async def _authorize_skill_file(self, entry, file_path: Path, agent, ctx, require_executable: bool = False) -> Tuple[bool, str]:
        mode = self._trust_mode()
        if mode == "off":
            return True, "trust=off"

        builtin_dir = self._builtin_dir()
        custom_dir = self._custom_dir(agent)
        if mode == "enforce":
            consulted = [resolve_store(file_path, builtin_dir=builtin_dir, custom_dir=custom_dir)]
            res, _ = self._catalog(agent)
            if res is not None:
                for s in res.skills:
                    t = s.root if getattr(s, "is_folder", False) else s.path
                    consulted.append(resolve_store(t, builtin_dir=builtin_dir, custom_dir=custom_dir))
            if not any(store.is_file() for store in set(consulted)):
                mode = "lint"

        key, _ = record_key(file_path, skill_root=entry.root)
        verdict, record = trust_record(
            file_path, key, builtin_dir=builtin_dir, custom_dir=custom_dir, skill_root=entry.root
        )
        if verdict == "trusted":
            if require_executable and (record or {}).get("executable") is not True:
                return False, (
                    f"'{key}' is approved for reading but not for execution: its review record "
                    "carries no executable tag (non-script content, or reviewed before the "
                    "executable-tag schema). Re-review with `ask -e skill_lint` if it should run."
                )
            return True, "trusted"
        if verdict == "failed":
            reason = str((record or {}).get("reasoning", "") or "no reason recorded")
            return False, f"'{key}' previously failed skill_lint ({reason}); edit the file to trigger re-review."
        if verdict == "unreadable":
            return False, f"'{key}' is unreadable."
        if verdict == "tampered" and mode in ("enforce", "warn"):
            return False, (
                f"'{key}' content hash differs from its approved record (tampered); "
                f"blocked — run `ask -e skill_lint {file_path}` to re-approve."
            )
        if verdict == "superseded" and mode in ("enforce", "warn"):
            return False, (
                f"'{key}' was reviewed under an older skill_lint version; blocked — "
                f"run `ask -e skill_lint {file_path}` to re-approve under current rules."
            )

        if mode == "enforce":
            return False, f"'{key}' has no approved review record; run `ask -e skill_lint {file_path}` to approve."

        if ctx is None or getattr(ctx, "driver", None) is None:
            if mode == "warn" and not require_executable:
                _console_note(f"'{key}' not yet reviewed (no model wired for lint); allowed advisory")
                return True, "advisory"
            return False, f"'{key}' requires skill_lint approval before use (no model wired to review it)."

        from assets.core.eval_runner import dispatch_evaluator
        eval_input: Dict[str, Any] = {"skill_path": str(file_path)}
        if builtin_dir is not None:
            eval_input["builtin_dir"] = str(builtin_dir)
        if custom_dir is not None:
            eval_input["custom_dir"] = str(custom_dir)
        try:
            res = await dispatch_evaluator(ctx, "skill_lint", eval_input, agent=agent)
        except Exception as exc:
            if mode == "warn":
                _console_note(f"triggered review for '{key}' errored ({exc}); allowed advisory")
                return True, "advisory"
            return False, f"Triggered review for '{key}' failed: {exc}"

        if res.status == "PASS":
            if require_executable:
                # The post-hook wrote a fresh record during dispatch; execution
                # requires the CURRENT record to carry the executable tag.
                fresh_verdict, fresh_record = trust_record(
                    file_path, key, builtin_dir=builtin_dir, custom_dir=custom_dir, skill_root=entry.root
                )
                if not (fresh_verdict == "trusted" and (fresh_record or {}).get("executable") is True):
                    return False, (
                        f"'{key}' passed triggered review but is not approved for execution "
                        "(its fresh record carries no executable tag — non-script content)."
                    )
            _console_note(f"'{key}' passed triggered review and is now trusted")
            return True, "passed"
        if mode == "warn" and not require_executable:
            _console_note(f"'{key}' did not pass triggered review ({res.reasoning}); allowed advisory")
            return True, "advisory"

        journal = getattr(ctx, "journal", None)
        if journal:
            try:
                journal.record("SKILL_LINT_DROPPED", {
                    "name": key,
                    "reasoning": str(getattr(res, "reasoning", "") or ""),
                    "turn": getattr(agent, "_turn_count", 0),
                    "state": getattr(agent, "state_name", None),
                })
            except Exception:
                pass
        return False, f"'{key}' failed triggered skill_lint ({res.reasoning})."

    @staticmethod
    def _find_live_skill_blocks(internal_msgs, target_key: str, current_state: str) -> List[Dict[str, Any]]:
        matches = []
        for m in internal_msgs or []:
            if m.get("gc") or m.get("tombstone") or m.get("role") != "tool":
                continue
            for b in m.get("blocks") or []:
                if not isinstance(b, dict) or b.get("expired"):
                    continue
                if b.get("extension") != "skills":
                    continue
                allowed_states = b.get("states")
                if allowed_states is not None and current_state not in allowed_states:
                    continue
                if (b.get("skill_target") or b.get("skill_name")) == target_key:
                    matches.append(b)
        return matches

    async def wrap_tool_call(self, tool_name, args, ctx, agent, internal_msgs, call_next):
        state_cfg = agent.dynamic_states.get(agent.state_name) or agent.states.get(agent.state_name, {})
        mode = self._effective_tool_mode(tool_name, agent, state_cfg)
        if mode == "off":
            return await call_next(args)

        journal = getattr(ctx, "journal", None)

        if tool_name == "read":
            raw_target = args.get("target", args.get("path", args.get("url", "")))
            if not (isinstance(raw_target, str) and raw_target.strip().startswith(_SKILL_SCHEME)):
                if mode == "skills_only":
                    return {"role": "tool", "content": "Error: 'read' is restricted to 'skill://' targets in this state."}
                return await call_next(args)

            entry, file_path, err = self._resolve_skill_target(raw_target.strip(), agent, require_folder_file=False)
            if err:
                return {"role": "tool", "content": err}

            if entry.is_folder and file_path != entry.path:
                ok_entry, reason_entry = await self._authorize_skill_file(entry, entry.path, agent, ctx)
                if not ok_entry:
                    return {"role": "tool", "content": f"Error: {reason_entry}"}

            ok, reason = await self._authorize_skill_file(entry, file_path, agent, ctx)
            if not ok:
                return {"role": "tool", "content": f"Error: {reason}"}

            rel_target = file_path.relative_to(entry.root).as_posix() if entry.root else file_path.name
            target_key = entry.name if file_path == entry.path else f"{entry.name}/{rel_target}"
            eff_ttl = agent.ttl_override("read", extension_ttl=self.declaration_ttl) if hasattr(agent, "ttl_override") else self.declaration_ttl
            if eff_ttl is None:
                ttl_note = "retained"
            elif eff_ttl == 0:
                ttl_note = "expired (ttl=0 — not retained)"
            else:
                ttl_note = f"ttl={eff_ttl} user turn(s)"
            try:
                cur_hash = content_hash(file_path)
            except Exception:
                cur_hash = None

            live_blocks = self._find_live_skill_blocks(internal_msgs, target_key, getattr(agent, "state_name", "none"))
            matching = [b for b in live_blocks if cur_hash is not None and b.get("file_hash") == cur_hash]
            if matching:
                keep = matching[-1]
                keep["ttl"] = eff_ttl
                keep["remaining_turns"] = eff_ttl
                keep["expired"] = (eff_ttl == 0)
                if eff_ttl is not None:
                    keep["ttl_unit"] = "user_turn"
                for stale in live_blocks:
                    if stale is not keep:
                        stale["expired"] = True
                _console_note(f"refreshed '{target_key}' ({ttl_note})")
                label = f"ACTIVE SKILL: {entry.name}" if file_path == entry.path else f"ACTIVE REFERENCE: {target_key}"
                refresh_verb = "TTL reset to" if eff_ttl not in (0, None) else ""
                phrase = f"{refresh_verb} {ttl_note}".strip()
                return {"role": "tool", "content": f"=== {label} (already in context — {phrase}) ===", "_extension_ttl": 1}

            for stale in live_blocks:
                stale["expired"] = True

            ret_msg = await call_next({**args, "target": str(file_path)})
            content = ret_msg.get("content")
            if isinstance(content, str) and not content.startswith(("Error:", "User aborted")):
                if file_path == entry.path:
                    formatted = _format_entry_body(entry.name, content, ttl=eff_ttl)
                    ret_msg["content"] = formatted
                    for b in ret_msg.get("blocks") or []:
                        if isinstance(b, dict) and b.get("type") == "tool_result":
                            b["content"] = formatted
                    _console_note(f"loaded '{entry.name}' ({ttl_note})")
                    if journal:
                        journal.record("SKILL_ACTIVATED", {
                            "name": entry.name,
                            "file": str(file_path),
                            "ttl": eff_ttl,
                            "turn": getattr(agent, "_turn_count", 0),
                            "state": getattr(agent, "state_name", None),
                        })
                else:
                    _console_note(f"loaded reference '{target_key}' ({ttl_note})")
                    if journal:
                        journal.record("SKILL_REFERENCE_READ", {
                            "name": entry.name,
                            "file": str(file_path),
                            "ttl": eff_ttl,
                            "turn": getattr(agent, "_turn_count", 0),
                            "state": getattr(agent, "state_name", None),
                        })
                if self.declaration_ttl is not None:
                    ret_msg.setdefault("_extension_ttl", self.declaration_ttl)
                if "blocks" in ret_msg and isinstance(ret_msg["blocks"], list):
                    for b in ret_msg["blocks"]:
                        if isinstance(b, dict):
                            b["extension"] = "skills"
                            # declaration_ttl counts USER turns (one per user
                            # message), not assistant messages — tick_turn_blocks
                            # skips these; tick_user_turn_blocks owns them.
                            if eff_ttl is not None:
                                b["ttl_unit"] = "user_turn"
                            b["skill_name"] = entry.name
                            b["skill_target"] = target_key
                            b["file_hash"] = cur_hash
                else:
                    blk = asdict(ContentBlock(
                        type="tool_result",
                        content=ret_msg.get("content", ""),
                        origin_state=getattr(agent, "state_name", None),
                        extension="skills",
                    ))
                    blk["skill_name"] = entry.name
                    blk["skill_target"] = target_key
                    blk["file_hash"] = cur_hash
                    # declaration_ttl counts USER turns, not assistant messages
                    # (see tick_user_turn_blocks in assets/core/blocks.py).
                    if eff_ttl is not None:
                        blk["ttl_unit"] = "user_turn"
                    ret_msg["blocks"] = [blk]
            return ret_msg

        if tool_name == "run":
            raw_cmd = args.get("command", "")
            if not (isinstance(raw_cmd, str) and raw_cmd.lstrip().startswith(_SKILL_SCHEME)):
                if mode == "skills_only":
                    return {"role": "tool", "content": "Error: 'run' is restricted to 'skill://' script commands in this state."}
                # Plain (non-skill://) run: explicitly no binds — this forward
                # did not earn any, and must never inherit an outer value.
                with skill_binds(()):
                    return await call_next(args)

            stripped = raw_cmd.strip()
            if any(tok in stripped for tok in _SHELL_META_TOKENS):
                return {"role": "tool", "content": "Error: Shell chaining or redirection is not allowed in 'skill://' commands."}
            try:
                tokens = shlex.split(stripped)
            except ValueError as exc:
                return {"role": "tool", "content": f"Error: Invalid 'skill://' command syntax: {exc}"}
            if not tokens or not tokens[0].startswith(_SKILL_SCHEME):
                return {"role": "tool", "content": "Error: Invalid 'skill://' command."}

            entry, script_path, err = self._resolve_skill_target(tokens[0], agent, require_folder_file=True)
            if err:
                return {"role": "tool", "content": err}

            ok_entry, reason_entry = await self._authorize_skill_file(entry, entry.path, agent, ctx)
            if not ok_entry:
                return {"role": "tool", "content": f"Error: {reason_entry}"}
            ok, reason = await self._authorize_skill_file(entry, script_path, agent, ctx, require_executable=True)
            if not ok:
                return {"role": "tool", "content": f"Error: {reason}"}

            plan = plan_interpreter(script_path)
            if plan is None:
                return {"role": "tool", "content": (
                    f"Error: no supported interpreter for '{script_path.name}' "
                    "(malformed/unsupported shebang, or unknown type with no exec bit)."
                )}
            prefix, uses_python = plan
            if prefix and prefix[0] is not sys.executable:
                # Runtime-only availability check: the planner and the review
                # path NEVER consult PATH (records stay machine-independent).
                resolved = shutil.which(prefix[0])
                if resolved is None:
                    return {"role": "tool", "content": (
                        f"Error: skill script requires '{prefix[0]}', which is "
                        "not available on PATH."
                    )}
                prefix = [resolved]
            exec_tokens = [*prefix, str(script_path), *tokens[1:]]
            cmd_body = " ".join(shlex.quote(t) for t in exec_tokens)
            safe_cmd = f"PYTHONDONTWRITEBYTECODE=1 {cmd_body}" if uses_python else cmd_body

            sandbox_binds: List[Tuple[str, str]] = []
            use_sandbox = bool(
                ctx is not None
                and isinstance(getattr(ctx, "config", None), dict)
                and defaults.get(ctx.config, "use_sandbox_default")
            )
            if use_sandbox and entry.source == "custom" and entry.root is not None and self._is_masked_by_sandbox(entry.root):
                bind_path = str(entry.root.resolve())
                sb_cfg = self.config.get("sandbox_bind")
                if sb_cfg is False or (isinstance(sb_cfg, str) and sb_cfg.strip().lower() in ("false", "no", "off", "deny")):
                    return {
                        "role": "tool",
                        "content": f"Error: Custom skill '{entry.name}' ({bind_path}) is hidden by --sandbox and 'sandbox_bind' is disabled.",
                    }
                if sb_cfg is True or (isinstance(sb_cfg, str) and sb_cfg.strip().lower() in ("true", "yes", "on", "allow")):
                    allowed_bind = True
                else:
                    binds_map = getattr(ctx, "skill_sandbox_binds", None)
                    if not isinstance(binds_map, dict):
                        binds_map = {}
                        ctx.skill_sandbox_binds = binds_map
                    if bind_path in binds_map:
                        allowed_bind = bool(binds_map[bind_path])
                    else:
                        prompt_fn = getattr(ctx, "async_prompt_user", None)
                        if not callable(prompt_fn):
                            return {
                                "role": "tool",
                                "content": f"Error: Custom skill '{entry.name}' ({bind_path}) is hidden by --sandbox and cannot prompt for a session bind mount.",
                            }
                        prompt_msg = (
                            f"Sandbox (-s) hides custom skill '{entry.name}' ({bind_path}). "
                            "Read-only bind-mount it for this session? (y/n): "
                        )
                        ui_lock = getattr(ctx, "ui_lock", None)
                        if ui_lock is not None:
                            async with ui_lock:
                                ans = await prompt_fn(prompt_msg)
                        else:
                            ans = await prompt_fn(prompt_msg)
                        allowed_bind = ans.strip().lower() == "y"
                        binds_map[bind_path] = allowed_bind
                if not allowed_bind:
                    return {
                        "role": "tool",
                        "content": f"Error: Sandbox bind mount denied for custom skill '{entry.name}' ({bind_path}).",
                    }
                sandbox_binds.append((bind_path, bind_path))
                abs_root = os.path.abspath(str(entry.root))
                if abs_root != bind_path:
                    sandbox_binds.append((bind_path, abs_root))

            rel_script = script_path.relative_to(entry.root).as_posix() if entry.root else script_path.name
            _console_note(f"running script '{entry.name}/{rel_script}'")
            if journal:
                journal.record("SKILL_SCRIPT_RUN", {
                    "name": entry.name,
                    "script": str(script_path),
                    "turn": getattr(agent, "_turn_count", 0),
                    "state": getattr(agent, "state_name", None),
                })
            # Binds ride the trusted in-process channel (ContextVar), scoped
            # to this exact forwarded call; tool args never carry them because
            # they are model-authored. () when no binds were granted.
            with skill_binds(sandbox_binds):
                next_args = {**args, "command": safe_cmd}
                return await call_next(next_args)

        return await call_next(args)
