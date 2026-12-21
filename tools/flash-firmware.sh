#!/usr/bin/env bash
# Build the firmware for one board and flash it over USB.
#
# Usage: tools/flash-firmware.sh [options] <board>
#   <board>            the board's serial, e.g. 002: its board-id-<serial>.h gives the token and the profile
#   --define NAME      add -DNAME to the build (repeatable), e.g. LTE_AT_DEBUG
#   --port PORT        upload to PORT (default: the only /dev/ttyACM*; with more than one it stops and asks)
#   --wait SECONDS     how long to wait for the port (default 600). A sleeping board only shows up on USB for a few
#                      seconds per wake, so the port is retried until then.
#   --no-upload        only compile (into build/<serial>/)
#
# For an over-the-air update instead, see tools/release-firmware.sh.
set -euo pipefail

repo="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
sketch="$repo/src/departure-board"
# shellcheck source=firmware-board.sh
. "$repo/tools/firmware-board.sh"
defines=() port="" wait_s=600 upload=1 board=""
while [ $# -gt 0 ]; do
  case "$1" in
    --define) defines+=("-D$2"); shift ;;
    --port) port="$2"; shift ;;
    --wait) wait_s="$2"; shift ;;
    --no-upload) upload=0 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    -*) echo "unknown option $1" >&2; exit 2 ;;
    *) board="$1" ;;
  esac
  shift
done
if [ -z "$board" ]; then
  echo "Give the board's serial, e.g. tools/flash-firmware.sh 002" >&2
  exit 2
fi
firmware_board "$board"

# A build with extra flags isn't the released version, so it gets a bench version
stamp=()
if [ ${#defines[@]} -gt 0 ]; then stamp=(--stamp); fi
ver="$("$repo/tools/update-git-version.sh" "${stamp[@]}")"
build="$sketch/build/$board_serial"
mkdir -p "$build"
rm -f "$build/departure-board.ino.bin"  # so a failed build can't leave the last image to be flashed
echo "Building $ver for $board_device (profile $board_profile${defines[*]:+, ${defines[*]}})"
arduino-cli compile --profile "$board_profile" \
  --build-property "compiler.cpp.extra_flags=$board_flags${defines[*]:+ ${defines[*]}}" \
  --output-dir "$build" "$sketch" | sed -nE '/Sketch uses|Global variables/p'
[ -f "$build/departure-board.ino.bin" ] || { echo "No image in $build" >&2; exit 1; }
[ "$upload" = 1 ] || exit 0

# Wait for the board's port: it's only there while the board is awake, and the Arduino IDE's serial monitor can
# hold it (close the monitor rather than kill it). A port doesn't say which board it is, so never pick one of several,
# even if the others are held open.
deadline=$((SECONDS + wait_s))
found=""
echo "Waiting up to ${wait_s}s for ${port:-a /dev/ttyACM* port} (wake the board, or press RST)"
while [ $SECONDS -lt $deadline ]; do
  if [ -n "$port" ]; then ports=("$port"); else ports=(/dev/ttyACM*); fi
  if [ ${#ports[@]} -gt 1 ]; then
    echo "More than one port; pick $board_device's with --port:" >&2
    for p in "${ports[@]}"; do
      echo "  $p  $(cat "/sys/class/tty/${p##*/}/device/../product" 2>/dev/null || true)" >&2
    done
    exit 1
  fi
  if [ -e "${ports[0]}" ] && ! fuser -s "${ports[0]}" 2>/dev/null; then
    found="${ports[0]}"
    break
  fi
  sleep 0.2
done
[ -n "$found" ] || { echo "No free port within ${wait_s}s" >&2; exit 1; }

echo "Uploading to $found"
arduino-cli upload --profile "$board_profile" -p "$found" --input-dir "$build" "$sketch"
echo "Flashed $board_device with $ver. With a battery attached, press RST if the new sketch doesn't start."
