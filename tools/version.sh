#!/usr/bin/env bash
# Print the version of the firmware or the server, from its newest fw-vX.Y.Z / server-vX.Y.Z tag (docs/versioning.md).
#
# Usage: tools/version.sh [--stamp] fw|server
#   1.2.0                         the component's code is exactly what the tag has
#   1.2.0-dev.3.g4a91625          3 commits to it since the tag, the last one 4a91625
#   1.2.0-dev.3.g4a91625.dirty    ...plus uncommitted changes
#   1.2.0-dev.3.d1220150606       --stamp: a bench build, unique by its time (MMDDHHMMSS)
# Only commits to the component's own code count, so a server commit doesn't change the firmware's version.
# At most 31 characters of [A-Za-z0-9.-]: the firmware stores a version in 32 bytes (ota-driver.cpp), the server
# uses it as a file name (VERSION_RE in boards.py). That's why a stamp replaces the hash.
set -euo pipefail

repo="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
cd "$repo"
stamp=0
if [ "${1:-}" = --stamp ]; then stamp=1; shift; fi
component="${1:-}"
case "$component" in
  fw) paths=(src/departure-board) ;;
  server) paths=(server/busboard server/deploy server/pyproject.toml server/uv.lock) ;;
  *) sed -n '2,11p' "$0" >&2; exit 2 ;;
esac

# The highest version tagged in HEAD's history; other tag names (e.g. fw-vNext) are ignored
tag="$(git tag --merged HEAD --list "$component-v*" --sort=-v:refname \
       | sed -nE "/^$component-v[0-9]+\.[0-9]+\.[0-9]+$/p" | sed -n 1p)"
if [ -n "$tag" ]; then
  base="${tag#"$component-v"}"
  range="refs/tags/$tag..HEAD"
else
  base="0.0.0"
  range="HEAD"
fi

commits="$(git rev-list --count "$range" -- "${paths[@]}")"
dirty=""
if ! git diff --quiet HEAD -- "${paths[@]}" || \
   [ -n "$(git ls-files --others --exclude-standard -- "${paths[@]}")" ]; then
  dirty=".dirty"
fi

if [ "$stamp" = 1 ]; then
  ver="$base-dev.$commits.d$(date +%m%d%H%M%S)"
elif [ "$commits" = 0 ] && [ -z "$dirty" ]; then
  ver="$base"
else
  hash="$(git log -1 --format=%h "$range" -- "${paths[@]}")"
  ver="$base-dev.$commits.g${hash:-$(git rev-parse --short HEAD)}$dirty"
fi
if [ ${#ver} -gt 31 ]; then
  echo "Version $ver is longer than the 31 characters the boards can store" >&2
  exit 1
fi
echo "$ver"
