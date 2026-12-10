#if CROSSINK_CODEX_READER
#include "CodexReaderActivity.h"
#include <ArduinoJson.h>
#include <HalStorage.h>
#include <I18n.h>
#include <HalClock.h>
#if CROSSINK_APP_CAP_BLE_PAGE_TURNER
#include <HalBlePageTurner.h>
#endif
#include <Memory.h>
#include <chrono>
#include <sys/time.h>
#include <WiFi.h>
#include <esp_tls.h>
#include <mbedtls/ssl.h>
#include <mbedtls/x509_crt.h>
#include <strings.h>
#include <atomic>
#include <mbedtls/platform_util.h>
#include <cstdint>
#include <ctime>
#include <utility>
#include "WifiSelectionActivity.h"
#include "activities/util/KeyboardEntryActivity.h"
#include "fontIds.h"

namespace {
constexpr int Chunk = 768;
constexpr int MaxParts = 13;
constexpr int PickerRows = 8;
constexpr int PickerControlsTop = 32;
constexpr int PickerRowsTop = 76;
constexpr int PickerRowGap = 5;
constexpr int PickerSide = 8;
constexpr int PickerFooterHeight = 44;
constexpr int PickerStatusHeight = 22;

int pickerRowHeight(int top, int footer) {
  return std::max(1, (footer - top - PickerRowsTop - PickerStatusHeight) / PickerRows);
}

struct ChatRow {
  char id[41], title[217], project[105];
};
constexpr int DraftBytes = 120 * 4 + 1;
constexpr int ResponseBytes = Chunk * 12 + 2048;  // Include escaped composer preview and message boundaries.
enum class Speaker : uint8_t { Codex, You, Draft };
struct Part {
  uint16_t end;
  Speaker speaker;
};
constexpr int TextBytes = Chunk * 4 + 1;

int64_t timestamp(int year, int month, int day, int hour, int minute, int second) {
  return (((((static_cast<int64_t>(year) * 100 + month) * 100 + day) * 100 + hour) * 100 + minute) * 100 + second);
}
int64_t timestamp(const mbedtls_x509_time& date) {
  return timestamp(date.year, date.mon, date.day, date.hour, date.min, date.sec);
}
void restoreClockFromRtc() {
  if (time(nullptr) >= 1577836800) return;
  uint16_t year;
  uint8_t month, day, hour, minute;
  if (!halClock.getDateTime(year, month, day, hour, minute) || year < 2020) return;
  using namespace std::chrono;
  const auto date = sys_days{std::chrono::year{year} / month / day};
  timeval tv{duration_cast<seconds>((date + hours(hour) + minutes(minute)).time_since_epoch()).count(), 0};
  settimeofday(&tv, nullptr);
}
const char* hint(const char* phase) {
  if (!strcmp(phase, "idle")) return tr(STR_CODEX_IDLE);
  if (!strcmp(phase, "review")) return tr(STR_CODEX_REVIEW);
  if (!strcmp(phase, "running")) return tr(STR_CODEX_RUNNING);
  if (!strcmp(phase, "listening")) return tr(STR_CODEX_LISTENING);
  if (!strcmp(phase, "transcribing")) return tr(STR_CODEX_TRANSCRIBING);
  return tr(STR_CODEX_ERROR);
}
}  // namespace

