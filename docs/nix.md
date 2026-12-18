---
when_to_read: "Building, installing, or changing Nix packaging."
related: ["config.md"]
---
# Nix

## Flake Outputs

`flake.nix` pins `nixpkgs` (nixos-unstable) and exposes, for `x86_64-linux` and
`aarch64-linux`:

- `packages.<system>.ask-cli` (and `.default`) — built from `./default.nix`
- `apps.<system>.default` — runs `bin/ask` directly (`nix run .#`)
- `checks.<system>.default` — runs the offline `unittest` suite, `generate_docs.py --check`, and `check_skills.py --check`

`default.nix` sets `doCheck = true`, so `nix build .#ask-cli` and `nix flake check` both
run the offline suite automatically. There is still no `devShells` output; for fast
local runs from a checkout, invoke the store interpreter directly:

```bash
nix build .#ask-cli     # build the package
nix run .#              # run the CLI from the flake
nix flake check         # run unit tests + docs freshness + skill integrity checks

# tests (from a checkout; no bare python on $PATH, no pytest required)
PY=$(ls -d /nix/store/*-python3-3.13.12-env/bin/python3 | head -1)
PYTHONPATH="$PWD" "$PY" -m unittest discover -s tests -p 'test_*.py'
PYTHONPATH="$PWD" "$PY" check_skills.py --check
```

## Install Phase (default.nix)

`default.nix` builds with `makeWrapper` and a Python env of
`requests`, `rich`, `cryptography`. The install phase:

1. Creates `$out/bin` and `$out/share/ask`.
2. Copies `ask.py` → `$out/bin/ask`, `oobe.py` → `$out/bin/oobe`.
3. Copies `assets/`, `AGENTS.md`, and `docs/` → `$out/share/ask/`.
4. Patches shebangs, then wraps both binaries with:
   - `ASK_ASSETS_DIR="$out/share/ask/assets"`
   - `PYTHONPATH` prefixed with `$out/share/ask`
   - `PATH` prefixed with `ddgr`, `lynx`, `bubblewrap`, `coreutils`, `gnugrep`

> Note: `ASK_ASSETS_DIR` points at the `assets/` subdir. The shipped docs live
> one level up (`$out/share/ask/`), so consumers resolve the parent
> (`${ASK_ASSETS_DIR%/*}`) to reach `AGENTS.md` / `docs/`.

> Caveat for checkout development: because the wrapper sets `ASK_ASSETS_DIR` into the
> environment, code that prefers it over its own file location (such as
> `ModelResolver._get_profiles_dir()`) loads the **store** `assets/models/*.json` and
> silently ignores working-tree profile edits — failures read as "my profile isn't
> loading". Run such checks as `env -u ASK_ASSETS_DIR "$PY" …`.

## Dependencies

- Python 3 with `requests`, `rich`, `cryptography`
- `ddgr` (DuckDuckGo search CLI)
- `lynx` (URL reading)
- `bubblewrap` (sandboxed `run` tool, optional)
- `coreutils`, `gnugrep` (system utilities)
