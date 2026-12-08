"""skill_hash: post-evaluation hook that records a reviewed skill.

Design: .scratch/skills-design.md §4 (trust-domain separation), §4.1 (record
shape), §5 (pipeline: evaluator reviews, hook hashes on PASS).

Fires after skill_lint (wired via the evaluator's post_hooks). Post-hooks fire
REGARDLESS of outcome, so this hook explicitly gates on PASS: only a passing
verdict is hashed and recorded. The record is written to the store of the
skill's trust domain — developer content (assets/skills/) goes to the
developer store, everything else to the user store — and the two stores are
never mixed. The skill file is never mutated; the verdict is bound to the
content hash by being recorded together.
"""

from assets.core.registry import ask_hook
from assets.core.skill_review import make_record, resolve_store, write_record


@ask_hook(name="skill_hash", description="Records a PASS-reviewed skill: hashes its content and writes the review record to its trust-domain store.")
async def skill_hash_handler(ctx, eval_name: str, input_data: dict, result):
    # Gate: only PASS verdicts are recorded (§5). FAIL/other outcomes leave
    # the stores untouched — nothing to trust.
    if getattr(result, "status", None) != "PASS":
        return

    skill_path = str((input_data or {}).get("skill_path", "") or "")
    if not skill_path:
        return

    try:
        builtin_dir = (input_data or {}).get("builtin_dir")
        custom_dir = (input_data or {}).get("custom_dir")
        name, record = make_record(skill_path)
        store = resolve_store(skill_path, builtin_dir=builtin_dir, custom_dir=custom_dir)
        write_record(store, name, record)
    except Exception as exc:
        # Degrade with a note: a recording failure must never break evaluation.
        _note(f"could not record '{skill_path}': {exc}")
        return

    journal = getattr(getattr(ctx, "journal", None), "record", None)
    if journal:
        try:
            journal("SKILL_APPROVED", {
                "name": name,
                "hash": record["hash"],
                "store": str(store),
                "version": record.get("version", ""),
            })
        except Exception:
            pass


def _note(message: str) -> None:
    try:
        from rich.console import Console
        Console().print(f"[dim yellow]⚠ skill-hash:[/dim yellow] {message}")
    except Exception:
        pass