// The FreeRTOS worker takes ownership after creation and frees this state when the activity signals Stop.
struct CodexReaderActivity::Job {
  TaskHandle_t task = nullptr;
  enum Notification : uint32_t { Exchange = 1, Stop = 2 };
  bool triedNtp = false;
  int64_t caFrom = 0, caTo = 0;
  HeapByteBuffer buffers;
  uint16_t* lineStarts = nullptr;
  int lineCount = 0, measuredWidth = 0;
  Part parts[MaxParts]{};
  ChatRow* rows = nullptr;
  bool picker = false, refreshCatalog = false;
  char projectId[ProjectIdBytes]{}, searchQuery[QueryBytes]{};
  char selectedId[41]{};
  char draft[DraftBytes]{};
  int partCount = 0;
  char* response = nullptr;
  char* text = nullptr;
  char* ca = nullptr;
  static constexpr size_t CaBytes = 4096;
  std::atomic<bool> done{false};
  char host[16]{}, auth[160]{"Bearer "}, action[10]{};
  int offset = -1, limit = Chunk, status = 0;
  int64_t revision = -1;
  ~Job() {
    mbedtls_platform_zeroize(auth, sizeof(auth));
    if (response) mbedtls_platform_zeroize(response, ResponseBytes + TextBytes);
  }
  bool allocate() {
    constexpr size_t IndexBytes = (Chunk + MaxParts + 1) * sizeof(uint16_t);
    buffers = makePsramByteBufferNoThrow(IndexBytes + ResponseBytes + TextBytes + CaBytes + PickerRows * sizeof(ChatRow));
    if (!buffers) return false;
    lineStarts = reinterpret_cast<uint16_t*>(buffers.get());
    response = reinterpret_cast<char*>(buffers.get() + IndexBytes);
    text = response + ResponseBytes;
    ca = text + TextBytes;
    rows = reinterpret_cast<ChatRow*>(ca + CaBytes);
    *text = 0;
    return true;
  }
  bool load() {
    FsFile file;
    if (!Storage.openFileForRead("Codex", "/codex-reader.cfg", file)) return false;
    auto line = [&](char* out, size_t cap) {
      size_t n = 0;
      int c;
      while ((c = file.read()) >= 0 && c != '\n') {
        if (c == '\r') {
          if (file.read() != '\n') return false;
          break;
        }
        if (n + 1 >= cap || c == 0) return false;
        out[n++] = char(c);
      }
      out[n] = 0;
      return n > 0;
    };
    IPAddress ip;
    bool ok =
        line(host, sizeof(host)) && ip.fromString(host) && ip.toString() == host && line(auth + 7, sizeof(auth) - 7);
    for (const char* p = auth + 7; ok && *p; ++p)
      ok = static_cast<unsigned char>(*p) > 32 && static_cast<unsigned char>(*p) < 127;
    int n = ok ? file.read(ca, CaBytes - 1) : 0;
    if (n > 0) ca[n] = 0;
    ok = n > 0 && !file.available() && strstr(ca, "-----BEGIN CERTIFICATE-----") &&
         strstr(ca, "-----END CERTIFICATE-----");
    file.close();
    return ok;
  }
  bool readCaDates() {
    mbedtls_x509_crt cert;
    mbedtls_x509_crt_init(&cert);
    bool ok =
        mbedtls_x509_crt_parse(&cert, reinterpret_cast<const unsigned char*>(ca), strlen(ca) + 1) == 0 && !cert.next;
    if (ok) {
      caFrom = timestamp(cert.valid_from);
      caTo = timestamp(cert.valid_to);
    }
    mbedtls_x509_crt_free(&cert);
    return ok;
  }
  void exchange() {
    status = 0;
    if (!caTo && !readCaDates()) return;
    if (time(nullptr) < 1577836800) {
      if (triedNtp) return;
      triedNtp = true;
      if (!halClock.syncSystemTimeFromNTP()) return;
    }
    auto tls = std::unique_ptr<esp_tls_t, decltype(&esp_tls_conn_destroy)>(esp_tls_init(), esp_tls_conn_destroy);
    if (!tls) return;
    esp_tls_cfg_t cfg{};
    cfg.cacert_buf = reinterpret_cast<const unsigned char*>(ca);
    cfg.cacert_bytes = strlen(ca) + 1;
    cfg.timeout_ms = 3500;
    if (esp_tls_conn_new_sync(host, strlen(host), 8765, &cfg, tls.get()) != 1) return;

    // The bundled IDF validates the CA signature and host but omits MBEDTLS_HAVE_TIME_DATE.
    // Enforce validity of the configured trust anchor and presented chain before sending the token.
    const auto ssl = static_cast<mbedtls_ssl_context*>(esp_tls_get_ssl_context(tls.get()));
    const auto peer = ssl ? mbedtls_ssl_get_peer_cert(ssl) : nullptr;
    time_t now = time(nullptr);
    tm utc{};
    if (!peer || !gmtime_r(&now, &utc)) return;
    auto date = timestamp(utc.tm_year + 1900, utc.tm_mon + 1, utc.tm_mday, utc.tm_hour, utc.tm_min, utc.tm_sec);
    if (date < caFrom || date > caTo) return;
    for (auto cert = peer; cert; cert = cert->next) {
      if (date < timestamp(cert->valid_from) || date > timestamp(cert->valid_to)) return;
    }

    char path[80], body[80]{};
    const bool catalog = picker && !action[0];
    JsonDocument catalogRequest;
    if (!strcmp(action, "select")) {
      strcpy(path, "/reader/select");
      snprintf(body, sizeof(body), "{\"id\":\"%s\"}", selectedId);
    } else if (action[0]) {
      strcpy(path, "/reader/action");
      snprintf(body, sizeof(body), "{\"action\":\"%s\",\"revision\":%lld}", action, static_cast<long long>(revision));
    } else if (catalog) {
      strcpy(path, "/reader/catalog");
      catalogRequest["offset"] = offset;
      if (projectId[0]) catalogRequest["project"] = static_cast<const char*>(projectId);
      if (searchQuery[0]) catalogRequest["query"] = static_cast<const char*>(searchQuery);
      if (refreshCatalog) catalogRequest["refresh"] = true;
      if (catalogRequest.overflowed()) {
        LOG_ERR("Codex", "Cannot allocate catalog request");
        return;
      }
    } else {
      snprintf(path, sizeof(path), "/reader/chat?offset=%d&limit=%d", offset, limit);
    }
    const size_t bodyLength = catalog ? measureJson(catalogRequest) : strlen(body);
    const int headerLength =
        snprintf(response, ResponseBytes,
                 "%s %s HTTP/1.1\r\nHost: %s:8765\r\nAuthorization: %s\r\nContent-Type: "
                 "application/json\r\nContent-Length: %u\r\nConnection: close\r\n\r\n",
                 (action[0] || catalog) ? "POST" : "GET", path, host, auth, static_cast<unsigned>(bodyLength));
    if (headerLength < 0 || headerLength + bodyLength >= ResponseBytes) return;
    if (catalog) {
      if (serializeJson(catalogRequest, response + headerLength, ResponseBytes - headerLength) != bodyLength) return;
    } else {
      memcpy(response + headerLength, body, bodyLength);
    }
    const int length = headerLength + bodyLength;
    int sent = 0;
    while (sent < length) {
      int n = esp_tls_conn_write(tls.get(), response + sent, length - sent);
      if (n <= 0) return;
      sent += n;
    }
    // The bridge uses Content-Length. Bound both headers and body, and never follow redirects.
    int used = 0, contentLength = -1, statusCode = 0;
    const auto started = millis();
    while (millis() - started < 8000 && used < ResponseBytes - 1) {
      int n = esp_tls_conn_read(tls.get(), response + used, ResponseBytes - 1 - used);
      if (n == MBEDTLS_ERR_SSL_WANT_READ || n == MBEDTLS_ERR_SSL_WANT_WRITE) {
        vTaskDelay(1);
        continue;
      }
      if (n <= 0) return;
      used += n;
      response[used] = 0;
      if (contentLength < 0) {
        auto end = strstr(response, "\r\n\r\n");
        if (!end) {
          if (used > 3072) return;
          continue;
        }
        if (sscanf(response, "HTTP/%*d.%*d %d", &statusCode) != 1) return;
        for (auto header = strstr(response, "\r\n"); header && header < end; header = strstr(header + 2, "\r\n")) {
          if (!strncasecmp(header + 2, "Content-Length:", 15)) {
            char* tail = nullptr;
            long value = strtol(header + 17, &tail, 10);
            if (tail == header + 17 || *tail != '\r' || value < 0 || value >= ResponseBytes) return;
            contentLength = static_cast<int>(value);
          }
        }
        if (contentLength < 0) return;
        int headers = static_cast<int>(end - response) + 4;
        used -= headers;
        memmove(response, response + headers, used);
      }
      if (used == contentLength) {
        response[used] = 0;
        status = statusCode;
        return;
      }
      if (used > contentLength) return;
    }
  }
  static void run(void* data) {
    auto job = static_cast<Job*>(data);
    for (;;) {
      uint32_t message = 0;
      xTaskNotifyWait(0, UINT32_MAX, &message, portMAX_DELAY);
      if (message & Stop) break;
      job->exchange();
      job->done.store(true, std::memory_order_release);
    }
    delete job;
    vTaskDelete(nullptr);
  }
};

