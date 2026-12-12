#include <AppCapabilities.h>

#if CROSSINK_HOME_PET
#include "BookwormActivity.h"

#include <HalStorage.h>
#include <I18n.h>

#include <algorithm>
#include <array>
#include <cstdio>
#include <cstring>

#if !defined(SIMULATOR)
#if CROSSINK_APP_CAP_BLE_PAGE_TURNER
#include <HalBlePageTurner.h>
#endif
#include <WiFi.h>

#include "CrossPointState.h"
#include "Epub/converters/PngToFramebufferConverter.h"
#include "../network/BookwormBridgeJob.h"
#include "../network/WifiSelectionActivity.h"
#endif

#include "components/TouchRegistry.h"
#include "components/UITheme.h"
#include "fontIds.h"

#if CROSSINK_CODEX_READER && !defined(SIMULATOR) && __has_include("BookwormPortrait.h")
#define CROSSINK_HAS_LOCAL_BOOKWORM_PORTRAIT 1
#include "BookwormPortrait.h"
#else
#define CROSSINK_HAS_LOCAL_BOOKWORM_PORTRAIT 0
#endif

namespace {
constexpr char ScenePath[] = "/bookworm.bwa";
constexpr int MaxWidth = 480;
constexpr int MaxHeight = 800;
constexpr int MaxFrames = 120;
constexpr uint32_t FrameHoldMs = 450;
constexpr int ReplayTouchId = 1;
#if !defined(SIMULATOR)
constexpr int FeedTouchId = 2;
constexpr int HeldTouchId = 3;
constexpr int MenuHeight = 58;
using MealState = BookwormFeedStore::State;
#endif

uint16_t readUint16(const uint8_t* data) { return uint16_t(data[0]) | (uint16_t(data[1]) << 8); }

#if CROSSINK_HAS_LOCAL_BOOKWORM_PORTRAIT
bool drawPortrait(GfxRenderer& renderer, int footerHeight) {
  int top, right, bottom, left;
  renderer.getOrientedViewableTRBL(&top, &right, &bottom, &left);
  const int width = renderer.getScreenWidth() - left - right;
  const int height = renderer.getScreenHeight() - top - bottom - footerHeight;
  constexpr int size = BookwormPortrait::Size;
  if (width < size || height < size) return false;
  const int x = left + (width - size) / 2;
  const int y = top + (height - size) / 2;
  for (int row = 0; row < size; ++row) {
    for (int col = 0; col < size; ++col) {
      if (BookwormPortrait::Ink[row * (size / 8) + col / 8] & (0x80 >> (col % 8))) {
        renderer.drawPixel(x + col, y + row);
      }
    }
  }
  return true;
}
#endif
}  // namespace

void BookwormActivity::onEnter() {
  Activity::onEnter();
#if !defined(SIMULATOR)
  mealState = meals.load(bookPath.c_str());
  if (mealState == MealState::Pending && WiFi.status() == WL_CONNECTED) beginSync();
#endif
  requestUpdate();
}

void BookwormActivity::onExit() {
#if !defined(SIMULATOR)
  if (bridge) bridge->cancel();
#endif
  Activity::onExit();
}

bool BookwormActivity::preventAutoSleep() {
#if !defined(SIMULATOR)
  return bridge != nullptr;
#else
  return false;
#endif
}

bool BookwormActivity::allowGlobalHomeGesture() const {
#if !defined(SIMULATOR)
  return bridge == nullptr || bridge->waitingForArtwork();
#else
  return true;
#endif
}

