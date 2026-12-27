---
name: vendor-github-orgs
description: >
  Source skill: vendor GitHub orgs that publish SKILL.md trees. Use when a
  skill candidate or capability gap resolves to a GitHub org that builds the
  technology -- to locate the upstream tree, pin a commit SHA, and check the
  license before adopting. The publisher is the tool's author, so this is the
  strongest provenance available; registries carry stale and license-stripped
  copies. Not a registry -- no search API, you go to the org. Not for deciding
  whether to adopt (that is skill-acquisition's gate), not for authoring
  skills, and not for tooling whose vendor publishes no GitHub org.
metadata:
  version: 1.1.0
  author: AgentStateKit.com
  authored: 2026-12-24
  source_status: active
  last_verified: 2026-12-24
  license: MIT
---

# Vendor GitHub orgs

Skills published by the organisation that builds the technology. Strongest
provenance available: the publisher is the tool's author, has a name and
reputation to protect, and the repo is usually the tool's own. Commit SHA,
author identity, and license are all checkable. There is no install-count or
audit signal -- provenance is the whole story.

## Going to the org

Plain GitHub HTTPS, no auth. There is no index and no search API; you go to
the org:

- Org skill listing: `https://github.com/search?q=org%3A<org>+filename%3ASKILL.md&type=repositories`
- Common in-repo layouts: `skills/<name>/SKILL.md`, `.agents/skills/<name>/SKILL.md`
- Raw content at a pinned commit: `https://raw.githubusercontent.com/<org>/<repo>/<sha>/<path>`

Re-derive the org list rather than trusting a recorded one -- the snapshot
below decays.

## Pinning and license checks

1. Resolve the repo from the listing metadata (registry `source_repo` field,
   repo metadata, or the skill's own frontmatter).
2. Check the license: repo metadata (`license` field), a root `LICENSE` /
   `LICENSE.md` / `LICENSE.txt`, or a per-skill license file inside the skill
   directory (some vendors ship one per skill).
3. Pin a commit SHA: `https://api.github.com/repos/<org>/<repo>/commits/HEAD`
   returns the current SHA; record the SHA any listing cites.
4. Fetch every file at the pinned SHA (never at `HEAD`/`main`), record its
   SHA-256, and record the pin in the adopted skill's metadata.
5. Treat registry copies as pointers, not sources: adopt from the upstream
   pinned SHA.

## Observed orgs (verified 2026-12-24; decaying snapshot)

- `vercel-labs/agent-skills` -- web-interface skill sets (e.g. web-design-guidelines); no root LICENSE, rules content licensed via the referenced content repo (MIT).
- `vercel-labs/open-agents` -- MIT at root (`LICENSE.md`, (c) 2026 Vercel, Inc.); skills under `.agents/skills/`.
- `github/awesome-copilot` -- MIT at root; skills under `skills/`.
- `anthropics/skills` -- Apache-2.0 via per-skill `LICENSE.txt`; skills under `skills/`.

## What provenance does not buy

Vendor repos are not security-audited. A first-party skill can still be wrong,
stale, or unsafe for a particular machine. Strong provenance is not the same
as verified content.

## Observed failure mode of registry copies (2026-12-24)

Registries can carry stale and license-stripped copies of upstream skills.
Two examples:

- The skillmd copy of `vercel-labs/web-design-guidelines` was v1.0.0, which
  instructed fetching the rulebook from a live URL at review time; upstream
  v1.1.0 bundles a commit-pinned rulebook with a recorded SHA-256 and says
  "Do not fetch rules from the network."
- Registry `license` fields were null for candidates whose upstream repos
  declare MIT or Apache-2.0.

Always resolve a listing to the upstream pinned SHA before adopting.


## Aggregator drift (2026-12-24)

Do not cite aggregator lists of vendor skills, and never treat an aggregator's
inclusion as vetting.

Observed: VoltAgent's collection appeared under two names --
search results said `VoltAgent/awesome-agent-skills`, the live page said
`VoltAgent/claude-code-skills`. The repo had been renamed. Aggregators drift
because they name repos rather than owning them; cite the upstream org, which
cannot be renamed out from under you.

Their own README says "curated, not audited." An aggregator is a finding aid,
not a source of truth, and its inclusion of a skill carries no provenance.

<!-- END OF SKILL -->