void CodexReaderActivity::onEnter() {
  Activity::onEnter();
#if CROSSINK_APP_CAP_BLE_PAGE_TURNER
  if (blePageTurner.resident()) {
    startError = StartError::Bluetooth;
    requestUpdate();
    return;
  }
#endif
  job = new (std::nothrow) Job();
  restoreClockFromRtc();
  if (!job || !job->allocate()) {
    startError = StartError::Memory;
    LOG_ERR("Codex", "Cannot allocate bridge buffers");
  } else if (!job->load()) {
    startError = StartError::Pairing;
    LOG_ERR("Codex", "Pairing configuration unavailable");
  } else if (WiFi.status() == WL_CONNECTED) {
    startWorker();
  } else {
    auto selection = makeUniqueNoThrow<WifiSelectionActivity>(renderer, mappedInput);
    if (!selection) {
      startError = StartError::Memory;
      LOG_ERR("Codex", "Cannot allocate Wi-Fi selection");
    } else {
      ownsWifi = true;
      startActivityForResult(std::move(selection), [this](const ActivityResult& result) {
        if (result.isCancelled)
          finish();
        else
          startWorker();
      });
    }
  }
  requestUpdate();
}
bool CodexReaderActivity::preventAutoSleep() {
  return online && (!strcmp(phase, "listening") || !strcmp(phase, "transcribing") || !strcmp(phase, "running"));
}
void CodexReaderActivity::startWorker() {
  // TLS and certificate parsing need their own task stack, allocated only after Wi-Fi selection closes.
  active = xTaskCreate(Job::run, "CodexTLS", 8192, job, 1, &job->task) == pdPASS;
  if (!active) {
    LOG_ERR("Codex", "Cannot allocate TLS task");
    startError = StartError::Memory;
  }
}
void CodexReaderActivity::onExit() {
  if (job && job->task) {
    xTaskNotify(job->task, Job::Stop, eSetBits);
  } else
    delete job;
  job = nullptr;
  if (ownsWifi) {
    WiFi.disconnect(false);
    WiFi.mode(WIFI_OFF);
  }
  Activity::onExit();
}
void CodexReaderActivity::submit(const char* action) {
  job->offset = picker ? listOffset : target;
  job->limit = targetLimit;
  job->picker = picker;
  if (picker && !action) {
    strcpy(job->projectId, searchQuery[0] ? "" : projectId);
    strcpy(job->searchQuery, searchQuery);
    job->refreshCatalog = std::exchange(refreshCatalog, false);
  }
  if (picker && action && !strcmp(action, "select")) {
    strcpy(job->selectedId, job->rows[selectedRow].id);
    pickerStatus = tr(STR_CODEX_OPENING);
    requestUpdate();
  }
  if (action && !strcmp(action, "record")) {
    recordStarted = millis();
    recordingReadyTimed = false;
    stopStarted = 0;
  }
  if (action && !strcmp(action, "stop")) stopStarted = millis();
  job->revision = revision;
  if (action && !strcmp(action, "send")) {
    sending = true;
    firstTextSeen = false;
    sendStarted = millis();
    requestUpdate();
  }
  snprintf(job->action, sizeof(job->action), "%s", action ? action : "");
  job->done.store(false);

  busy = true;
  xTaskNotify(job->task, Job::Exchange, eSetBits);
}
void CodexReaderActivity::openPicker() {
  picker = true;
  dragging = dragMoved = false;
  refreshCatalog = !online || strcmp(phase, "running");
  loadPickerPage(listOffset, selectedRow);
}

void CodexReaderActivity::loadPickerPage(int page, int row) {
  listOffset = page;
  selectedRow = row;
  listReady = false;
  pickerStatus = nullptr;
  nextPoll = millis();
  requestUpdate();
}

void CodexReaderActivity::editSearch() {
  auto keyboard = makeUniqueNoThrow<KeyboardEntryActivity>(renderer, mappedInput, tr(STR_SEARCH), searchQuery,
                                                           QueryBytes - 1);
  if (!keyboard) {
    LOG_ERR("Codex", "Cannot allocate search keyboard");
    return;
  }
  startActivityForResult(std::move(keyboard), [this](const ActivityResult& result) {
    if (result.isCancelled) return;
    RenderLock lock;
    const auto& text = std::get<KeyboardResult>(result.data).text;
    const auto start = text.find_first_not_of(" \t\r\n");
    if (start == std::string::npos) {
      if (searchQuery[0]) {
        searchQuery[0] = 0;
        loadPickerPage(beforeSearchOffset, beforeSearchRow);
      }
      return;
    }
    const auto length = text.find_last_not_of(" \t\r\n") - start + 1;
    if (length >= QueryBytes) return;
    if (!searchQuery[0]) {
      beforeSearchOffset = listOffset;
      beforeSearchRow = selectedRow;
    }
    memcpy(searchQuery, text.data() + start, length);
    searchQuery[length] = 0;
    loadPickerPage(0, 0);
  });
}

