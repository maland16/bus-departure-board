// Draws the board with the firmware's own display-driver.cpp on a PC and writes
// the portrait screen (480x800) as a PBM. Input on stdin, from preview.py:
//   line 1: now live clock_times_only stop
//   line 2: stop name
//   then per departure: route \t headsign \t est \t sched \t src
#include <time.h>
#include <Arduino.h>
#include "display-driver.h"
#include "rtc-driver.h"
#include "wake-stats.h"

HostSerial Serial;
ESP32Time rtc;
bool rtcValid = true;
WakeStats wakeStats;
unsigned long millis() { return 0; }

// display-driver.cpp's panel object is static; reach it through the one the
// stub GxEPD2_BW registers
extern GFXcanvas1 *previewCanvas;

static void chomp(char *s) { s[strcspn(s, "\r\n")] = 0; }

int main(int argc, char **argv) {
  if (argc < 2) { fprintf(stderr, "usage: %s out.pbm < board.txt\n", argv[0]); return 2; }
  setenv("TZ", "EST5EDT,M3.2.0,M11.1.0", 1); // rtc-driver.cpp's CLOCK_TIMEZONE
  tzset();

  static BoardData b = {};
  unsigned long now; int live, clockOnly; char line[256];
  if (!fgets(line, sizeof line, stdin) || sscanf(line, "%lu %d %d %7s", &now, &live, &clockOnly, b.stop) != 4) return 1;
  b.now = now; b.live = live;
  if (!fgets(line, sizeof line, stdin)) return 1;
  chomp(line); strlcpy(b.name, line, sizeof b.name);
  while (b.count < MAX_DEPARTURES && fgets(line, sizeof line, stdin)) {
    chomp(line);
    Departure &d = b.deps[b.count];
    char *f[5]; int n = 0; char *save;
    for (char *t = strtok_r(line, "\t", &save); t && n < 5; t = strtok_r(nullptr, "\t", &save)) f[n++] = t;
    if (n != 5) continue;
    strlcpy(d.route, f[0], sizeof d.route); strlcpy(d.headsign, f[1], sizeof d.headsign);
    d.est = strtoul(f[2], 0, 10); d.sched = strtoul(f[3], 0, 10); d.src = atoi(f[4]);
    b.count++;
  }

  initDisplayDriver();
  setBoardData(b);
  rtc.epoch = now;
  drawBoard(clockOnly);

  GFXcanvas1 &c = *previewCanvas; // still in rotation 3 (portrait)
  FILE *out = fopen(argv[1], "wb");
  fprintf(out, "P1\n%d %d\n", c.width(), c.height());
  for (int y = 0; y < c.height(); y++) {
    for (int x = 0; x < c.width(); x++) fputs(c.getPixel(x, y) ? "0 " : "1 ", out); // canvas 0 = GxEPD_BLACK
    fputc('\n', out);
  }
  fclose(out);
  return 0;
}

GFXcanvas1 *previewCanvas = nullptr;
