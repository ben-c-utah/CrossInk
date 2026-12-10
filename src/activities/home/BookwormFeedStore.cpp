#include "BookwormFeedStore.h"

#if CROSSINK_HOME_PET && !defined(SIMULATOR)
#include <HalStorage.h>
#include <Logging.h>
#include <esp_random.h>

#include <array>
#include <cstdio>
#include <cstring>
#include <string_view>

#include "BookwormFeedSelection.h"
#include "CrossPointSettings.h"
#include "CrossPointState.h"

namespace {
using BookwormFeed::Span;
using State = BookwormFeedStore::State;
constexpr size_t MaxRanges = 64;
constexpr size_t MaxCoverage = 8192;
constexpr size_t ExcerptLimit = 2048;
constexpr size_t TextBudget = 48000;
constexpr char PendingName[] = "pending.feed";

struct Record {
  Span span;
  uint32_t textSize;
};

struct Pick {
  Record record;
  uint32_t textOffset;
  char filename[24];
};

struct Selection {
  size_t count = 0;
  std::array<Pick, MaxRanges> picks;
};

uint32_t readUint32(const uint8_t* data) {
  return uint32_t(data[0]) | (uint32_t(data[1]) << 8) | (uint32_t(data[2]) << 16) | (uint32_t(data[3]) << 24);
}

void writeUint32(uint8_t* data, uint32_t value) {
  for (int i = 0; i < 4; ++i) data[i] = static_cast<uint8_t>(value >> (i * 8));
}

bool readMagic(FsFile& file, const char* expected) {
  char header[4];
  return file.read(header, sizeof(header)) == sizeof(header) && memcmp(header, expected, sizeof(header)) == 0;
}

bool readRecord(FsFile& file, Record& record) {
  uint8_t data[16];
  if (file.read(data, sizeof(data)) != sizeof(data)) return false;
  record = {{readUint32(data), readUint32(data + 4), readUint32(data + 8)}, readUint32(data + 12)};
  return record.span.spine <= UINT16_MAX && record.span.start < record.span.end && record.textSize != 0 &&
         record.textSize <= ExcerptLimit && record.textSize <= file.fileSize() - file.position();
}

bool writeRecord(FsFile& file, const Record& record) {
  uint8_t data[16];
  writeUint32(data, record.span.spine);
  writeUint32(data + 4, record.span.start);
  writeUint32(data + 8, record.span.end);
  writeUint32(data + 12, record.textSize);
  return file.write(data, sizeof(data)) == sizeof(data);
}

template <typename Visitor>
bool visitFiles(const char* folder, std::string_view suffix, Visitor&& visit) {
  FsFile directory = Storage.open(folder);
  if (!directory.isDirectory()) {
    directory.close();
    return false;
  }

  for (auto file = directory.openNextFile(); file; file = directory.openNextFile()) {
    char name[48]{};
    const size_t size = file.getName(name, sizeof(name));
    if (size < sizeof(name) && !file.isDirectory() && std::string_view(name, size).ends_with(suffix) &&
        !visit(file, name)) {
      file.close();
      directory.close();
      return false;
    }
    file.close();
  }
  const bool readAll = !directory.iterationFailed();
  directory.close();
  return readAll;
}

void mergeCoverage(Span* coverage, size_t& count) {
  std::sort(coverage, coverage + count, BookwormFeed::before);
  size_t write = 0;
  for (size_t i = 0; i < count; ++i) {
    if (write && coverage[write - 1].spine == coverage[i].spine && coverage[write - 1].end >= coverage[i].start) {
      coverage[write - 1].end = std::max(coverage[write - 1].end, coverage[i].end);
    } else {
      coverage[write++] = coverage[i];
    }
  }
  count = write;
}

bool copyText(FsFile& file, FsFile& destination, size_t left) {
  std::array<uint8_t, 192> chunk;
  while (left) {
    const size_t size = std::min(left, chunk.size());
    if (file.read(chunk.data(), size) != static_cast<int>(size)) return false;
    if (destination.write(chunk.data(), size) != size) return false;
    left -= size;
  }
  return true;
}

State failed(const char* reason) {
  LOG_ERR("WORM", "%s", reason);
  return State::Error;
}
}  // namespace

