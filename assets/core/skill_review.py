"""Skill review-record store management.

Documentation: docs/skills.md (Trust & review).

Two stores, one per trust domain, NEVER mixed:
  - Developer store: <builtin skills dir>/reviews.json — validates
    developer-shipped content only (assets/skills/).
  - User store: <custom skills dir>/reviews.json — validates
    user-originating content only (~/.local/share/ask/skills/).

A review record binds a verdict to a content hash by being recorded
TOGETHER with it; the skill file is never mutated or stamped, so
there is no stamp-then-hash ordering problem. An override of a bundled
skill is user-originating: its record goes to the user store and never
inherits the developer's approval (different content → different hash →
different domain).
"""

import os
import sys
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import skills
from .skills import content_hash, parse_frontmatter

EVALUATOR_NAME = "skill_lint"
EVALUATOR_VERSION = "2.0.0"
STORE_FILENAME = "reviews.json"

# Trust-gate policies (see docs/skills.md). "enforce" blocks skills with no approved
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


def _parse_shebang(line1: bytes):
    """Classify a #! line (WITHOUT the leading b'#!' bytes). Returns (kind, interp).

    kind in {"PYTHON", "SH", "BASH", "UNSUPPORTED", "MALFORMED"} — ALWAYS a
    2-tuple so callers can unpack safely. Strict arity: 1 token, or 2 tokens
    with basename(parts[0])=="env" (covers /usr/bin/env AND nix-rewritten
    .../bin/env — STRICTER than _normalize_shebang in skills.py, which matches
    only the two literal forms; the hash path does not need the env-wrapper
    identity, dispatch does). Flags (`sh -e`, `env -S ...`) and an empty or
    absent interpreter -> MALFORMED. The truncation guard inspects the RAW
    bytes BEFORE decode/strip (strip() would delete the very newline the
    guard checks for).
    """
    if len(line1) >= 4096 and not line1.endswith(b"\n"):
        return ("MALFORMED", None)
    parts = line1.decode("utf-8", "replace").strip().split()
    if len(parts) == 2:
        if os.path.basename(parts[0]) != "env":
            return ("MALFORMED", None)
        interp = parts[1]
    elif len(parts) == 1:
        interp = parts[0]
    else:
        return ("MALFORMED", None)
    base = os.path.basename(interp)
    if base in ("python", "python3") or (base.startswith("python3.") and base[8:].isdigit()):
        return ("PYTHON", interp)
    if base == "sh":
        return ("SH", interp)
    if base == "bash":
        return ("BASH", interp)
    return ("UNSUPPORTED", interp)


def plan_interpreter(path):
    """Ordered interpreter plan for a skill script, or None (fail closed).

    Returns (prefix_tokens, uses_python); prefix excludes script path/args.
    Order: a WELL-FORMED shebang wins (the declared interpreter is RE-PLANNED,
    not direct-execed, so NixOS resolvability and -B are guaranteed instead of
    left to kernel shebang resolution) -> extension map -> +x with no declared
    interpreter -> None. MALFORMED/UNSUPPORTED is a HARD STOP (beats +x and
    extension). The b"#!" prefix is consumed here with read(2); the parser
    receives the FULL remaining line (no second slice).

    Tradeoff (accepted): version-specific python shebangs are honored only in
   sofar as the harness interpreter satisfies the script; the harness runtime
    is the supported target.

    shutil.which() MUST NOT be called here (or anywhere in the review path):
    review records stay deterministic and machine-independent. Dispatch
    resolves interpreter availability at run time only.
    """
    p = Path(path)
    if not p.is_file():
        return None
    try:
        with open(p, "rb") as f:
            if f.read(2) == b"#!":
                kind, _interp = _parse_shebang(f.readline(4096))
                if kind == "PYTHON":
                    return ([sys.executable, "-B"], True)
                if kind == "SH":
                    return (["sh"], False)
                if kind == "BASH":
                    return (["bash"], False)
                return None          # MALFORMED or UNSUPPORTED -> fail closed
        # no shebang: extension / exec-bit map. Permission bits are an INPUT
        # only: the tag freezes at review time, bound to the content hash like
        # the verdict (chmod after review does not change the record).
        sfx = p.suffix.lower()
        if sfx == ".py":
            return ([sys.executable, "-B"], True)
        if sfx == ".sh":
            return (["sh"], False)
        if sfx == ".bash":
            return (["bash"], False)
        if os.access(p, os.X_OK):
            return ([], False)       # executable, no declared interpreter
        return None
    except OSError:
        return None


