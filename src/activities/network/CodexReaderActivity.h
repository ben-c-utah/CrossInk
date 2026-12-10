#pragma once
#if CROSSINK_CODEX_READER
#include "activities/Activity.h"

class CodexReaderActivity final : public Activity {
 public:
  CodexReaderActivity(GfxRenderer& renderer, MappedInputManager& input) : Activity("Codex", renderer, input) {}
  void onEnter() override;
  void onExit() override;
  void loop() override;
  void render(RenderLock&&) override;
  bool preventAutoSleep() override;
  bool handleHomeKeyTap() override;

 private:
  struct Job;
  Job* job = nullptr;
  bool active = false, ownsWifi = false, busy = false, online = false, previousChunk = false;
  int64_t revision = -1;
  int offset = 0, end = 0, total = 0, base = 0, target = -1, firstLine = 0;
  int targetLimit = 768, windowLimit = 768, lastLine = 0;
  bool followLatest = true, hasChat = false, sending = false, resultAwaitingDisplay = false;
  uint32_t nextPoll = 0, sendStarted = 0, resultReceived = 0;
  char phase[16]{};
  bool picker = true, listReady = false, microphoneReady = false, firstTextSeen = false, recordingReadyTimed = false;
  bool chatLocked = false, pickerAfterDiscard = false;
  static constexpr size_t ProjectIdBytes = 33, PickerTitleBytes = 217, QueryBytes = 97;
  char projectId[ProjectIdBytes]{}, projectTitle[PickerTitleBytes]{}, searchQuery[QueryBytes]{};
  bool refreshCatalog = false, catalogRefreshing = false;
  int listOffset = 0, listTotal = 0, listCount = 0, selectedRow = 0;
  int projectsOffset = 0, projectsRow = 0, beforeSearchOffset = 0, beforeSearchRow = 0;
  uint32_t recordStarted = 0, stopStarted = 0, lastDragRefresh = 0;
  int dragY = 0;
  bool dragging = false, dragMoved = false;
  const char* pickerStatus = nullptr;
  enum class Input { None, Confirm, Back, Previous, Next, Picker, PreviousPage, NextPage, Search, Refresh };
  void consumePicker();
  void renderPicker(int top, int left, int right, int bottom);
  void openPicker();
  void loadPickerPage(int page, int row);
  void editSearch();
  void dragScroll();
  void scroll(int lines);
  Input pending = Input::None;
  int64_t pendingRevision = -1, displayedRevision = -1, cancelRevision = -1;
  bool cancelRecording = false;
  bool tried = false;
  enum class StartError { None, Bluetooth, Memory, Pairing };
  StartError startError = StartError::None;
  void startWorker();
  void submit(const char* action = nullptr);
  void consume();
  Input readInput();
  void handle(Input input);
  void layout(bool draw);
};
#endif
