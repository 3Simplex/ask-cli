"""Skill discovery and structural validation (skills system, slice 1).

A skill is a situational capability package: frontmatter metadata plus a
markdown body, in one of two forms inside a skills directory:

  single-file:  <name>.md
  folder:       <name>/SKILL.md   (+ optional references/ and scripts/)

This module scans the built-in skills dir (assets/skills/) and the user's
custom dir (custom_skills_dir), validates frontmatter structure, resolves
name-level overrides (custom wins; newer built-in versions warn), and builds
a catalog of entries for later slices to inject into the system prompt.

Design: .scratch/skills-design.md (format §2, storage §3, scanner §14).
Slice 1 covers discovery/validation/catalog only — catalog injection, the
<skillset> extension, body placement, review stores, and the trust gate are
later slices.

PyYAML is not a dependency of this package, so frontmatter parsing is a
deliberately minimal parser scoped to the agreed format: `key: value`
scalars plus the folded `description: >` block. Nothing else is supported.
"""

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import defaults

# --- console notes ---

# Shared, best-effort console note for the skills subsystem (scanner, trust
# gate, review records, extensions). Skills-system diagnostics previously each
# grew their own print helper, and because catalog scans run several times per
# turn (prompt build, body sync, declaration handling) per-scan prints repeated
# identical yellow lines forever. Routing every note through here gives the
# subsystem ONE chokepoint with:
#   - once=True: a module-level registry so an identical (prefix, message)
#     pair is emitted at most once per process (recurring config errors,
#     corrupt stores, persistent scan failures);
#   - _note_sink: a test seam; when set it receives (prefix, message) instead
#     of printing;
#   - ASK_SKILLS_CONSOLE=quiet: suppresses all skills-system console notes
#     (the same information is still injected into the model's system prompt
#     as trust/scan/whitelist notes).
# Display problems must never fail a turn, so this swallows its own errors.

_console_emitted: set = set()
_note_sink = None


def console_note(prefix: str, message: str, *, once: bool = False) -> None:
    """Best-effort console note; ``prefix`` carries the rich markup label.

    once=True additionally dedupes identical (prefix, message) pairs for the
    lifetime of the process. ASK_SKILLS_CONSOLE=quiet suppresses the print.
    """
    if os.environ.get("ASK_SKILLS_CONSOLE", "").strip().lower() == "quiet":
        return
    if once:
        key = (prefix, message)
        if key in _console_emitted:
            return
        _console_emitted.add(key)
    try:
        if _note_sink is not None:
            _note_sink(prefix, message)
            return
        from rich.console import Console
        Console().print(f"{prefix} {message}")
    except Exception:
        pass

# --- frontmatter ---

REQUIRED_FIELDS = ("name", "description", "version")
KNOWN_FIELDS = ("name", "description", "version", "author", "authored", "license")

# Required terminator for reviewable skills: the skill's entry file (the
# <name>.md / SKILL.md body) must END with this marker as its final
# non-empty line. skill_lint verifies the marker was reached within the
# reviewable portion of the file, so a PASS verdict always covers the FULL
# content — a truncated file can never be approved. Approvals recorded
# before this policy are grandfathered (their records stay valid); the
# marker is enforced at the next review of any skill.
SKILL_EOF_MARKER = "<!-- END OF SKILL -->"

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(.*)$")


