---
name: skill-authoring
description: >
  Use when authoring, adapting, reviewing, or managing skills for the
  ask-cli harness — creating new skills from scratch, adapting
  third-party skills, building environment overlay skills, or working
  through the review and trust pipeline. Not for using existing skills
  at runtime (that is the skills extension's job), not for general
  markdown writing, and not for harness code changes to the skills
  system itself.
metadata:
  version: "0.4.0"
  author: AgentStateKit.com
  authored: "2026-12-18"
  license: MIT
---

This skill captures the process of building and managing skills for
the ask-cli harness, from real-world experience.

## Standards

Skills follow the Linux Foundation Agent Skills specification
(agentskills.io). The harness adopts the spec's format, directory
structure, frontmatter fields, and progressive disclosure model.

The harness also adds requirements beyond the spec — a required
`version` field, end-of-file markers, an LLM review pipeline,
content hashing, trust stores, and stricter description routing.
These divergences are intentional and serve the harness's trust
and security model.

For the full spec summary and a detailed list of harness
divergences, read
[references/spec-and-divergences.md](references/spec-and-divergences.md).

## Skill locations

| Location | Purpose |
|----------|---------|
| `assets/skills/` | Developer-shipped skills, committed to the repo |
| `~/.local/share/ask/skills/` | Custom/user skills (per-user) |

## Skill format

Two forms, per the spec:

- **Single-file** — `<name>.md` with YAML frontmatter + body.
  Good for short skills that fit in one file.
- **Folder** — `<name>/SKILL.md` + `references/` + optional
  `scripts/`. Required when the skill exceeds the evaluator's
  char limit or has multiple domains of content.

Frontmatter fields: the spec requires only `name` and `description`
at top level. By harness convention everything else goes inside
`metadata` — keeping the file a valid spec skill for other harnesses
that consume it. The convention set is `version` (semver
`MAJOR.MINOR.PATCH`; used for catalog display and staleness
comparison), `author`, `authored` (`YYYY-MM-DD`), `license` (SPDX
id; expected for shipped skills), and `editor` (credits whoever
adapted or edited the skill, distinguishing an edited skill from an
authored one). The harness scanner parses frontmatter as flat
`key: value` lines (indentation ignored), so nested keys resolve as
top-level fields — an entry missing `version` anywhere is rejected.
The parser is deliberately minimal: plain `key: value` scalars and
one folded `description: >` block only — YAML lists, block scalars
(`|`), or multi-line quoted values fail parsing. The spec's
`compatibility` and `allowed-tools` keys are tolerated but ignored.

The `description` field is the routing signal. Use the
"Use when… / Not for…" pattern — it is what the evaluator checks
and what the agent uses to decide whether to load the skill.

## The authoring workflow

1. **Identify the need** — what task or environment knowledge is
   missing? Is it a new skill, an adaptation of an existing one,
   or an environment overlay?
2. **Draft the frontmatter** — name must match the directory,
   write a tight description with positive and negative routing.
3. **Write the body** — imperative, dense, task-focused. Keep
   SKILL.md under 500 lines / 8000 chars. Split into `references/`
   by domain if it grows.
4. **Add the end-of-file marker** — `<!-- END OF SKILL -->` at
   the bottom. The evaluator validates this was reached.
5. **Review** — run `ask -e skill_lint <path>` to get a verdict.
   On PASS, a trust record is written automatically.
6. **Verify** — the catalog rescans every turn; no state switch
   or restart is needed. The skill appears (with a trust badge)
   next turn; if not, check the trust store and audit log.

## Write for the reader who did not write it

A skill is read cold, by an agent that was not present for its
authoring and has no memory of the conversation that produced it.
Everything in the file must stand alone.

- No colloquialisms, shorthand, or references to the originating
  session ("the bug we hit last week", "the sed problem"). Describe
  mechanisms and rules directly.
- State rules with their rationale, not as backstory: "sed exits 0
  even when the pattern matches nothing, so a repair can silently
  no-op" -- not "my sed repair failed".
- Examples must carry their own context: enough input, bytes,
  output, and expected result that the example teaches without the
  narrative.

### The description is the hardest part of this rule

The `description` is the only text a future agent sees when deciding
whether a task matches the skill; the body loads only after that
decision. It must therefore describe the situation the *reader* will
find themselves in -- observable symptoms, task types, file states --
never the author's journey ("lessons from fixing X", "notes from our
debugging session"). A description written from the author's
perspective routes to nothing, because the reader cannot recognize
their situation in it.

Test: hand the description, alone, to someone who has never heard of
the skill. Can they tell when it applies? If the test requires any
shared context, rewrite the description.

## Adaptation pattern

When adapting a third-party skill (e.g. one from HuggingFace):

1. Place it in `~/.local/share/ask/skills/<name>/`.
2. Fix the description — tighten routing, add "Not for…"
   boundaries.
3. Fix safety issues — remove `curl | bash`, strip
   self-regeneration nudges, remove instructions that could
   overwrite the agent's own files.
4. Add `metadata` with the original author and our editor credit.
5. Split into folder form if needed.
6. Review and verify.

Scripts under `~/.local/share/ask/skills/` are masked by the
sandbox (`-s`: tmpfs over `/home`). The harness prompts once per
session for a read-only bind of the skill folder;
`"sandbox_bind": false` disables it (scripts then fail under the
sandbox).

## Environment overlay pattern

When an upstream skill needs local adaptation (binary not on PATH,
auth quirks, machine-specific conventions), create a companion
skill rather than forking the upstream. The companion skill
explains how to operate the upstream tool on this specific machine.

Both skills are declared together when the task needs them.

## Review pipeline

- `ask -e skill_lint <path>` — reviews a skill's substance; the
  `skill_hash` post-hook records the verdict (PASS or FAIL, with
  reasoning on FAILs for fail-fast) to the trust store.
- Audit log: `~/.local/share/ask/skill_reviews/audit.jsonl`
- User trust store: `~/.local/share/ask/skills/reviews.json`
- Developer trust store: `assets/skills/reviews.json`
- Build-time integrity for shipped skills (no LLM review):
  `check_skills.py --check`

Under `"trust": "lint"` mode, unreviewed or tampered skills stay
catalog-visible and trigger `skill_lint` on first `skill://` use
(PASS approves, FAIL blocks) — review happens automatically in
production, though reviewing up front is still preferable.

The evaluator enforces a char limit and requires the end-of-file
marker to be reached. If the file is truncated, it will refuse to
issue a verdict.

For more detail on the review pipeline internals, read
[references/review-pipeline.md](references/review-pipeline.md).

## Known pitfalls

- Version drift: if the upstream tool updates, the skill's command
  reference may be stale. Note the source version in metadata.
- After editing any file of a reviewed skill, its trust record no
  longer matches (the record is keyed to the content hash). The
  skill shows as tampered until re-reviewed: run `ask -e skill_lint`
  on it, or let triggered review re-approve it under `lint` mode.

<!-- END OF SKILL -->
