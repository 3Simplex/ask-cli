<!-- Progressive disclosure (design §2.3): loaded only when a task rolls back. -->

# Rollback reference

## Options
1. **Bootloader menu (safest):** pick the previous generation from the
   systemd-boot / GRUB menu at boot. Immutable; touches no store state.
2. **`nixos-rebuild switch --rollback`:** re-activates the previous configuration.

## After a rollback
- Newer generations remain present and bootable until garbage-collected.
- Do NOT run `nix-collect-garbage -d` immediately after a rollback if you may
  need to return to the rolled-back state — GC can prune it.