#if !defined(SIMULATOR)
void BookwormActivity::beginSync() {
  auto& status = transferSync();
  if (!Storage.exists("/codex-reader.cfg")) {
    status = Sync::Pairing;
    requestUpdate();
    return;
  }
#if CROSSINK_APP_CAP_BLE_PAGE_TURNER
  if (blePageTurner.resident()) {
    status = Sync::Bluetooth;
    requestUpdate();
    return;
  }
#endif
  if (BookwormBridgeJob::active()) {
    status = Sync::Failed;
    requestUpdate();
    return;
  }
  if (WiFi.status() == WL_CONNECTED) {
    startTransfer();
    return;
  }
  auto wifi = makeUniqueNoThrow<WifiSelectionActivity>(renderer, mappedInput);
  if (!wifi) {
    LOG_ERR("WORM", "Cannot allocate Bookworm Wi-Fi selection");
    status = Sync::Failed;
    requestUpdate();
    return;
  }
  status = Sync::Connecting;
  startActivityForResult(std::move(wifi), [this](const ActivityResult& result) {
    RenderLock lock(*this);
    if (result.isCancelled) {
      transferSync() = Sync::Idle;
    } else {
      startTransfer();
    }
    requestUpdate();
  });
}

void BookwormActivity::startTransfer() {
  BookwormFeedStore::SavedMeal meal;
  if (checkingHeld) meal = meals.held;
  if ((checkingHeld && meal.id[0]) || (!checkingHeld && meals.readSavedMeal(meal))) bridge = BookwormBridgeJob::start(meal);
  if (!bridge) {
    WiFi.disconnect(false);
    WiFi.mode(WIFI_OFF);
  }
  transferSync() = bridge ? Sync::Transferring : Sync::Failed;
  requestUpdate();
}

void BookwormActivity::finishTransfer() {
  using Result = BookwormBridgeJob::Result;
  const auto result = bridge->result();
  if (result == Result::Working) return;
  auto& status = transferSync();
  const auto attempts = bridge->attempts();
  if (!checkingHeld) {
    artworkAttempts = attempts;
    heldSync = Sync::Idle;
  }
  holdMessage = nullptr;
  heldAttempts = 0;
  switch (result) {
    case Result::WithoutArtwork: holdMessage = tr(STR_BOOKWORM_ARTWORK_HELD); break;
    case Result::HeldBlank: holdMessage = tr(STR_BOOKWORM_HELD_BLANK); break;
    case Result::HeldDuplicate: holdMessage = tr(STR_BOOKWORM_HELD_DUPLICATE); break;
    case Result::HeldAction: holdMessage = tr(STR_BOOKWORM_HELD_ACTION); break;
    case Result::HeldAnatomy: holdMessage = tr(STR_BOOKWORM_HELD_ANATOMY); break;
    case Result::HeldPolicy: holdMessage = tr(STR_BOOKWORM_HELD_POLICY); break;
    case Result::HeldUncertain: holdMessage = tr(STR_BOOKWORM_HELD_UNCERTAIN); break;
    case Result::HeldService: holdMessage = tr(STR_BOOKWORM_HELD_SERVICE); break;
    case Result::HeldPlanning: holdMessage = tr(STR_BOOKWORM_HELD_PLANNING); break;
    case Result::HeldNoScene: holdMessage = tr(STR_BOOKWORM_HELD_NO_SCENE); break;
    case Result::HeldReview: holdMessage = tr(STR_BOOKWORM_HELD_REVIEW); break;
    case Result::HeldScene: holdMessage = tr(STR_BOOKWORM_HELD_SCENE); break;
    default: break;
  }
  if (result == Result::Ready && meals.installArtwork(bridge->meal())) {
    status = Sync::Installed;
    mealState = meals.load(bookPath.c_str());
  } else if (holdMessage && meals.archiveMeal(bridge->meal(), true)) {
    heldAttempts = attempts;
    status = Sync::WithoutArtwork;
    mealState = meals.load(bookPath.c_str());
    // The count and reason belong to the meal just checked, even if another held meal is on the card.
    meals.held = bridge->meal();
    meals.held.archived = true;
  } else if (result == Result::WaitingForArtwork) {
    status = Sync::Cooking;
  } else if (result == Result::PairingRequired) {
    status = Sync::Pairing;
  } else {
    status = Sync::Failed;
  }
  bridge->cancel();
  bridge = nullptr;
  requestUpdate();
}
#endif