void CodexReaderActivity::consumePicker() {
  if (!strcmp(job->action, "select")) {
    if (job->status == 200) {
      picker = false;
      online = hasChat = sending = false;
      revision = displayedRevision = -1;
      phase[0] = 0;
      target = -1;
      targetLimit = Chunk;
      followLatest = true;
      previousChunk = false;
      firstLine = 0;
      sendStarted = recordStarted = stopStarted = 0;
      nextPoll = millis();
    } else {
      pickerStatus = job->status == 409 ? tr(STR_CODEX_CHAT_BUSY) : tr(STR_CODEX_CHAT_ERROR);
      nextPoll = millis() + 12000;
    }
    requestUpdate();
    return;
  }
  JsonDocument doc;
  if (job->status != 200 || deserializeJson(doc, job->response) || !doc["rows"].is<JsonArrayConst>() ||
      !doc["offset"].is<int>() || !doc["total"].is<int>() || !doc["hasCatalog"].is<bool>() ||
      !doc["catalogStatus"].is<const char*>()) {
    if (job->status == 404) pickerStatus = tr(STR_CODEX_UPDATE_BRIDGE);
    else if (job->refreshCatalog || catalogRefreshing) pickerStatus = tr(STR_CODEX_REFRESH_FAILED);
    else if (!listReady) pickerStatus = job->status == 503 ? tr(STR_CODEX_CHATS_LOADING) : tr(STR_CODEX_OFFLINE);
    catalogRefreshing = false;
    nextPoll = millis() + (listReady ? 12000 : 1000);
    requestUpdate();
    return;
  }
  const char* catalogStatus = doc["catalogStatus"];
  catalogRefreshing = strcmp(catalogStatus, "refreshing") == 0;
  const bool hasCatalog = doc["hasCatalog"];
  const char* newStatus = nullptr;
  if (catalogRefreshing)
    newStatus = hasCatalog ? tr(STR_CODEX_REFRESHING) : tr(STR_CODEX_CHATS_LOADING);
  else if (strcmp(catalogStatus, "failed") == 0)
    newStatus = tr(STR_CODEX_REFRESH_FAILED);
  nextPoll = millis() + (catalogRefreshing ? 1200 : 12000);
  if (!hasCatalog) {
    if (pickerStatus != newStatus) {
      pickerStatus = newStatus;
      requestUpdate();
    }
    return;
  }
  const int newOffset = doc["offset"], newTotal = doc["total"];
  const auto rows = doc["rows"].as<JsonArrayConst>();
  if (newOffset < 0 || newOffset > newTotal || rows.size() > PickerRows) {
    LOG_ERR("Codex", "Invalid chat listing");
    return;
  }
  const bool projects = !job->projectId[0] && !job->searchQuery[0];
  for (auto row : rows) {
    const char* id = row["id"] | "";
    const char* title = row["title"] | "";
    const char* project = row["project"] | "";
    const auto idLength = strlen(id);
    if (!idLength || idLength >= sizeof(ChatRow::id) || (projects && idLength != ProjectIdBytes - 1) ||
        strlen(title) >= sizeof(ChatRow::title) || strlen(project) >= sizeof(ChatRow::project) ||
        strspn(id, "0123456789abcdefABCDEF-") != idLength) {
      LOG_ERR("Codex", "Invalid chat listing entry");
      return;
    }
  }
  bool changed = !listReady || pickerStatus != newStatus || listOffset != newOffset || listTotal != newTotal ||
                 listCount != static_cast<int>(rows.size());
  int count = 0;
  for (auto row : rows) {
    const char* id = row["id"] | "";
    const char* title = row["title"] | "";
    const char* project = row["project"] | "";
    ChatRow& entry = job->rows[count];
    changed = changed || strcmp(entry.id, id) || strcmp(entry.title, title) || strcmp(entry.project, project);
    strcpy(entry.id, id);
    strcpy(entry.title, title);
    strcpy(entry.project, project);
    ++count;
  }
  listOffset = newOffset;
  listTotal = newTotal;
  listCount = count;
  selectedRow = std::clamp(selectedRow, 0, std::max(0, listCount - 1));
  listReady = true;
  pickerStatus = newStatus;
  if (changed) requestUpdate();
}

