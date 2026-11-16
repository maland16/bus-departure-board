# Over-the-air updates (groundwork)

Not implemented yet. What exists is the control path, so the server can ask and the board can report:

- **Server:** `[boards.devices."<device>"] fw = "<git hash>"` and `firmware_url` in `config.toml`. When `fw` is set and
  the board reports a different `fw` in its sync, the response carries `ctl.ota = {"ver": ..., "url": ...}`;
  otherwise `ctl.ota` is `null`.
- **Board:** `ota-driver.cpp` keeps the request in RTC memory (`otaNoteRequest()`), clears it when the server stops
  asking, reports `ota_state = 1` (requested) in every wake record and echoes the pending version (`ota`) in the sync
  request. `otaRun()` only logs that the update isn't implemented.

## Intended flow

The LTE link is too slow and metered for a 0.5 MB image, so the update itself goes over WiFi:

1. The server marks the wanted version (and serves the image, e.g. `GET /v1/firmware/<hash>.bin` from `data/firmware/`).
2. The board sees `ctl.ota` in a sync, records it, and on the next wake-up (outside a sync, with a healthy battery) brings
   up WiFi with `WIFI_CREDENTIALS` from `credentials.h`: a known network at the stop, or a phone hotspot brought to it.
3. It downloads the image with `HTTPClient` + `Update.h` into the other OTA slot (the `tinyuf2` partition scheme has
   `ota_0`/`ota_1` of 2 MB each; the image is ~0.5 MB), sets `ota_state = 2` while downloading, then reboots.
4. The build has `CONFIG_APP_ROLLBACK_ENABLE`: the new image must call `esp_ota_mark_app_valid_cancel_rollback()` after
   its first successful sync (`ota_state = 3`), or the bootloader rolls back to the previous image (`ota_state = 4`).
5. The next sync reports the new `fw`, the server's `ctl.ota` goes back to `null`, and the board clears the request.

No WiFi failure may delay the display: the attempt gets its own time budget and gives up until the next day.
