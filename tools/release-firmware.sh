#!/usr/bin/env bash
# Build the firmware and upload it to the board server for an OTA update (docs/ota.md).
# The version comes from the newest fw-vX.Y.Z tag (docs/versioning.md).
#
# Usage: tools/release-firmware.sh [options] <board> [user@host]     (or BUSBOARD_HOST=user@host)
#   <board>            the board's serial, e.g. 002: its board-id-<serial>.h gives the token and the profile
#   --dev              a bench build: allows uncommitted changes, version <tag>-dev.<commits>.d<MMDDHHMMSS>
#   --define NAME      add -DNAME to the build (repeatable, needs --dev), e.g. OTA_TEST_FAIL_CONFIRM
#   --no-upload        only build and write <serial>-<ver>.bin/.json (into $OUT_DIR, default build/release/)
#
# The image includes the board's token (board-id-<serial>.h) and credentials.h, so it's for that one board; the
# files go to busboard/data/firmware/departure-board-<serial>/ on the host. Then set fw (and ota_until) for that
# board in the server config and deploy.
set -euo pipefail

repo="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
sketch="$repo/src/departure-board"
# shellcheck source=firmware-board.sh
. "$repo/tools/firmware-board.sh"
dev=0 upload=1 defines=() board=""
host="${BUSBOARD_HOST:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --dev) dev=1 ;;
    --no-upload) upload=0 ;;
    --define) defines+=("-D$2"); shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    -*) echo "unknown option $1" >&2; exit 2 ;;
    *) if [ -z "$board" ]; then board="$1"; else host="$1"; fi ;;
  esac
  shift
done
if [ -z "$board" ]; then
  echo "Give the board's serial, e.g. tools/release-firmware.sh 002 user@host" >&2
  exit 2
fi
firmware_board "$board"
profile="$board_profile"
device="$board_device"
if [ "$upload" = 1 ] && [ -z "$host" ]; then
  echo "Give the server as user@host (or BUSBOARD_HOST), or --no-upload" >&2
  exit 2
fi
# A bench version is unique, so a board that rolled it back (and won't try that version again) still takes the next
# one, and a test build can't pass for the released version
stamp=()
source_ver="$("$repo/tools/version.sh" fw)"  # names the commit, which a bench version doesn't
if [ "$dev" = 1 ]; then
  stamp=(--stamp)
elif [ ${#defines[@]} -gt 0 ]; then
  echo "--define makes a test build: use it with --dev" >&2
  exit 1
elif [[ "$source_ver" == *.dirty ]]; then
  echo "src/departure-board has uncommitted changes. Commit them, or use --dev for a bench build." >&2
  exit 1
fi
# Written into the image too: the version it reports must be exactly the one the server is told to want
ver="$("$repo/tools/update-git-version.sh" "${stamp[@]}")"

out="${OUT_DIR:-$sketch/build/release}"
mkdir -p "$out"
build="$(mktemp -d)"
trap 'rm -rf "$build"' EXIT
props=(--build-property "compiler.cpp.extra_flags=$board_flags${defines[*]:+ ${defines[*]}}")
echo "Building $ver for $device (profile $profile${defines[*]:+, ${defines[*]}})"
hw="$(arduino-cli compile --profile "$profile" --show-properties "$sketch" | sed -n 's/^build.board=//p')"
arduino-cli compile --profile "$profile" "${props[@]}" --output-dir "$build" "$sketch" | sed -n '/Sketch uses/p'
bin="$build/departure-board.ino.bin"
[ -f "$bin" ] || { echo "No image at $bin" >&2; exit 1; }

size="$(stat -c %s "$bin")"
sha="$(sha256sum "$bin" | cut -d' ' -f1)"
# The serial is in the local names because every board's files land in $out; on the server each board has its own
# directory, and the image is looked up there as <ver>.bin
local_name="$board_serial-$ver"
cp "$bin" "$out/$local_name.bin"
cat > "$out/$local_name.json" <<EOF
{"ver": "$ver", "hw": "$hw", "sha256": "$sha", "size": $size, "built_at": $(date +%s), "profile": "$profile", "source": "$source_ver"}
EOF
echo "Image $out/$local_name.bin: $size B, sha256 $sha, hw $hw"

if [ "$upload" = 1 ]; then
  dest="busboard/data/firmware/$device"
  ssh "$host" "mkdir -p $dest"
  # The .json last: the server only offers an image once its .json is there and the size matches
  scp -q "$out/$local_name.bin" "$host:$dest/$ver.bin"
  scp -q "$out/$local_name.json" "$host:$dest/.$ver.json.tmp"
  ssh "$host" "mv $dest/.$ver.json.tmp $dest/$ver.json"
  echo "Uploaded to $host:$dest/"
fi

cat <<EOF

To roll it out, set this in the server config and deploy:
  [boards.devices."$device"]
  fw = "$ver"
  ota_until = $(date -d '+1 day' +%Y-%m-%dT%H:%M:%S%:z)   # stop trying after this
EOF
