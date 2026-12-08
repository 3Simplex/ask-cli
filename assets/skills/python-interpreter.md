---
name: python-interpreter
description: >
  Use when a task needs to run or locate Python on this NixOS system or inside an
  ask-cli checkout — choosing an interpreter, bare vs -env, or avoiding bare
  `python3`. Not for code already running inside a nix shell or a built flake app.
version: 1.0.0
author: Clayton W.
authored: 2026-11-12
license: MIT
---

<!-- Skills format example (design §2, single-file form). Pending the
     review/hash pipeline (§5): this is a format sample, not yet reviewed. -->

# Using Python on this system

Any agent that needs to run or locate Python. `python3` is NOT on PATH. Never
run bare `python3` — locate an interpreter in the Nix store first:

```sh
ls /nix/store/*/bin/python3            # bare (stdlib only)
ls -d /nix/store/*-python3-*-env       # env (bare + project deps: requests, rich, …)
```

Prefer the version matching the repo's bytecode (`cpython-313` → 3.13).

## Which interpreter?

| Task imports | Use |
|---|---|
| stdlib only (`ast`, `json`, `unittest`, …) — e.g. `generate_docs.py` (AST-only by design) | bare `…-python3-X` |
| anything importing `assets.*` / `ask.py` / third-party (`requests`, `rich`) | `…-python3-X-env` |

Wrong choice = `ModuleNotFoundError` mid-run, possibly a *partial* write or
silently skipped test modules. If unsure, test: `<interp> -c 'import requests'`

## This repo (~/src/flakes/ask-cli)

```sh
# Docs generator — bare is correct and intended
/nix/store/…-python3-3.13.12/bin/python3 generate_docs.py

# Tests — env is REQUIRED (assets.* pull requests+rich)
PY=$(ls -d /nix/store/*-python3-3.13.12-env/bin/python3 | head -1)
PYTHONPATH="$PWD" "$PY" -m unittest discover -s tests -p 'test_*.py'
```

Do NOT trust green results from piecemeal runs: under the bare interpreter,
modules that import third-party deps fail discovery silently, so a partial run
can look green while whole test modules never executed. Always measure the
full discovered suite under env.

## Notes

- No `pytest` anywhere; the suite is stdlib `unittest`.
- Run from repo root with `PYTHONPATH="$PWD"` so `assets.*` resolves.
- Don't hardcode store hashes in scripts; glob `*python3-<ver>*` at runtime.
<!-- END OF SKILL -->
