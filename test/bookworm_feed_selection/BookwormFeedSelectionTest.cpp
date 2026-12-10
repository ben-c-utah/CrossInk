#include "src/activities/home/BookwormFeedSelection.h"

#include <array>

namespace {
using BookwormFeed::Span;
using BookwormFeed::forEachUnfedSpan;

constexpr bool exactRereadEarnsNothing() {
  const Span fed[] = {{3, 10, 70}};
  size_t count = 0;
  return forEachUnfedSpan({3, 10, 70}, fed, 1, [&](const Span&) { return ++count != 0; }) && count == 0;
}

constexpr bool reflowOnlyEarnsNewText() {
  const Span fed[] = {{3, 10, 25}, {3, 30, 40}, {3, 60, 70}};
  std::array<Span, 4> added{};
  size_t count = 0;
  const bool complete = forEachUnfedSpan({3, 20, 80}, fed, 3, [&](const Span& span) {
    if (count == added.size()) return false;
    added[count++] = span;
    return true;
  });
  return complete && count == 3 && added[0].start == 25 && added[0].end == 30 && added[1].start == 40 &&
         added[1].end == 60 && added[2].start == 70 && added[2].end == 80;
}

constexpr bool sameOffsetsInOtherSpinesAreIndependent() {
  const Span fed[] = {{2, 0, UINT32_MAX}, {4, 0, UINT32_MAX}};
  size_t count = 0;
  return forEachUnfedSpan({3, 0, UINT32_MAX}, fed, 2,
                         [&](const Span& span) { return ++count == 1 && span.spine == 3 && span.end == UINT32_MAX; }) &&
         count == 1;
}

constexpr bool canStopAtTheQueueLimit() {
  const Span fed[] = {{3, 10, 20}, {3, 30, 40}};
  size_t count = 0;
  return !forEachUnfedSpan({3, 0, 50}, fed, 2, [&](const Span&) { return ++count < 2; }) && count == 2;
}

static_assert(exactRereadEarnsNothing());
static_assert(reflowOnlyEarnsNewText());
static_assert(sameOffsetsInOtherSpinesAreIndependent());
static_assert(canStopAtTheQueueLimit());
}  // namespace

int main() {}
