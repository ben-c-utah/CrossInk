#include "BookwormBridgeJob.h"

#if CROSSINK_HOME_PET && !defined(SIMULATOR)
#include <HalStorage.h>
#include <Logging.h>
#include <WiFi.h>
#include <mbedtls/platform_util.h>
#include <mbedtls/sha256.h>
#include <mbedtls/ssl.h>
#include <strings.h>

#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "network/PairedReaderTls.h"

namespace {
using Meal = BookwormFeedStore::SavedMeal;
using Result = BookwormBridgeJob::Result;
constexpr size_t BufferBytes = 4096;
constexpr size_t MaxMealBytes = 49044;
constexpr size_t MaxArtworkBytes = 480000;
constexpr uint32_t TransferTimeoutMs = 15000;
constexpr uint32_t ArtworkWaitLimitMs = 15 * 60 * 1000;
std::atomic<bool> jobActive{false};

struct Reply {
  int status = 0;
  size_t length = 0;
  size_t bodyOffset = 0;
  size_t bufferedBody = 0;
  uint8_t checksum[32]{};
  bool hasChecksum = false;
  bool png = false;
  Result held = Result::WithoutArtwork;
  uint8_t attempts = 0;
  uint8_t retryAfterSeconds = 0;
};

int hexDigit(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  return -1;
}

bool readChecksum(const char* text, uint8_t (&value)[32]) {
  if (strlen(text) != 64) return false;
  for (size_t i = 0; i < sizeof(value); ++i) {
    const int hi = hexDigit(text[2 * i]);
    const int lo = hexDigit(text[2 * i + 1]);
    if (hi < 0 || lo < 0) return false;
    value[i] = static_cast<uint8_t>(hi * 16 + lo);
  }
  return true;
}

class Transfer {
 public:
  Transfer(const Meal& meal, const std::atomic<bool>& cancelled, std::atomic<bool>& waiting)
      : meal(meal), cancelled(cancelled), waiting(waiting) {}
  Result run();
  uint8_t attempts() const { return attemptCount; }

 private:
  bool send(esp_tls_t* tls, const void* data, size_t size, uint32_t started);
  int read(esp_tls_t* tls, uint8_t* out, size_t size, uint32_t started);
  bool readReply(esp_tls_t* tls, Reply& reply, uint32_t started);
  int request(bool submit);
  bool receiveArtwork(esp_tls_t* tls, const Reply& reply, uint32_t started);
  bool validPng(const char* path, const uint8_t* expected = nullptr);

