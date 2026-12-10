#include "PairedReaderTls.h"

#if CROSSINK_HOME_PET && !defined(SIMULATOR)
#include <HalClock.h>
#include <HalStorage.h>
#include <IPAddress.h>
#include <mbedtls/platform_util.h>
#include <mbedtls/ssl.h>
#include <mbedtls/x509_crt.h>
#include <sys/time.h>

#include <chrono>
#include <cstring>
#include <ctime>

namespace PairedReaderTls {
namespace {
constexpr time_t FirstValidClock = 1577836800;

int64_t timestamp(int year, int month, int day, int hour, int minute, int second) {
  return (((((static_cast<int64_t>(year) * 100 + month) * 100 + day) * 100 + hour) * 100 + minute) * 100 + second);
}

int64_t timestamp(const mbedtls_x509_time& date) {
  return timestamp(date.year, date.mon, date.day, date.hour, date.min, date.sec);
}

bool readLine(FsFile& file, char* out, size_t capacity) {
  size_t size = 0;
  int c;
  while ((c = file.read()) >= 0 && c != '\n') {
    if (c == '\r') {
      if (file.read() != '\n') return false;
      break;
    }
    if (!c || size + 1 >= capacity) return false;
    out[size++] = char(c);
  }
  out[size] = '\0';
  return size > 0;
}
}  // namespace

Pairing::~Pairing() { mbedtls_platform_zeroize(authorization, sizeof(authorization)); }

bool Pairing::load(char* ca) {
  FsFile file;
  if (!Storage.openFileForRead("PAIR", "/codex-reader.cfg", file)) return false;
  IPAddress ip;
  bool ok = readLine(file, host, sizeof(host)) && ip.fromString(host) && ip.toString() == host &&
            readLine(file, authorization + 7, sizeof(authorization) - 7);
  for (const char* p = authorization + 7; ok && *p; ++p) {
    ok = static_cast<unsigned char>(*p) > 32 && static_cast<unsigned char>(*p) < 127;
  }
  const int size = ok ? file.read(ca, CaBytes - 1) : 0;
  if (size > 0) ca[size] = '\0';
  const bool valid = size > 0 && !file.available() && strstr(ca, "-----BEGIN CERTIFICATE-----") &&
                     strstr(ca, "-----END CERTIFICATE-----");
  file.close();
  return valid;
}

void restoreClockFromRtc() {
  if (time(nullptr) >= FirstValidClock) return;
  uint16_t year;
  uint8_t month, day, hour, minute;
  if (!halClock.getDateTime(year, month, day, hour, minute) || year < 2020) return;
  using namespace std::chrono;
  const auto date = sys_days{std::chrono::year{year} / month / day};
  const timeval tv{duration_cast<seconds>((date + hours(hour) + minutes(minute)).time_since_epoch()).count(), 0};
  settimeofday(&tv, nullptr);
}

Connection connect(const Pairing& pairing, const char* ca) {
  Connection empty(nullptr, esp_tls_conn_destroy);
  if (time(nullptr) < FirstValidClock && !halClock.syncSystemTimeFromNTP()) return empty;
  time_t now = time(nullptr);
  tm utc{};
  if (!gmtime_r(&now, &utc)) return empty;
  const auto date = timestamp(utc.tm_year + 1900, utc.tm_mon + 1, utc.tm_mday, utc.tm_hour, utc.tm_min, utc.tm_sec);
  mbedtls_x509_crt caCert;
  mbedtls_x509_crt_init(&caCert);
  const bool validCa = mbedtls_x509_crt_parse(&caCert, reinterpret_cast<const uint8_t*>(ca), strlen(ca) + 1) == 0 &&
                       !caCert.next && date >= timestamp(caCert.valid_from) && date <= timestamp(caCert.valid_to);
  mbedtls_x509_crt_free(&caCert);
  if (!validCa) return empty;

  Connection tls(esp_tls_init(), esp_tls_conn_destroy);
  if (!tls) return empty;
  esp_tls_cfg_t config{};
  config.cacert_buf = reinterpret_cast<const uint8_t*>(ca);
  config.cacert_bytes = strlen(ca) + 1;
  config.timeout_ms = 3500;
  if (esp_tls_conn_new_sync(pairing.host, strlen(pairing.host), Port, &config, tls.get()) != 1) return empty;
  // IDF verifies the chain and hostname. Its TLS build omits date checks.
  const auto* ssl = static_cast<mbedtls_ssl_context*>(esp_tls_get_ssl_context(tls.get()));
  const auto* peer = ssl ? mbedtls_ssl_get_peer_cert(ssl) : nullptr;
  if (!peer) return empty;
  for (auto* cert = peer; cert; cert = cert->next) {
    if (date < timestamp(cert->valid_from) || date > timestamp(cert->valid_to)) return empty;
  }
  return tls;
}
}  // namespace PairedReaderTls
#endif
