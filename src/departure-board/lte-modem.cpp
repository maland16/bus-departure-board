#include "lte-modem.h"

#define TINY_GSM_MODEM_SIM7080
#define TINY_GSM_RX_BUFFER (2048)
#include <TinyGsmClient.h>
#include <driver/gpio.h>
#include <esp_task_wdt.h>

#include "credentials.h"
#include "rtc-driver.h"

#ifdef LTE_AT_DEBUG
#include <StreamDebugger.h>
static StreamDebugger lteDebugger(LTE_SERIAL, Serial);
static TinyGsmSim7080 modem(lteDebugger);
#else
static TinyGsmSim7080 modem(LTE_SERIAL);
#endif
static TinyGsmSim7080::GsmClientSim7080 gsmClient(modem, 0);

// PWRKEY pulse lengths (SIM7080G hardware design guide: >= 1 s to power on,
// >= 1.2 s to power off). A short pulse wakes it from PSM without being long
// enough to power a running modem off; tune LTE_PSM_WAKE_PULSE_MS on the bench.
#define LTE_PSM_WAKE_PULSE_MS (300)
#define LTE_POWER_ON_PULSE_MS (1500)
#define LTE_AT_POLL_MS (3000)        // how long we poll AT after a PSM wake-up pulse
#define LTE_BOOT_WAIT_MS (15000)     // how long we poll AT after a power-on pulse
#define LTE_REGISTER_TIMEOUT_MS (60000)
#define LTE_FIRST_REGISTER_TIMEOUT_MS (180000) // the first attach on a new SIM/site can scan every band
#define LTE_PDP_TIMEOUT_MS (30000)
#define LTE_POWER_OFF_WAIT_MS (3000)

// 3GPP timer encodings for AT+CPSMS (bits 8-6 unit, 5-1 value):
// T3412 (periodic TAU) "00100001" = 1 x 1 h; T3324 (active time) "00000001" = 1 x 2 s
#define LTE_T3412 "00100001"
#define LTE_T3324 "00000001"

// Survive deep sleep: how the modem was left, and whether its NVRAM config has
// been written since the last cold boot
RTC_DATA_ATTR static LteMode lteMode = LTE_MODE_PSM;
RTC_DATA_ATTR static bool lteEverAttached = false;
RTC_DATA_ATTR static uint8_t forcedResets = 0;

static bool uartStarted = false;

// ---------------------------------------------------------------------------
// AT helpers
// ---------------------------------------------------------------------------

// Send a command, wait for a `prefix` reply and copy the rest of that line into
// `out`. Also eats the trailing OK.
static bool atQuery(const char *cmd, const char *prefix, char *out, size_t outLen, uint32_t timeoutMs = 2000) {
  modem.sendAT(cmd);
  if (modem.waitResponse(timeoutMs, prefix) != 1) {
    if (out) out[0] = '\0';
    return false;
  }
  String line = modem.stream.readStringUntil('\n');
  line.trim();
  if (out) strlcpy(out, line.c_str(), outLen);
  modem.waitResponse(1000);
  return true;
}

static bool atOk(const char *cmd, uint32_t timeoutMs = 2000) {
  modem.sendAT(cmd);
  return modem.waitResponse(timeoutMs) == 1;
}

// Split a comma separated reply in place (quotes stripped); returns field count
static int splitFields(char *line, char *fields[], int maxFields) {
  int n = 0;
  char *p = line;
  while (n < maxFields) {
    fields[n++] = p;
    char *comma = strchr(p, ',');
    if (comma == NULL) break;
    *comma = '\0';
    p = comma + 1;
  }
  for (int i = 0; i < n; i++) {
    char *f = fields[i];
    size_t len = strlen(f);
    if (len >= 2 && f[0] == '"' && f[len - 1] == '"') {
      f[len - 1] = '\0';
      fields[i] = f + 1;
    }
  }
  return n;
}

static void pulsePwrkey(uint32_t ms) {
  digitalWrite(LTE_PWRKEY_PIN, HIGH);
  delay(ms);
  digitalWrite(LTE_PWRKEY_PIN, LOW);
}

static bool pollAt(uint32_t forMs) {
  const uint32_t start = millis();
  while (millis() - start < forMs) {
    if (modem.testAT(300)) return true;
    esp_task_wdt_reset();
  }
  return false;
}

