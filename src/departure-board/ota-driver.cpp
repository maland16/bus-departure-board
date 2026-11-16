#include "ota-driver.h"

#include <esp_attr.h>

typedef struct {
  char version[24];
  char url[128];
  uint8_t state;
} OtaRequest;

RTC_DATA_ATTR static OtaRequest otaRequest = {};

void otaNoteRequest(const char *version, const char *url) {
  if (version == NULL || version[0] == '\0') return;
  if (otaRequest.state == OTA_STATE_REQUESTED && strcmp(otaRequest.version, version) == 0) {
    return; // already pending
  }
  strlcpy(otaRequest.version, version, sizeof(otaRequest.version));
  strlcpy(otaRequest.url, url ? url : "", sizeof(otaRequest.url));
  otaRequest.state = OTA_STATE_REQUESTED;
  Serial.printf("OTA: server wants firmware %s from %s\n", otaRequest.version, otaRequest.url);
}

void otaClearRequest(void) {
  if (otaRequest.state != OTA_STATE_NONE) {
    Serial.println("OTA: request cleared");
  }
  memset(&otaRequest, 0, sizeof(otaRequest));
}

bool otaPending(void) {
  return otaRequest.state == OTA_STATE_REQUESTED;
}

OtaState otaState(void) {
  return (OtaState)otaRequest.state;
}

const char *otaRequestedVersion(void) {
  return otaRequest.version;
}

void otaRun(void) {
  if (!otaPending()) return;
  // Intended flow (docs/ota.md): bring up WiFi with WIFI_CREDENTIALS from
  // credentials.h, download the image into the other OTA slot with Update.h,
  // reboot, confirm after a good sync. None of that exists yet.
  Serial.printf("OTA: %s requested, but updating over WiFi isn't implemented yet\n", otaRequest.version);
}