def parse_frontmatter(text: str) -> Tuple[Dict[str, str], Optional[str]]:
    """Parse the agreed frontmatter subset. Returns (fields, error).

    Supported shape only: a leading `---` fence, `key: value` scalar lines,
    a folded `key: >` block (indented continuation lines folded into one
    space-joined string), and the closing `---` fence. On any structural
    problem, returns the fields parsed so far plus an error string.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, "missing opening '---' frontmatter fence"
    close = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            close = i
            break
    if close is None:
        return {}, "missing closing '---' frontmatter fence"

    fields: Dict[str, str] = {}
    i = 1
    while i < close:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        m = _KEY_RE.match(stripped)
        if not m:
            return fields, f"malformed frontmatter line: {stripped!r}"
        key, value = m.group(1), m.group(2).strip()
        if value in (">", ">-", ">+"):
            # Folded block: consume following indented lines, fold to one string.
            block: List[str] = []
            i += 1
            while i < close:
                nxt = lines[i]
                if not nxt.strip():
                    block.append("")
                    i += 1
                    continue
                indent = len(nxt) - len(nxt.lstrip())
                if indent == 0:
                    break
                block.append(nxt.strip())
                i += 1
            # Fold: blank lines become newlines, wrapped lines join with spaces.
            parts = []
            for piece in block:
                if piece == "":
                    parts.append("\n")
                elif parts and not parts[-1].endswith("\n"):
                    parts.append(" " + piece)
                else:
                    parts.append(piece)
            fields[key] = "".join(parts).strip()
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        fields[key] = value
        i += 1
    return fields, None


def parse_semver(version: str) -> Optional[Tuple[int, int, int]]:
    """Return (major, minor, patch) for a valid MAJOR.MINOR.PATCH, else None."""
    m = _SEMVER_RE.match(version.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


# --- skill model ---

@dataclass
class Skill:
    name: str
    description: str
    version: str
    author: str = ""
    authored: str = ""
    license: str = ""
    source: str = "builtin"          # "builtin" | "custom"
    path: Optional[Path] = None      # the SKILL.md / <name>.md file
    root: Optional[Path] = None      # folder root for folder form, else None
    valid: bool = True
    errors: List[str] = field(default_factory=list)

    @property
    def is_folder(self) -> bool:
        return self.root is not None


@dataclass
class ScanResult:
    skills: List[Skill] = field(default_factory=list)   # catalog, sorted by name
    notes: List[str] = field(default_factory=list)      # human-readable warnings


# --- scanning ---

def _default_builtin_dir() -> Path:
    """Locate the built-in skills dir, mirroring context.py's asset resolution.

    ASK_ASSETS_DIR wins when set; otherwise the module's own location decides
    between the checkout layout (<repo>/assets/skills) and the installed one
    (<prefix>/share/ask/assets/skills).
    """
    if env := os.environ.get("ASK_ASSETS_DIR"):
        return Path(env) / "skills"
    here = Path(__file__).resolve().parent          # .../assets/core
    checkout = here.parent / "skills"               # .../assets/skills
    if checkout.is_dir():
        return checkout
    return here.parent.parent / "share" / "ask" / "assets" / "skills"


def default_custom_dir(config: Optional[dict] = None) -> Path:
    """Resolve custom_skills_dir from config (or defaults), expanded."""
    return Path(os.path.expanduser(defaults.get(config or {}, "custom_skills_dir")))


def _validate(skill: Skill, expected_name: str) -> List[str]:
    errors: List[str] = []
    for fname in REQUIRED_FIELDS:
        if not getattr(skill, fname, "").strip():
            errors.append(f"missing required field '{fname}'")
    if skill.version.strip() and parse_semver(skill.version) is None:
        errors.append(f"version '{skill.version}' is not valid semver (MAJOR.MINOR.PATCH)")
    if skill.name.strip() and skill.name.strip() != expected_name:
        errors.append(f"name '{skill.name}' does not match {'directory' if skill.is_folder else 'file name'} '{expected_name}'")
    return errors


def _load_skill_file(path: Path, expected_name: str, source: str, root: Optional[Path] = None):
    """Read one skill file and build a Skill. Returns (skill, parse_error)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    fields, parse_error = parse_frontmatter(text)
    skill = Skill(
        name=fields.get("name", "").strip(),
        description=fields.get("description", "").strip(),
        version=fields.get("version", "").strip(),
        author=fields.get("author", "").strip(),
        authored=fields.get("authored", "").strip(),
        license=fields.get("license", "").strip(),
        source=source,
        path=path,
        root=root,
    )
    return skill, parse_error


