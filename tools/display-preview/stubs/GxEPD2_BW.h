// The panel, as an Adafruit GFX 1-bit canvas the same size (800x480 native)
#pragma once
#include <Adafruit_GFX.h>
#define GxEPD_BLACK 0x0000
#define GxEPD_WHITE 0xFFFF
extern GFXcanvas1 *previewCanvas; // main.cpp reads the drawing back from here
struct GxEPD2_750_GDEY075T7 {
  static const int WIDTH = 800, HEIGHT = 480;
  GxEPD2_750_GDEY075T7(int, int, int, int) {}
};
template <class Driver, int PageHeight>
class GxEPD2_BW : public GFXcanvas1 {
 public:
  explicit GxEPD2_BW(Driver) : GFXcanvas1(Driver::WIDTH, Driver::HEIGHT) { previewCanvas = this; }
  void init(uint32_t, bool, uint16_t, bool) {}
  void setFullWindow() {}
  void firstPage() {}
  bool nextPage() { return false; }
  void hibernate() {}
};