void CodexReaderActivity::consume() {
  bool first = !tried;
  tried = true;
  busy = false;
  nextPoll = millis() + 450;
  if (job->picker) {
    consumePicker();
    return;
  }
  bool wasOnline = online;
  online = job->status == 200;
  if (job->action[0] || job->status == 409) {
    // Never retry a POST automatically; obtain the authoritative revision even after a lost response.
    if (cancelRecording && online && !strcmp(job->action, "record")) {
      JsonDocument result;
      if (!deserializeJson(result, job->response) && result["revision"].is<int64_t>())
        cancelRevision = result["revision"];
    }
    cancelRecording = false;
    if (pickerAfterDiscard && !strcmp(job->action, "discard")) {
      pickerAfterDiscard = false;
      if (job->status == 200) {
        openPicker();
        return;
      }
    }
    if (!strcmp(job->action, "send")) {
      LOG_INF("Codex", "Confirm to bridge response: %u ms (HTTP %d)", unsigned(millis() - sendStarted), job->status);
      if (job->status != 200) sending = false;
    }
    online = false;
    nextPoll = millis();
    if (job->status != 200 && job->status != 409) requestUpdate();
    return;
  }
  JsonDocument doc;
  if (online) {
    online = !deserializeJson(doc, job->response) && doc["parts"].is<JsonArrayConst>() &&
             doc["draft"].is<const char*>() && doc["phase"].is<const char*>() &&
             doc["revision"].is<int64_t>() && doc["offset"].is<int>() &&
             doc["total"].is<int>() && doc["base"].is<int>();
  }
  if (online) {
    auto parts = doc["parts"].as<JsonArrayConst>();
    const char* state = doc["phase"];
    const char* draft = doc["draft"];
    const bool ready = doc["microphoneReady"] | false;
    const int start = doc["offset"], count = doc["total"], oldest = doc["base"];
    size_t bytes = 0;
    int characters = 0;
    online = parts.size() <= MaxParts && strlen(state) < sizeof(phase) && strlen(draft) < DraftBytes &&
             oldest >= 0 && start >= oldest && start <= count;
    for (auto part : parts) {
      const char* role = part[0] | "";
      const char* value = part[1] | "";
      bytes += strlen(value);
      for (const char* p = value; *p; ++p)
        if ((static_cast<unsigned char>(*p) & 0xc0) != 0x80) ++characters;
      if (!*value || (strcmp(role, "codex") && strcmp(role, "you") && strcmp(role, "draft"))) online = false;
    }
    online = online && bytes < TextBytes && characters <= targetLimit && characters <= count - start;
    if (online) {
      const int64_t rev = doc["revision"];
      if (!hasChat || rev != revision || offset != start || targetLimit != windowLimit ||
          ready != microphoneReady || strcmp(state, phase)) {
        microphoneReady = ready;
        chatLocked = !strcmp(doc["errorKind"] | "", "locked");
        if (recordStarted && ready && !recordingReadyTimed && !strcmp(state, "listening")) {
          LOG_INF("Codex", "Home tap to microphone ready: %u ms", unsigned(millis() - recordStarted));
          recordingReadyTimed = true;
        }
        if (stopStarted && !strcmp(state, "review")) {
          LOG_INF("Codex", "Home stop tap to draft: %u ms", unsigned(millis() - stopStarted));
          stopStarted = 0;
        }
        const bool wasRunning = sendStarted && (sending || !strcmp(phase, "running"));
        const bool moving = !hasChat || start != offset;
        int length = 0;
        const int oldEnd = end;
        end = start + characters;
        job->partCount = 0;
        for (auto part : parts) {
          const char* role = part[0];
          const char* value = part[1];
          const size_t size = strlen(value);
          memcpy(job->text + length, value, size);
          length += size;
          auto speaker = !strcmp(role, "codex") ? Speaker::Codex : !strcmp(role, "you") ? Speaker::You : Speaker::Draft;
          job->parts[job->partCount++] = {static_cast<uint16_t>(length), speaker};
        }
        job->text[length] = 0;
        strcpy(job->draft, draft);
        strcpy(phase, state);
        revision = rev;
        offset = start;
        total = count;
        base = oldest;
        windowLimit = targetLimit;
        hasChat = true;
        sending = false;
        if (sendStarted && !firstTextSeen && !strcmp(phase, "running") && end > oldEnd &&
            job->partCount && job->parts[job->partCount - 1].speaker == Speaker::Codex) {
          LOG_INF("Codex", "Send to first reply text on reader: %u ms", unsigned(millis() - sendStarted));
          firstTextSeen = true;
        }
        if (wasRunning && strcmp(phase, "running")) {
          resultReceived = millis();
          resultAwaitingDisplay = true;
          LOG_INF("Codex", "Confirm to result received: %u ms", unsigned(resultReceived - sendStarted));
        }
        if (moving) firstLine = 0;
        layout(false);
        if (followLatest || previousChunk) firstLine = lastLine;
        previousChunk = false;
        requestUpdate();
      }
    }
  }
  if (online) {
    if (cancelRevision == revision && !strcmp(phase, "listening")) submit("discard");
    cancelRevision = -1;
    if (!strcmp(phase, "idle") || !strcmp(phase, "review")) nextPoll = millis() + 12000;
  }
  if (!online) nextPoll = millis() + (hasChat ? 1000 : 2000);
  if (wasOnline != online || first) requestUpdate();
}
CodexReaderActivity::Input CodexReaderActivity::readInput() {
  using B = MappedInputManager::Button;
  const bool up = mappedInput.wasReleased(B::Up);
  const bool down = mappedInput.wasReleased(B::Down);
  if (mappedInput.wasReleased(B::Back) || (up && mappedInput.getHeldTime() >= 600)) return Input::Back;
  if (mappedInput.wasReleased(B::Confirm) || (down && mappedInput.getHeldTime() >= 600)) return Input::Confirm;
  if (up || mappedInput.wasReleased(B::PageBack) || mappedInput.wasReleased(B::Left)) return Input::Previous;
  if (down || mappedInput.wasReleased(B::PageForward) || mappedInput.wasReleased(B::Right)) return Input::Next;
  int x, y, t, r, b, l;
  renderer.getOrientedViewableTRBL(&t, &r, &b, &l);
  const int width = renderer.getScreenWidth() - l - r;
  if (mappedInput.wasScreenTapped(x, y) && x >= l && x < l + width) {
    const int footer = renderer.getScreenHeight() - b - PickerFooterHeight;
    if (y >= footer && y < renderer.getScreenHeight() - b) {
      constexpr Input controls[]{Input::Picker, Input::Previous, Input::Next, Input::Confirm};
      constexpr Input listControls[]{Input::Picker, Input::PreviousPage, Input::NextPage, Input::Confirm};
      return (picker ? listControls : controls)[(x - l) * 4 / width];
    }
    if (picker && !busy && x >= l + PickerSide && x < l + width - PickerSide) {
      if (y >= t + PickerControlsTop && y < t + PickerRowsTop - 6) {
        const int split = l + width * 3 / 4;
        if (x < split - 3) return Input::Search;
        if (x >= split + 3) return Input::Refresh;
      }
      const int rowHeight = pickerRowHeight(t, footer);
      const int rowY = y - t - PickerRowsTop;
      if (listReady && rowY >= 0 && rowY < listCount * rowHeight && rowY % rowHeight < rowHeight - PickerRowGap) {
        const int row = rowY / rowHeight;
        selectedRow = row;
        return Input::Confirm;
      }
    }
    if (!busy && !picker && !followLatest && y >= t && y < t + 34 && x > l + width / 2) {
      followLatest = true;
      target = -1;
      targetLimit = Chunk;
      firstLine = lastLine;
      nextPoll = millis();
      requestUpdate();
    }
  }
  return Input::None;
}
bool CodexReaderActivity::handleHomeKeyTap() {
  RenderLock lock;
  if (picker || !active) return false;
  if (busy) {
    if (!job->action[0] && online) {
      pending = Input::Confirm;
      pendingRevision = revision;
    }
  } else {
    handle(Input::Confirm);
  }
  return true;
}