  Result held = Result::WithoutArtwork;
  uint8_t attemptCount = 0;
  uint8_t retryAfterSeconds = 0;
  const Meal& meal;
  const std::atomic<bool>& cancelled;
  std::atomic<bool>& waiting;
  PairedReaderTls::Pairing pairing;
  HeapByteBuffer buffer;
};

bool Transfer::send(esp_tls_t* tls, const void* data, size_t size, uint32_t started) {
  const auto* next = static_cast<const uint8_t*>(data);
  while (size && !cancelled.load(std::memory_order_relaxed) && millis() - started < TransferTimeoutMs) {
    const int written = esp_tls_conn_write(tls, next, size);
    if (written == MBEDTLS_ERR_SSL_WANT_READ || written == MBEDTLS_ERR_SSL_WANT_WRITE) {
      vTaskDelay(1);
      continue;
    }
    if (written <= 0) return false;
    next += written;
    size -= written;
  }
  return size == 0;
}

int Transfer::read(esp_tls_t* tls, uint8_t* out, size_t size, uint32_t started) {
  while (!cancelled.load(std::memory_order_relaxed) && millis() - started < TransferTimeoutMs) {
    const int received = esp_tls_conn_read(tls, out, size);
    if (received != MBEDTLS_ERR_SSL_WANT_READ && received != MBEDTLS_ERR_SSL_WANT_WRITE) return received;
    vTaskDelay(1);
  }
  return -1;
}

bool Transfer::readReply(esp_tls_t* tls, Reply& reply, uint32_t started) {
  char* text = reinterpret_cast<char*>(buffer.get());
  size_t used = 0;
  char* end = nullptr;
  while (used < BufferBytes - 1 && !end) {
    const int received = read(tls, buffer.get() + used, BufferBytes - 1 - used, started);
    if (received <= 0) return false;
    used += received;
    text[used] = 0;
    end = std::strstr(text, "\r\n\r\n");
  }
  if (!end || std::sscanf(text, "HTTP/%*d.%*d %d", &reply.status) != 1 || reply.status < 100 ||
      reply.status > 599) return false;
  reply.bodyOffset = static_cast<size_t>(end - text) + 4;
  reply.bufferedBody = used - reply.bodyOffset;
  bool haveLength = false;
  for (char* line = std::strstr(text, "\r\n") + 2; line <= end;) {
    char* next = std::strstr(line, "\r\n");
    if (!next) return false;
    *next = 0;
    constexpr char Length[] = "Content-Length: ";
    constexpr char Mime[] = "Content-Type: ";
    constexpr char Hold[] = "X-Bookworm-Hold: ";
    constexpr char Attempt[] = "X-Bookworm-Attempt: ";
    constexpr char Checksum[] = "X-Bookworm-SHA256: ";
    constexpr char Retry[] = "Retry-After: ";
    if (!strncasecmp(line, Length, sizeof(Length) - 1)) {
      const char* start = line + sizeof(Length) - 1;
      char* after = nullptr;
      const auto value = std::strtoul(start, &after, 10);
      if (haveLength || start == after || *after || value > MaxArtworkBytes) return false;
      reply.length = value;
      haveLength = true;
    } else if (!strncasecmp(line, Hold, sizeof(Hold) - 1)) {
      const char* reason = line + sizeof(Hold) - 1;
      if (!strcmp(reason, "no_readable_text")) reply.held = Result::HeldBlank;
      else if (!strcmp(reason, "duplicate_character")) reply.held = Result::HeldDuplicate;
      else if (!strcmp(reason, "missing_action")) reply.held = Result::HeldAction;
      else if (!strcmp(reason, "moderation_blocked")) reply.held = Result::HeldPolicy;
      else if (!strcmp(reason, "request_uncertain")) reply.held = Result::HeldUncertain;
      else if (!strcmp(reason, "service_rejected")) reply.held = Result::HeldService;
      else if (!strcmp(reason, "planning_failed")) reply.held = Result::HeldPlanning;
      else if (!strcmp(reason, "no_grounded_scene")) reply.held = Result::HeldNoScene;
      else if (!strcmp(reason, "scene_mismatch")) reply.held = Result::HeldScene;
      else if (!strcmp(reason, "review_failed") || !strcmp(reason, "invalid_overlay") ||
               !strcmp(reason, "review_check_limit") || !strcmp(reason, "adaptation_likeness"))
        reply.held = Result::HeldReview;
      else if (strcmp(reason, "review")) reply.held = Result::HeldAnatomy;
    } else if (!strncasecmp(line, Attempt, sizeof(Attempt) - 1)) {
      const char* count = line + sizeof(Attempt) - 1;
      if (count[0] >= '1' && count[0] <= '3' && count[1] == '\0') reply.attempts = count[0] - '0';
    } else if (!strncasecmp(line, Retry, sizeof(Retry) - 1)) {
      const char* start = line + sizeof(Retry) - 1;
      char* after = nullptr;
      const auto seconds = std::strtoul(start, &after, 10);
      if (start != after && !*after && seconds >= 2 && seconds <= 60) reply.retryAfterSeconds = seconds;
    } else if (!strncasecmp(line, Mime, sizeof(Mime) - 1)) {
      reply.png = !strcasecmp(line + sizeof(Mime) - 1, "image/png");
    } else if (!strncasecmp(line, Checksum, sizeof(Checksum) - 1)) {
      if (reply.hasChecksum || !readChecksum(line + sizeof(Checksum) - 1, reply.checksum)) return false;
      reply.hasChecksum = true;
    }
    line = next + 2;
  }
  if (reply.status == 204) return !haveLength && reply.bufferedBody == 0;
  return haveLength && reply.bufferedBody <= reply.length;
}

bool Transfer::validPng(const char* path, const uint8_t* expected) {
  FsFile file;
  if (!Storage.openFileForRead("WORM", path, file)) return false;
  // PNG signature and the IHDR chunk through the dimensions and bit depth.
  constexpr uint8_t header[] = {137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 'I', 'H', 'D', 'R',
                                0, 0, 1, 224, 0, 0, 3, 32, 8};
  uint8_t actual[29];
  bool valid = file.fileSize() <= MaxArtworkBytes && file.read(actual, sizeof(actual)) == sizeof(actual) &&
               !std::memcmp(actual, header, sizeof(header)) && (actual[25] == 0 || actual[25] == 4 || actual[25] == 6)
               && !actual[26] && !actual[27] && !actual[28];
  if (valid && expected) {
    mbedtls_sha256_context sha;
    mbedtls_sha256_init(&sha);
    uint8_t hash[32];
    valid = file.seekSet(0) && mbedtls_sha256_starts(&sha, 0) == 0;
    size_t remaining = file.fileSize();
    while (valid && remaining) {
      const size_t chunk = std::min(remaining, BufferBytes);
      valid = file.read(buffer.get(), chunk) == static_cast<int>(chunk) &&
              mbedtls_sha256_update(&sha, buffer.get(), chunk) == 0;
      remaining -= chunk;
    }
    valid = valid && mbedtls_sha256_finish(&sha, hash) == 0 && !std::memcmp(hash, expected, sizeof(hash));
    mbedtls_sha256_free(&sha);
  }
  file.close();
  return valid;
}

bool Transfer::receiveArtwork(esp_tls_t* tls, const Reply& reply, uint32_t started) {
  if (!reply.png || !reply.hasChecksum || reply.length < 33) return false;
  char staged[Meal::PathBytes], final[Meal::PathBytes];
  meal.artworkPath(final);
  if (Storage.exists(final)) return validPng(final, reply.checksum);
  std::snprintf(staged, sizeof(staged), "%s/%s.part", meal.folder, meal.id);
  FsFile file;
  if (!Storage.openFileForWrite("WORM", staged, file)) return false;
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  size_t remaining = reply.length;
  size_t size = reply.bufferedBody;
  auto* data = buffer.get() + reply.bodyOffset;
  bool ok = mbedtls_sha256_starts(&sha, 0) == 0;
  while (ok && remaining) {
    if (size) {
      ok = file.write(data, size) == size && mbedtls_sha256_update(&sha, data, size) == 0;
      remaining -= size;
    }
    if (!ok || !remaining) break;
    const int received = read(tls, buffer.get(), std::min(remaining, BufferBytes), started);
    if (received <= 0) {
      ok = false;
      break;
    }
    size = received;
    data = buffer.get();
  }
  uint8_t hash[32];
  ok = ok && remaining == 0 && mbedtls_sha256_finish(&sha, hash) == 0 && !memcmp(hash, reply.checksum, sizeof(hash)) &&
       file.sync();
  mbedtls_sha256_free(&sha);
  const bool closed = file.close();
  if (ok && closed && !cancelled.load(std::memory_order_relaxed) && validPng(staged) && Storage.rename(staged, final)) {
    return true;
  }
  Storage.remove(staged);
  return false;
}

int Transfer::request(bool submit) {
  if (cancelled.load(std::memory_order_relaxed)) return 0;
  const auto* ca = reinterpret_cast<const char*>(buffer.get() + BufferBytes);
  auto tls = PairedReaderTls::connect(pairing, ca);
  if (!tls) return 0;
  size_t size = 0;
  FsFile file;
  if (submit) {
    char saved[Meal::PathBytes];
    meal.requestPath(saved);
    if (!Storage.openFileForRead("WORM", saved, file)) return 0;
    size = file.fileSize();
    if (size <= 36 || size > MaxMealBytes) {
      file.close();
      return 0;
    }
  }
  const int header = std::snprintf(
      reinterpret_cast<char*>(buffer.get()), BufferBytes,
      "%s /reader/bookworm?%s=%s HTTP/1.1\r\nHost: %s:%d\r\nAuthorization: %s\r\n"
      "Connection: close\r\nContent-Type: application/vnd.crossink.bookworm-feed\r\nContent-Length: %u\r\n\r\n",
      submit ? "POST" : "GET", submit ? "book" : "id", submit ? meal.book() : meal.id, pairing.host,
      PairedReaderTls::Port, pairing.authorization, static_cast<unsigned>(size));
  const uint32_t started = millis();
  bool ok = header > 0 && header < BufferBytes && send(tls.get(), buffer.get(), header, started);
  mbedtls_platform_zeroize(buffer.get(), BufferBytes);
  while (ok && size) {
    const size_t count = std::min(size, BufferBytes);
    ok = file.read(buffer.get(), count) == static_cast<int>(count) && send(tls.get(), buffer.get(), count, started);
    size -= count;
  }
  file.close();
  Reply reply;
  if (!ok || !readReply(tls.get(), reply, started)) return 0;
  if (!submit && reply.status == 200 && !receiveArtwork(tls.get(), reply, started)) return 0;
  held = reply.held;
  attemptCount = reply.attempts;
  retryAfterSeconds = reply.retryAfterSeconds;
  return reply.status;
}

Result Transfer::run() {
  // Reuse one PSRAM buffer for TLS configuration and all sequential SD I/O.
  buffer = makePsramByteBufferNoThrow(BufferBytes + PairedReaderTls::CaBytes);
  if (!buffer) return Result::Failed;
  if (!pairing.load(reinterpret_cast<char*>(buffer.get() + BufferBytes))) return Result::PairingRequired;
  PairedReaderTls::restoreClockFromRtc();
  int status = request(false);
  if (status == 404 && !meal.archived) {
    const int submitted = request(true);
    if (submitted != 200 && submitted != 202) return Result::Failed;
    status = request(false);
  }
  const uint32_t waitStarted = millis();
  while (status == 202 && retryAfterSeconds && !cancelled.load(std::memory_order_relaxed)) {
    const uint32_t pollStarted = millis();
    const uint32_t delayMs = retryAfterSeconds * 1000UL;
    if (pollStarted - waitStarted + delayMs >= ArtworkWaitLimitMs) break;
    waiting.store(true, std::memory_order_relaxed);
    // Sleep in short intervals so leaving Bookworm cancels the wait promptly.
    while (!cancelled.load(std::memory_order_relaxed) && millis() - pollStarted < delayMs) {
      vTaskDelay(pdMS_TO_TICKS(100));
    }
    if (cancelled.load(std::memory_order_relaxed)) break;
    status = request(false);
  }
  if (status == 200) return Result::Ready;
  if (status == 204) return held;
  return status == 202 ? Result::WaitingForArtwork : Result::Failed;
}
}  // namespace