BookwormFeedStore::State BookwormFeedStore::load(const char* epubPath) {
  pages = 0;
  const auto lastHeld = held;
  held = {};
  selection.reset();
  if (!epubPath || !*epubPath) return State::Empty;
  // The Bookworm screen owns these bounded PSRAM workspaces. Coverage can be
  // much larger than the main task's stack and is released after selection.
  auto bytes = makePsramByteBufferNoThrow(sizeof(Span) * MaxCoverage);
  if (!bytes) return failed("Cannot allocate Bookworm range workspace");
  if (!BookwormReadJournal::bookFolder(epubPath, folder, bytes.get())) return State::Error;
  if (!Storage.exists(folder)) return State::Empty;

  char path[64];
  std::snprintf(path, sizeof(path), "%s/%s", folder, PendingName);
  if (Storage.exists(path)) return State::Pending;

  auto* coverage = reinterpret_cast<Span*>(bytes.get());
  size_t covered = 0;
  auto readCompleted = [&](FsFile& file, const char* filename) {
        const bool marked = std::string_view(filename).ends_with(".held");
        if (strlen(filename) == (marked ? 37 : 36)) {
          SavedMeal candidate{};
          std::memcpy(candidate.folder, folder, sizeof(folder));
          std::memcpy(candidate.id, filename, 32);
          char art[SavedMeal::PathBytes];
          candidate.artworkPath(art);
          const bool afterLast = strcmp(candidate.id, lastHeld.id) > 0;
          const bool selectedAfter = strcmp(held.id, lastHeld.id) > 0;
          if ((marked || !Storage.exists(art)) &&
              (!held.id[0] || (afterLast && !selectedAfter) ||
               (afterLast == selectedAfter && strcmp(candidate.id, held.id) < 0))) {
            candidate.archived = true;
            held = candidate;
          }
        }
        if (!readMagic(file, "BWF1") || !file.seekCur(16)) return false;
        while (file.position() < file.fileSize()) {
          Record record{};
          if (!readRecord(file, record) || !file.seekCur(record.textSize)) return false;
          if (covered == MaxCoverage) mergeCoverage(coverage, covered);
          if (covered == MaxCoverage) return false;
          std::construct_at(coverage + covered++, record.span);
        }
        return true;
      };
  if (!visitFiles(folder, ".fed", readCompleted) || !visitFiles(folder, ".held", readCompleted)) {
    return failed("Cannot read completed Bookworm feeds");
  }
  mergeCoverage(coverage, covered);

  selection = makePsramByteBufferNoThrow(sizeof(Selection));
  if (!selection) return failed("Cannot allocate Bookworm selection");
  auto& chosen = *std::construct_at(reinterpret_cast<Selection*>(selection.get()));
  size_t bytesUsed = 0;
  if (!visitFiles(folder, ".read", [&](FsFile& file, const char* name) {
        if (strlen(name) >= sizeof(Pick::filename)) return false;
        if (!readMagic(file, "BWR1")) return false;
        while (file.position() < file.fileSize() && chosen.count < MaxRanges) {
          Record record{};
          if (!readRecord(file, record)) return false;
          const auto textOffset = static_cast<uint32_t>(file.position());
          if (!file.seekCur(record.textSize)) return false;
          const auto firstNew = chosen.count;
          BookwormFeed::forEachUnfedSpan(record.span, coverage, covered, [&](const Span& remaining) {
            if (chosen.count == MaxRanges || bytesUsed + record.textSize > TextBudget ||
                covered + chosen.count - firstNew == MaxCoverage) {
              return false;
            }
            auto& pick = chosen.picks[chosen.count++];
            pick.record = {remaining, record.textSize};
            pick.textOffset = textOffset;
            std::snprintf(pick.filename, sizeof(pick.filename), "%s", name);
            bytesUsed += record.textSize;
            return true;
          });
          if (chosen.count != firstNew) {
            ++pages;
            for (size_t i = firstNew; i < chosen.count; ++i) {
              std::construct_at(coverage + covered++, chosen.picks[i].record.span);
            }
            mergeCoverage(coverage, covered);
          }
        }
        return true;
      })) {
    selection.reset();
    pages = 0;
    return failed("Cannot read Bookworm reading evidence");
  }
  if (!pages) {
    selection.reset();
    return State::Empty;
  }
  std::sort(chosen.picks.begin(), chosen.picks.begin() + chosen.count,
            [](const Pick& a, const Pick& b) { return BookwormFeed::before(a.record.span, b.record.span); });
  return State::Available;
}

BookwormFeedStore::State BookwormFeedStore::queue() {
  char pending[64], staging[64];
  std::snprintf(pending, sizeof(pending), "%s/%s", folder, PendingName);
  std::snprintf(staging, sizeof(staging), "%s/feed.tmp", folder);
  if (Storage.exists(pending)) return State::Pending;
  if (!selection || !pages) return State::Empty;

  const auto& chosen = *reinterpret_cast<const Selection*>(selection.get());
  FsFile output;
  if (!Storage.openFileForWrite("WORM", staging, output)) return failed("Cannot open Bookworm feed for writing");
  uint8_t id[16];
  esp_fill_random(id, sizeof(id));
  bool ok = output.write("BWF1", 4) == 4 && output.write(id, sizeof(id)) == sizeof(id);
  for (size_t i = 0; ok && i < chosen.count; ++i) {
    const auto& pick = chosen.picks[i];
    char path[76];
    std::snprintf(path, sizeof(path), "%s/%s", folder, pick.filename);
    FsFile source;
    ok = Storage.openFileForRead("WORM", path, source) && source.seekSet(pick.textOffset) &&
         writeRecord(output, pick.record) && copyText(source, output, pick.record.textSize);
    source.close();
  }
  const bool synced = ok && output.sync();
  const bool closed = output.close();
  if (!synced || !closed || !Storage.rename(staging, pending)) {
    return failed("Cannot commit Bookworm feed");
  }
  selection.reset();
  pages = 0;
  return State::Pending;
}

