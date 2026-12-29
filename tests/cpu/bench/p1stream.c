// One cold pass over disjoint CXL arrays. Each worker owns the same
// contiguous interval in every array. RV64 scalar stores allocate lines.
#include "bench.h"

#include <inttypes.h>
#include <stdio.h>
#include <string.h>

enum { THREADS = 8, WORDS = 8 };
enum { COPY = 1, SCALE, ADD, TRIAD };
_Static_assert(sizeof(double) == 8, "requires binary64");

static volatile double *a, *b, *dst;
static unsigned count, op;

static void
exercise(unsigned id, unsigned threads)
{
    unsigned chunk = count / threads;
    unsigned lo = id * chunk, hi = lo + chunk;
    switch (op) {
      case COPY:
        for (unsigned i = lo; i < hi; ++i)
            dst[i] = a[i];
        break;
      case SCALE:
        for (unsigned i = lo; i < hi; ++i)
            dst[i] = 3.0 * a[i];
        break;
      case ADD:
        for (unsigned i = lo; i < hi; ++i)
            dst[i] = a[i] + b[i];
        break;
      case TRIAD:
        for (unsigned i = lo; i < hi; ++i)
            dst[i] = a[i] + 3.0 * b[i];
        break;
    }
}

static uint64_t
bits(double value)
{
    uint64_t word;
    memcpy(&word, &value, sizeof(word));
    return word;
}

static int
verify(void)
{
    // The driver supplies small positive binary64 subnormal bit patterns.
    // These sums and integer multiples stay in the subnormal range and
    // have exact integer oracles independent of the floating-point results.
    uint64_t hash = 0;
    unsigned errors = 0;
    for (unsigned i = 0; i < count; ++i) {
        uint64_t expected = bits(a[i]) * (op == SCALE ? 3 : 1);
        if (op >= ADD)
            expected += bits(b[i]) * (op == TRIAD ? 3 : 1);
        uint64_t actual = bits(dst[i]);
        errors += actual != expected;
        hash = hash * 31 + actual;
    }
    printf("RESULT p1stream checksum=%" PRIu64 " errors=%u\n", hash, errors);
    return errors != 0;
}

int
benchmark(unsigned threads, unsigned size, unsigned mode)
{
    unsigned arrays = mode >= ADD ? 3 : 2;
    if (threads != THREADS || mode < COPY || mode > TRIAD || !size ||
        size > 65536 || size % (arrays * THREADS))
        return 2;
    op = mode;
    count = size * WORDS / arrays;
    a = tier_arena(size * 64);
    if (!a)
        return 2;
    b = a + count;
    dst = a + count * (arrays - 1);
    printf("P1STREAM op=%u arrays=%u count=%u threads=%u\n", op, arrays,
           count, threads);
    int rc = run_threads(threads, exercise);
    return rc ? rc : verify();
}
