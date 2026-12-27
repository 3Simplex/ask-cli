# Template: promoting a verified source to its own skill

A source is a peer skill, not a reference inside skill-acquisition. Copy this
into `<source-name>/SKILL.md` and fill every field.

**Do this only after verifying the source live** -- a working endpoint or repo,
and content you actually retrieved. An unverified source is a rumour.

---

## Frontmatter

```yaml
---
name: <source-name>          # lowercase, hyphens, matches the directory
description: >
  <One line: use this source to DO X. Then the trust caveat a reader must
  know before adopting anything from it. Then "Not for" the boundaries.>
metadata:
  version: 1.0.0
  author: <you>
  authored: <YYYY-MM-DD>
  source_status: active      # or retired
  last_verified: <YYYY-MM-DD>
  license: MIT
---
```

## How to write the description

It is the routing signal, and it is the only place a retiring agent looks.

- Route on **the source**, not the intent. "Use this to find skills for X"
  competes with every other source skill and routes worse than nothing.
- State the trust caveat inline. "Being listed does not establish authorship"
  stops a bad adoption before the body is ever read.
- **To retire, lead with it.** `RETIRED <date> -- do not adopt from X.` plus
  the reason. Keep the material reachable; retirement in the description stops
  casual adoption without hiding the record from someone who needs it.

Add `retired_on` and `retry_if` when retiring. "No, permanently" is a valid
`retry_if`; silence is not.

## Body sections

- **What this is** -- registry / curated index / first-party org / spec body.
  The trust model differs by kind, so say which.
- **Querying** -- exact, copy-pasteable commands that return real content.
  Prefer plain HTTPS GET. If the only route needs a runtime or package
  manager, say so and mark it a vet failure.
- **Provenance signals** -- which of these it exposes and how: commit SHA,
  author handle, license, install counts, audit verdicts, duplicate flags.
- **Trust model** -- who reviews, what the review covers, what a "pass" does
  and does not certify.
- **Known weaknesses** -- durable properties only.
- **Coverage** -- method, not verdict. Never record "nothing covers X for me";
  that is your domain, not the source's property. Tell the reader to search for
  their own domain and judge from what comes back.

## Where observations go

Dated findings go in `<source-name>/references/findings.md`, never in
skill-acquisition. Each entry dated, because sources change; anything older
than a few months is stale and must be re-verified.

Keep the rule in the body and the evidence beside it. The evidence earns its
place by illustrating a rule and giving recognition value -- not by being a
snapshot of what the source happened to contain that day.

## Clean up

Remove your staging copies once the gate is decided. Record what you verified,
not the payload.
<!-- END OF FILE -->
