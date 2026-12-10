#include "BookwormReadJournal.h"

#if CROSSINK_HOME_PET && !defined(SIMULATOR)
#include <HalStorage.h>
#include <Logging.h>
#include <mbedtls/sha256.h>
#include <esp_random.h>

#include <cstdio>
#include <cstring>

#include "Epub/Page.h"
#include "Epub/Section.h"
#include "Epub/blocks/TextBlock.h"

namespace {
constexpr char Root[] = "/.bookworm";
constexpr char Header[] = "BWR1";

bool editionId(const char* path, uint8_t (&digest)[32], uint8_t* chunk) {
  FsFile book;
  if (!Storage.openFileForRead("WORM", path, book)) return false;
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  bool ok = mbedtls_sha256_starts(&sha, 0) == 0;
  size_t remaining = book.fileSize();
  while (ok && remaining != 0) {
    const size_t count = remaining < BookwormReadJournal::HashScratchBytes ? remaining
                                                                          : BookwormReadJournal::HashScratchBytes;
    ok = book.read(chunk, count) == static_cast<int>(count) && mbedtls_sha256_update(&sha, chunk, count) == 0;
    remaining -= count;
  }
  ok = ok && mbedtls_sha256_finish(&sha, digest) == 0;
  mbedtls_sha256_free(&sha);
  book.close();
  return ok;
}

void put32(uint8_t* out, uint32_t value) {
  for (int i = 0; i < 4; ++i) out[i] = static_cast<uint8_t>(value >> (8 * i));
}
}  // namespace

bool BookwormReadJournal::bookFolder(const char* epubPath, char (&folder)[FolderBytes], uint8_t* hashScratch) {
  uint8_t digest[32];
  if (!editionId(epubPath, digest, hashScratch)) {
    LOG_ERR("WORM", "Cannot identify EPUB edition for reading journal");
    return false;
  }
  constexpr char Hex[] = "0123456789abcdef";
  auto* name = folder + std::snprintf(folder, sizeof(folder), "%s/", Root);
  for (int i = 0; i < 16; ++i) {
    name[i * 2] = Hex[digest[i] >> 4];
    name[i * 2 + 1] = Hex[digest[i] & 15];
  }
  name[32] = '\0';
  return true;
}

void BookwormReadJournal::open(const char* epubPath) {
  // One bounded PSRAM allocation holds a displayed excerpt and a write batch
  // so rendering and page turns can reuse it without growing the reader heap.
  buffer = makePsramByteBufferNoThrow(ExcerptBytes + BatchBytes);
  if (!buffer) {
    LOG_ERR("WORM", "Cannot allocate reading journal scratch");
    return;
  }
  if (!bookFolder(epubPath, folder, buffer.get())) {
    buffer.reset();
    return;
  }
  if (!Storage.ensureDirectoryExists(Root) || !Storage.ensureDirectoryExists(folder)) {
    LOG_ERR("WORM", "Cannot create reading journal directory");
    buffer.reset();
  }
}

void BookwormReadJournal::capture(const Page& page, const Section& section, int spine, int renderedPage) {
  discardPage();
  if (!buffer || spine < 0 || spine > UINT16_MAX || renderedPage < 0 || renderedPage >= UINT16_MAX) return;
  const auto start = section.getVisibleTextOffsetForPage(renderedPage);
  const auto next = renderedPage + 1 < section.pageCount
                        ? section.getVisibleTextOffsetForPage(renderedPage + 1)
                        : ((!section.isPartial() && !section.isBuilding()) ? std::optional<uint32_t>(UINT32_MAX)
                                                                          : std::nullopt);
  if (!start || !next || *start >= *next) return;
  displayed = {static_cast<uint32_t>(spine), *start, *next};
  pageIndex = renderedPage;
  page.forEachTextLine(
      [](const PageTextLine& line, void* opaque) {
        auto& self = *static_cast<BookwormReadJournal*>(opaque);
        const auto& block = *line.block;
        for (uint16_t word = 0; word < block.wordCount(); ++word) {
          const size_t size = block.wordTextLen(word);
          if (!size) continue;
          if (self.textSize + size + 1 > ExcerptBytes) return false;
          if (self.textSize) self.buffer[self.textSize++] = ' ';
          std::memcpy(self.buffer.get() + self.textSize, block.wordText(word), size);
          self.textSize += size;
        }
        return true;
      },
      this);
}

void BookwormReadJournal::advance(int spine, int displayedPage) {
  if (!textSize || spine < 0 || static_cast<uint32_t>(spine) != displayed.spine || displayedPage != pageIndex) return;
  constexpr size_t recordHeader = 16;
  if (batchSize + recordHeader + textSize > BatchBytes) flush();
  if (batchSize + recordHeader + textSize <= BatchBytes) {
    uint8_t* record = buffer.get() + ExcerptBytes + batchSize;
    put32(record, displayed.spine);
    put32(record + 4, displayed.start);
    put32(record + 8, displayed.end);
    put32(record + 12, static_cast<uint32_t>(textSize));
    std::memcpy(record + recordHeader, buffer.get(), textSize);
    batchSize += recordHeader + textSize;
  } else {
    LOG_ERR("WORM", "Reading journal batch is full after a write failure");
  }
  discardPage();
}

void BookwormReadJournal::flush() {
  if (!batchSize) return;
  char staging[65];
  char committed[75];
  std::snprintf(staging, sizeof(staging), "%s/pending.tmp", folder);
  do {
    std::snprintf(committed, sizeof(committed), "%s/%08lx%08lx.read", folder, static_cast<unsigned long>(esp_random()),
                  static_cast<unsigned long>(esp_random()));
  } while (Storage.exists(committed));
  FsFile file;
  if (!Storage.openFileForWrite("WORM", staging, file)) return;
  const bool stored = file.write(Header, sizeof(Header) - 1) == sizeof(Header) - 1 &&
                      file.write(buffer.get() + ExcerptBytes, batchSize) == batchSize && file.sync();
  const bool closed = file.close();
  if (!stored || !closed || !Storage.rename(staging, committed)) {
    LOG_ERR("WORM", "Cannot commit reading journal batch");
    return;
  }
  batchSize = 0;
}

void BookwormReadJournal::close() {
  flush();
  discardPage();
  batchSize = 0;
  buffer.reset();
}
#endif
