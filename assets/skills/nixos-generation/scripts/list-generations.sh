#!/usr/bin/env bash
# Executable helper for the nixos-generation skill (read-only).
#
# scripts/ tier (design §2.3): helpers here are EXECUTED by the agent via the
# `run` tool (and audited by security_watcher) — they are never loaded into
# the model's context. Only SKILL.md and references/*.md are ever "read".
set -euo pipefail
echo "Recent NixOS system generations (newest first):"
ls -dt /nix/var/nix/profiles/system-*-link 2>/dev/null | head -n 10 \
  || echo "(no generation links found — run on the target NixOS host)"
