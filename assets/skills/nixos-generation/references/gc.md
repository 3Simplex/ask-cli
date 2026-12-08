<!-- Progressive disclosure (design §2.3): loaded only when a task reclaims space. -->

# Garbage collection reference

## Procedure
1. Preview what would be removed:
   `sudo nix-collect-garbage --dry-run`
2. Review the list; confirm nothing you need is targeted.
3. Collect:
   `sudo nix-collect-garbage -d`

## Cautions
- `-d` also removes old boot entries (generation links).
- GC deletes generations no boot profile points at — this is what makes
  rollback windows finite.
