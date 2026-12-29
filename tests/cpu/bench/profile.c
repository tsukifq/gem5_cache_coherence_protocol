// Cold CPU requests against a single CXL memory window. To force writebacks
// with --compact, step through a 2 MiB window in 256 B increments. A store
// makes just one word dirty. Its cold allocation also causes a 64 B read.
#include "bench.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>

enum { LOADS = 7, STORES, MIXED };
enum { THREADS = 8, STRIDE = 4, WORDS = 8, LANES = 8, STEP = STRIDE * WORDS };
_Static_assert(sizeof(uintptr_t) * WORDS == 64, "requires RV64");

static volatile uint64_t *data;
static unsigned lines, kind;
static _Alignas(64) uint64_t result[THREADS][LANES];

static uint64_t
stamp(unsigned line)
{
    return UINT64_C(0xca11beef00000000) | line;
}

static void
exercise(unsigned id, unsigned threads)
{
    const unsigned chunk = lines / threads;
    const unsigned begin = id * chunk;
    volatile uint64_t *p = data + begin * WORDS;
    uint64_t sum[LANES] = {0};
    for (unsigned i = 0; i < chunk; i += LANES * STRIDE, p += LANES * STEP) {
        for (unsigned lane = 0; lane < LANES; ++lane) {
            if (kind == STORES || (kind == MIXED && lane % 2 == 0)) {
                uint64_t word = stamp(begin + i + lane * STRIDE);
                p[lane * STEP] = word;
                sum[lane] += word;
            } else {
                sum[lane] += p[lane * STEP];
            }
        }
    }
    for (unsigned lane = 0; lane < LANES; ++lane)
        result[id][lane] = sum[lane];
}

static int
verify(void)
{
    // Reconstruct the initializer from its seed. Check all eight words per
    // measured line by real CPU loads outside the timed interval.
    unsigned *order = malloc(lines * sizeof(*order));
    if (!order)
        return 2;
    for (unsigned i = 0; i < lines; i++)
        order[i] = i;
    uint32_t seed = UINT32_C(0x12345678);
    for (unsigned i = lines - 1; i > 1; i--) {
        seed ^= seed << 13;
        seed ^= seed >> 17;
        seed ^= seed << 5;
        unsigned j = 1 + seed % i;
        unsigned tmp = order[i];
        order[i] = order[j];
        order[j] = tmp;
    }

    uint64_t expected[THREADS][LANES] = {0};
    unsigned errors = 0;
    for (unsigned i = 0; i < lines; ++i) {
        unsigned line = order[i];
        if (line % STRIDE)
            continue;
        uint64_t value = (uintptr_t)(data + WORDS * order[(i + 1) % lines]);
        if (kind == STORES || (kind == MIXED && line % (2 * STRIDE) == 0))
            value = stamp(line);
        unsigned id = line / (lines / THREADS);
        expected[id][(line / STRIDE) % LANES] += value;
        unsigned offset = line * WORDS;
        errors += data[offset] != value;
        for (unsigned j = 1; j < WORDS; ++j)
            errors += data[offset + j] != offset + j;
    }
    free(order);
    uint64_t checksum = 0;
    for (unsigned id = 0; id < THREADS; ++id) {
        for (unsigned lane = 0; lane < LANES; ++lane) {
            errors += result[id][lane] != expected[id][lane];
            checksum += result[id][lane];
        }
    }
    printf("RESULT profile checksum=%" PRIu64 " errors=%u\n", checksum, errors);
    return errors != 0;
}

int
benchmark(unsigned threads, unsigned size, unsigned mode)
{
    if (threads != THREADS || !size || size > 65536 ||
        size % (THREADS * STRIDE * LANES) || mode < LOADS || mode > MIXED)
        return 2;
    lines = size;
    kind = mode;
    data = tier_arena(lines * WORDS * sizeof(*data));
    if (!data)
        return 2;
    printf("PROFILE kind=%s core=all window=%u stride=%u lines=%u\n",
           mode == LOADS ? "read" : mode == STORES ? "store" : "mixed",
           lines, STRIDE, lines / STRIDE);
    int rc = run_threads(threads, exercise);
    return rc ? rc : verify();
}