void BookwormActivity::loop() {
  using Button = MappedInputManager::Button;
#if !defined(SIMULATOR)
  if (bridge) {
    if (bridge->result() != BookwormBridgeJob::Result::Working) {
      RenderLock lock(*this);
      finishTransfer();
    } else if (bridge->waitingForArtwork()) {
      if (mappedInput.wasReleased(Button::Back)) {
        onGoHome();
        return;
      }
      RenderLock lock(*this, RenderLock::Mode::Try);
      if (lock.ownsLock() && transferSync() != Sync::Cooking) {
        transferSync() = Sync::Cooking;
        requestUpdate();
      }
    }
    return;
  }
#endif
  if (mappedInput.wasReleased(Button::Back)) {
    onGoHome();
    return;
  }

  int target = -1;
  const bool tapped = mappedInput.wasItemTapped(target);
  const bool confirm = mappedInput.wasReleased(Button::Confirm);
  RenderLock lock(*this, confirm || tapped ? RenderLock::Mode::Blocking : RenderLock::Mode::Try);
  if (!lock.ownsLock()) return;

#if !defined(SIMULATOR)
  if (meals.held.id[0] && ((tapped && target == HeldTouchId) || (confirm && mealState == MealState::Empty))) {
    checkingHeld = true;
    beginSync();
    return;
  }
  if ((mealState == MealState::Available || mealState == MealState::Pending) &&
      (confirm || (tapped && target == FeedTouchId))) {
    checkingHeld = false;
    if (mealState == MealState::Available) mealState = meals.queue();
    if (mealState == MealState::Pending) beginSync();
    requestUpdate();
    return;
  }
#endif
  const bool replay = confirm || (tapped && target == ReplayTouchId);
  if (replay) {
    frame = 0;
  } else if (!pending && frame + 1 < frameCount && millis() - lastRendered >= FrameHoldMs) {
    ++frame;
  } else {
    return;
  }
  pending = true;
  requestUpdate();
}

bool BookwormActivity::drawScene([[maybe_unused]] int footerRows) {
#if !defined(SIMULATOR)
  if (!APP_STATE.bookwormArtworkPath.empty()) {
    int top, right, bottom, left;
    renderer.getOrientedViewableTRBL(&top, &right, &bottom, &left);
    const int width = renderer.getScreenWidth() - left - right;
    const int height = renderer.getScreenHeight() - top - bottom - MenuHeight * std::max(1, footerRows);
    if (width <= 0 || height <= 0) return false;
    RenderConfig config{};
    config.maxWidth = std::min(width, height * MaxWidth / MaxHeight);
    config.maxHeight = config.maxWidth * MaxHeight / MaxWidth;
    config.x = left + (width - config.maxWidth) / 2;
    config.y = top + (height - config.maxHeight) / 2;
    config.useExactDimensions = true;
    config.useDithering = true;
    PngToFramebufferConverter converter;
    frame = 0;
    frameCount = 1;
    return converter.decodeToFramebuffer(APP_STATE.bookwormArtworkPath, renderer, config);
  }
#endif
  FsFile file;
  if (!Storage.openFileForRead("WORM", ScenePath, file)) {
    LOG_ERR("WORM", "Cannot open %s", ScenePath);
    return false;
  }

  uint8_t header[10]{};
  const bool headerRead = file.read(header, sizeof(header)) == sizeof(header);
  const int width = readUint16(header + 4);
  const int height = readUint16(header + 6);
  const int count = readUint16(header + 8);
  const auto rowBytes = static_cast<uint32_t>((width + 7) / 8);
  const uint32_t frameBytes = rowBytes * height;
  if (!headerRead || std::memcmp(header, "BWA1", 4) != 0 || width <= 0 || width > MaxWidth || height <= 0 ||
      height > MaxHeight || count <= 0 || count > MaxFrames ||
      file.fileSize() != sizeof(header) + frameBytes * count) {
    file.close();
    LOG_ERR("WORM", "Invalid animation file %s", ScenePath);
    return false;
  }

  frameCount = count;
  frame = std::min<int>(frame, count - 1);
  if (!file.seekSet(sizeof(header) + frameBytes * frame)) {
    file.close();
    LOG_ERR("WORM", "Cannot locate animation frame %u", unsigned(frame));
    return false;
  }

  int top, right, bottom, left;
  renderer.getOrientedViewableTRBL(&top, &right, &bottom, &left);
  const int widthAvailable = renderer.getScreenWidth() - left - right;
  int heightAvailable = renderer.getScreenHeight() - top - bottom;
#if !defined(SIMULATOR)
  if (mealState != MealState::Empty || sync == Sync::Installed) heightAvailable -= MenuHeight;
#endif
  if (widthAvailable <= 0 || heightAvailable <= 0) {
    file.close();
    LOG_ERR("WORM", "Invalid viewable area for Bookworm");
    return false;
  }
  const int step = std::max({1, (width + widthAvailable - 1) / widthAvailable,
                            (height + heightAvailable - 1) / heightAvailable});
  const int x = left + (widthAvailable - (width + step - 1) / step) / 2;
  const int y = top + (heightAvailable - (height + step - 1) / step) / 2;
  std::array<uint8_t, (MaxWidth + 7) / 8> row;
  for (int sy = 0; sy < height; ++sy) {
    if (file.read(row.data(), rowBytes) != static_cast<int>(rowBytes)) {
      file.close();
      LOG_ERR("WORM", "Cannot read animation frame %u", unsigned(frame));
      return false;
    }
    if (sy % step != 0) continue;
    for (int sx = 0; sx < width; sx += step) {
      if (row[sx / 8] & (0x80 >> (sx % 8))) renderer.drawPixel(x + sx / step, y + sy / step);
    }
  }
  file.close();
  return true;
}