static void startUart(void) {
  if (uartStarted) return;
  pinMode(LTE_PWRKEY_PIN, OUTPUT);
  digitalWrite(LTE_PWRKEY_PIN, LOW);
  gpio_hold_dis((gpio_num_t)LTE_PWRKEY_PIN);
#if LTE_STATUS_PIN >= 0
  pinMode(LTE_STATUS_PIN, INPUT);
#endif
  LTE_SERIAL.begin(LTE_BAUD, SERIAL_8N1, LTE_RX_PIN, LTE_TX_PIN);
  LTE_SERIAL.setTimeout(1000);
  uartStarted = true;
}

// ---------------------------------------------------------------------------
// Power
// ---------------------------------------------------------------------------

bool lteWake(LteStats &stats) {
  startUart();
  const uint32_t start = millis();
  stats.coldBoot = false;

  // Already awake? (power-cycle mode that didn't actually power down, or a
  // network that kept it out of PSM)
  if (pollAt(600)) {
    atOk("E0");
    stats.wakeMs = millis() - start;
    Serial.printf("LTE: modem was awake (%u ms)\n", stats.wakeMs);
    return true;
  }

  if (lteMode == LTE_MODE_PSM && lteEverAttached) {
    pulsePwrkey(LTE_PSM_WAKE_PULSE_MS);
    if (pollAt(LTE_AT_POLL_MS)) {
      atOk("E0");
      stats.wakeMs = millis() - start;
      Serial.printf("LTE: woke from PSM (%u ms)\n", stats.wakeMs);
      return true;
    }
    Serial.println("LTE: no answer after the PSM wake-up pulse, powering on");
  }

  pulsePwrkey(LTE_POWER_ON_PULSE_MS);
  stats.coldBoot = true;
  if (!pollAt(LTE_BOOT_WAIT_MS)) {
    // Maybe it was on after all and the long pulse turned it off: one more try
    delay(1000);
    pulsePwrkey(LTE_POWER_ON_PULSE_MS);
    if (!pollAt(LTE_BOOT_WAIT_MS)) {
      stats.wakeMs = millis() - start;
      Serial.println("LTE: modem not responding");
      return false;
    }
  }
  atOk("E0");
  atOk("+CMEE=2");
  stats.wakeMs = millis() - start;
  Serial.printf("LTE: powered on (%u ms)\n", stats.wakeMs);
  return true;
}

// Written after every cold boot: cheap, and it makes a swapped module behave
static void configureModem(void) {
  atOk("+CMEE=2");
  atOk("+CNMP=38");                                 // LTE only
  atOk("+CMNB=1");                                  // Cat-M, not NB-IoT
  atOk("+CBANDCFG=\"CAT-M\",2,4,12,13,66,71");      // US bands Hologram roams on
  atOk("+CGDCONT=1,\"IP\",\"" LTE_APN "\"");
  atOk("+CNCFG=0,1,\"" LTE_APN "\"");               // the app-layer PDP uses index 0
  atOk("+CEREG=4");                                 // registration URCs incl. PSM timers
  atOk("+CEDRXS=0");                                // no eDRX, PSM only
  atOk("+CPSMS=1,,,\"" LTE_T3412 "\",\"" LTE_T3324 "\"");
  atOk("+CSCLK=0");                                 // no UART sleep (there's no DTR)
  atOk("+CFUN=1", 10000);
}

// +CEREG: 4,<stat>,<tac>,<ci>,<AcT>,,,<Active-Time>,<Periodic-TAU>  (PSM granted when Active-Time is given)
// +CEREG: 4,<stat>                                                   (not registered)
static int readRegistration(bool *psmGranted, char *tac, size_t tacLen, char *ci, size_t ciLen) {
  char line[96];
  if (!atQuery("+CEREG?", "+CEREG:", line, sizeof(line))) return -1;
  char *f[10];
  const int n = splitFields(line, f, 10);
  if (n < 2) return -1;
  const int stat = atoi(f[1]);
  if (n >= 4) {
    if (tac) strlcpy(tac, f[2], tacLen);
    if (ci) strlcpy(ci, f[3], ciLen);
  }
  if (psmGranted) {
    // Active-Time "111xxxxx" means the timer is deactivated
    *psmGranted = n >= 8 && strlen(f[7]) == 8 && strncmp(f[7], "111", 3) != 0;
  }
  return stat;
}

