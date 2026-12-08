"""Skill review-record store management (skills system, slice 4).

Design: .scratch/skills-design.md — §4 (review records & trust domains, the
separation rule), §4.1 (record structure), §5 (review pipeline).

Two stores, one per trust domain, NEVER mixed (§4):
  - Developer store: <builtin skills dir>/reviews.json — validates
    developer-shipped content only (assets/skills/).
  - User store: <custom skills dir>/reviews.json — validates
    user-originating content only (~/.local/share/ask/skills/).

A review record binds a verdict to a content hash by being recorded
TOGETHER with it; the skill file itself is never mutated or stamped, so
there is no stamp-then-hash ordering problem. An override of a bundled
skill is user-originating: its record goes to the user store and never
inherits the developer's approval (different content → different hash →
different domain).
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

from . import skills
from .skills import content_hash, parse_frontmatter

EVALUATOR_NAME = "skill_lint"
EVALUATOR_VERSION = "1.0.0"
STORE_FILENAME = "reviews.json"

# Trust-gate policies (design §11). "enforce" blocks skills with no approved
# record AND tampered ones; "warn" blocks tampered ones but only notes the
# unapproved; "off" skips the gate entirely.
TRUST_MODES = ("enforce", "warn", "off")
DEFAULT_TRUST_MODE = "enforce"


def _content_target(path):
    """The content unit to hash for a skill path.

    Folder skills (…/<name>/SKILL.md) hash the whole FOLDER so tampering with
    references/ or scripts/ is detected; single-file skills hash the file.
    make_record and the runtime trust gate both use this so the recorded hash
    and the checked hash always agree.
    """
    p = Path(path)
    if p.name == "SKILL.md":
        return p.parent
    return p


def resolve_store(skill_path, builtin_dir=None, custom_dir=None) -> Path:
    """Return the reviews.json path for a skill's trust domain (§4 rules 1-6).

    Content under the built-in (developer) skills dir belongs to the
    DEVELOPER store; everything else — custom skills, overrides, anything
    from outside the developer dir — belongs to the USER store. Injecting
    the dirs keeps this hermetic for tests.
    """
    path = Path(skill_path).resolve()
    if builtin_dir is None:
        builtin_dir = skills._default_builtin_dir()
    else:
        builtin_dir = Path(builtin_dir)
    try:
        path.relative_to(Path(builtin_dir).resolve())
        base = Path(builtin_dir).resolve()
    except ValueError:
        if custom_dir is None:
            custom_dir = skills.default_custom_dir()
        else:
            custom_dir = Path(custom_dir)
        base = Path(custom_dir).resolve()
    return base / STORE_FILENAME


def load_records(store_path) -> Dict[str, dict]:
    """Read a review store. Missing or corrupt stores degrade to {} (with a note)."""
    p = Path(store_path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _note(f"review store {p} unreadable ({exc}); starting empty")
        return {}
    if not isinstance(data, dict):
        _note(f"review store {p} has unexpected shape; starting empty")
        return {}
    return data


def write_record(store_path, skill_name: str, record: dict) -> None:
    """Read-modify-write one record into a store (creating the store if needed)."""
    p = Path(store_path)
    records = load_records(p)
    records[skill_name] = record
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(records, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def make_record(skill_path) -> Tuple[str, dict]:
    """Build the review record for a skill file. Returns (skill_name, record).

    Record shape is design §4.1: hash, verdict, evaluator_version,
    reviewed_at, author, version. The skill file is only READ — never
    mutated — so hashing and authoring are decoupled.
    """
    p = Path(skill_path)
    digest = content_hash(_content_target(p))
    name = p.parent.name if p.name == "SKILL.md" else p.stem
    author = ""
    version = ""
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
        fields, _ = parse_frontmatter(text)
        author = fields.get("author", "").strip()
        version = fields.get("version", "").strip()
    except OSError:
        pass  # content_hash already failed loudly upstream; stay graceful here
    record = {
        "hash": digest,
        "verdict": "PASS",
        "evaluator_version": f"{EVALUATOR_NAME}@{EVALUATOR_VERSION}",
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "author": author,
        "version": version,
    }
    return name, record


def trust_verdict(skill_path, skill_name, builtin_dir=None, custom_dir=None) -> str:
    """Classify one skill against its trust-domain store.

    Returns one of:
      "trusted"    — a record exists and its hash matches the content on disk.
      "tampered"   — a record exists but its hash no longer matches (the content
                     changed after approval — the bundled-skill tamper check).
      "unapproved" — no record for this skill in its store.
      "unreadable" — the content cannot be hashed (missing/unreadable file).
    """
    try:
        digest = content_hash(_content_target(skill_path))
    except Exception:
        return "unreadable"
    store = resolve_store(skill_path, builtin_dir=builtin_dir, custom_dir=custom_dir)
    record = load_records(store).get(skill_name)
    if not isinstance(record, dict):
        return "unapproved"
    if record.get("hash") == digest:
        return "trusted"
    return "tampered"


def apply_trust_gate(entries, mode=DEFAULT_TRUST_MODE, builtin_dir=None, custom_dir=None):
    """Filter catalog entries by trust. Returns (kept_entries, notes).

    Design §11: bundled skills ship pre-approved, so the runtime check for them
    is a TAMPER check (hash vs the committed developer-store record). Custom
    skills need an approval record in the user store. "Block by default for
    unhashed skills" is enforced via mode="enforce".

    Bootstrap: when mode is "enforce" but NEITHER trust store exists yet (a
    fresh checkout where no skill has been reviewed), enforcement would empty
    the catalog and make the harness unusable, so the gate degrades to advisory
    ("warn") for that scan and says so. Once any store exists, enforcement is
    full. Tampered skills are blocked in every non-off mode.
    """
    if mode not in TRUST_MODES:
        mode = DEFAULT_TRUST_MODE
    if mode == "off":
        return list(entries), []

    b_dir = Path(builtin_dir) if builtin_dir is not None else skills._default_builtin_dir()
    c_dir = Path(custom_dir) if custom_dir is not None else skills.default_custom_dir()
    notes: list = []
    if mode == "enforce" and entries and not ((b_dir / STORE_FILENAME).is_file() or (c_dir / STORE_FILENAME).is_file()):
        mode = "warn"
        notes.append("[trust] no review stores found yet; gate is advisory — run `ask -e skill_lint <skill>` to approve skills and enable enforcement")

    kept = []
    for skill in entries:
        target = skill.root if getattr(skill, "is_folder", False) else skill.path
        verdict = trust_verdict(target, skill.name, builtin_dir=b_dir, custom_dir=c_dir)
        if verdict == "trusted":
            kept.append(skill)
        elif verdict == "tampered":
            notes.append(f"[trust] '{skill.name}' content hash differs from its approved record (tampered); blocked")
        elif verdict == "unreadable":
            notes.append(f"[trust] '{skill.name}' content is unreadable; blocked")
        else:  # unapproved
            if mode == "enforce":
                notes.append(f"[trust] '{skill.name}' has no approved review record; blocked — run `ask -e skill_lint {target}` to approve")
            else:
                notes.append(f"[trust] '{skill.name}' not yet reviewed; allowed (advisory)")
                kept.append(skill)
    return kept, notes


def _note(message: str) -> None:
    try:
        from rich.console import Console
        Console().print(f"[yellow]skill-review:[/yellow] {message}")
    except Exception:
        pass