void BookwormActivity::render(RenderLock&&) {
#if !defined(SIMULATOR)
  const bool adventureInstalled = sync == Sync::Installed || heldSync == Sync::Installed;
  const bool showMealStatus = mealState != MealState::Empty || adventureInstalled;
  const bool showHeldStatus = meals.held.id[0];
  const int footerRows = static_cast<int>(showMealStatus) + static_cast<int>(showHeldStatus);
#else
  constexpr int footerRows = 0;
#endif
  renderer.clearScreen();
  if (!drawScene(footerRows)) {
    frameCount = 0;
    renderer.clearScreen();
    bool portraitDrawn = false;
#if CROSSINK_HAS_LOCAL_BOOKWORM_PORTRAIT
    portraitDrawn = drawPortrait(renderer, footerRows * MenuHeight);
#endif
    if (!portraitDrawn) {
      renderer.drawCenteredText(UI_10_FONT_ID, renderer.getScreenHeight() / 2, tr(STR_BOOKWORM_MISSING_SCENE));
    }
  }
  int replayHeight = renderer.getScreenHeight();
#if !defined(SIMULATOR)
  if (footerRows) {
    int top, right, bottom, left;
    renderer.getOrientedViewableTRBL(&top, &right, &bottom, &left);
    replayHeight -= bottom + MenuHeight;
    const int buttonY = replayHeight + 8;
    const int width = renderer.getScreenWidth() - left - right;
    const char* label = tr(STR_BOOKWORM_FEED_ERROR);
    char countLabel[80];
    char heldCountLabel[96];
    bool buttonEnabled = mealState == MealState::Available;
    if (mealState == MealState::Empty && adventureInstalled) label = tr(STR_BOOKWORM_ARTWORK_READY);
    if (mealState == MealState::Pending) {
      buttonEnabled = bridge == nullptr && sync != Sync::Transferring && sync != Sync::Connecting;
      switch (sync) {
        case Sync::Connecting:
        case Sync::Transferring:
          label = tr(STR_BOOKWORM_SYNCING);
          break;
        case Sync::Cooking:
          if (bridge) {
            label = tr(STR_BOOKWORM_AUTO_COOKING);
          } else if (artworkAttempts) {
            std::snprintf(countLabel, sizeof(countLabel), tr(STR_BOOKWORM_ARTWORK_ATTEMPT),
                          static_cast<unsigned>(artworkAttempts));
            label = countLabel;
          } else {
            label = tr(STR_BOOKWORM_CHECK_ARTWORK);
          }
          break;
        case Sync::Pairing:
          label = tr(STR_BOOKWORM_PAIR_PC);
          break;
        case Sync::Bluetooth:
          label = tr(STR_BOOKWORM_DISABLE_BLUETOOTH);
          break;
        case Sync::Failed:
          label = tr(STR_BOOKWORM_SYNC_RETRY);
          break;
        default:
          label = tr(STR_BOOKWORM_SYNC_MEAL);
          break;
      }
    }
    if (mealState == MealState::Available) {
      if (meals.pageCount() == 1) {
        label = tr(STR_BOOKWORM_FEED_ONE);
      } else {
        std::snprintf(countLabel, sizeof(countLabel), tr(STR_BOOKWORM_FEED_PAGES),
                      static_cast<unsigned>(meals.pageCount()));
        label = countLabel;
      }
    }
    if (showHeldStatus) {
      const bool currentMealHeld = sync == Sync::WithoutArtwork && !checkingHeld;
      const char* heldLabel = tr(STR_BOOKWORM_CHECK_EARLIER_MEAL);
      if (currentMealHeld && holdMessage) {
        heldLabel = holdMessage;
        if (heldAttempts) {
          std::snprintf(heldCountLabel, sizeof(heldCountLabel), tr(STR_BOOKWORM_STOPPED_AFTER),
                        static_cast<unsigned>(heldAttempts), heldLabel);
          heldLabel = heldCountLabel;
        }
      } else if (holdMessage) {
        std::snprintf(heldCountLabel, sizeof(heldCountLabel), tr(STR_BOOKWORM_EARLIER_MEAL_STATUS), holdMessage);
        heldLabel = heldCountLabel;
      }
      switch (heldSync) {
        case Sync::Connecting:
        case Sync::Transferring: heldLabel = tr(STR_BOOKWORM_SYNCING); break;
        case Sync::Pairing: heldLabel = tr(STR_BOOKWORM_PAIR_PC); break;
        case Sync::Bluetooth: heldLabel = tr(STR_BOOKWORM_DISABLE_BLUETOOTH); break;
        case Sync::Failed: heldLabel = tr(STR_BOOKWORM_CHECK_EARLIER_MEAL); break;
        default: break;
      }
      if (!showMealStatus) {
        label = heldLabel;
        TouchRegistry::getInstance().add(Rect{left, buttonY, width, MenuHeight - 8}, HeldTouchId, TouchRegistry::Item);
      } else {
        replayHeight -= MenuHeight;
        renderer.drawCenteredText(UI_10_FONT_ID, replayHeight + 12, heldLabel);
        TouchRegistry::getInstance().add(Rect{left, replayHeight, width, MenuHeight}, HeldTouchId, TouchRegistry::Item);
      }
    }
    if (buttonEnabled) {
      const Rect button{left + 12, buttonY, width - 24, MenuHeight - 16};
      renderer.drawRoundedRect(button.x, button.y, button.width, button.height, 1, 7, true);
      TouchRegistry::getInstance().add(button, FeedTouchId, TouchRegistry::Item);
    }
    renderer.drawCenteredText(UI_10_FONT_ID, buttonY + 12, label);
  }
#endif
  TouchRegistry::getInstance().add(Rect{0, 0, renderer.getScreenWidth(), replayHeight}, ReplayTouchId,
                                   TouchRegistry::Item);
  renderer.displayBuffer(frame == 0 ? HalDisplay::FULL_REFRESH : HalDisplay::FAST_REFRESH);
  lastRendered = millis();
  pending = false;
}
#endif
