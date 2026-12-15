---
when_to_read: "Authoring, shipping, or debugging skills, the <skillset> activation loop, or the skill trust/review pipeline."
related: ["extensions.md", "evaluators.md", "agents.md", "config.md"]
---
# Skills

A **skill** is a situational capability package that *augments* a profiled agent:
instructions (and optionally scripts/references) the agent loads on demand when a
task calls for it. It is knowledge loaded at the moment it is needed, not something
always present.

Three things a skill is **not**:

- **Not a routine.** Routines (`-r <name>`) are user-invoked, replace the whole agent,
  and run profile-less. A skill runs *inside* a profiled agent and adds to it.
- **Not a system prompt.** If a capability is needed in *every* session, put it in the
  system prompt as plain text. The defining property of a skill is that it is
  **situational** — "expected every session" disqualifies it.
- **Not a tool.** Tools are callable functions with schemas; skills are instructions
  that steer behavior. Skills never add wire tools.

## Skill format

Two forms coexist in a skills directory:

| Form | Layout | When |
| --- | --- | --- |
| Single-file | `<name>.md` (frontmatter + body) | default; whole skill fits one file |
| Folder | `<name>/SKILL.md` + `references/` + `scripts/` | skill grows scripts or on-demand references |

Frontmatter (YAML, six fields):

| Field | Required | Meaning |
| --- | --- | --- |
| `name` | yes | Machine id; matches the file/dir name; the token you type in `<skillset>` |
| `description` | yes | The routing signal — phrase it **"Use when… / Not for…"** |
| `version` | yes | Semver `MAJOR.MINOR.PATCH`; used for staleness comparison |
| `author` | no | Attribution name (the "sign"); not a trust control |
| `authored` | no | Date `YYYY-MM-DD` |
| `license` | no | SPDX id; expected for shipped skills, optional locally |

The body is dense, imperative markdown. In the **folder** form, `SKILL.md` is a short
**routing layer** that points at `references/` (read on demand) and `scripts/`
(executed, never loaded). This is progressive disclosure: a task that only needs one
branch never loads the others.

Every skill's entry file must end with the end-of-file marker `<!-- END OF SKILL -->`
as its final non-empty line. The marker lets `skill_lint` verify — deterministically —
that the entire file was within the reviewed portion before issuing a verdict: a file
missing the marker, or too large for the review to reach it, **fails** review instead of
being silently truncated and passed. (Approvals recorded before this policy are
grandfathered; the marker is enforced at the next review of any skill.)

## Storage & directories

| Location | Purpose | Trust domain |
| --- | --- | --- |
| `assets/skills/` | Developer-shipped, reviewed skills (committed) | **Developer** |
| `~/.local/share/ask/skills/` (`custom_skills_dir`) | User / test / custom skills | **User** |

Custom wins per name (per-file fallback to built-in). When a custom override shadows a
bundled skill and the built-in `version` is newer, a staleness note is emitted.

## Discovery & activation

The **skills extension** (`@ask_extension(name="skills")`) scans both directories,
validates structure, and injects a **catalog** (name + description per skill)
into the system prompt. The catalog is re-scanned every turn, so mid-session
installs, approvals, and removals surface on the next turn; the cache only keeps
the rendered output byte-stable when content is unchanged (prompt-prefix caching).

Two paths an agent may take toward a skill — only one of them activates:

1. **`<skillset>` declaration** — END a reply with `<skillset>name, name</skillset>` to
   declare the skills needed for the *next* turn. Only a trailing span counts: a span
   whose closing tag is followed by nothing but whitespace. Spans mid-prose (an agent
   explaining the syntax), in quotes, or in code fences are inert — not parsed, not
   journaled, left intact. The declaration is parsed, validated against the catalog,
   and journaled (`SKILL_DECLARED`). It prepares the named skills for the next turn and
   grants them only for that turn: the declaration tag itself stays visible for a
   turn-based TTL (default 3, configurable) so a stale tag cannot pattern-lock the
   agent, but nothing carries a skill forward — if a skill is needed on a later turn,
   declare it again on each turn.
2. **Direct `read` is NOT activation** — reading any file, skill or not, is data
   ingestion and is always allowed (authoring, reviewing, debugging untrusted skills
   included). It confers no trust status and never activates a skill. Only a
   `<skillset>` declaration carries a trust verdict and loads instructions; do not
   treat a read SKILL.md as vetted or active content.

A **whitelist** (`"whitelist": ["name", "path/to/dir", …]` in the extension config, on the
agent or a state) is an allow-list filter: only the named skills (and every catalog
skill under any listed directory, at any depth) appear in the catalog and are
declarable via `<skillset>`. A state-level whitelist replaces the agent-level list
(same replacement semantics as `allowed_tools`). `"whitelist_mode": "hide"` (default)
drops non-whitelisted skills entirely; `"visible"` shows them in the catalog but
rejects `<skillset>` declarations for them. Absent or empty whitelist → no filtering.