void CodexReaderActivity::handle(Input input) {
  if (picker) {
    if (input == Input::Back || input == Input::Picker) {
      if (searchQuery[0]) {
        searchQuery[0] = 0;
        loadPickerPage(beforeSearchOffset, beforeSearchRow);
      } else if (projectId[0]) {
        projectId[0] = projectTitle[0] = 0;
        loadPickerPage(projectsOffset, projectsRow);
      } else {
        finish();
      }
    } else if (active && input == Input::Search) {
      editSearch();
    } else if (active && input == Input::Refresh) {
      refreshCatalog = true;
      pickerStatus = tr(STR_CODEX_REFRESHING);
      submit();
      requestUpdate();
    } else if (listReady && input == Input::Confirm && listCount) {
      if (projectId[0] || searchQuery[0]) {
        submit("select");
      } else {
        const auto& entry = job->rows[selectedRow];
        strcpy(projectId, entry.id);
        strcpy(projectTitle, entry.title);
        projectsOffset = listOffset;
        projectsRow = selectedRow;
        loadPickerPage(0, 0);
      }
    } else if (listReady && (input == Input::PreviousPage || input == Input::NextPage)) {
      const int page = listOffset + (input == Input::NextPage ? PickerRows : -PickerRows);
      if (page >= 0 && page < listTotal) {
        loadPickerPage(page, 0);
      }
    } else if (listReady && input == Input::Next) {
      if (selectedRow + 1 < listCount) {
        ++selectedRow;
      } else if (listOffset + listCount < listTotal) {
        loadPickerPage(listOffset + listCount, 0);
      }
      requestUpdate();
    } else if (listReady && input == Input::Previous) {
      if (selectedRow > 0) {
        --selectedRow;
      } else if (listOffset > 0) {
        loadPickerPage(std::max(0, listOffset - PickerRows), PickerRows - 1);
      }
      requestUpdate();
    }
    return;
  }
  if (input == Input::Picker) {
    if (online && (!strcmp(phase, "review") || !strcmp(phase, "listening") || !strcmp(phase, "transcribing"))) {
      pickerAfterDiscard = true;
      submit("discard");
    } else {
      openPicker();
    }
    return;
  }
  if (input == Input::Back) {
    if (online && (!strcmp(phase, "review") || !strcmp(phase, "listening") || !strcmp(phase, "transcribing")))
      submit("discard");
    else
      finish();
  } else if (online && input == Input::Confirm) {
    if (!strcmp(phase, "review") && displayedRevision == revision)
      submit("send");
    else if (!strcmp(phase, "listening"))
      submit("stop");
    else if (!strcmp(phase, "idle") || !strcmp(phase, "error"))
      submit("record");
  } else if (input == Input::Previous || input == Input::Next) {
    scroll(input == Input::Next ? 3 : -3);
  }
}

void CodexReaderActivity::scroll(int lines) {
  if (!hasChat || !lines) return;
  if (lines > 0) {
    if (firstLine < lastLine) {
      firstLine = std::min(firstLine + lines, lastLine);
      if (firstLine == lastLine && end == total) {
        followLatest = true;
        target = -1;
        targetLimit = Chunk;
      }
      requestUpdate();
    } else if (online && end < total) {
      target = end;
      targetLimit = Chunk;
      submit();
    } else if (online) {
      followLatest = true;
      target = -1;
      targetLimit = Chunk;
      submit();
    }
  } else {
    if (firstLine > 0) {
      followLatest = false;
      target = offset;
      targetLimit = windowLimit;
      firstLine = std::max(0, firstLine + lines);
      requestUpdate();
    } else if (online && offset > base) {
      followLatest = false;
      target = std::max(base, offset - Chunk);
      targetLimit = offset - target;
      previousChunk = true;
      submit();
    }
  }
}
void CodexReaderActivity::dragScroll() {
  int x, y, top, right, bottom, left;
  renderer.getOrientedViewableTRBL(&top, &right, &bottom, &left);
  const int endOfContent =
      renderer.getScreenHeight() - bottom - (picker ? PickerFooterHeight + PickerStatusHeight : 98);
  if (picker || hasChat) {
    int sx, sy, ex, ey;
    MappedInputManager::SwipeDir direction;
    if (!busy && !dragMoved && mappedInput.wasSwipeWithPoints(direction, sx, sy, ex, ey) &&
        sy >= top + (picker ? PickerRowsTop : 36) && sy < endOfContent &&
        (direction == MappedInputManager::SwipeDir::Up || direction == MappedInputManager::SwipeDir::Down)) {
      if (picker) handle(ey < sy ? Input::NextPage : Input::PreviousPage);
      else scroll(std::clamp((sy - ey) / 24, -6, 6));
      dragging = false;
      return;
    }
  }
  if (picker || !hasChat) return;
  if (mappedInput.wasScreenTouchDown(x, y)) {
    dragging = y >= top + 36 && y < endOfContent;
    dragMoved = false;
    dragY = y;
  }
  if (mappedInput.wasScreenTouchReleased()) dragging = false;
  if (!dragging || busy || !mappedInput.isScreenTouchHeld(x, y)) return;
  const int lines = (dragY - y) / 24;
  if (lines && millis() - lastDragRefresh >= 180) {
    lastDragRefresh = millis();
    dragY = y;
    dragMoved = true;
    scroll(std::clamp(lines, -6, 6));
  }
}

