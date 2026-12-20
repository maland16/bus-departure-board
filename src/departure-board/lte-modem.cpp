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
// >= 1.2 s to power off). The PSM wake-up pulse has to stay short of powering a
// running modem off. On the bench (2026-11-29) 300 ms didn't wake it from PSM and
// 1 s did; in the field the whole PSM wake-up is ~3.7-4 s.
#define LTE_PSM_WAKE_PULSE_MS (1000)
#define LTE_POWER_ON_PULSE_MS (1500)
// How long we poll AT after the PSM wake-up pulse before trying the long one.
// It usually answers 2.1-2.4 s after the pulse, but some wake-ups take longer than
// 3 s (the old value), and the 1.5 s pulse then reaches a modem that is already
// on: a pulse over 1.2 s powers it off. Every one of those syncs failed (12-02/03
// telemetry: 9 of 9, as no data connection, a dead HTTP exchange, or a 60 s
// registration timeout), and the next sync had to register from scratch.
#define LTE_AT_POLL_MS (8000)
#define LTE_BOOT_WAIT_MS (15000)     // how long we poll AT after a power-on pulse
#define LTE_REGISTER_TIMEOUT_MS (60000)
#define LTE_FIRST_REGISTER_TIMEOUT_MS (180000) // the first attach on a new SIM/site can scan every band
#define LTE_PDP_TIMEOUT_MS (30000)
#define LTE_POWER_OFF_WAIT_MS (3000)
// Hard reset: PWRKEY held low past the modem's internal reset timer. SIMCom's
// SIM7080G Hardware Design V1.04, 3.2.1: "The PWRKEY pin has its own reset
// function ... default is 12.6 seconds" (V1.03 said 15 s, hence 16). The module
// has no RESET pin, and nothing here can cut its power, so this is the only way
// back for a modem that stops working for good: 2026-12-17 board 001 synced
// nothing for 3.5 h, through a forced AT+CPOWD/cold boot, until its power was
// cycled by hand. What a hold this long does to a working modem isn't in the
// datasheet; bench results are in docs/lte.md "Hard reset".
#define LTE_HARD_RESET_HOLD_MS (16000)
// A modem counts as booted once it has answered AT this long without a break,
// after a hard reset or a power-on pulse: a first answer comes mid-boot (see settle())
#define LTE_SETTLE_MS (5000)
#define LTE_OFF_ON_GAP_MS (2000)     // Toff-on: the least time from power-off to power-on
// How long to wait for the SIM's status after a power-on: the modem answers
// "SIM busy" (or nothing) until it has read the card, ~1 s after AT+CFUN=1
#define LTE_SIM_WAIT_MS (6000)

// 3GPP timer encodings for AT+CPSMS (bits 8-6 unit, 5-1 value):
// T3412 (periodic TAU) "00100100" = 4 x 1 h; T3324 (active time) "00000001" = 1 x 2 s.
// The same request in seconds, to tell a modem still holding an older request
// (its NVRAM keeps it across power cycles).
// 4 h: AT&T (310410) grants an extended T3412 to roamers (Hologram) only from 4 h
// up, and an active time only from 16 s (GSMA "LTE-M Roaming settings", April
// 2022). Asked 1 h / 2 s, it gave board 002 an active time of 16 s and no
// extended T3412 (+CPSMRDP: 1,2,3600,16,0,3600). Verizon granted 1 h / 2 s as asked.
#define LTE_T3412 "00100100"
#define LTE_T3324 "00000001"
#define LTE_T3412_S (4L * 3600)
#define LTE_T3324_S (2L)

// Survive deep sleep: how the modem was left, and whether its NVRAM config has
// been written since the last cold boot
RTC_DATA_ATTR static LteMode lteMode = LTE_MODE_PSM;
RTC_DATA_ATTR static bool lteEverAttached = false;
RTC_DATA_ATTR static uint8_t forcedResets = 0;
RTC_DATA_ATTR static uint8_t hardResets = 0;
RTC_DATA_ATTR static bool hardResetDue = false; // do one at the start of the next lteWake()
// The modem confirmed AT+CPOWD ("NORMAL POWER DOWN": night, a failed attach,
// power-cycle mode, a forced reset), so the next lteWake() powers it on with the
// long pulse and waits for it to settle. Before 12-20 the PSM wake-up pulse went
// first, powered it on (1 s is enough), and the boot was taken for a PSM wake:
// no settle. Board 001 got away with it every morning because its modem
// registered from its saved settings.
RTC_DATA_ATTR static bool modemOff = false;
// The long first-attach timeout has been used since power-on. It's for a new
// SIM's first band scan; once it has run out, the next tries wait the normal
// LTE_REGISTER_TIMEOUT_MS (a board without a usable SIM spent 3.5 min awake on
// every try, bench 2026-12-08).
RTC_DATA_ATTR static bool longAttachTried = false;