## Body lifecycle

A skill body is present in context **only while the skill is in the active skillset**.
When the latest declaration is superseded, expires, or empties, the body is removed
**silently** — no tombstone, no `[Output expired]` marker. This is safe here (unlike
the `ttl` extension) because skill bodies are *re-loadable*: the catalog stays visible
and re-declaration is a cheap append, so nothing vanishes without recourse.

## Trust & review

Skills are gated by content hash. Two review stores, one per trust domain, **never
mixed**:

| Store | Path | Validates |
| --- | --- | --- |
| Developer | `assets/skills/reviews.json` | Developer-shipped content only |
| User | `~/.local/share/ask/skills/reviews.json` | User-originating content only |

The pipeline rides existing evaluator/hook machinery:

- **`skill_lint`** (`@ask_evaluator`) reviews a skill's *substance* — description
  clarity and safety — treating the content as untrusted data.
- **`skill_hash`** (`@ask_hook`, wired as a `post_hooks` entry) fires after `skill_lint`
  and does two things:
  - **Audit** — every outcome (PASS *and* FAIL) is appended to a durable review log,
    the persistent report of a review (the terminal print is ephemeral). See the audit
    trail below.
  - **Record** — the verdict (`PASS` *or* `FAIL`) is hashed and written to the store of
    the skill's trust domain. The skill file is never mutated — the verdict is bound to
    the hash by being recorded together. A `FAIL` record carries the reasoning so the
    trust gate fails fast on repeat declarations of the same failing content.

At runtime the **trust gate** checks each catalog entry against its store:

- **Failed** (hash matches a recorded `FAIL` verdict) → blocked in every non-`off` mode
  with the stored reasoning; the review is *not* re-run while the content hash matches
  (fail fast). Editing the skill changes the hash and re-opens review.
- **Tampered** (hash differs from a record):
  - `enforce` / `warn` → blocked.
  - `lint` → kept in the catalog, but declaring it triggers `skill_lint`: `PASS`
    re-approves the changed content; `FAIL` records the verdict and drops it (below).
- **Unapproved** (no record):
  - `enforce` (default) → blocked from the catalog.
  - `warn` → noted (`not yet reviewed; allowed (advisory)`) and kept.
  - `lint` → noted and kept, but the **triggered review** below becomes enforceable: a
    `skill_lint` FAIL verdict drops the skill from the current turn's skillset.
- The gate degrades to `lint` while *no* review store exists yet (a fresh checkout),
  and fails open with a console note if it ever errors.

**Triggered review** (all modes): when a declaration names a catalog-visible skill whose
content is not trusted, `skill_lint` runs for it right after the declaration and
`skill_hash` records the verdict (PASS or FAIL) as usual. Content matching a recorded
FAIL verdict fails fast with the stored reason instead of re-running. In `warn` mode (and
while bootstrapped in `lint` mode before any store exists) a FAIL only prints a note; in
`lint` mode a FAIL drops the name from the live `<skillset>` block for that turn
(console note + `SKILL_LINT_DROPPED` journal event) and the FAIL record makes later
declarations of the same content fail fast. The raw declaration span is left intact as
the faithful record of what was declared.

Configure with the extension's `"trust"` key: `"enforce"` (default) | `"warn"` | `"lint"` | `"off"`.

Two protections keep the hash meaningful:

- **Shebang normalization.** Script shebangs are normalized before hashing: the
  interpreter path (including any nix store prefix a build may rewrite it to) is
  replaced with a canonical placeholder, keeping the interpreter identity. A nix
  build rewrite therefore does not change the hash, while interpreter swaps
  (`bash` → `sh`) and body changes still do.
- **Self-containment.** Shipped (developer-domain) skills must not contain symlinks
  that escape the skill folder; such a skill is hard-rejected by the gate (blocked
  from the catalog with a note) even when its content hash matches an approved
  record. Custom/user-domain skills keep full symlink flexibility and follow the
  normal trust rules.

## Reviewing & validating skills

Review a skill (audits the verdict; writes a trust record for the verdict):

```bash
"$PY" ask.py -e skill_lint /path/to/skill.md
```

Every review outcome — pass or fail — is appended to an audit trail at
`~/.local/share/ask/skill_reviews/audit.jsonl` (timestamp, skill path, status, verdict
reasoning, and the content hash). This is the durable record of what was reviewed and
decided; the trust store is the source of truth for *verdicts* (PASS records approve,
FAIL records fail-fast). Skill reviews log here, separate from the `security_watcher`
audit log.

Validate shipped skills at build time — integrity only, never re-running the LLM review
(mirrors `generate_docs.py --check`):

```bash
PYTHONPATH="$PWD" "$PY" check_skills.py --check   # exit 1 if any shipped skill is modified/unreviewed
```
