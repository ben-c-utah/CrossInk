#pragma once

class Activity;  // forward declaration

// RAII helper to lock rendering mutex for the duration of a scope.
class RenderLock {
  bool isLocked = false;

 public:
  // UnlessOwned borrows this task's outer lock without releasing it.
  enum class Mode { Blocking, Try, UnlessOwned };
  explicit RenderLock(Mode mode = Mode::Blocking);
  explicit RenderLock(Activity&, Mode mode = Mode::Blocking);  // Compatibility overload used by activity call sites.
  RenderLock(const RenderLock&) = delete;
  RenderLock& operator=(const RenderLock&) = delete;
  ~RenderLock();
  void unlock();
  bool ownsLock() const { return isLocked; }
  static bool peek();
};
