#pragma once

#include <AppCapabilities.h>

#if CROSSINK_HOME_PET && !defined(SIMULATOR)
#include <esp_tls.h>

#include <cstddef>
#include <cstdint>
#include <memory>

namespace PairedReaderTls {
constexpr int Port = 8765;
constexpr size_t CaBytes = 4096;
using Connection = std::unique_ptr<esp_tls_t, decltype(&esp_tls_conn_destroy)>;

struct Pairing {
  char host[16]{};
  char authorization[160]{"Bearer "};
  ~Pairing();
  bool load(char* ca);
};

void restoreClockFromRtc();
Connection connect(const Pairing& pairing, const char* ca);
}  // namespace PairedReaderTls
#endif
