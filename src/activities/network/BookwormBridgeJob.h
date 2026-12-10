#pragma once

#include <AppCapabilities.h>

#if CROSSINK_HOME_PET && !defined(SIMULATOR)
#include <atomic>
#include <cstdint>

#include "../home/BookwormFeedStore.h"

class BookwormBridgeJob {
 public:
  enum class Result {
    Working,
    WaitingForArtwork,
    Ready,
    WithoutArtwork,
    HeldBlank,
    HeldDuplicate,
    HeldAction,
    HeldAnatomy,
    HeldPolicy,
    HeldUncertain,
    HeldService,
    HeldPlanning,
    HeldNoScene,
    HeldReview,
    HeldScene,
    PairingRequired,
    Failed
  };

  explicit BookwormBridgeJob(const BookwormFeedStore::SavedMeal& meal) : savedMeal(meal) {}
  static BookwormBridgeJob* start(const BookwormFeedStore::SavedMeal& meal);
  static bool active();
  Result result() const { return outcome.load(std::memory_order_acquire); }
  bool waitingForArtwork() const { return waiting.load(std::memory_order_relaxed); }
  uint8_t attempts() const { return result() == Result::Working ? 0 : attemptCount; }
  const BookwormFeedStore::SavedMeal& meal() const { return savedMeal; }
  void cancel();

 private:
  static void run(void* context);
  void release();

  const BookwormFeedStore::SavedMeal savedMeal;
  uint8_t attemptCount = 0;
  std::atomic<Result> outcome{Result::Working};
  std::atomic<bool> waiting{false};
  std::atomic<bool> cancelled{false};
  // The caller and FreeRTOS task each hold one reference once start succeeds.
  std::atomic<unsigned> references{2};
};
#endif
