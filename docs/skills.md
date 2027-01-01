---
when_to_read: "Authoring, shipping, or debugging skills, skill:// tool access, or the skill trust/review pipeline."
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
  that steer behavior. Skills never add new skill-specific tool types — they reuse (and
  can optionally scope) existing `read` and `run` tools.

## Skill format

Two forms coexist in a skills directory:

| Form | Layout | When |
| --- | --- | --- |
| Single-file | `<name>.md` (frontmatter + body) | default; whole skill fits one file |
| Folder | `<name>/SKILL.md` + `references/` + `scripts/` | skill grows scripts or on-demand references |

Frontmatter (YAML, six fields):

| Field | Required | Meaning |
| --- | --- | --- |
| `name` | yes | Machine id; matches the file/dir name; the name used in `skill://<name>` |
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
Companion files (`references/*`, `scripts/*`) do not require the EOF marker, and instead
must be valid UTF-8 and within the 8,000-character per-file review limit.

## Storage & directories

| Location | Purpose | Trust domain |
| --- | --- | --- |
| `assets/skills/` | Developer-shipped, reviewed skills (committed) | **Developer** |
| `~/.local/share/ask/skills/` (`custom_skills_dir`) | User / test / custom skills | **User** |

Custom wins per name (per-file fallback to built-in). When a custom override shadows a
bundled skill and the built-in `version` is newer, a staleness note is emitted.

## Discovery & activation

The **skills extension** (`@ask_extension(name="skills")`, subclassing
`BaseToolExtension`) scans both directories, validates structure, and injects a
**catalog** (name + description per skill) into the system prompt while augmenting
`read` and `run`:

1. **`skill://` access via `read` and `run`** —
   - `read(target="skill://<name>")` loads the skill's entry file (`SKILL.md` or `<name>.md`) and journals `SKILL_ACTIVATED`.
   - `read(target="skill://<name>/references/<file>")` reads a companion reference file inside a folder skill (`SKILL_REFERENCE_READ`).
   - `run(command="skill://<name>/scripts/<script> [args...]")` executes a bundled script (`SKILL_SCRIPT_RUN`, still subject to `security_watcher` / confirmation / `bwrap`, with shell chaining disabled).
     When `-s` (`--sandbox`) is active and a custom skill folder would be hidden by
     `bwrap`'s `--tmpfs` (`/home`, `/root`, `/tmp`), the user is prompted once per
     session for a read-only bind mount unless `"sandbox_bind": true | false` is configured.
   - Loaded skill reads default to `declaration_ttl` USER turns (default `3`, configurable) before expiring to `[Output expired]`. One user turn = one user message plus the agent's full reply to it (any number of assistant messages and tool calls in between); a skill loaded with `ttl=3` survives an entire tool-heavy turn and expires after three further user messages.
   - Re-reading an already-active unchanged `skill://` target resets its TTL in place without duplicating the body in history (editing the file expires the stale copy and loads the updated content).
   - Catalog entries display `[trusted]`, `[unreviewed]`, `[tampered]`, or `[superseded]` badges, and active loaded reads show remaining turns in the CLI spinner (`| Skills [<target>: Nt]`).
2. **Plain `read(<path>)` / `run(<cmd>)` stay data/command operations** — reading a file
   on disk with a filesystem path is always allowed for authoring or debugging and never
   confers skill trust or activation.
3. **Catalog visibility & `skills_only` / `grant` mutation:** When `skills` is enabled, the
   catalog stays visible even in states without `read`/`run` (such as `none` or `initialization`)
   so the agent knows which skills exist. Configure `"skills_only": true | ["read", "run"]`
   (or `"tools": {"read": "skills_only"}`) to restrict `read`/`run` schemas and calls to
   `skill://` URIs only, and `"grant": ["read"]` (or `"tools": {"read": "grant_skills_only"}`)
   to expose a mutated `skills_only` tool even in states that do not list general `read`/`run`
   in `allowed_tools`.

A **whitelist** (`"whitelist": ["name", "path/to/dir", …]` in the extension config, on the
agent or a state) is an allow-list filter: only the named skills (and every catalog
skill under any listed directory, at any depth) appear in the catalog and are
accessible via `skill://`. A state-level whitelist replaces the agent-level list
(same replacement semantics as `allowed_tools`). `"whitelist": "*"` (or `["*"]`)
allows all catalog skills without filtering. `"whitelist_mode": "hide"` (default)
drops non-whitelisted skills entirely; `"visible"` shows them in the catalog but
rejects `skill://` calls for them. An absent or empty whitelist (`[]`) means no filtering;
a non-empty whitelist that matches nothing exposes zero skills.

## Trust & review

Skills are gated **per file** by content hash (`<name>` for single-file skills;
`<name>/<relpath>` for files inside folder skills). Two review stores, one per trust
domain, **never mixed**:

