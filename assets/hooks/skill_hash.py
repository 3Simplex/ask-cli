"""skill_hash: post-evaluation hook for skill reviews.

Design: .scratch/skills-design.md §4 (trust-domain separation), §4.1 (record
shape), §5 (pipeline: evaluator reviews, hook hashes on PASS).

Two responsibilities, both post-review side effects:

  1. AUDIT — every review outcome (PASS or FAIL) is appended to a durable
     audit log at <data_dir>/skill_reviews/audit.jsonl, mirroring
     security_watcher's audit trail. This is the persistent "report" of a
     review; the terminal print is ephemeral. Skill reviews get their own
     log so they never mix with the security audit.
  2. RECORD — the verdict (PASS or FAIL) is hashed and written to the
     skill's trust-domain review store (developer content → developer store,
     everything else → user store; the two are never mixed). A FAIL record
     carries the reasoning so the trust gate can fail fast on repeat
     declarations of the same failing content instead of re-running review;
     editing the content changes the hash and re-opens review.

The skill file is never mutated; the verdict is bound to the content hash by
being recorded together. Audit logging and recording are both best-effort:
neither may break evaluation.
"""

import json
from datetime import datetime
from pathlib import Path

from assets.core.registry import ask_hook
from assets.core.skill_review import _content_target, make_record, resolve_store, write_record
from assets.core.skills import content_hash


def _audit(ctx, skill_path: str, result) -> None:
    """Append one review outcome (PASS or FAIL) to the durable audit log.

    Best-effort: any failure here is swallowed so a logging problem can never
    break evaluation. The entry mirrors security_watcher's shape (timestamp +
    a "Reasoning: … P/F" decision) and additionally records the content hash
    when the file is hashable, so an audit line can be correlated with a
    review record. The hash is content-based and independent of the verdict,
    so it is captured for both outcomes.
    """
    try:
        data_dir = getattr(ctx, "data_dir", None)
        if data_dir is None:
            return
        log_dir = Path(data_dir) / "skill_reviews"
        log_dir.mkdir(parents=True, exist_ok=True)
        status = str(getattr(result, "status", "") or "")
        reasoning = str(getattr(result, "reasoning", "") or "")
        entry = {
            "timestamp": datetime.now().isoformat(),
            "skill": skill_path,
            "status": status,
            "decision": f"Reasoning: {reasoning} {'P' if status == 'PASS' else 'F'}",
        }
        try:
            entry["hash"] = content_hash(_content_target(skill_path))
        except Exception:
            pass  # unreadable/missing content: log the verdict without a hash
        with open(log_dir / "audit.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


@ask_hook(name="skill_hash", description="Records skill-review outcomes: audits every verdict to a durable log and writes per-file trust records.")
async def skill_hash_handler(ctx, eval_name: str, input_data: dict, result):
    data = input_data or {}
    skill_path = str(data.get("skill_path", "") or "")
    builtin_dir = data.get("builtin_dir")
    custom_dir = data.get("custom_dir")
    if custom_dir is None:
        cfg_custom = getattr(ctx, "custom_skills_dir", None)
        if cfg_custom is not None:
            custom_dir = str(cfg_custom)
        elif isinstance(getattr(ctx, "config", None), dict) and ctx.config.get("custom_skills_dir"):
            custom_dir = ctx.config["custom_skills_dir"]

    file_verdicts = (getattr(result, "metadata", None) or {}).get("file_verdicts")
    if isinstance(file_verdicts, list) and file_verdicts:
        items = [(str(fp), str(st or "").strip().upper(), str(rs or "")) for fp, st, rs in file_verdicts]
    elif skill_path:
        status = str(getattr(result, "status", "") or "").strip().upper()
        reasoning = str(getattr(result, "reasoning", "") or "")
        items = [(skill_path, status, reasoning)]
    else:
        return

    for item_path, status, reasoning in items:
        class _ItemRes:
            pass
        item_res = _ItemRes()
        item_res.status = status
        item_res.reasoning = reasoning
        _audit(ctx, item_path, item_res)

        if status not in ("PASS", "FAIL"):
            continue
        try:
            name, record = make_record(item_path, verdict=status, reasoning=reasoning)
            store = resolve_store(item_path, builtin_dir=builtin_dir, custom_dir=custom_dir)
            write_record(store, name, record)
        except Exception as exc:
            _note(f"could not record '{item_path}': {exc}")
            continue

        journal = getattr(getattr(ctx, "journal", None), "record", None)
        if journal:
            try:
                if status == "PASS":
                    journal("SKILL_APPROVED", {
                        "name": name,
                        "hash": record["hash"],
                        "store": str(store),
                        "version": record.get("version", ""),
                    })
                else:
                    journal("SKILL_REVIEW_FAILED", {
                        "name": name,
                        "hash": record["hash"],
                        "store": str(store),
                        "reasoning": record.get("reasoning", ""),
                    })
            except Exception:
                pass


def _note(message: str) -> None:
    """Console note via the shared skills chokepoint (see core.skills.console_note)."""
    from assets.core.skills import console_note
    console_note("[dim yellow]⚠ skill-hash:[/dim yellow]", message)
