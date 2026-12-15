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
from typing import Dict, List, Optional, Tuple

from . import skills
from .skills import content_hash, parse_frontmatter

EVALUATOR_NAME = "skill_lint"
EVALUATOR_VERSION = "1.0.0"
STORE_FILENAME = "reviews.json"

# Trust-gate policies (design §11). "enforce" blocks skills with no approved
# record AND tampered ones; "warn" blocks tampered ones but only notes the
# unapproved (pure advisory); "lint" keeps tampered skills catalog-visible so
# a declaration triggers skill_lint (PASS re-approves the changed content;
# FAIL drops the declared skill for that turn and records the FAIL verdict),
# notes the unapproved, and lets the extension's triggered skill_lint drop a
# declared skill on a FAIL verdict; "off" skips the gate entirely. Content
# matching a recorded FAIL verdict is blocked in every non-off mode with the
# stored reasoning (fail fast — no re-review while the hash matches).
TRUST_MODES = ("enforce", "warn", "lint", "off")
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


def _symlink_escapes(root, target_path) -> bool:
    """True if a symlink under the skill's content unit resolves OUTSIDE it.

    Developer-shipped skills must be self-contained (design §11): a symlink
    pointing outside the skill folder binds the approval to content that lives
    outside the approved unit — that is rejected by the trust gate. For folder
    skills, every entry under the root is checked (references/, scripts/, and
    nested paths included — the same enumeration content_hash uses). A symlink
    resolving to another file WITHIN the folder is fine: content_hash follows
    it and hashes the target's bytes, so the approval still covers the real
    content. A broken symlink resolves outside the root and is rejected.

    Custom/user-domain skills are not checked here — they keep full symlink
    flexibility (a user may legitimately point references at their own files).
    """
    root = Path(root).resolve()

    def _escapes(p: Path) -> bool:
        try:
            return not p.resolve().is_relative_to(root)
        except OSError:
            return True  # unresolvable link: cannot stay contained

    if target_path.is_file() and not target_path.is_dir():
        if target_path.is_symlink():
            return _escapes(target_path)
        return False
    for child in target_path.rglob("*"):
        if child.is_symlink() and _escapes(child):
            return True
    return False


def _structural_developer_base(path: Path) -> Optional[Path]:
    """Innermost `<...>/assets/skills` ancestor of a path, or None.

    The developer domain is a LAYOUT convention: anything under an
    `assets/skills` tree is developer-shipped content, so its review record
    belongs to that tree's OWN developer store. This is independent of
    ASK_ASSETS_DIR and of where the running module was built, which is what
    lets an installed binary review a working-tree skill and still land the
    record in that checkout's developer store.
    """
    for parent in path.parents:
        if parent.name == "skills" and parent.parent.name == "assets":
            return parent
    return None


def _resolve_developer_base(skill_path, builtin_dir=None) -> Optional[Path]:
    """The developer-store base dir for a skill, or None if user-domain.

    Precedence:
      1. An explicitly injected `builtin_dir` is authoritative: the skill is
         developer-domain iff it is under that dir (tests rely on this).
      2. Otherwise (production, builtin_dir=None) the developer domain is
         resolved STRUCTURALLY from the content's own location (see
         _structural_developer_base), then by the legacy candidate dirs as a
         fallback for non-`assets/skills` layouts.
    """
    path = Path(skill_path).resolve()
    if builtin_dir is not None:
        base = Path(builtin_dir).resolve()
        try:
            path.relative_to(base)
            return base
        except ValueError:
            return None
    structural = _structural_developer_base(path)
    if structural is not None:
        return structural
    for base in _builtin_dir_candidates():
        try:
            path.relative_to(base)
            return base
        except ValueError:
            continue
    return None


def _builtin_dir_candidates() -> List[Path]:
    """Built-in skills dirs to consider for trust-domain routing, in order.

    skills._default_builtin_dir() honors ASK_ASSETS_DIR, which points at the
    packaged store copy even when running from a checkout — so reviewing a
    working-tree assets/skills/ file through the installed CLI would
    otherwise misroute its record to the USER store. The checkout's own
    assets/skills (derived from this module's location) is offered as a
    second candidate, so the trust domain follows the content's ACTUAL
    location rather than the wrapper's environment. In the packaged runtime
    both candidates resolve to the same directory, so this is a no-op there.
    """
    dirs: List[Path] = []
    default = Path(skills._default_builtin_dir()).resolve()
    dirs.append(default)
    checkout = (Path(__file__).resolve().parent.parent / "skills").resolve()
    if checkout not in dirs and checkout.is_dir():
        dirs.append(checkout)
    return dirs


