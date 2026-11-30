// Just enough of the Arduino core for Adafruit GFX and display-driver.cpp on a PC
#pragma once
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#include <string>
#include <algorithm>
#include <math.h>
#define radians(deg) ((deg) * M_PI / 180.0)
#include "Print.h"
#define PROGMEM
using std::max;
using std::min;
typedef bool boolean;
unsigned long millis();
class __FlashStringHelper;
class String {
 public:
  String(const char *s = "") : s_(s) {}
  const char *c_str() const { return s_.c_str(); }
  unsigned length() const { return s_.size(); }
 private:
  std::string s_;
};
class HostSerial : public Print {
 public:
  size_t write(uint8_t c) override { return fputc(c, stderr) == EOF ? 0 : 1; }
  int printf(const char *fmt, ...) {
    va_list ap; va_start(ap, fmt); int n = vfprintf(stderr, fmt, ap); va_end(ap); return n;
  }
};
extern HostSerial Serial;
