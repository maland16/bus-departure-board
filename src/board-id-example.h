// One board's identity. Copy to src/departure-board/board-id-<serial>.h (e.g.
// board-id-002.h; not in git) for each board, and build with
// tools/flash-firmware.sh <serial> or tools/release-firmware.sh <serial>.
// The serial comes from the file name (board-id.h); the server knows the board
// as departure-board-<serial>, and its stop is set there, not here.

// The board's hardware, as a sketch.yaml profile: feather_esp32s3 or
// powerfeather_v2. The build scripts read this line; the firmware doesn't.
#define BOARD_PROFILE feather_esp32s3

// Must match [boards.devices."departure-board-<serial>"] token in the server's config.toml
#define BOARD_TOKEN "your_board_token_here"