def is_script_like(path) -> bool:
    """Structural classifier behind the review-time `executable` tag.

    True iff the dispatch planner can plan an interpreter for the file:
    review-time tagging and run-time dispatch share ONE structural fact, so
    a file tagged executable is always dispatchable (and vice versa). False
    means the file can never earn the tag — prose, docs, and malformed or
    unsupported shebangs stay unrunnable no matter what review says.
    """
    return plan_interpreter(path) is not None


def entry_file(path) -> Path:
    """Resolve a skill path (file or directory) to its readable file."""
    p = Path(path)
    if p.is_dir():
        return p / "SKILL.md"
    return p


def find_skill_root(path) -> Optional[Path]:
    """Return the enclosing folder-skill root (directory with SKILL.md), or None."""
    p = Path(path)
    if p.is_dir():
        return p if (p / "SKILL.md").is_file() else None
    if p.name == "SKILL.md":
        return p.parent
    for parent in p.parents:
        if (parent / "SKILL.md").is_file():
            return parent
    return None


def record_key(skill_path, skill_root=None) -> Tuple[str, Optional[Path]]:
    """Canonical store key for a skill file: '<name>' or '<folder>/<relpath>'."""
    p = Path(skill_path)
    root = Path(skill_root) if skill_root else find_skill_root(p)
    if root is not None:
        if p == root:
            return f"{root.name}/SKILL.md", root
        try:
            rel = p.relative_to(root).as_posix()
        except ValueError:
            rel = p.resolve().relative_to(root.resolve()).as_posix()
        return f"{root.name}/{rel}", root
    return p.stem, None


def _content_target(path):
    """The content unit to hash for a skill file or folder."""
    return Path(path)


def _symlink_escapes(root, target_path, domain_root=None) -> bool:
    """True if a symlink under the skill's content unit resolves OUTSIDE it.

    Developer-shipped skills must be self-contained (docs/skills.md): a symlink
    pointing outside the skill folder binds the approval to content that lives
    outside the approved unit — that is rejected by the trust gate. For folder
    skills, every entry under the root is scanned (references/, scripts/, and
    nested paths included), so escaping symlinks at any depth are caught.

    Containment semantics: a broken link UNDER the folder root is inert, not
    rejected — its resolved path stays inside the root, and any read/hash of
    it fails ("unreadable" at access time). Only a TOP-LEVEL broken target
    (the target itself dangling) is rejected here, plus any top-level symlink
    checked against domain_root when provided.
    """
    resolved_root = Path(root).resolve()
    resolved_domain = Path(domain_root).resolve() if domain_root is not None else None
    tp = Path(target_path)
    if tp.is_symlink() and not tp.exists():
        return True

    def _escapes(p: Path, boundary: Path) -> bool:
        try:
            return not p.resolve().is_relative_to(boundary)
        except OSError:
            return True  # unresolvable link: cannot stay contained

    if tp.is_symlink() and resolved_domain is not None and _escapes(tp, resolved_domain):
        return True
    if tp.is_file() and not tp.is_dir():
        if tp.is_symlink():
            boundary = resolved_domain if resolved_domain is not None else resolved_root
            return _escapes(tp, boundary)
        return False
    for child in tp.rglob("*"):
        if child.is_symlink() and _escapes(child, resolved_root):
            return True
    return False


