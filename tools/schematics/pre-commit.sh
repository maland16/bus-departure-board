#!/bin/sh
# Pre-commit check (installed by tools/install-git-hooks.sh): when a commit touches the
# pins or the drawing tool, refuse it if the wiring drawings and header checklists in
# docs/ no longer match src/departure-board/board-config.h.
#
# It checks the working tree, not just what's staged. Skips, with a warning, when the
# tools aren't set up on this machine. Bypass once with git commit --no-verify.
root="$(git rev-parse --show-toplevel)"

git diff --cached --name-only | grep -qE \
  '^(src/departure-board/(board-config\.h|sketch\.yaml)|tools/schematics/|docs/schematics/|docs/electricalTopology\.md)' \
  || exit 0

py="$root/tools/schematics/.venv/bin/python"
if [ ! -x "$py" ] || ! command -v arduino-cli >/dev/null 2>&1 || ! command -v g++ >/dev/null 2>&1; then
  echo "pre-commit: skipping the schematics check (needs tools/schematics/.venv, arduino-cli and g++)" >&2
  exit 0
fi

if ! "$py" "$root/tools/schematics/draw_schematics.py" --check; then
  echo "pre-commit: the wiring drawings don't match board-config.h. Regenerate and stage them:" >&2
  echo "  tools/schematics/.venv/bin/python tools/schematics/draw_schematics.py" >&2
  echo "  git add docs/schematics docs/electricalTopology.md" >&2
  exit 1
fi
