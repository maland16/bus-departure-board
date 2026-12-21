#ifndef BOARD_ID_H
#define BOARD_ID_H

// Which board this image is for. Each image is built for one board: its serial
// picks board-id-<serial>.h (not in git: the board's token and hardware, from
// src/board-id-example.h). tools/flash-firmware.sh and tools/release-firmware.sh
// take the serial, pass -DBOARD_ID=<serial>, and build with the profile that
// file names, so the serial never has to be edited into a file to switch boards.
#ifndef BOARD_ID
#error "No board picked: build with tools/flash-firmware.sh <serial> (or add -DBOARD_ID=002 to compiler.cpp.extra_flags)"
#else

#define BOARD_ID_STR_(x) #x
#define BOARD_ID_STR(x) BOARD_ID_STR_(x)

#define BOARD_SERIAL BOARD_ID_STR(BOARD_ID)  // "002"

#if !__has_include(BOARD_ID_STR(board-id-BOARD_ID.h))
#error "No board-id-<serial>.h for this BOARD_ID: copy src/board-id-example.h to src/departure-board/board-id-<serial>.h"
#endif
#include BOARD_ID_STR(board-id-BOARD_ID.h)

#ifndef BOARD_TOKEN
#error "board-id-<serial>.h must define BOARD_TOKEN"
#endif

#define BOARD_DEVICE "departure-board-" BOARD_SERIAL
// The token must match [boards.devices."departure-board-<serial>"] token in the server's config.toml
#define BOARD_SERVER_PATH "/v1/boards/" BOARD_DEVICE "/sync"

#endif // BOARD_ID
#endif // BOARD_ID_H
