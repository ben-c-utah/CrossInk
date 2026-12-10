#pragma once

#include <algorithm>
#include <cstddef>
#include <cstdint>

namespace BookwormFeed {

struct Span {
  uint32_t spine;
  uint32_t start;
  uint32_t end;  // Exclusive.
};

constexpr bool before(const Span& a, const Span& b) {
  if (a.spine != b.spine) return a.spine < b.spine;
  if (a.start != b.start) return a.start < b.start;
  return a.end < b.end;
}

// The caller supplies sorted coverage. Visit only source text that remains
// eligible, even if the same page was displayed with a different pagination.
template <typename Visitor>
constexpr bool forEachUnfedSpan(const Span& observed, const Span* covered, size_t count, Visitor&& emit) {
  uint32_t start = observed.start;
  for (size_t i = 0; i < count; ++i) {
    const auto& range = covered[i];
    if (range.spine < observed.spine || (range.spine == observed.spine && range.end <= start)) continue;
    if (range.spine > observed.spine || range.start >= observed.end) break;
    if (start < range.start && !emit(Span{observed.spine, start, range.start})) return false;
    start = std::max(start, range.end);
    if (start >= observed.end) return true;
  }
  return start >= observed.end || emit(Span{observed.spine, start, observed.end});
}

}  // namespace BookwormFeed