| Store | Path | Validates |
| --- | --- | --- |
| Developer | `assets/skills/reviews.json` | Developer-shipped content only |
| User | `~/.local/share/ask/skills/reviews.json` | User-originating content only |

The pipeline rides existing evaluator/hook machinery:

- **`skill_lint`** (`@ask_evaluator`) reviews a skill's *substance* — description
  clarity and safety on entry files (`SKILL.md` / `<name>.md`), safety-only on companion
  files (`references/*`, `scripts/*`), or full-folder review when given a directory.
- **`skill_hash`** (`@ask_hook`, wired as a `post_hooks` entry) fires after `skill_lint`
  and does two things:
  - **Audit** — every outcome (PASS *and* FAIL) is appended to a durable review log,
    the persistent report of a review (the terminal print is ephemeral). See the audit
    trail below.
  - **Record** — each file's verdict (`PASS` *or* `FAIL`) is hashed and written to the store of
    the skill's trust domain, together with an `executable` tag. The skill file is never
    mutated — the verdict is bound to the hash by being recorded together. A `FAIL` record
    carries the reasoning so the trust gate fails fast on repeat accesses to the same
    failing content. The `executable` tag is decided *at review time*: only a `PASS` on
    script-like content (a known script extension, the executable bit, or a well-formed shebang naming a supported interpreter)
    is tagged executable; prose never is, whatever the reviewer says. `run(command="skill://…")`
    requires the tag on the target file's record — a trusted-but-unexecutable file stays
    readable and unrunnable.

At runtime the **trust gate** checks each catalog entry's entry file (`<name>.md` or
`<name>/SKILL.md`) against its store, and checks each companion file lazily when
accessed via `read` or `run`:

- **Failed** (hash matches a recorded `FAIL` verdict) → blocked in every non-`off` mode
  with the stored reasoning; the review is *not* re-run while the content hash matches
  (fail fast). Editing the skill changes the hash and re-opens review.
- **Tampered** (hash differs from a record):
  - `enforce` / `warn` → blocked.
  - `lint` → kept in the catalog; accessing it via `skill://` triggers `skill_lint` on
    that file (`PASS` re-approves; `FAIL` caches `FAIL` and blocks the tool call).
- **Superseded** (hash matches but the record's `evaluator_version` is not the current
  `skill_lint` — this includes records written before the field existed): reviewed under
  older rules, so fail closed until re-reviewed. Handled exactly like Tampered:
  - `enforce` / `warn` → blocked.
  - `lint` → kept in the catalog; accessing it via `skill://` triggers `skill_lint` on
    that file (`PASS` re-approves under current rules, with a fresh `executable` tag;
    `FAIL` caches `FAIL` and blocks the tool call).
  Bumping `EVALUATOR_VERSION` in `assets/core/skill_review.py` invalidates every record
  written by an older evaluator — the mechanism that migrates stores when review rules
  change.
- **Unapproved** (no record):
  - `enforce` (default) → blocked from the catalog (and companion files blocked on `skill://`).
  - `warn` → noted (`not yet reviewed; allowed (advisory)`) and kept; accessing via `skill://` with a model wired runs `skill_lint` (advisory on that run, fail-fast on later runs if `FAIL` is recorded).
  - `lint` → noted and kept; accessing the entry or a companion file via `skill://` triggers
    `skill_lint` once for that file (`PASS` approves and returns/runs it; `FAIL` blocks it).
- The gate degrades to `lint` while *no* review store exists yet (a fresh checkout),
  and fails open with a console note if it ever errors.
- **Stale records are pruned automatically.** When a keyed skill file is deleted, its
  review record is dropped from its store at the first successful catalog scan of each
  process (once per session; a later review of same-named content rewrites the record).
  Invalid-but-present skills are never pruned — the file is still on disk, so the review
  stays available to fix it — and the audit trail below is append-only and untouched.
  Pruning is best-effort housekeeping: a failure is noted once and never fails a turn.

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

Review a single-file skill, folder skill (reviews `SKILL.md` plus each companion file),
or individual companion file (audits each verdict; writes per-file trust records):

```bash
"$PY" ask.py -e skill_lint /path/to/skill.md      # single-file skill (or SKILL.md / reference / script)
"$PY" ask.py -e skill_lint /path/to/skill-dir     # folder skill (reviews SKILL.md + companions)
```

Every review outcome — pass or fail — is appended to an audit trail at
`~/.local/share/ask/skill_reviews/audit.jsonl` (timestamp, skill path, status, verdict
reasoning, and the content hash). This is the durable record of what was reviewed and
decided; the trust store is the source of truth for *verdicts* (PASS records approve,
FAIL records fail-fast). Skill reviews log here, separate from the `security_watcher`
audit log.

Validate shipped skills at build time — verifies per-file `PASS` records, valid frontmatter,
and folder containment without re-running the LLM review (mirrors `generate_docs.py --check`):

```bash
PYTHONPATH="$PWD" "$PY" check_skills.py --check   # exit 1 if any shipped skill is modified/unreviewed
```