SyncResult lteAttach(LteStats &stats) {
  uint32_t start = millis();
  if (stats.coldBoot) {
    configureModem();
  }

  const uint32_t timeoutMs = lteEverAttached ? LTE_REGISTER_TIMEOUT_MS : LTE_FIRST_REGISTER_TIMEOUT_MS;
  int stat = -1;
  bool psm = false;
  while (millis() - start < timeoutMs) {
    stat = readRegistration(&psm, stats.tac, sizeof(stats.tac), stats.cellId, sizeof(stats.cellId));
    if (stat == 1 || stat == 5) break;
    esp_task_wdt_reset();
    delay(1000);
  }
  stats.registerMs = millis() - start;
  if (stat != 1 && stat != 5) {
    Serial.printf("LTE: not registered after %u ms (CEREG stat %d)\n", stats.registerMs, stat);
    return SYNC_NO_NETWORK;
  }
  stats.psm = psm;
  Serial.printf("LTE: registered (%s) in %u ms, PSM %s\n", stat == 5 ? "roaming" : "home", stats.registerMs,
                psm ? "granted" : "not granted");

  // Which mode we'll leave the modem in afterwards
  const LteMode wanted = psm ? LTE_MODE_PSM : LTE_MODE_POWER_CYCLE;
  if (wanted != lteMode) {
    Serial.printf("LTE: switching to %s mode\n", wanted == LTE_MODE_PSM ? "PSM" : "power-cycle");
    lteMode = wanted;
  }
  lteEverAttached = true;

  // Data connection. After a PSM wake-up it's usually still up.
  start = millis();
  char line[64];
  bool active = atQuery("+CNACT?", "+CNACT:", line, sizeof(line)) && strncmp(line, "0,1", 3) == 0;
  if (!active) {
    modem.sendAT("+CNACT=0,1");
    const int8_t r = modem.waitResponse(LTE_PDP_TIMEOUT_MS, GF(AT_NL "+APP PDP: 0,ACTIVE"), GF(AT_NL "+APP PDP: 0,DEACTIVE"));
    modem.waitResponse(500);
    active = (r == 1);
    if (!active) {
      // The URC can be missed if it raced the OK; ask again
      active = atQuery("+CNACT?", "+CNACT:", line, sizeof(line)) && strncmp(line, "0,1", 3) == 0;
    }
  }
  stats.pdpMs = millis() - start;
  if (!active) {
    Serial.printf("LTE: no data connection after %u ms\n", stats.pdpMs);
    return SYNC_NO_PDP;
  }
  Serial.printf("LTE: data connection up (%u ms): %s\n", stats.pdpMs, line);
  return SYNC_OK;
}

// ---------------------------------------------------------------------------
// Diagnostics
// ---------------------------------------------------------------------------

// SIM70xx report RSRP/RSRQ/RSSI x10 in +CPSI? (-850 = -85.0 dBm); some firmware
// report plain dB(m). `plainMax` is the largest magnitude a plain value can have.
static int16_t tenths(const char *s, long plainMax) {
  const long v = atol(s);
  return (int16_t)((v > plainMax || v < -plainMax) ? v / 10 : v);
}

void lteReadDiagnostics(LteStats &stats) {
  char line[160];
  char *f[16];

  stats.rssi = 0;
  stats.ber = 99;
  if (atQuery("+CSQ", "+CSQ:", line, sizeof(line))) {
    const int n = splitFields(line, f, 16);
    const int csq = atoi(f[0]);
    if (csq >= 0 && csq <= 31) stats.rssi = (int8_t)(-113 + 2 * csq);
    if (n >= 2) stats.ber = (uint8_t)atoi(f[1]);
  }

  // +CPSI: LTE CAT-M1,Online,310-410,0x1234,12345678,123,EUTRAN-BAND12,5110,3,3,-94,-850,-545,15
  //        mode,status,MCC-MNC,TAC,SCellID,PCellID,band,earfcn,dlbw,ulbw,RSRQ,RSRP,RSSI,RSSNR
  if (atQuery("+CPSI?", "+CPSI:", line, sizeof(line))) {
    const int n = splitFields(line, f, 16);
    if (n >= 14 && strncmp(f[0], "LTE", 3) == 0) {
      char op[8] = "";
      const char *src = f[2];
      size_t o = 0;
      for (; *src && o < sizeof(op) - 1; src++) {
        if (*src != '-') op[o++] = *src;
      }
      op[o] = '\0';
      strlcpy(stats.mccMnc, op, sizeof(stats.mccMnc));
      const char *band = strstr(f[6], "BAND");
      stats.band = band ? (uint8_t)atoi(band + 4) : 0;
      stats.rsrq = tenths(f[10], 20);   // RSRQ is -3..-20 dB
      stats.rsrp = tenths(f[11], 140);  // RSRP is -44..-140 dBm
      if (stats.rssi == 0) stats.rssi = (int8_t)max<int16_t>(-128, tenths(f[12], 140));
      stats.sinr = (int16_t)atol(f[13]); // RSSNR, dB
      if (stats.cellId[0] == '\0') strlcpy(stats.cellId, f[4], sizeof(stats.cellId));
      if (stats.tac[0] == '\0') strlcpy(stats.tac, f[3], sizeof(stats.tac));
    } else {
      Serial.printf("LTE: CPSI %s\n", line);
    }
  }

  // +CBC: 0,85,3879  (charging state, percent, mV)
  if (atQuery("+CBC", "+CBC:", line, sizeof(line))) {
    const int n = splitFields(line, f, 16);
    stats.modemMv = (uint16_t)atoi(f[n - 1]);
  }

  Serial.printf("LTE: %s band %u cell %s, RSSI %d dBm, RSRP %d dBm, RSRQ %d dB, SINR %d dB, modem %u mV\n",
                stats.mccMnc, stats.band, stats.cellId, stats.rssi, stats.rsrp, stats.rsrq, stats.sinr, stats.modemMv);
}