def _scan_dir(root_dir: Path, source: str) -> Tuple[Dict[str, Skill], List[str]]:
    """Scan one skills dir. Returns {name: Skill} (all found, valid or not) + notes."""
    found: Dict[str, Skill] = {}
    notes: List[str] = []
    if not root_dir.is_dir():
        return found, notes
    for entry in sorted(root_dir.iterdir()):
        path: Optional[Path] = None
        expected = ""
        folder_root: Optional[Path] = None
        if entry.is_file() and entry.suffix == ".md":
            path = entry
            expected = entry.stem
        elif entry.is_dir() and (entry / "SKILL.md").is_file():
            path = entry / "SKILL.md"
            expected = entry.name
            folder_root = entry
        if path is None:
            continue
        try:
            skill, parse_error = _load_skill_file(path, expected, source, folder_root)
        except OSError as exc:
            notes.append(f"skill '{expected}' unreadable: {exc}")
            continue
        # A frontmatter parse failure IS the diagnosis; don't pile on
        # missing-field notes for fields we never got to read.
        skill.errors = [parse_error] if parse_error else _validate(skill, expected)
        skill.valid = not skill.errors
        if not skill.valid:
            notes.append(f"skill '{expected}' ({source}) invalid: {'; '.join(skill.errors)}")
        # Key by filesystem identity (filename/dirname), which is unique per
        # dir by construction — keying by frontmatter name would let broken
        # skills (name="" or mismatched) collide and mask each other.
        if expected in found:
            notes.append(f"duplicate skill entry '{expected}' in {source} dir; keeping first")
            continue
        found[expected] = skill
    return found, notes


def scan_skills(builtin_dir: Optional[Path] = None, custom_dir: Optional[Path] = None) -> ScanResult:
    """Scan built-in and custom skills dirs, resolve overrides, build the catalog.

    Both roots are injectable so tests never depend on the real assets/skills
    or the user's home dir. The catalog contains only VALID skills, sorted by
    name; invalid entries are reported via notes (with the reason) and excluded.

    Override resolution: custom wins per name — but only when the custom entry
    is valid. A broken custom override never destroys a working built-in (the
    built-in is kept, with a note saying why the override was ignored). When
    both are valid and the built-in version is newer (semver compare — mtime
    is unreliable under nix store builds), a staleness note is emitted.
    """
    builtin_dir = Path(builtin_dir) if builtin_dir is not None else _default_builtin_dir()
    custom_dir = Path(custom_dir) if custom_dir is not None else default_custom_dir()

    builtin, notes = _scan_dir(builtin_dir, "builtin")
    custom, custom_notes = _scan_dir(custom_dir, "custom")
    notes.extend(custom_notes)

    # Keyed by filesystem identity (== frontmatter name for valid skills,
    # enforced by validation). Invalid built-ins never enter the catalog;
    # their notes were already emitted by _scan_dir.
    catalog: Dict[str, Skill] = {i: s for i, s in builtin.items() if s.valid}
    for ident, skill in custom.items():
        if not skill.valid:
            if ident in catalog:
                notes.append(
                    f"custom override '{ident}' is invalid; keeping the built-in "
                    "version (fix or remove the custom file to activate it)"
                )
            continue
        prev = catalog.get(ident)
        if prev is not None:
            # Custom (valid) wins per name, but warn when the built-in is newer.
            cur_v, new_v = parse_semver(prev.version), parse_semver(skill.version)
            if cur_v and new_v and cur_v > new_v:
                notes.append(
                    f"custom skill '{ident}' (version {skill.version}) is older than "
                    f"the built-in version ({prev.version}); consider updating your override"
                )
        catalog[ident] = skill

    return ScanResult(skills=sorted(catalog.values(), key=lambda s: s.name), notes=notes)


# --- hashing (used by later slices' review pipeline) ---