bool BookwormBridgeJob::active() { return jobActive.load(std::memory_order_acquire); }

BookwormBridgeJob* BookwormBridgeJob::start(const Meal& meal) {
  auto job = makeUniqueNoThrow<BookwormBridgeJob>(meal);
  if (!job || jobActive.exchange(true, std::memory_order_acq_rel)) {
    LOG_ERR("WORM", "Cannot reserve the Bookworm transfer worker");
    return nullptr;
  }
  // TLS certificate parsing needs its own stack. The worker never retains an
  // activity or mutates application settings.
  if (xTaskCreate(run, "BookwormTLS", 8192, job.get(), 1, nullptr) != pdPASS) {
    jobActive.store(false, std::memory_order_release);
    LOG_ERR("WORM", "Cannot allocate Bookworm TLS task");
    return nullptr;
  }
  return job.release();
}

void BookwormBridgeJob::cancel() {
  cancelled.store(true, std::memory_order_relaxed);
  release();
}

void BookwormBridgeJob::release() {
  if (references.fetch_sub(1, std::memory_order_acq_rel) == 1) delete this;
}

void BookwormBridgeJob::run(void* context) {
  auto* job = static_cast<BookwormBridgeJob*>(context);
  Transfer transfer(job->meal(), job->cancelled, job->waiting);
  const Result result = transfer.run();
  job->attemptCount = transfer.attempts();
  WiFi.disconnect(false);
  WiFi.mode(WIFI_OFF);
  if (result == Result::Failed) LOG_ERR("WORM", "Feed exchange failed. Meal stays on SD");
  jobActive.store(false, std::memory_order_release);
  job->outcome.store(result, std::memory_order_release);
  job->release();
  vTaskDelete(nullptr);
}
#endif