void CodexReaderActivity::loop() {
  RenderLock lock;
  auto input = readInput();
  dragScroll();
  if (busy && input == Input::Back && !strcmp(job->action, "record")) {
    cancelRecording = true;
    input = Input::None;
  }
  if (busy && input != Input::None) {
    const bool pickerBack = picker && (input == Input::Back || input == Input::Picker);
    if (pickerBack && !projectId[0] && !searchQuery[0] && !job->action[0]) {
      finish();
      return;
    }
    if (!job->action[0] && (!picker || pickerBack) && (pending == Input::None || pickerBack || input == Input::Back)) {
      pending = input;
      pendingRevision = revision;
    }
    input = Input::None;
  }
  if (busy && job->done.load(std::memory_order_acquire)) {
    consume();
    if ((online || picker) && (pendingRevision == revision || pending != Input::Confirm))
      input = pending;
    pending = Input::None;
  }
  if (busy) return;
  if (input != Input::None) {
    handle(input);
    return;
  }
  if (active && (!picker || !listReady || catalogRefreshing) && int32_t(millis() - nextPoll) >= 0) submit();
}
void CodexReaderActivity::layout(bool draw) {
  int t, r, b, l;
  renderer.getOrientedViewableTRBL(&t, &r, &b, &l);
  const int available = renderer.getScreenWidth() - l - r;
  const int bubbleWidth = available * 4 / 5;
  const int width = bubbleWidth - 24;
  const int lineHeight = std::max(1, renderer.getLineHeight(UI_10_FONT_ID)) + 10;
  const int top = t + lineHeight + 12;
  const int rows = std::max(1, (renderer.getScreenHeight() - b - top - 98) / lineHeight);
  const char* text = job->text;
  char line[256];
  if (!draw || job->measuredWidth != width) {
    job->measuredWidth = width;
    job->lineCount = 0;
    int pos = 0;
    for (int part = 0; part < job->partCount; ++part) {
      int endOfPart = job->parts[part].end;
      job->lineStarts[job->lineCount++] = pos;  // The sender label occupies a row.
      while (pos < endOfPart) {
        job->lineStarts[job->lineCount++] = pos;
        int n = 0, lastSpace = -1;
        while (pos < endOfPart && text[pos] != '\n') {
          int end = pos + 1;
          while (end < endOfPart && (static_cast<unsigned char>(text[end]) & 0xc0) == 0x80) ++end;
          if (n + end - pos >= static_cast<int>(sizeof(line))) break;
          memcpy(line + n, text + pos, end - pos);
          line[n + end - pos] = 0;
          // Usually measure once per word. Fall back to glyph boundaries for long unbroken tokens.
          const bool boundary = end == endOfPart || text[end] == ' ' || text[end] == '\n';
          if (n && (lastSpace < 0 || boundary) && renderer.getTextWidth(UI_10_FONT_ID, line) > width) {
            if (lastSpace > 0) pos = lastSpace;
            break;
          }
          n += end - pos;
          pos = end;
          if (line[n - 1] == ' ') lastSpace = pos;
        }
        if (pos < endOfPart && text[pos] == '\n') ++pos;
      }
    }
    job->lineStarts[job->lineCount] = pos;
  }
  lastLine = std::max(0, job->lineCount - rows);
  firstLine = std::min(firstLine, lastLine);
  if (!draw) return;
  const int stop = std::min(job->lineCount, firstLine + rows);
  int part = 0;
  for (int i = firstLine; i < stop;) {
    while (job->lineStarts[i] >= job->parts[part].end) ++part;
    const Speaker speaker = job->parts[part].speaker;
    const bool left = speaker == Speaker::Codex;
    const int x = left ? l + 8 : l + available - bubbleWidth - 8;
    int after = i + 1;
    while (after < stop && job->lineStarts[after] < job->parts[part].end) ++after;
    const int y = top + (i - firstLine) * lineHeight;
    const bool dark = speaker == Speaker::You || (speaker == Speaker::Draft && sending);
    const int bubbleHeight = (after - i) * lineHeight - 7;
    if (dark) renderer.fillRoundedRect(x, y, bubbleWidth, bubbleHeight, 7, Black);
    else renderer.drawRoundedRect(x, y, bubbleWidth, bubbleHeight, 1, 7, true);
    for (; i < after; ++i) {
      int start = job->lineStarts[i], length = job->lineStarts[i + 1] - start;
      int textY = top + (i - firstLine) * lineHeight + 2;
      if (!length) {
        const char* label = left ? tr(STR_CODEX_READER) :
          (speaker == Speaker::Draft && !sending ? tr(STR_CODEX_DRAFT) : tr(STR_CODEX_YOU));
        renderer.drawText(SMALL_FONT_ID, x + 10, textY, label, !dark, EpdFontFamily::BOLD);
        continue;
      }
      while (length && (text[start + length - 1] == '\n' || text[start + length - 1] == ' ')) --length;
      memcpy(line, text + start, length);
      line[length] = 0;
      renderer.drawText(UI_10_FONT_ID, x + 10, textY, line, !dark);
    }
  }
}
void CodexReaderActivity::renderPicker(int top, int left, int right, int bottom) {
  const int width = renderer.getScreenWidth() - left - right;
  const int footer = renderer.getScreenHeight() - bottom - PickerFooterHeight;
  const int controlTop = top + PickerControlsTop;
  const int controlHeight = PickerRowsTop - PickerControlsTop - 6;
  const int split = left + width * 3 / 4;
  const int searchWidth = split - 3 - (left + PickerSide);
  const int refreshWidth = left + width - PickerSide - (split + 3);
  renderer.drawRoundedRect(left + PickerSide, controlTop, searchWidth, controlHeight, 1, 6, true);
  renderer.drawRoundedRect(split + 3, controlTop, refreshWidth, controlHeight, 1, 6, true);
  const auto drawControl = [&](int x, int controlWidth, const char* label, bool centered) {
    const auto text = renderer.truncatedText(SMALL_FONT_ID, label, controlWidth - 16);
    const auto bounds = renderer.getTextVerticalBounds(SMALL_FONT_ID, text.c_str());
    const int textX = centered ? x + (controlWidth - renderer.getTextWidth(SMALL_FONT_ID, text.c_str())) / 2 : x + 8;
    renderer.drawText(SMALL_FONT_ID, textX, controlTop + (controlHeight - bounds.top - bounds.bottom) / 2,
                      text.c_str());
  };
  drawControl(left + PickerSide, searchWidth, searchQuery[0] ? searchQuery : tr(STR_SEARCH), false);
  drawControl(split + 3, refreshWidth, tr(STR_CODEX_REFRESH), true);

  const int rowHeight = pickerRowHeight(top, footer);
  const int bubbleHeight = rowHeight - PickerRowGap;
  for (int row = 0; listReady && row < listCount; ++row) {
    const auto& entry = job->rows[row];
    const int y = top + PickerRowsTop + row * rowHeight;
    renderer.fillRoundedRect(left + PickerSide, y, width - 2 * PickerSide, bubbleHeight, 6, Color::LightGray);
    if (row == selectedRow)
      renderer.drawRoundedRect(left + PickerSide, y, width - 2 * PickerSide, bubbleHeight, 2, 6, true);
    const auto title = renderer.truncatedText(UI_10_FONT_ID, entry.title, width - 36);
    const auto titleBounds = renderer.getTextVerticalBounds(UI_10_FONT_ID, title.c_str());
    const bool showSubtitle = entry.project[0] && (!projectId[0] || searchQuery[0]);
    const auto subtitle = renderer.truncatedText(SMALL_FONT_ID, showSubtitle ? entry.project : "", width - 36);
    const auto subtitleBounds = renderer.getTextVerticalBounds(SMALL_FONT_ID, subtitle.c_str());
    constexpr int lineGap = 3;
    const int titleHeight = titleBounds.bottom - titleBounds.top;
    const int subtitleHeight = subtitle.empty() ? 0 : lineGap + subtitleBounds.bottom - subtitleBounds.top;
    const int textTop = y + (bubbleHeight - titleHeight - subtitleHeight) / 2;
    renderer.drawText(UI_10_FONT_ID, left + 16, textTop - titleBounds.top, title.c_str());
    if (!subtitle.empty())
      renderer.drawText(SMALL_FONT_ID, left + 16, textTop + titleHeight + lineGap - subtitleBounds.top,
                        subtitle.c_str());
  }
  const char* status = pickerStatus;
  if (!status && !listReady) status = tr(STR_CODEX_CHATS_LOADING);
  if (!status && !listCount) status = searchQuery[0] ? tr(STR_CODEX_NO_MATCHES) : tr(STR_CODEX_NO_CHATS);
  if (status) {
    const auto line = renderer.truncatedText(SMALL_FONT_ID, status, width - 20);
    renderer.drawText(SMALL_FONT_ID, left + 10, footer - PickerStatusHeight, line.c_str());
  } else if (listReady && listTotal) {
    char range[40];
    snprintf(range, sizeof(range), "%d-%d / %d", listOffset + 1, listOffset + listCount, listTotal);
    renderer.drawText(SMALL_FONT_ID, left + 10, footer - PickerStatusHeight, range);
  }
}

