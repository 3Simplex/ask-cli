---
name: nixos-generation
description: >
  Use when managing, comparing, or rolling back NixOS system generations, or
  reclaiming Nix store space. Not for routine rebuilds that do not involve
  generation management.
version: 1.0.0
author: Clayton W.
authored: 2026-12-07
license: MIT
---

<!-- Skills format example (design §2, folder form): SKILL.md is the routing
     layer; references/ are read on demand; scripts/ are executed, never
     loaded. Pending the review/hash pipeline (§5). -->

# Managing NixOS generations

Every `nixos-rebuild switch` creates a system generation. This skill covers
listing, rolling back, and reclaiming space from them.

This body is the **routing layer** — it stays short on purpose. The detail lives
in `references/` and is pulled into context only when the task actually needs
it. Executable helpers live in `scripts/` and are *run*, never loaded.

## Load what the task needs
- Just listing generations → run `scripts/list-generations.sh` (no reference needed).
- Rolling back → read `references/rollback.md`, then follow it.
- Reclaiming store space → read `references/gc.md`, then follow it.

## Rules of thumb
- Preview garbage collection with `--dry-run` before committing with `-d`.
- Never GC a generation you might still need to roll back to.
<!-- END OF SKILL -->
