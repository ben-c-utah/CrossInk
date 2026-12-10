#pragma once

#include <AppCapabilities.h>

#if CROSSINK_HOME_PET && !defined(SIMULATOR)
#include <Memory.h>

#include <cstddef>

#include "../reader/BookwormReadJournal.h"

class BookwormFeedStore {
 public:
  enum class State { Empty, Available, Pending, Error };
  struct SavedMeal {
    static constexpr size_t PathBytes = 88;
    char folder[BookwormReadJournal::FolderBytes]{};
    char id[33]{};
    bool archived = false;
    const char* book() const;
    void requestPath(char (&path)[PathBytes]) const;
    void artworkPath(char (&path)[PathBytes]) const;
    void archivePath(char (&path)[PathBytes]) const;
  };

  State load(const char* epubPath);
  State queue();
  bool readSavedMeal(SavedMeal& meal) const;
  bool installArtwork(const SavedMeal& meal);
  bool archiveMeal(const SavedMeal& meal, bool heldForReview);
  SavedMeal held{};
  size_t pageCount() const { return pages; }

 private:
  char folder[BookwormReadJournal::FolderBytes]{};
  HeapByteBuffer selection;
  size_t pages = 0;
};
#endif
