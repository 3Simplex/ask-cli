#!/usr/bin/env python3
"""Skill build-time integrity gate.

Mirrors `generate_docs.py --check`: write NOTHING, exit non-zero if any
shipped skill's on-disk content no longer matches its committed review
record. It verifies INTEGRITY only — it never re-runs the LLM review (an LLM
verdict is nondeterministic, so re-running it here would make the gate
flaky). The verdict was established at authoring time via skill_lint and is
trusted from the review record.

Documentation: docs/skills.md (Reviewing & validating skills).

Usage (repo root):
    PY=$(ls -d /nix/store/*-python3-3.13.12-env/bin/python3 | head -1)
    PYTHONPATH="$PWD" "$PY" check_skills.py [--check]
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify shipped skills match their review records.")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 if any shipped skill is modified/unreviewed")
    parser.add_argument("--skills-dir", default=None,
                        help="built-in skills dir (default: assets/skills relative to repo root)")
    parser.add_argument("--store", default=None,
                        help="review store to verify against (default: <skills-dir>/reviews.json)")
    args = parser.parse_args(argv)

    builtin_dir = Path(args.skills_dir).expanduser() if args.skills_dir else ROOT / "assets" / "skills"
    store_path = Path(args.store).expanduser() if args.store else builtin_dir / "reviews.json"

    from assets.core.skill_review import EVALUATOR_NAME, EVALUATOR_VERSION, load_records, _symlink_escapes
    from assets.core.skills import content_hash, scan_skills

    records = load_records(store_path)
    if not builtin_dir.is_dir():
        # Nothing shipped (e.g. a checkout without assets/skills): nothing to verify.
        if args.check:
            print("no built-in skills dir to check; OK")
            return 0
        print(f"no built-in skills dir at {builtin_dir}; nothing to do")
        return 0

    result = scan_skills(builtin_dir=builtin_dir, custom_dir=Path(builtin_dir) / "__no_custom__")
    problems = []
    for note in result.notes:
        problems.append(f"invalid shipped skill: {note}")

    checked = 0
    for skill in result.skills:
        target = skill.root if getattr(skill, "is_folder", False) else skill.path
        if _symlink_escapes(target, target, domain_root=builtin_dir):
            problems.append(f"{skill.name}: contains a symlink escaping its directory")
            continue
        if getattr(skill, "is_folder", False):
            files = [
                (f"{skill.name}/{c.relative_to(skill.root).as_posix()}", c)
                for c in sorted(skill.root.rglob("*"), key=lambda p: p.relative_to(skill.root).as_posix())
                if c.is_file()
            ]
        else:
            files = [(skill.name, skill.path)]

        for key, fpath in files:
            checked += 1
            record = records.get(key)
            if not isinstance(record, dict):
                problems.append(f"{key}: no review record (unreviewed) — run `ask -e skill_lint {fpath}`")
                continue
            if str(record.get("verdict", "")).strip().upper() != "PASS":
                problems.append(f"{key}: review verdict is '{record.get('verdict')}' (must be PASS) — fix and re-run `ask -e skill_lint {fpath}`")
                continue
            if str(record.get("evaluator_version", "") or "") != f"{EVALUATOR_NAME}@{EVALUATOR_VERSION}":
                problems.append(f"{key}: reviewed under '{record.get('evaluator_version') or '<none>'}' — current is {EVALUATOR_NAME}@{EVALUATOR_VERSION} — re-run `ask -e skill_lint {fpath}`")
                continue
            try:
                digest = content_hash(fpath)
            except Exception as exc:
                problems.append(f"{key}: content unreadable ({exc})")
                continue
            if record.get("hash") != digest:
                problems.append(f"{key}: content hash changed since review — re-run `ask -e skill_lint {fpath}`")

    if problems:
        print(f"skill review records are stale ({len(problems)} problem(s)):")
        for p in problems:
            print(f"  - {p}")
        return 1 if args.check else 0

    if args.check:
        print(f"all {checked} shipped skill(s) match their review records; OK")
        return 0
    print(f"checked {checked} shipped skill(s) against {store_path}; all OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
