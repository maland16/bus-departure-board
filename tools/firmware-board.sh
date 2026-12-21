# Sourced by tools/flash-firmware.sh and tools/release-firmware.sh: which board a build is for.
#   firmware_board <serial>   sets board_serial, board_device, board_profile, board_flags
# The board's identity is src/departure-board/board-id-<serial>.h (src/board-id-example.h); its BOARD_PROFILE
# line names the sketch.yaml profile, so a board is always built for its own hardware.

firmware_board() {
  local serial="$1" file
  if ! [[ "$serial" =~ ^[0-9]{3}$ ]]; then
    echo "The board is its 3-digit serial, e.g. 002 (got '$serial')" >&2
    return 2
  fi
  file="$sketch/board-id-$serial.h"
  if [ ! -f "$file" ]; then
    echo "No $file: copy src/board-id-example.h there and fill it in" >&2
    return 1
  fi
  board_profile="$(sed -n 's/^#define BOARD_PROFILE *\([A-Za-z0-9_]*\).*/\1/p' "$file")"
  if [ -z "$board_profile" ]; then
    echo "No BOARD_PROFILE in $file" >&2
    return 1
  fi
  if ! grep -q "^  $board_profile:" "$sketch/sketch.yaml"; then
    echo "$file names profile $board_profile, which isn't in sketch.yaml" >&2
    return 1
  fi
  if grep -q '^#define BOARD_TOKEN *"your_board_token_here"' "$file"; then
    echo "$file still has the example token: set BOARD_TOKEN to departure-board-$serial's in the server config" >&2
    return 1
  fi
  board_serial="$serial"
  board_device="departure-board-$serial"
  board_flags="-DBOARD_ID=$serial"
}
