#pragma once

#include "activities/Activity.h"
#include "BookwormFeedStore.h"

class BookwormBridgeJob;

class BookwormActivity final : public Activity {
 public:
  BookwormActivity(GfxRenderer& renderer, MappedInputManager& input, std::string bookPath)
      : Activity("Bookworm", renderer, input), bookPath(std::move(bookPath)) {}

  void onEnter() override;
  void onExit() override;
  void loop() override;
  void render(RenderLock&&) override;
  bool preventAutoSleep() override;
  bool allowGlobalHomeGesture() const override;

 private:
  bool drawScene(int footerRows);
  std::string bookPath;
#if CROSSINK_HOME_PET && !defined(SIMULATOR)
  enum class Sync { Idle, Connecting, Transferring, Cooking, Pairing, Bluetooth, Failed, Installed, WithoutArtwork };
  bool checkingHeld = false;
  const char* holdMessage = nullptr;
  uint8_t artworkAttempts = 0;
  uint8_t heldAttempts = 0;
  Sync& transferSync() { return checkingHeld ? heldSync : sync; }
  void beginSync();
  void startTransfer();
  void finishTransfer();
  BookwormFeedStore meals;
  BookwormFeedStore::State mealState = BookwormFeedStore::State::Empty;
  BookwormBridgeJob* bridge = nullptr;
  Sync sync = Sync::Idle;
  Sync heldSync = Sync::Idle;
#endif
  uint16_t frame = 0;
  uint16_t frameCount = 0;
  uint32_t lastRendered = 0;
  bool pending = true;
};