def _contained_within(root, path) -> bool:
    """True iff path resolves inside root; fail closed on resolve errors.

    Outcome test (not mechanism): a symlinked INTERMEDIATE directory is
    caught because the resolved path leaves root, which per-final-component
    is_symlink() checks miss. An unresolvable path or symlink loop cannot
    be shown contained and fails closed.
    """
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, RuntimeError):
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
    raw_abs = Path(os.path.abspath(str(skill_path)))
    resolved = Path(skill_path).resolve()
    if builtin_dir is not None:
        for candidate, base in (
            (raw_abs, Path(os.path.abspath(str(builtin_dir)))),
            (resolved, Path(builtin_dir).resolve()),
        ):
            try:
                candidate.relative_to(base)
                return Path(builtin_dir).resolve()
            except ValueError:
                continue
        return None
    for candidate in (raw_abs, resolved):
        structural = _structural_developer_base(candidate)
        if structural is not None:
            return structural
    for candidate in (raw_abs, resolved):
        for base in _builtin_dir_candidates():
            for b in (Path(os.path.abspath(str(base))), base):
                try:
                    candidate.relative_to(b)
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
    """Return the reviews.json path for a skill's trust domain (see docs/skills.md).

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
        custom_dir = Path(os.path.expanduser(str(custom_dir)))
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


def _live_file_keys(skills_dir) -> set:
    """Record keys whose file exists under one skills dir.

    Keys are built exactly the way the review pipeline builds them
    (check_skills.py / skill_lint / skill_hash): the '<name>' or
    '<folder>/<relpath>' of every FILE under the dir. Folder skills
    contribute one key per file, never the directory itself. Invalid
    entries count as live too: an invalid-but-present skill file with a
    record is not stale, and pruning it would lose the review for a file
    the user can simply fix.
    """
    keys: set = set()
    d = Path(skills_dir)
    if not d.is_dir():
        return keys
    # Enumerate entries directly (not via scan_skills) so INVALID skill
    # entries count as live too: their files are on disk, and pruning their
    # records would destroy a review the user needs to fix the skill.
    for entry in sorted(d.iterdir()):
        if entry.is_file() and entry.suffix == ".md" and entry.name != STORE_FILENAME:
            keys.add(entry.stem)
        elif entry.is_dir() and entry.name != "__pycache__":
            for child in sorted(entry.rglob("*"), key=lambda c: c.relative_to(entry).as_posix()):
                if child.is_file():
                    keys.add(f"{entry.name}/{child.relative_to(entry).as_posix()}")
    return keys


def _owning_skills_dir_for_store(store_path, builtin_dir=None, custom_dir=None) -> Optional[Path]:
    """The skills dir that owns a reviews.json store, or None.

    Mirrors resolve_store's routing in reverse: a store under the developer
    base (injected or structural) is owned by that dir; a store under the
    custom dir is owned by it; anything else owns nothing.
    """
    store = Path(store_path).resolve()
    base = _resolve_developer_base(store.parent, builtin_dir=builtin_dir)
    if base is not None:
        return Path(base)
    if custom_dir is None:
        custom_dir = skills.default_custom_dir()
    custom = Path(os.path.expanduser(str(custom_dir))).resolve()
    try:
        store.parent.relative_to(custom)
    except ValueError:
        return None
    return custom


def prune_stale_records(store_path, builtin_dir=None, custom_dir=None) -> List[str]:
    """Drop review-store records whose keyed skill file no longer exists.

    The store is the source of truth for CURRENT verdicts, so a record for
    a deleted skill is simply wrong, and dead records let the store drift
    further from reality. Pruning is safe: a later review of same-named
    content rewrites the record. The store is pruned only against the
    skills dir that owns it — the same domain resolve_store routes records
    by (developer store <-> builtin dir; any other store <-> custom dir).

    The AUDIT log is never touched: it stays append-only as the durable
    record of what was reviewed and decided, including reviews of files
    since deleted.

    Returns the dropped keys, sorted.
    """
    store = Path(store_path).resolve()
    records = load_records(store)
    if not records:
        return []
    # Which skills dir owns this store? Mirror resolve_store's routing: a
    # developer-domain store is pruned against the builtin dir; a user-store
    # path (under the custom dir) against the custom dir; anything else has
    # no skills dir to check against and is left alone.
    # A store outside both domains has no skills dir to check against: the
    # caller cannot know which content the keys referred to, so leave it alone.
    owning_skills_dir = _owning_skills_dir_for_store(store, builtin_dir=builtin_dir, custom_dir=custom_dir)
    if owning_skills_dir is None:
        return []
    live = _live_file_keys(owning_skills_dir)
    stale = sorted(key for key in records if key not in live)
    if not stale:
        return []
    kept = {key: rec for key, rec in records.items() if key in live}
    store.write_text(json.dumps(kept, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return stale


def make_record(skill_path, verdict: str = "PASS", reasoning: str = "", skill_root=None) -> Tuple[str, dict]:
    """Build the review record for a skill file. Returns (record_key, record).

    Record fields: hash, verdict, executable, evaluator_version,
    reviewed_at, author, version (+ reasoning on a FAIL verdict). The skill
    file is only READ — never mutated — so hashing and authoring are
    decoupled. A FAIL record binds the verdict reasoning to the content hash
    so repeat declarations of the SAME failing content fail fast (with the
    stored reason) instead of re-running the review; editing the content
    changes the hash and re-opens review.
    """
    p = entry_file(skill_path)
    name, detected_root = record_key(p, skill_root=skill_root)
    digest = content_hash(p)
    meta_path = (detected_root / "SKILL.md") if detected_root is not None else p
    author = ""
    version = ""
    try:
        text = meta_path.read_text(encoding="utf-8", errors="replace")
        fields, _ = parse_frontmatter(text)
        author = fields.get("author", "").strip()
        version = fields.get("version", "").strip()
    except OSError:
        pass  # content_hash already failed loudly upstream; stay graceful here
    record = {
        "hash": digest,
        "verdict": verdict,
        # Executability is decided AT REVIEW TIME and bound to the content
        # hash like the verdict itself: a PASS on script-like content only.
        # run() requires this tag on the target file's record; a trusted
        # PASS on prose never grants execution.
        "executable": str(verdict).strip().upper() == "PASS" and is_script_like(p),
        "evaluator_version": f"{EVALUATOR_NAME}@{EVALUATOR_VERSION}",
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "author": author,
        "version": version,
    }
    if verdict != "PASS":
        record["reasoning"] = reasoning
    return name, record


def trust_record(skill_path, skill_name=None, builtin_dir=None, custom_dir=None, skill_root=None) -> Tuple[str, Optional[dict]]:
    """Classify one skill AND return its store record. Returns (verdict, record|None).

    Verdicts:
      "trusted"    — a PASS record exists and its hash matches the content on disk.
      "failed"     — a FAIL record exists and its hash matches the current content
                     (the review verdict reasoning is carried on the record; the
                     gate fails fast with it instead of re-reviewing).
      "tampered"   — a record exists but its hash no longer matches (the content
                     changed after the review — the bundled-skill tamper check).
      "superseded" — the hash matches but the record's evaluator_version is not
                     the current skill_lint@VERSION (includes records with no
                     version field): reviewed under older rules, fail closed
                     until re-reviewed. Mirrors "tampered" in every trust mode.
      "unapproved" — no record for this skill in its store.
      "unreadable" — the content cannot be hashed (missing/unreadable file).
    """
    p = entry_file(skill_path)
    if skill_name is None:
        skill_name, _ = record_key(p, skill_root=skill_root)
    try:
        digest = content_hash(p)
    except Exception:
        return "unreadable", None
    store = resolve_store(p, builtin_dir=builtin_dir, custom_dir=custom_dir)
    record = load_records(store).get(skill_name)
    if not isinstance(record, dict):
        return "unapproved", None
    if record.get("hash") == digest:
        current_version = f"{EVALUATOR_NAME}@{EVALUATOR_VERSION}"
        if str(record.get("evaluator_version", "") or "") != current_version:
            return "superseded", record
        verdict = str(record.get("verdict", "PASS")).strip().upper()
        return ("trusted" if verdict == "PASS" else "failed"), record
    return "tampered", record


def trust_verdict(skill_path, skill_name=None, builtin_dir=None, custom_dir=None, skill_root=None) -> str:
    """Classify one skill against its trust-domain store (see trust_record)."""
    verdict, _record = trust_record(skill_path, skill_name, builtin_dir=builtin_dir, custom_dir=custom_dir, skill_root=skill_root)
    return verdict


def apply_trust_gate(entries, mode=DEFAULT_TRUST_MODE, builtin_dir=None, custom_dir=None):
    """Filter catalog entries by trust. Returns (kept_entries, notes).

    Bundled skills ship pre-approved, so the runtime check for them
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
        entry = skill.path
        key = f"{skill.name}/SKILL.md" if getattr(skill, "is_folder", False) else skill.name
        # Developer-domain hardening (checked BEFORE the hash verdict so an
        # otherwise-matching record cannot smuggle an escaping symlink past):
        # shipped skills must be self-contained. Custom/user skills keep full
        # symlink flexibility and are never hard-rejected here. Domain
        # resolution matches resolve_store, so a structural (checkout)
        # developer store is recognized regardless of the runtime env.
        dev_base = _resolve_developer_base(target, builtin_dir)
        if dev_base is not None and _symlink_escapes(target, target, domain_root=dev_base):
            notes.append(
                f"[trust] '{skill.name}' contains a symlink escaping its folder; "
                "blocked (shipped skills must be self-contained)"
            )
            continue
        verdict, record = trust_record(entry, key, builtin_dir=builtin_dir, custom_dir=custom_dir, skill_root=skill.root)
        if verdict == "trusted":
            skill.trust_status = "trusted"
            kept.append(skill)
        elif verdict == "failed":
            reason = str((record or {}).get("reasoning", "") or "no reason recorded")
            notes.append(f"[trust] '{skill.name}' content previously failed `skill_lint` ({reason}); blocked — edit the skill to trigger a re-review")
        elif verdict == "tampered":
            if mode == "lint":
                notes.append(f"[trust] '{skill.name}' content hash differs from its approved record (tampered); allowed pending triggered `skill_lint` (a PASS verdict re-approves it, a FAIL drops it on declare)")
                skill.trust_status = "tampered"
                kept.append(skill)
            else:
                notes.append(f"[trust] '{skill.name}' content hash differs from its approved record (tampered); blocked")
        elif verdict == "superseded":
            if mode == "lint":
                notes.append(f"[trust] '{skill.name}' was reviewed under an older skill_lint version; allowed pending triggered `skill_lint` (a PASS re-approves it under current rules, a FAIL drops it on declare)")
                skill.trust_status = "superseded"
                kept.append(skill)
            else:
                notes.append(f"[trust] '{skill.name}' was reviewed under an older skill_lint version; blocked — run `ask -e skill_lint {entry}` to re-review under current rules")
        elif verdict == "unreadable":
            notes.append(f"[trust] '{skill.name}' content is unreadable; blocked")
        else:  # unapproved
            if mode == "enforce":
                notes.append(f"[trust] '{skill.name}' has no approved review record; blocked — run `ask -e skill_lint {entry}` to approve")
            elif mode == "lint":
                notes.append(f"[trust] '{skill.name}' not yet reviewed; allowed pending triggered `skill_lint` (a FAIL verdict blocks it on use)")
                skill.trust_status = "unreviewed"
                kept.append(skill)
            else:
                notes.append(f"[trust] '{skill.name}' not yet reviewed; allowed (advisory)")
                skill.trust_status = "unreviewed"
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