uint32_t lteNetworkEpoch(void) {
  // +CCLK: "26/11/16,19:30:00-20"  (local time, zone in quarter hours)
  char line[40];
  if (!atQuery("+CCLK?", "+CCLK:", line, sizeof(line))) return 0;
  int yy, mo, dd, hh, mi, ss, tz = 0;
  if (sscanf(line, "\"%d/%d/%d,%d:%d:%d%d", &yy, &mo, &dd, &hh, &mi, &ss, &tz) < 6) return 0;
  if (yy < 24) return 0; // not set (SIMCom's reset value is 80/01/01)
  const uint32_t local = epochFromCivilUtc(2000 + yy, mo, dd, hh, mi, ss);
  return local - (int32_t)tz * 900;
}

void lteReadIdentity(char *fw, size_t fwLen, char *imei, size_t imeiLen, char *iccid, size_t iccidLen) {
  fw[0] = imei[0] = iccid[0] = '\0';
  // These three answer with a bare line, not a prefixed one
  modem.sendAT("+CGMR");
  if (modem.waitResponse(1000, "Revision:") == 1) {
    String s = modem.stream.readStringUntil('\n');
    s.trim();
    strlcpy(fw, s.c_str(), fwLen);
    modem.waitResponse(500);
  }
  String s = modem.getIMEI();
  strlcpy(imei, s.c_str(), imeiLen);
  s = modem.getSimCCID();
  strlcpy(iccid, s.c_str(), iccidLen);
}

Client &lteClient(void) {
  return gsmClient;
}

bool lteConnect(const char *host, uint16_t port, int timeoutS) {
  return gsmClient.connect(host, port, timeoutS) == 1;
}

// ---------------------------------------------------------------------------
// Sleep
// ---------------------------------------------------------------------------

void lteSleep(bool powerOff) {
  if (!uartStarted) return;
  gsmClient.stop();
  if (powerOff || lteMode == LTE_MODE_POWER_CYCLE) {
    atOk("+CNACT=0,0", 5000);
    modem.sendAT("+CPOWD=1");
    modem.waitResponse(LTE_POWER_OFF_WAIT_MS, GF("NORMAL POWER DOWN"));
    Serial.println("LTE: modem powered off");
  } else {
    // Nothing to do: with T3324 at 2 s the modem drops into PSM once the
    // network releases the connection
    Serial.println("LTE: leaving the modem attached (PSM)");
  }
}

void lteHoldPinsForSleep(void) {
  if (uartStarted) {
    LTE_SERIAL.flush();
    LTE_SERIAL.end();
  }
  pinMode(LTE_PWRKEY_PIN, OUTPUT);
  digitalWrite(LTE_PWRKEY_PIN, LOW);
  gpio_hold_en((gpio_num_t)LTE_PWRKEY_PIN);
  gpio_deep_sleep_hold_en();
}

LteMode lteGetMode(void) {
  return lteMode;
}

uint8_t lteForcedResets(void) {
  return forcedResets;
}

void lteForceReset(void) {
  if (forcedResets < UINT8_MAX) forcedResets++;
  lteMode = LTE_MODE_POWER_CYCLE; // next lteWake() will do a full power-on
  lteSleep(true);
}
