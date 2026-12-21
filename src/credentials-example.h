#ifndef _CREDENTIALS_H_
#define _CREDENTIALS_H_

// What every board shares. Copy to src/departure-board/credentials.h (not in
// git). What differs per board (serial, token, hardware) is in
// board-id-<serial>.h instead (src/board-id-example.h).

// The board server (server/ in this repo), reached over LTE with plain HTTP.
#define BOARD_SERVER_HOST "board.example.com"
#define BOARD_SERVER_PORT (80)

// Cellular APN for the SIM (Hologram: "hologram")
#define LTE_APN "hologram"

// Departures and telemetry go over LTE only. WiFi is used for one thing: a
// firmware update over a local network (a known network at the stop or a phone
// hotspot), started when the server's sync response asks for one (ctl.ota, see
// docs/ota.md). The strongest of these in range is used. Comments inside the
// list must be /* */ before the backslash: a // comment ends the macro.
#define WIFI_CREDENTIALS(X) \
  X("your_ssid_here", "your_password_here") \
  X("your_secondary_ssid_here", "your_secondary_password_here")

#endif // _CREDENTIALS_H_
