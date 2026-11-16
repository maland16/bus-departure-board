#ifndef _CREDENTIALS_H_
#define _CREDENTIALS_H_

#define SERIAL_NUMBER "001"
#define CONFIGURED_STOP_ID "1117"
inline constexpr char BOARD_DEVICE[] = "departure-board-" SERIAL_NUMBER;

// The board server (server/ in this repo), reached over LTE with plain HTTP.
// The token must match [boards.devices."departure-board-001"] in its config.toml.
#define BOARD_SERVER_HOST "board.example.com"
#define BOARD_SERVER_PORT (80)
#define BOARD_SERVER_PATH "/v1/boards/" "departure-board-" SERIAL_NUMBER "/sync"
#define BOARD_TOKEN "your_board_token_here"

// Cellular APN for the SIM (Hologram: "hologram")
#define LTE_APN "hologram"

// WiFi is no longer used for departures or telemetry. These are kept for the
// planned over-the-air updates, which will run over WiFi (see docs/ota.md).
#define WIFI_CREDENTIALS(X) \
  X("your_ssid_here", "your_password_here") \
  X("your_secondary_ssid_here", "your_secondary_password_here")

#endif // _CREDENTIALS_H_