const char* BookwormFeedStore::SavedMeal::book() const {
  const char* slash = std::strrchr(folder, '/');
  return slash ? slash + 1 : "";
}

void BookwormFeedStore::SavedMeal::requestPath(char (&path)[PathBytes]) const {
  std::snprintf(path, sizeof(path), "%s/%s", folder, PendingName);
}

void BookwormFeedStore::SavedMeal::artworkPath(char (&path)[PathBytes]) const {
  std::snprintf(path, sizeof(path), "%s/%s.png", folder, id);
}

void BookwormFeedStore::SavedMeal::archivePath(char (&path)[PathBytes]) const {
  std::snprintf(path, sizeof(path), "%s/%s.fed", folder, id);
}

bool BookwormFeedStore::readSavedMeal(SavedMeal& meal) const {
  if (!*folder) return false;
  std::memcpy(meal.folder, folder, sizeof(folder));
  char path[SavedMeal::PathBytes];
  meal.requestPath(path);
  FsFile file;
  if (!Storage.openFileForRead("WORM", path, file)) return false;
  uint8_t id[16];
  const bool valid = file.fileSize() > 36 && readMagic(file, "BWF1") && file.read(id, sizeof(id)) == sizeof(id);
  file.close();
  if (!valid) {
    LOG_ERR("WORM", "Invalid saved meal");
    return false;
  }
  constexpr char hex[] = "0123456789abcdef";
  for (size_t i = 0; i < sizeof(id); ++i) {
    meal.id[2 * i] = hex[id[i] >> 4];
    meal.id[2 * i + 1] = hex[id[i] & 15];
  }
  meal.id[32] = '\0';
  return true;
}

bool BookwormFeedStore::installArtwork(const SavedMeal& meal) {
  char path[SavedMeal::PathBytes];
  meal.artworkPath(path);
  if (!Storage.exists(path)) return false;

  const auto oldMode = SETTINGS.sleepScreen;
  const bool follow = APP_STATE.bookwormArtworkPath.empty() ||
      (APP_STATE.favoriteSleepImagePath == APP_STATE.bookwormArtworkPath && oldMode == CrossPointSettings::SLEEP_SCREEN_MODE::OVERLAY);
  if (follow && oldMode != CrossPointSettings::SLEEP_SCREEN_MODE::OVERLAY) {
    SETTINGS.sleepScreen = CrossPointSettings::SLEEP_SCREEN_MODE::OVERLAY;
    if (!SETTINGS.saveToFile()) {
      SETTINGS.sleepScreen = oldMode;
      LOG_ERR("WORM", "Cannot enable Page Overlay");
      return false;
    }
  }
  // The prior image stays on disk. Only a verified file can become the new
  // favorite, and an unsuccessful settings save leaves the meal retryable.
  auto previous = std::move(APP_STATE.bookwormArtworkPath);
  APP_STATE.bookwormArtworkPath = path;
  const auto oldFavorite = APP_STATE.favoriteSleepImagePath;
  if (follow) APP_STATE.favoriteSleepImagePath = path;
  if (!APP_STATE.saveToFile()) {
    APP_STATE.bookwormArtworkPath = std::move(previous);
    APP_STATE.favoriteSleepImagePath = oldFavorite;
    if (SETTINGS.sleepScreen != oldMode) {
      SETTINGS.sleepScreen = oldMode;
      if (!SETTINGS.saveToFile()) LOG_ERR("WORM", "Cannot restore prior sleep mode");
    }
    LOG_ERR("WORM", "Cannot select Bookworm's new artwork");
    return false;
  }

  if (meal.archived) {
    char marked[SavedMeal::PathBytes], done[SavedMeal::PathBytes];
    std::snprintf(marked, sizeof(marked), "%s/%s.held", meal.folder, meal.id);
    meal.archivePath(done);
    return Storage.exists(done) || Storage.rename(marked, done);
  }
  return archiveMeal(meal, false);
}

bool BookwormFeedStore::archiveMeal(const SavedMeal& meal, bool heldForReview) {
  char path[SavedMeal::PathBytes];
  char done[SavedMeal::PathBytes];
  meal.archivePath(done);
  meal.requestPath(path);
  if (heldForReview) std::snprintf(done, sizeof(done), "%s/%s.held", meal.folder, meal.id);
  if (meal.archived) return true;
  if (!Storage.rename(path, done)) {
    LOG_ERR("WORM", "Cannot archive Bookworm's completed meal");
    return false;
  }
  return true;
}
#endif
