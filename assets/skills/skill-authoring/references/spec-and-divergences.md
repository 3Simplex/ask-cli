# Linux Foundation Agent Skills Spec — Adoption & Divergences

## The spec

The ask-cli harness adopts the Linux Foundation Agent Skills
specification as its skill format standard. The spec defines:

- **Directory structure** — `SKILL.md` (required) plus optional
  `scripts/`, `references/`, and `assets/` directories.
- **Frontmatter fields** — `name` (required, must match directory
  name), `description` (required, max 1024 chars), `license`,
  `compatibility`, `metadata`, `allowed-tools` (all optional).
- **Progressive disclosure** — metadata at startup, SKILL.md body
  on activation, references/scripts on demand. Keep SKILL.md
  under 500 lines.
- **File references** — relative paths from skill root, one level
  deep.
- **Validation** — `skills-ref validate` for frontmatter and naming.

The full spec is bundled at
[references/agent-skills-spec.md](agent-skills-spec.md) (retrieved
from agentskills.io, December 2026).

## Harness divergences

The ask-cli harness adds requirements and conventions beyond the
spec. These are intentional — they serve the harness's trust,
security, and evaluation model:

### Required fields beyond the spec

The spec requires only `name` and `description`. The harness
additionally requires `version`, placed inside the spec's
`metadata` map (`metadata.version`) per the harness convention —
nesting keeps the file a valid spec skill for other harnesses that
consume it. The scanner in `assets/core/skills.py` rejects skills
missing it.

**Current status:** version lives in `metadata.version` — spec
compliant. The harness scanner (`assets/core/skills.py`) parses
frontmatter as flat `key: value` lines and ignores indentation, so
keys nested under `metadata:` resolve as top-level fields — the
required set (`name`, `description`, `version`, plus the optional
`author`, `authored`, `license`) is picked up either way. The
parser is deliberately minimal: plain scalars plus one folded
`description: >` block; YAML lists, block scalars, or multi-line
quoted values fail parsing. Unknown keys are tolerated.

### End-of-file marker

The spec has no end-of-file marker requirement. The harness
*enforces* `<!-- END OF SKILL -->` as the final non-empty line of
each entry file (SKILL.md / <name>.md) — the evaluator refuses a
verdict without it, because the marker proves the whole file was
reviewed. (Approvals recorded before the policy were grandfathered;
the marker is enforced at the next review of any skill.) By
convention, companion files (references/, scripts/) end with
`<!-- END OF FILE -->`; the evaluator does not check for it
(companions get UTF-8 and size checks instead), but the marker is
still required by convention: it is the only proof of completeness
a companion file carries, and without it a truncated file could
pass review as whole.

### Review and trust pipeline

The spec has no review or trust model. The harness adds:

- **`skill_lint` evaluator** — LLM-reviewed substance check
  (description clarity + safety) before a skill enters the catalog.
- **Content hashing** — SHA-256 per file, so gating is per file
  (single-file skills: the file itself; folder skills: every file
  under the root gets its own `<name>/<relpath>` record), with
  shebang normalization for Nix compatibility.
- **Trust stores** — two stores (developer and user), never mixed.
  A PASS verdict writes a record binding the verdict to the hash.
- **`executable` tag** — decided at review time and bound to the
  content hash: only a `PASS` on script-like content (known script
  extension, exec bit, or a well-formed shebang) earns it. `run`
  requires the tag on the target file's record, so trusted prose
  stays readable and unrunnable.
- **Superseded verdict** — a record whose `evaluator_version` is not
  the current one was reviewed under older rules; it fails closed
  (like Tampered) until re-reviewed, which is how store migrations
  happen when review rules change.
- **Runtime trust gate** — catalog entries are checked against
  their store on every scan. What is blocked depends on the trust
  mode (`"enforce"` default, `"warn"`, `"lint"`, `"off"`):
  - `enforce` — unapproved and tampered skills are blocked.
  - `warn` — tampered is blocked; unapproved is kept with an
    advisory note (reporting without intervention).
  - `lint` — unapproved and tampered stay catalog-visible; first
    `skill://` use triggers `skill_lint` (PASS re-approves, FAIL
    blocks and caches the verdict).
  - A recorded FAIL verdict fail-fasts in every non-`off` mode
    until the content hash changes.

### Description routing pattern

The spec says the description "should describe both what the skill
does and when to use it." The harness evaluator enforces a stronger
convention: explicit "Use when… / Not for…" boundaries. A
description without negative routing will fail review. This is
stricter than the spec but necessary for reliable agent routing.

### Character limit

The spec recommends keeping SKILL.md under 500 lines but does not
enforce a hard limit. The harness evaluator enforces an exact 8,000-character
review limit per file. Skills exceeding it must be split into folder form
with references/ files. This is the practical enforcement of the
spec's progressive disclosure recommendation.

### Storage directories

The spec does not define storage locations. The harness uses:

- `assets/skills/` — developer-shipped, committed, developer trust
  domain.
- `~/.local/share/ask/skills/` — custom/user skills, user trust
  domain.

Custom skills override developer skills by name. The two trust
stores are never mixed — a user override of a developer skill gets
its own record in the user store.

### Attribution conventions

The harness convention places attribution inside `metadata`:
`author` (the "sign" — not a trust control), `authored`
(`YYYY-MM-DD`), `license` (SPDX id; expected for shipped skills,
optional locally), and `editor` (credits whoever adapted or edited
the skill — an edited skill and an authored skill are different
artifacts, and `editor` records the difference). When adapting a
third-party skill, the original author is credited in `author`; the
editor credit notes who adapted it. Both are convention, not
enforced.

### Catalog access control

The spec has no catalog filtering. The harness supports, in the
skills extension config (agent-level or state-level; a state-level
list replaces the agent-level list):

- `"whitelist": ["name", "path/to/dir", …]` — allow-list filter;
  only the named skills (and every catalog skill under any listed
  directory, at any depth) appear and are accessible via
  `skill://`. An absent, empty, or `"*"` list means no filtering.
  `"whitelist_mode"`: `"hide"` (default) drops non-listed skills
  entirely; `"visible"` shows them in the catalog but rejects
  `skill://` calls. (`whitelist_mode` only has an effect when a
  non-empty list is configured.)
- `"skills_only": true | ["read", "run"]` (or
  `"tools": {"read": "skills_only"}`) — restricts `read`/`run`
  schemas and calls to `skill://` URIs only.
- `"grant": ["read"]` (or `"tools": {"read": "grant_skills_only"}`)
  — exposes a `skills_only`-mutated tool even in states that do
  not list general `read`/`run` in `allowed_tools`.
<!-- END OF FILE -->