# Nix rewrites script shebangs at build time: "#!/usr/bin/env bash" becomes
# "#!/nix/store/<hash>-bash/bin/bash" (or similar). Both spellings are the
# SAME interpreter intent, so the interpreter token — everything between
# "#!" and the first argument — is replaced with a canonical placeholder
# before hashing. The nix rewrite then no longer changes the hash, while
# interpreter SWAPS (bash -> sh) and BODY changes still do. Files without a
# shebang (markdown skills) hash their raw bytes exactly as before.
_SHEBANG_INTERPRETER_PLACEHOLDER = b"#!<interpreter>"


def _normalize_shebang(data: bytes) -> bytes:
    """Canonicalize a shebang line so nix build rewrites don't change the hash.

    Nix rewrites "#!/usr/bin/env bash" to "#!/nix/store/<hash>-bash/bin/bash"
    (or similar). Both spellings name the SAME interpreter intent, so the
    interpreter PATH is replaced with a canonical placeholder while the
    interpreter IDENTITY (its basename) is kept. The shebang LINE is isolated
    at the first newline; the body is preserved verbatim. Two forms:

      "#!/usr/bin/env bash ..."  -> env form: the interpreter is the first
                                     ARGUMENT ("bash"); "/usr/bin/env" is
                                     discarded.
      "#!/bin/bash ..."          -> direct form: the interpreter IS the path;
                                     its basename ("bash") is the identity and
                                     the path (incl. any nix store prefix) is
                                     discarded.

    Both normalize to "#!<interpreter>:<identity>", so the env form and the
    nix-rewritten direct form AGREE, while a genuine swap (bash -> sh) and any
    BODY change still differ. Any remaining shebang arguments are preserved.
    Files without a shebang (markdown skills) are returned untouched, so their
    existing hashes and review records remain valid.
    """
    if not data.startswith(b"#!"):
        return data
    # Isolate the shebang line (up to the first newline) from the body.
    nl = data.find(b"\n")
    line, body = (data, b"") if nl == -1 else (data[:nl], data[nl:])
    tokens = line[2:].split()
    if not tokens:
        return _SHEBANG_INTERPRETER_PLACEHOLDER + body
    # env form: interpreter is the first argument; direct form: the path.
    if tokens[0] in (b"/usr/bin/env", b"env"):
        interp = tokens[1] if len(tokens) > 1 else b""
        args = tokens[2:]
    else:
        interp = tokens[0]
        args = tokens[1:]
    identity = interp.rsplit(b"/", 1)[-1]
    canonical = _SHEBANG_INTERPRETER_PLACEHOLDER + b":" + identity
    if args:
        canonical += b" " + b" ".join(args)
    return canonical + body


def _hash_file_bytes(data: bytes) -> str:
    """sha256 hex digest of a file's content, with the shebang normalized."""
    return hashlib.sha256(_normalize_shebang(data)).hexdigest()


def content_hash(path) -> str:
    """sha256 of a skill's content, in the review-record form 'sha256:<hex>'.

    Single-file skills hash the file's bytes. Folder skills hash a canonical
    manifest of every file under the root (sorted relative paths + per-file
    digests), so tampering with references/ or scripts/ is detected too.
    Shebangs are normalized in both branches (see _SHEBANG_INTERPRETER_
    PLACEHOLDER). Deterministic: same content in, same hash out.
    """
    p = Path(path)
    if p.is_file():
        return f"sha256:{_hash_file_bytes(p.read_bytes())}"
    if p.is_dir():
        entries = []
        for child in sorted(p.rglob("*"), key=lambda c: c.relative_to(p).as_posix()):
            if child.is_file():
                rel = child.relative_to(p).as_posix()
                entries.append(f"{rel}\n{_hash_file_bytes(child.read_bytes())}")
        manifest = "\n".join(entries)
        return f"sha256:{hashlib.sha256(manifest.encode('utf-8')).hexdigest()}"
    raise FileNotFoundError(f"skill path does not exist: {p}")
