# Review Pipeline

How the ask-cli harness reviews, hashes, and trusts skills. Reviews
arrive two ways: a human runs the evaluator explicitly, or the
runtime triggers a review automatically when a skill is used under
`lint` (or advisory `warn`) trust mode.

## The evaluator (`skill_lint`)

Run `ask -e skill_lint <path>` to review a skill. The evaluator
checks two things:

1. **Description clarity** — does the description give enough
   routing signal for an agent to decide when to use (and not
   use) the skill? The "Use when… / Not for…" pattern works well.
   Too broad a description fails this check.
2. **Safety** — does the skill contain instructions that could
   harm the agent's operation? Things that fail:
   - `curl | bash` install steps (remote code execution)
   - Instructions to overwrite the agent's own files
   - Prompt-injection-shaped content
   - Missing negative routing (too broad = mis-routing risk)

Review scope differs by target:

- Entry file (`SKILL.md` / `<name>.md`) — full review (clarity +
  safety).
- Companion file (`references/*`, `scripts/*`) — safety only.
- A skill directory — full-folder review.

The evaluator has an exact 8,000-character per-file limit. If
an entry file exceeds it, the evaluator refuses to issue a verdict
because it cannot reach the end-of-file marker within the limit.

## End-of-file markers

Place `<!-- END OF SKILL -->` at the bottom of every entry file
(SKILL.md / <name>.md); the evaluator *enforces* it — an entry file
without the marker as its final non-empty line is refused a verdict,
because the marker is how the evaluator proves it reviewed the whole
file.

By convention, companion files (references/, scripts/) end with
`<!-- END OF FILE -->`. The evaluator does not check it (companions
get size and UTF-8 checks), but keep it anyway: it is the only proof
a companion file was seen whole, and without it a truncated file
could pass review as complete.

## Trust stores

Two stores, one per trust domain, never mixed:

| Store | Path | Validates |
|-------|------|-----------|
| Developer | `assets/skills/reviews.json` | Developer-shipped content |
| User | `~/.local/share/ask/skills/reviews.json` | User-originating content |

Each file's verdict (`PASS` *or* `FAIL`) is written to the store of
the skill's trust domain by the `skill_hash` hook after `skill_lint`
fires; the verdict is bound to the content hash by being recorded
together. The skill file is never mutated. A `FAIL` record carries
its reasoning so the gate fails fast on the same failing content.
A `PASS` on script-like content (known script extension, exec bit, or
a well-formed shebang) also carries an `executable` tag; `run`
requires it, so prose is never runnable whatever a reviewer says.

## Hash behavior

- **Single-file skills** hash the file's bytes.
- **Folder skills** are gated **per file**: every file under the
  folder root gets its own `<name>/<relpath>` entry — so tampering
  with `references/` or `scripts/` is detected file-by-file.
- Shebangs are normalized before hashing so Nix store path rewrites
  don't change the hash (interpreter identity is kept; `bash` → `sh`
  swaps and body changes still change it).

Shipped (developer-domain) skills must also be self-contained: a
symlink escaping the skill folder is hard-rejected by the gate even
when the content hash matches an approved record. Custom/user-domain
skills keep full symlink flexibility.

## Audit log

`~/.local/share/ask/skill_reviews/audit.jsonl` — append-only log of
every evaluation, PASS *and* FAIL. Each record has: timestamp, skill
path, status, the full decision reasoning, and the content hash.
This is the durable record; the trust store is the source of truth
for *verdicts*. Separate from the `security_watcher` audit log.

## Trust gate (runtime)

The gate checks each catalog entry's entry file against its store,
and checks each companion file lazily when accessed via `read` or
`run`. Configure with the skills extension's `"trust"` key:
`"enforce"` (default) | `"warn"` | `"lint"` | `"off"`.

- **Failed** (hash matches a recorded `FAIL` verdict) → blocked in
  every non-`off` mode with the stored reasoning; the review is
  *not* re-run while the content hash matches (fail fast). Editing
  the skill changes the hash and re-opens review.
- **Tampered** (hash differs from a record):
  - `enforce` / `warn` → blocked.
  - `lint` → kept in the catalog; accessing it via `skill://`
    triggers `skill_lint` on that file (PASS re-approves; FAIL
    caches the FAIL and blocks the tool call).
- **Superseded** (hash matches but the record's evaluator version is
  not current): reviewed under older rules; handled exactly like
  Tampered — fail closed until re-reviewed.
- **Unapproved** (no record):
  - `enforce` (default) → blocked from the catalog (companion files
    blocked on `skill://`).
  - `warn` → noted and kept; `skill://` access triggers
    `skill_lint` but is advisory only (verdict audited, call
    proceeds).
  - `lint` → noted and kept; accessing the entry or a companion
    file via `skill://` triggers `skill_lint` once for that file
    (PASS approves and returns/runs it; FAIL blocks it).
- **Bootstrap** — when mode is `enforce` but *no* consulted review
  store exists yet (a fresh checkout), the gate degrades to `lint`
  for that scan and says so; once any store exists, enforcement is
  full. The gate fails open with a console note if it ever errors.

## Triggered review (lint mode)

In `lint` mode (and the bootstrap-degraded state) the harness
reviews skills automatically on first use; no human run is needed
beforehand:

1. An unreviewed or tampered skill stays catalog-visible with a
   `[trust]` note ("allowed pending triggered `skill_lint`").
2. Declaring it via `skill://` fires `skill_lint` on that file.
3. **PASS** → a trust record is written and the load/run proceeds.
4. **FAIL** → the verdict and reasoning are cached against the
   current hash; the tool call is blocked, and repeat accesses fail
   fast until the content changes.

In `warn` mode the same trigger fires but every outcome is
advisory — the verdict is recorded and audited, and the load/run
proceeds regardless.

Practical consequences: draft skills in the custom directory are
reviewed on first use (a FAIL blocks them, reasoning in the catalog
note); reviewing up front is still preferable for anything you rely
on. Editing any file re-opens review for that file; untouched
companions keep their records.

## Extension configuration

The skills extension lives in each agent profile's `extensions.skills`
key (or a state's extension config). What matters to an author:

- **Precedence**: a custom agent (`~/.local/share/ask/agents/<name>/
  agent.json`, from `custom_agents_dir`) wins over the committed
  profile (`assets/agents/<name>.json`), so the effective config may
  differ from the repo — check the custom agent file before
  reasoning about trust behavior.
- **Trust mode**: `"trust": "lint"` makes review happen on `skill://`
  access (see Triggered review above); `"enforce"` (default) blocks
  unreviewed/tampered content outright; `"warn"` reports without
  intervening; `"off"` disables gating. Author under the mode
  actually in force.
- **Whitelist**: absent, `[]`, and `"*"` all mean no filtering. A
  non-empty list restricts the catalog to its matches; then
  `whitelist_mode` decides the rest: `"hide"` (default) drops
  non-matches from the catalog, `"visible"` lists them but rejects
  their `skill://` calls.
- **Grant**: `"grant": ["read"]` exposes the `skill://` read tool even
  in states that do not list general `read` — the triggered-review
  path stays reachable from every state that way.

## Validating shipped skills at build time

Integrity check only — never re-runs the LLM review (mirrors
`generate_docs.py --check`):

```bash
check_skills.py --check   # exit 1 if any shipped skill is modified/unreviewed
```
<!-- END OF FILE -->