static bool uartStarted = false;
// What this wake-up's session got as far as, so lteSleep() only undoes what was
// done: a modem that never answered gets no AT commands (each would wait out its
// timeout), and no data connection means nothing to deactivate
static bool modemAnswered = false;
static bool pdpUp = false;
static bool tcpOpened = false;

// For the PSM watch (LTE_PSM_DEBUG): how this wake-up found the modem
static const char *wakePath = "";
static uint32_t wakePathMs = 0;
static bool psmWatchArmed = false;

// ---------------------------------------------------------------------------
// AT helpers
// ---------------------------------------------------------------------------

// With AT+CMEE=2 a failed command ends in "+CME ERROR: <reason>" rather than
// "ERROR". TinyGSM's waitResponse() only recognises that in its debug builds, so
// without this a failing command waited out its whole timeout (bench: 5 s for
// AT+CNACT=0,0). Matched as the third response; the reason is left on the line.
#define LTE_CME_ERROR GF("+CME ERROR:")

// Send a command, wait for a `prefix` reply and copy the rest of that line into
// `out`. Also eats the trailing OK. On an error reply `out` gets the reason
// (e.g. "SIM not inserted") and it returns false.
static bool atQuery(const char *cmd, const char *prefix, char *out, size_t outLen, uint32_t timeoutMs = 2000) {
  modem.sendAT(cmd);
  const int8_t r = modem.waitResponse(timeoutMs, prefix, GFP(GSM_ERROR), LTE_CME_ERROR);
  if (r != 1) {
    if (out) out[0] = '\0';
    if (r == 3) {
      String reason = modem.stream.readStringUntil('\n');
      reason.trim();
      if (out) strlcpy(out, reason.c_str(), outLen);
    }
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
  const int8_t r = modem.waitResponse(timeoutMs, GFP(GSM_OK), GFP(GSM_ERROR), LTE_CME_ERROR);
  if (r == 3) modem.stream.readStringUntil('\n');
  return r == 1;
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

// Whether +CEREG? says registered (home or roaming). No answer counts as not.
static bool registeredNow(uint32_t timeoutMs = 2000) {
  char line[48];
  if (!atQuery("+CEREG?", "+CEREG:", line, sizeof(line), timeoutMs)) return false;
  char *f[4];
  const int n = splitFields(line, f, 4);
  const int stat = n >= 2 ? atoi(f[1]) : -1;
  return stat == 1 || stat == 5;
}

// How often settle() asks a modem that answers whether it has registered
#define LTE_SETTLE_CEREG_EVERY_MS (500)

enum SettleResult { SETTLED, UNSETTLED, SILENT };

// Wait for the modem to finish booting: answering AT without a break for
// LTE_SETTLE_MS. A first answer isn't enough. Bench (board 002, 2026-12-17):
// going on at the first answer after a hard reset from off, the modem was still
// booting, got the cold-boot configuration, and stopped answering for the rest of
// the sync (2 of 3 tries); settled first, it was registered every time. Field
// (board 002, 12-18, power-cycle mode, configuring at the first answer after the
// power-on pulse): 24 of 24 syncs whose modem answered one poll early (lte_wake_ms
// 3608) failed, as a false "no SIM" or a 60 s registration timeout, and 21 of 131
// of the rest. A boot also drops single answers (~3.5 s and ~6.7 s in, likely its
// URCs landing on the reply): the settle starts over then.
// A modem that says it's registered has finished booting, so the settle ends
// there without waiting out LTE_SETTLE_MS. Board 002 (12-18 to 12-20, power-cycle
// mode) was registered at the end of 262 of 265 settles, where the full 5 s was
// a quarter of its ~20 s modem session.
// SILENT: no answer for LTE_BOOT_WAIT_MS since the last one (or since the call),
// so the modem is off. UNSETTLED: it answered on and off until
// LTE_BOOT_WAIT_MS + LTE_SETTLE_MS ran out.
static SettleResult settle(const char *since, bool answering) {
  const uint32_t from = millis();
  uint32_t answeringSince = 0;
  uint32_t lastAnswer = from;
  uint32_t lastCereg = 0;
  while (millis() - from < LTE_BOOT_WAIT_MS + LTE_SETTLE_MS) {
    esp_task_wdt_reset();
    const bool now = modem.testAT(300);
    if (now != answering) {
      answering = now;
      Serial.printf("LTE:   %lu ms after %s: %s\n", (unsigned long)(millis() - from), since,
                    now ? "answers AT" : "stopped answering");
    }
    if (!now) {
      answeringSince = 0;
      // Silent for a boot's wait: it's off. (Not just silent at the 15 s mark: a
      // boot drops single answers, and a power-on pulse that followed would
      // switch a modem that's up off again.)
      if (millis() - lastAnswer >= LTE_BOOT_WAIT_MS) {
        Serial.printf("LTE:   silent %lu ms after %s\n", (unsigned long)(millis() - from), since);
        return SILENT;
      }
      continue;
    }
    lastAnswer = millis();
    if (answeringSince == 0) answeringSince = millis();
    if (lastCereg == 0 || millis() - lastCereg >= LTE_SETTLE_CEREG_EVERY_MS) {
      lastCereg = millis();
      if (registeredNow(500)) {
        Serial.printf("LTE:   registered %lu ms after %s (answering for %lu ms)\n",
                      (unsigned long)(millis() - from), since, (unsigned long)(millis() - answeringSince));
        return SETTLED;
      }
    }
    if (millis() - answeringSince >= LTE_SETTLE_MS) {
      Serial.printf("LTE:   settled %lu ms after %s\n", (unsigned long)(millis() - from), since);
      return SETTLED;
    }
  }
  Serial.printf("LTE:   not settled %lu ms after %s (answering on and off)\n", (unsigned long)(millis() - from), since);
  return UNSETTLED;
}

// Hold PWRKEY through the reset timer, logging when the modem stops and starts
// answering AT meanwhile, then wait for it to settle. False if it doesn't:
// lteWake() goes on to the power-on pulse.
static bool hardReset(void) {
  if (hardResets < UINT8_MAX) hardResets++;
  const uint32_t start = millis();
  bool answering = modem.testAT(300);
  Serial.printf("LTE: hard reset (%u since power-on): modem %s, holding PWRKEY %d ms\n",
                hardResets, answering ? "answers AT" : "silent", LTE_HARD_RESET_HOLD_MS);
  digitalWrite(LTE_PWRKEY_PIN, HIGH);
  const uint32_t held = millis();
  while (millis() - held < LTE_HARD_RESET_HOLD_MS) {
    const bool now = modem.testAT(300);
    if (now != answering) {
      answering = now;
      Serial.printf("LTE:   %lu ms into the hold: %s\n", (unsigned long)(millis() - held),
                    now ? "answers AT" : "stopped answering");
    }
    esp_task_wdt_reset();
  }
  digitalWrite(LTE_PWRKEY_PIN, LOW);
  const SettleResult r = settle("the release", answering);
  if (r == SETTLED) {
    Serial.printf("LTE:   (%lu ms since the press)\n", (unsigned long)(millis() - start));
    return true;
  }
  Serial.println("LTE:   powering on");
  delay(LTE_OFF_ON_GAP_MS);
  return false;
}

// Whether the settings configureModem() writes are already in the modem's NVRAM,
// judged by the ones a new or swapped module wouldn't have: LTE only, Cat-M, our
// APN. Configuring a modem that's still searching makes it start over: the 3
// syncs of 265 on board 002 (12-18 to 12-20) whose modem wasn't registered after
// the settle got the configuration and took 24-28 s to register, and board 001
// registers ~7 s after its first answer every morning, past the 5 s settle.
// Anything unreadable counts as missing, so it gets configured as before; so
// does the first power-on after a failed sync (afterPowerOn()), in case the
// trouble is a setting this doesn't look at, like the bands.
static bool savedConfigOk(void) {
  char line[64];
  if (!atQuery("+CNMP?", "+CNMP:", line, sizeof(line)) || atoi(line) != 38) return false;
  if (!atQuery("+CMNB?", "+CMNB:", line, sizeof(line)) || atoi(line) != 1) return false;
  // +CGDCONT: 1,"IP","hologram",... (context 1 comes first)
  if (!atQuery("+CGDCONT?", "+CGDCONT:", line, sizeof(line))) return false;
  return atoi(line) == 1 && strstr(line, "\"" LTE_APN "\"") != nullptr;
}

// The modem answered after a power-on pulse or a hard reset: echo off, and find
// out whether it needs the cold-boot configuration
static bool afterPowerOn(LteStats &stats, uint32_t start, bool afterReset) {
  const char *how = afterReset ? "hard reset" : "power-on pulse";
  atOk("E0");
  atOk("+CMEE=2");
  stats.coldBoot = true;
  stats.wakeMs = millis() - start;
  // The long pulse also wakes a modem from PSM. One that's still registered
  // wasn't cold booted, and mustn't get the cold-boot configuration: re-sending
  // the band/mode settings makes a registered modem search for the network again.
  // (Asked regardless of lteMode/lteEverAttached, which a reset of the ESP32 alone
  // loses; a modem that really just booted isn't registered yet.)
  if (registeredNow()) {
    // After a pulse: it was in PSM and the long pulse woke it, or (power-cycle
    // mode) it booted and registered while settling. After a hard reset: it
    // booted and registered while settling (bench: always)
    stats.coldBoot = false;
    Serial.printf("LTE: registered after the %s (%lu ms)\n", how, (unsigned long)stats.wakeMs);
    wakePath = afterReset ? "hard reset, registered by itself"
                          : "registered after the long power-on pulse (PSM wake, or booted and registered while settling)";
    wakePathMs = stats.wakeMs;
    return true;
  }
  if (stats.failuresBeforeSync == 0 && savedConfigOk()) {
    // Booted, not registered yet: lteAttach() waits for it
    stats.coldBoot = false;
    Serial.printf("LTE: powered on by the %s (%lu ms), saved configuration OK\n", how, (unsigned long)stats.wakeMs);
    wakePath = afterReset ? "cold booted (hard reset), saved configuration OK"
                          : "was cold booted (power-on pulse), saved configuration OK";
    wakePathMs = stats.wakeMs;
    return true;
  }
  Serial.printf("LTE: powered on by the %s (%lu ms), configuring it\n", how, (unsigned long)stats.wakeMs);
  wakePath = afterReset ? "cold booted (hard reset)" : "was cold booted (power-on pulse)";
  wakePathMs = stats.wakeMs;
  return true;
}

bool lteWake(LteStats &stats) {
  startUart();
  const uint32_t start = millis();
  stats.coldBoot = false;
  stats.hardReset = false;
  modemAnswered = true; // until the last try below fails
  const bool wasOff = modemOff;
  modemOff = false; // whatever happens next, it gets pulsed

  if (hardResetDue) {
    hardResetDue = false;
    stats.hardReset = true;
    if (hardReset()) return afterPowerOn(stats, start, true);
    lteMode = LTE_MODE_POWER_CYCLE; // silent: skip the PSM pulse, straight to power-on
  }

  // Already awake? (power-cycle mode that didn't actually power down, or a
  // network that kept it out of PSM)
  if (pollAt(600)) {
    atOk("E0");
    stats.wakeMs = millis() - start;
    Serial.printf("LTE: modem was awake (%lu ms)\n", (unsigned long)stats.wakeMs);
    wakePath = "was already awake (answered AT with no PWRKEY pulse)";
    wakePathMs = stats.wakeMs;
    return true;
  }

  if (lteMode == LTE_MODE_PSM && lteEverAttached && !wasOff) {
    pulsePwrkey(LTE_PSM_WAKE_PULSE_MS);
    if (pollAt(LTE_AT_POLL_MS)) {
      atOk("E0");
      stats.wakeMs = millis() - start;
      Serial.printf("LTE: woke from PSM (%lu ms)\n", (unsigned long)stats.wakeMs);
      wakePath = "woke from PSM on the PSM wake-up pulse";
      wakePathMs = stats.wakeMs;
      return true;
    }
    Serial.println("LTE: no answer after the PSM wake-up pulse, powering on");
  }

  // Configured only once it's settled (see settle()). An unsettled modem that
  // does answer gets used anyway: another long pulse would switch it off.
  pulsePwrkey(LTE_POWER_ON_PULSE_MS);
  if (settle("the power-on pulse", false) == SILENT) {
    // Maybe it was on after all and the long pulse turned it off: one more try
    delay(1000);
    pulsePwrkey(LTE_POWER_ON_PULSE_MS);
    if (settle("the second power-on pulse", false) == SILENT) {
      stats.coldBoot = true;
      stats.wakeMs = millis() - start;
      Serial.println("LTE: modem not responding");
      modemAnswered = false;
      return false;
    }
  }
  return afterPowerOn(stats, start, false);
}

// A configuration command that has to work: says so on Serial when it doesn't
static bool atConfig(const char *cmd, uint32_t timeoutMs = 2000) {
  String data;
  modem.sendAT(cmd);
  const int8_t r = modem.waitResponse(timeoutMs, data, GFP(GSM_OK), GFP(GSM_ERROR), LTE_CME_ERROR);
  if (r == 1) return true;
  if (r == 3) data += modem.stream.readStringUntil('\n');
  data.replace("\r\n", " ");
  data.trim();
  Serial.printf("LTE: AT%s failed: %s\n", cmd, data.c_str());
  return false;
}

#define LTE_CPSMS_SET "+CPSMS=1,,,\"" LTE_T3412 "\",\"" LTE_T3324 "\""

// Written after a cold boot when savedConfigOk() says the settings are missing: a new or swapped module
static void configureModem(void) {
  atConfig("+CMEE=2");                              // errors with a reason
  atConfig("+CNMP=38");                             // LTE only
  atConfig("+CMNB=1");                              // Cat-M, not NB-IoT
  atConfig("+CBANDCFG=\"CAT-M\",2,4,12,13,66,71");  // US bands Hologram roams on
  atConfig("+CGDCONT=1,\"IP\",\"" LTE_APN "\"");
  atConfig("+CNCFG=0,1,\"" LTE_APN "\"");           // the app-layer PDP uses index 0
  atConfig("+CEREG=4");                             // +CEREG? includes TAC and cell id (its PSM timer fields aren't usable, see readPsmGrant)
  atConfig("+CEDRXS=0");                            // no eDRX, PSM only
  atConfig(LTE_CPSMS_SET);
  atConfig("+CSCLK=0");                             // no UART sleep (there's no DTR)
  atConfig("+CFUN=1", 10000);
}

// A 3GPP GPRS timer as +CPSMS? gives it ("00000110") in seconds; -1 if
// deactivated or unreadable. Compared as seconds, not as the string we sent: the
// modem stores its own encoding (asked "00100001" = 1 x 1 h, +CPSMS? gave back
// "00000110" = 6 x 10 min).
// T3412 extended units (bits 8-6): 10 min, 1 h, 10 h, 2 s, 30 s, 1 min, 320 h.
// T3324 units: 2 s, 1 min, 6 min; other units read as 1 min (TS 24.008 10.5.7.4).
static long decodeGprsTimer(const char *bits, bool activeTime) {
  if (strlen(bits) != 8 || strspn(bits, "01") != 8) return -1;
  const int unit = (bits[0] - '0') * 4 + (bits[1] - '0') * 2 + (bits[2] - '0');
  const long value = strtol(bits + 3, nullptr, 2);
  if (unit == 7) return -1; // deactivated
  static const long tauUnitS[7] = {600, 3600, 36000, 2, 30, 60, 1152000};
  static const long activeUnitS[7] = {2, 60, 360, 60, 60, 60, 60};
  return value * (activeTime ? activeUnitS[unit] : tauUnitS[unit]);
}

// Whether the modem itself has PSM switched on (+CPSMS: 1,...) with our timers,
// asking for it when it isn't: a request that failed at cold boot would otherwise
// stay off for good (found on the bench: +CPSMS: 0 with the factory timers), and
// a modem that registers by itself after a power-on never gets the cold-boot
// configuration, so it keeps whatever timers an older build asked for. A change
// takes effect at the modem's next attach or tracking area update.
static bool ensurePsmRequested(void) {
  char line[48];
  if (!atQuery("+CPSMS?", "+CPSMS:", line, sizeof(line))) return false;
  if (line[0] == '1') {
    // +CPSMS: <mode>,<RAU>,<GPRS ready>,<TAU>,<active time>
    char *f[5];
    if (splitFields(line, f, 5) < 5) return true; // unreadable timers: leave it, it's on
    const long tauS = decodeGprsTimer(f[3], false);
    const long activeS = decodeGprsTimer(f[4], true);
    if (tauS == LTE_T3412_S && activeS == LTE_T3324_S) return true;
    Serial.printf("LTE: the modem asks for PSM TAU %ld s, active %ld s; asking for %ld s, %ld s\n",
                  tauS, activeS, LTE_T3412_S, LTE_T3324_S);
    atConfig(LTE_CPSMS_SET);
    return true; // still on, with whichever timers it holds now
  }
  Serial.printf("LTE: PSM was off in the modem (+CPSMS: %s), requesting it\n", line);
  atConfig("+CMEE=2");
  if (!atConfig(LTE_CPSMS_SET)) return false;
  return atQuery("+CPSMS?", "+CPSMS:", line, sizeof(line)) && line[0] == '1';
}

// +CEREG: 4,<stat>,<tac>,<ci>,<AcT>,,,<Active-Time>,<Periodic-TAU>  (timers: see readPsmGrant)
// +CEREG: 4,<stat>                                                   (not registered)
static int readRegistration(char *tac, size_t tacLen, char *ci, size_t ciLen) {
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
  return stat;
}

#ifdef LTE_PSM_DEBUG
// Send a command and print its whole reply on one line
static void atLog(const char *cmd, uint32_t timeoutMs = 2000) {
  String data;
  modem.sendAT(cmd);
  const int8_t r = modem.waitResponse(timeoutMs, data);
  data.replace("\r\n", " ");
  data.replace("\n", " ");
  data.trim();
  Serial.printf("LTE PSM: AT%s -> %s%s\n", cmd, r == 1 ? "" : (r == 2 ? "[ERROR] " : "[no reply] "), data.c_str());
}

// What we asked for vs what the network gave, and the other things that keep a modem out of PSM.
// (+CEDRXS? and +CSCON aren't supported by this modem's firmware, 1951B01SIM7080G-JC.)
static void ltePsmReport(void) {
  atLog("+CPSMS?");     // our request (1, TAU, active time)
  atLog("+CPSMRDP");    // PSM dynamic parameters: requested vs network-granted
  atLog("+CEDRXRDP");   // eDRX as granted
  atLog("+CSCLK?");     // UART sleep setting
}
#endif

// The PSM the network granted, from +CPSMRDP: <mode>,<req active>,<req TAU>,<nw active>,
// <nw extended T3412>,<nw T3412> (seconds). Readings: "1,2,3600,2,3600,11160" (Verizon,
// granted as asked); "1,2,3600,16,0,3600" (AT&T: its own minimum active time, no
// extended T3412); "0,20,14400,0,0,3240" with PSM off in the modem. The last field
// isn't documented; it reads like the plain T3412 (11160 s = 186 min, the
// longest it goes).
// PSM is granted with the active time (T3324). The extended T3412 is optional:
// without it the plain T3412 is the periodic TAU (3GPP TS 24.301). Until 12-20
// the firmware also required the extended one, so board 002 on AT&T ran in
// power-cycle mode with PSM granted.
// +CEREG's timer fields can't be used for this: they echo the modem's own values
// even with PSM off, and are missing altogether right after a PSM wake-up.
// Returns 1 granted, 0 not, -1 couldn't tell.
static long nwActiveS = -1, nwTauS = -1;
static bool nwTauExtended = false;
static int readPsmGrant(void) {
  char line[64];
  if (!atQuery("+CPSMRDP", "+CPSMRDP:", line, sizeof(line))) return -1;
  char *f[8];
  const int n = splitFields(line, f, 8);
  if (n < 5) return -1;
  nwActiveS = atol(f[3]);
  nwTauS = atol(f[4]);
  nwTauExtended = nwTauS > 0;
  if (!nwTauExtended && n >= 6) nwTauS = atol(f[5]);
  return (atoi(f[0]) == 1 && nwActiveS > 0) ? 1 : 0;
}

// Coming out of PSM (or just registered after a cold boot) the modem says it's
// registered but doesn't have the cell's signal yet (+CSQ 99, +CPSI band 1/RSSI
// 125 meanwhile); the first bench sync after a PSM wake-up failed its TCP connect
// for not waiting.
#define LTE_CELL_WAIT_MS (15000)
static uint32_t waitForCell(void) {
  const uint32_t start = millis();
  char line[24];
  while (millis() - start < LTE_CELL_WAIT_MS) {
    if (atQuery("+CSQ", "+CSQ:", line, sizeof(line)) && atoi(line) != 99) return millis() - start;
    esp_task_wdt_reset();
    delay(250);
  }
  return millis() - start;
}

// Whether there's a SIM the modem can use (+CPIN: READY). Without one it never
// registers, and waiting for that took the whole registration timeout; the modem
// knows within ~1 s of starting (bench 2026-12-08: "+CPIN: NOT INSERTED").
// Any other answer is asked again until LTE_SIM_WAIT_MS runs out, not taken as
// final: a modem still starting up answers "+CPIN: NOT READY", or "+CME ERROR:
// SIM busy" while it reads the card, and board 002 (12-18) reported 15 false
// "no SIM" syncs in 147 ms each, on the first answer, between good ones. So a
// board that really has no SIM spends the 6 s here on each try.
// Returns 1 ready, 0 no usable SIM (absent, failed, or locked with a PIN: the
// last answer is in `why`), -1 no answer at all (then registration is tried as
// before).
static int checkSim(char *why, size_t whyLen) {
  const uint32_t start = millis();
  char line[40];
  bool answered = false;
  // Errors with a reason ("SIM not inserted"), not a bare ERROR. Only the
  // power-on path sets this, and a modem that booted without us (the ESP32 reset
  // mid-session) and was found awake answered ERROR until the 6 s ran out, then
  // got the 180 s registration wait (bench 2026-12-08).
  atOk("+CMEE=2");
  while (millis() - start < LTE_SIM_WAIT_MS) {
    // A reply, or the "+CPIN: NOT INSERTED" the modem sends by itself at start-up
    const bool reply = atQuery("+CPIN?", "+CPIN:", line, sizeof(line));
    if (reply && strcmp(line, "READY") == 0) return 1;
    if (line[0]) {
      // NOT READY, NOT INSERTED, SIM PIN, ... or a +CME ERROR reason
      strlcpy(why, line, whyLen);
      answered = true;
    }
    esp_task_wdt_reset();
    delay(250);
  }
  if (!answered) {
    strlcpy(why, "no answer", whyLen);
    return -1;
  }
  return 0;
}

SyncResult lteAttach(LteStats &stats) {
  uint32_t start = millis();
  pdpUp = false;
  if (stats.coldBoot) {
    configureModem();
  }

  char simWhy[40] = "";
  const int sim = checkSim(simWhy, sizeof(simWhy));
  if (sim == 0) {
    stats.registerMs = millis() - start;
    Serial.printf("LTE: no usable SIM (%s) after %lu ms\n", simWhy, (unsigned long)stats.registerMs);
    return SYNC_NO_SIM;
  }
  if (sim < 0) Serial.printf("LTE: SIM status unknown (%s), trying to register anyway\n", simWhy);

  // The long timeout once per power-on, until the first attach
  const bool longTimeout = !lteEverAttached && !longAttachTried;
  longAttachTried = true;
  const uint32_t timeoutMs = longTimeout ? LTE_FIRST_REGISTER_TIMEOUT_MS : LTE_REGISTER_TIMEOUT_MS;
  int stat = -1;
  while (millis() - start < timeoutMs) {
    stat = readRegistration(stats.tac, sizeof(stats.tac), stats.cellId, sizeof(stats.cellId));
    if (stat == 1 || stat == 5) break;
    esp_task_wdt_reset();
    delay(1000);
  }
  stats.registerMs = millis() - start;
  if (stat != 1 && stat != 5) {
    Serial.printf("LTE: not registered after %lu ms (CEREG stat %d)\n", (unsigned long)stats.registerMs, stat);
    return SYNC_NO_NETWORK;
  }
  // PSM has to be on in the modem and granted by the network
  const bool psmOn = ensurePsmRequested();
  const int grant = psmOn ? readPsmGrant() : 0;
  // Couldn't read the grant: keep the mode we're in rather than flip on a hiccup
  const bool psm = grant < 0 ? (lteMode == LTE_MODE_PSM) : (grant == 1);
  stats.psm = psm;
  Serial.printf("LTE: registered (%s) in %lu ms, PSM %s%s (network: active %ld s, TAU %ld s%s)\n",
                stat == 5 ? "roaming" : "home", (unsigned long)stats.registerMs, psm ? "granted" : "not granted",
                psmOn ? "" : " (off in the modem)", nwActiveS, nwTauS, nwTauExtended ? "" : ", plain T3412");
#ifdef LTE_PSM_DEBUG
  ltePsmReport();
#endif

  // After a cold boot too: registration can come back before the radio has the
  // cell's signal (bench: +CPSI band 1/RSSI 125 and a 4 s TCP connect). Carries
  // on after LTE_CELL_WAIT_MS without one; lte_cell_ms shows how often that happens.
  stats.cellMs = waitForCell();
  Serial.printf("LTE: on a cell after %lu ms\n", (unsigned long)stats.cellMs);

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
    Serial.printf("LTE: no data connection after %lu ms\n", (unsigned long)stats.pdpMs);
    return SYNC_NO_PDP;
  }
  pdpUp = true;
  Serial.printf("LTE: data connection up (%lu ms): %s\n", (unsigned long)stats.pdpMs, line);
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
  tcpOpened = true;
  return gsmClient.connect(host, port, timeoutS) == 1;
}

// ---------------------------------------------------------------------------
// Sleep
// ---------------------------------------------------------------------------

void lteSleep(bool powerOff) {
  if (!uartStarted) return;
  if (!modemAnswered) {
    // Nothing would get an answer; the next lteWake() starts with a power-on
    // pulse either way (power-cycle mode, or no PSM yet)
    Serial.println("LTE: modem didn't answer, not shutting it down");
    return;
  }
  if (tcpOpened) gsmClient.stop();
  tcpOpened = false;
  if (powerOff || lteMode == LTE_MODE_POWER_CYCLE) {
    if (pdpUp) atOk("+CNACT=0,0", 5000);
    pdpUp = false;
    modem.sendAT("+CPOWD=1");
    modemOff = modem.waitResponse(LTE_POWER_OFF_WAIT_MS, GF("NORMAL POWER DOWN")) == 1;
    modemAnswered = false; // off now: a second lteSleep() (forced reset, then the failed sync's) has nothing to do
    Serial.println(modemOff ? "LTE: modem powered off" : "LTE: modem didn't confirm the power-off");
  } else {
    // Nothing to do: the modem drops into PSM once the network releases the
    // connection and the granted active time (2 s on Verizon, 16 s on AT&T) runs out
    Serial.println("LTE: leaving the modem attached (PSM)");
    psmWatchArmed = true;
  }
}

#ifdef LTE_PSM_DEBUG
// Listen to the modem after a sync until it says it entered PSM (or the window
// runs out), logging every URC with its time since the sync ended
static void ltePsmWatch(void) {
  Serial.printf("LTE PSM watch: this sync's modem %s (%lu ms); network grant active %ld s, TAU %ld s\n",
                wakePath, (unsigned long)wakePathMs, nwActiveS, nwTauS);
  // Repeated here: the copy printed after attaching usually goes out before the
  // host has the USB port open again and is lost
  ltePsmReport();
  atLog("+CPSMSTATUS=1");  // URC "ENTER PSM" when it goes in
  const uint32_t start = millis();
  bool entered = false;
  while (millis() - start < LTE_PSM_WATCH_MS) {
    esp_task_wdt_reset();
    if (!LTE_SERIAL.available()) {
      delay(10);
      continue;
    }
    String line = LTE_SERIAL.readStringUntil('\n');
    line.trim();
    if (line.length() == 0) continue;
    Serial.printf("LTE PSM watch +%lu ms: %s\n", (unsigned long)(millis() - start), line.c_str());
    if (line.indexOf("ENTER PSM") >= 0) {
      entered = true;
      break;
    }
  }
  const uint32_t watchedMs = millis() - start;
  if (entered) {
    // In PSM the UART is off; an answer here means it didn't really go in
    delay(2000);
    const bool answers = modem.testAT(1000);
    Serial.printf("LTE PSM watch: ENTER PSM after %lu ms; modem %s AT 2 s later\n", (unsigned long)watchedMs,
                  answers ? "STILL ANSWERS" : "doesn't answer (good)");
  } else {
    Serial.printf("LTE PSM watch: no ENTER PSM within %lu s\n", (unsigned long)(LTE_PSM_WATCH_MS / 1000));
    atLog("+CPSMRDP");
    atLog("+CEREG?");
    atLog("+CPSI?");
  }
  // We go straight into deep sleep after this; let USB get it out first
  Serial.flush();
  delay(200);
}
#endif

void lteHoldPinsForSleep(void) {
#ifdef LTE_PSM_DEBUG
  if (uartStarted && psmWatchArmed) {
    psmWatchArmed = false;
    ltePsmWatch();
  }
#endif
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

uint8_t lteHardResets(void) {
  return hardResets;
}

void lteScheduleHardReset(void) {
  hardResetDue = true;
}

void lteForceReset(void) {
  if (forcedResets < UINT8_MAX) forcedResets++;
  lteMode = LTE_MODE_POWER_CYCLE; // next lteWake() will do a full power-on
  lteSleep(true);
}