def resolve_store(skill_path, builtin_dir=None, custom_dir=None) -> Path:
    """Return the reviews.json path for a skill's trust domain (§4 rules 1-6).

    Content under a built-in (developer) skills dir belongs to the DEVELOPER
    store; everything else — custom skills, overrides, anything from outside
    the developer dirs — belongs to the USER store.

    Routing follows the CONTENT's actual location, never the runtime
    environment: when builtin_dir is not injected, the developer domain is
    found structurally (the innermost `<...>/assets/skills` ancestor of the
    skill — see _resolve_developer_base), so `ask -e skill_lint
    assets/skills/<name>/SKILL.md` lands in THAT checkout's developer store
    even when run through the installed binary, whose ASK_ASSETS_DIR and
    module location both point at the nix store. Injecting builtin_dir keeps
    tests hermetic and authoritative.
    """
    base = _resolve_developer_base(skill_path, builtin_dir)
    if base is not None:
        return base / STORE_FILENAME
    if custom_dir is None:
        custom_dir = skills.default_custom_dir()
    else:
        custom_dir = Path(custom_dir)
    return Path(custom_dir).resolve() / STORE_FILENAME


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


def make_record(skill_path, verdict: str = "PASS", reasoning: str = "") -> Tuple[str, dict]:
    """Build the review record for a skill file. Returns (skill_name, record).

    Record shape is design §4.1: hash, verdict, evaluator_version,
    reviewed_at, author, version (+ reasoning on a FAIL verdict). The skill
    file is only READ — never mutated — so hashing and authoring are
    decoupled. A FAIL record binds the verdict reasoning to the content hash
    so repeat declarations of the SAME failing content fail fast (with the
    stored reason) instead of re-running the review; editing the content
    changes the hash and re-opens review.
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
        "verdict": verdict,
        "evaluator_version": f"{EVALUATOR_NAME}@{EVALUATOR_VERSION}",
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "author": author,
        "version": version,
    }
    if verdict != "PASS":
        record["reasoning"] = reasoning
    return name, record


def trust_record(skill_path, skill_name, builtin_dir=None, custom_dir=None) -> Tuple[str, Optional[dict]]:
    """Classify one skill AND return its store record. Returns (verdict, record|None).

    Verdicts:
      "trusted"    — a PASS record exists and its hash matches the content on disk.
      "failed"     — a FAIL record exists and its hash matches the current content
                     (the review verdict reasoning is carried on the record; the
                     gate fails fast with it instead of re-reviewing).
      "tampered"   — a record exists but its hash no longer matches (the content
                     changed after the review — the bundled-skill tamper check).
      "unapproved" — no record for this skill in its store.
      "unreadable" — the content cannot be hashed (missing/unreadable file).
    """
    try:
        digest = content_hash(_content_target(skill_path))
    except Exception:
        return "unreadable", None
    store = resolve_store(skill_path, builtin_dir=builtin_dir, custom_dir=custom_dir)
    record = load_records(store).get(skill_name)
    if not isinstance(record, dict):
        return "unapproved", None
    if record.get("hash") == digest:
        verdict = str(record.get("verdict", "PASS")).strip().upper()
        return ("trusted" if verdict == "PASS" else "failed"), record
    return "tampered", record


def trust_verdict(skill_path, skill_name, builtin_dir=None, custom_dir=None) -> str:
    """Classify one skill against its trust-domain store (see trust_record)."""
    verdict, _record = trust_record(skill_path, skill_name, builtin_dir=builtin_dir, custom_dir=custom_dir)
    return verdict


def apply_trust_gate(entries, mode=DEFAULT_TRUST_MODE, builtin_dir=None, custom_dir=None):
    """Filter catalog entries by trust. Returns (kept_entries, notes).

    Design §11: bundled skills ship pre-approved, so the runtime check for them
    is a TAMPER check (hash vs the committed developer-store record). Custom
    skills need an approval record in the user store. "Block by default for
    unhashed skills" is enforced via mode="enforce".

    Bootstrap: when mode is "enforce" but NEITHER trust store exists yet (a
    fresh checkout where no skill has been reviewed), enforcement would empty
    the catalog and make the harness unusable, so the gate degrades to "lint"
    for that scan and says so (declared skills still get a triggered
    skill_lint that drops them on FAIL). Once any store exists, enforcement
    is full.

    Verdict handling: a recorded FAIL (hash matches a FAIL verdict) is
    blocked in every non-off mode with the stored reasoning — fail fast, no
    re-review until the content changes. Tampered skills are blocked in every
    non-off mode EXCEPT "lint", where they stay catalog-visible so declaring
    them triggers skill_lint (PASS re-approves the changed content, FAIL
    records the verdict and drops it).
    """
    if mode not in TRUST_MODES:
        mode = DEFAULT_TRUST_MODE
    if mode == "off":
        return list(entries), []

    notes: list = []
    if mode == "enforce" and entries:
        # Bootstrap fires only when NONE of the stores the entries would
        # actually consult exists — resolved with the SAME routing the gate
        # uses per skill, so a structural (checkout) developer store counts.
        consulted = {
            resolve_store(
                skill.root if getattr(skill, "is_folder", False) else skill.path,
                builtin_dir=builtin_dir, custom_dir=custom_dir,
            )
            for skill in entries
        }
        if not any(store.is_file() for store in consulted):
            mode = "lint"
            notes.append("[trust] no review stores found yet; enforce degraded to lint mode — declared skills get a triggered `skill_lint` (FAIL drops them); run `ask -e skill_lint <skill>` to approve skills and enable enforcement")

    kept = []
    for skill in entries:
        target = skill.root if getattr(skill, "is_folder", False) else skill.path
        # Developer-domain hardening (checked BEFORE the hash verdict so an
        # otherwise-matching record cannot smuggle an escaping symlink past):
        # shipped skills must be self-contained. Custom/user skills keep full
        # symlink flexibility and are never hard-rejected here. Domain
        # resolution matches resolve_store, so a structural (checkout)
        # developer store is recognized regardless of the runtime env.
        if _resolve_developer_base(target, builtin_dir) is not None and _symlink_escapes(target, target):
            notes.append(
                f"[trust] '{skill.name}' contains a symlink escaping its folder; "
                "blocked (shipped skills must be self-contained)"
            )
            continue
        verdict, record = trust_record(target, skill.name, builtin_dir=builtin_dir, custom_dir=custom_dir)
        if verdict == "trusted":
            kept.append(skill)
        elif verdict == "failed":
            reason = str((record or {}).get("reasoning", "") or "no reason recorded")
            notes.append(f"[trust] '{skill.name}' content previously failed `skill_lint` ({reason}); blocked — edit the skill to trigger a re-review")
        elif verdict == "tampered":
            if mode == "lint":
                notes.append(f"[trust] '{skill.name}' content hash differs from its approved record (tampered); allowed pending triggered `skill_lint` (a PASS verdict re-approves it, a FAIL drops it on declare)")
                kept.append(skill)
            else:
                notes.append(f"[trust] '{skill.name}' content hash differs from its approved record (tampered); blocked")
        elif verdict == "unreadable":
            notes.append(f"[trust] '{skill.name}' content is unreadable; blocked")
        else:  # unapproved
            if mode == "enforce":
                notes.append(f"[trust] '{skill.name}' has no approved review record; blocked — run `ask -e skill_lint {target}` to approve")
            elif mode == "lint":
                notes.append(f"[trust] '{skill.name}' not yet reviewed; allowed pending triggered `skill_lint` (a FAIL verdict drops it on declare)")
                kept.append(skill)
            else:
                notes.append(f"[trust] '{skill.name}' not yet reviewed; allowed (advisory)")
                kept.append(skill)
    return kept, notes


def _note(message: str) -> None:
    """Console note via the shared skills chokepoint.

    load_records is consulted once per skill per scan, so a persistently
    broken store must be noted once per process, not on every look-up:
    route through console_note with once=True.
    """
    from assets.core.skills import console_note
    console_note("[yellow]skill-review:[/yellow]", message, once=True)