void CodexReaderActivity::render(RenderLock&&) {
  int t, r, b, l;
  renderer.getOrientedViewableTRBL(&t, &r, &b, &l);
  renderer.clearScreen();
  const int width = renderer.getScreenWidth() - l - r;
  if (picker && active) {
    const char* heading = searchQuery[0] ? tr(STR_SEARCH) : (projectId[0] ? projectTitle : tr(STR_CODEX_PROJECTS));
    const auto title = renderer.truncatedText(UI_10_FONT_ID, heading, width - 20);
    renderer.drawText(UI_10_FONT_ID, l + 10, t + 4, title.c_str());
  } else {
    renderer.drawText(UI_10_FONT_ID, l + 10, t + 4, tr(STR_CODEX_READER));
  }
  const char* status = online ? hint(phase) : (tried ? tr(STR_CODEX_OFFLINE) : tr(STR_CODEX_LOADING));
  switch (startError) {
    case StartError::Bluetooth:
      status = tr(STR_BLE_CACHE_RADIO);
      break;
    case StartError::Memory:
      status = tr(STR_MEMORY_ERROR);
      break;
    case StartError::Pairing:
      status = tr(STR_CODEX_CONFIG);
      break;
    case StartError::None:
      break;
  }
  if (!picker && hasChat) layout(true);
  if (!picker && !followLatest) {
    const char* label = tr(STR_CODEX_LATEST);
    renderer.drawText(UI_10_FONT_ID, renderer.getScreenWidth() - r - 10 - renderer.getTextWidth(UI_10_FONT_ID, label),
                      t + 4, label);
  }
  const int footer = renderer.getScreenHeight() - b - PickerFooterHeight;
  const int composer = footer - 52;
  if (picker && active) {
    renderPicker(t, l, r, b);
  } else {
    renderer.drawRoundedRect(l + 8, composer, width - 16, 48, 1, 7, true);
    const bool reviewing = hasChat && !strcmp(phase, "review") && !sending;
    if (online && !strcmp(phase, "listening") && !microphoneReady) status = tr(STR_CODEX_MIC_STARTING);
    if (online && chatLocked && !strcmp(phase, "error")) status = tr(STR_CODEX_CHAT_ERROR);
    const char* composerText = reviewing ? job->draft : (sending ? tr(STR_CODEX_SENDING) : status);
    const auto preview = renderer.truncatedText(UI_10_FONT_ID, composerText, width - 36);
    renderer.drawText(UI_10_FONT_ID, l + 18, composer + 4, preview.c_str());
    if (reviewing)
      renderer.drawText(SMALL_FONT_ID, l + 18, composer + 25, tr(STR_CODEX_REVIEW));
  }
  const char* labels[]{tr(STR_BACK), tr(STR_DIR_LEFT), tr(STR_DIR_RIGHT), tr(STR_CONFIRM)};
  for (int i = 0; i < 4; ++i) {
    int center = l + (2 * i + 1) * width / 8;
    renderer.drawText(SMALL_FONT_ID, center - renderer.getTextWidth(SMALL_FONT_ID, labels[i]) / 2, footer + 10,
                      labels[i]);
  }
  renderer.displayBuffer();
  if (resultAwaitingDisplay) {
    LOG_INF("Codex", "Result received to screen refresh: %u ms", unsigned(millis() - resultReceived));
    resultAwaitingDisplay = false;
    sendStarted = 0;
  }
  displayedRevision = online ? revision : -1;
}
#endif
