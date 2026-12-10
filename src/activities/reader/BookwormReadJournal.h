#pragma once

#include <AppCapabilities.h>

#if CROSSINK_HOME_PET && !defined(SIMULATOR)
#include <Memory.h>

#include <cstddef>
#include <cstdint>

class Page;
class Section;

// Records evidence from displayed pages. Feed jobs consume unions of these
// spans; a reread can provide evidence for the same span without earning food.
class BookwormReadJournal {
 public:
  static constexpr size_t FolderBytes = 48;
  static constexpr size_t HashScratchBytes = 4096;
  static bool bookFolder(const char* epubPath, char (&folder)[FolderBytes], uint8_t* hashScratch);

  void open(const char* epubPath);
  void capture(const Page& page, const Section& section, int spine, int renderedPage);
  void discardPage() { textSize = 0; }
  void advance(int spine, int displayedPage);
  void flush();
  void close();

 private:
  static constexpr size_t ExcerptBytes = 2048;
  static constexpr size_t BatchBytes = 8192;
  struct Span {
    uint32_t spine = 0;
    uint32_t start = 0;
    uint32_t end = 0;
  };

  HeapByteBuffer buffer;
  char folder[FolderBytes]{};
  Span displayed;
  int pageIndex = -1;
  size_t textSize = 0;
  size_t batchSize = 0;
};
#endif
