#pragma once
#include <stddef.h>
class Preferences {
 public:
  bool begin(const char *, bool) { return false; }
  size_t getString(const char *, char *buf, size_t) { buf[0] = 0; return 0; }
  size_t putString(const char *, const char *) { return 0; }
  void end() {}
};
