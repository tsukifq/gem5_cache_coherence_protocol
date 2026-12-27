// Stable least-significant-digit sort of 32-bit keys.
#include "bench.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { RADIX_THREADS = 8, DIGIT_BITS = 4, BUCKETS = 1 << DIGIT_BITS };

// One cache line per worker. Each histogram becomes that worker's
// private set of output cursors after the prefix sum.
#ifdef TIER_BENCH
static unsigned (*bins)[BUCKETS];
#else
_Alignas(64) static unsigned bins[RADIX_THREADS][BUCKETS];
#endif
static uint32_t *keys, *scratch;
static unsigned length, batches;

static void
sort_worker(unsigned id, unsigned threads)
{
    const unsigned begin = (uint64_t)length * id / threads;
    const unsigned end = (uint64_t)length * (id + 1) / threads;
    unsigned *cursor = bins[id];

    for (unsigned batch = 0; batch < batches; batch++) {
        uint32_t *src = keys + (size_t)batch * length;
        uint32_t *dst = scratch;
        for (unsigned shift = 0; shift < 32; shift += DIGIT_BITS) {
            memset(cursor, 0, sizeof(bins[id]));
            for (unsigned i = begin; i < end; i++)
                cursor[(src[i] >> shift) & (BUCKETS - 1)]++;
            sync_threads();

            // Thread order matches input order within each bucket. This
            // keeps the scatter stable and the output ranges disjoint.
            if (id == 0) {
                unsigned offset = 0;
                for (unsigned digit = 0; digit < BUCKETS; digit++) {
                    for (unsigned t = 0; t < threads; t++) {
                        unsigned count = bins[t][digit];
                        bins[t][digit] = offset;
                        offset += count;
                    }
                }
            }
            sync_threads();

            for (unsigned i = begin; i < end; i++) {
                uint32_t key = src[i];
                unsigned digit = (key >> shift) & (BUCKETS - 1);
                dst[cursor[digit]++] = key;
            }
            sync_threads();
            uint32_t *tmp = src;
            src = dst;
            dst = tmp;
        }
    }
}

// Multiplication by an odd number permutes the 32-bit integers.
#define MULTIPLIER UINT32_C(0x9e3779b1)
#define INVERSE UINT32_C(0x0e8b2f51)
_Static_assert(MULTIPLIER * INVERSE == 1u, "invalid key permutation");

int
benchmark(unsigned threads, unsigned size, unsigned repeats)
{
    if (!threads || threads > RADIX_THREADS || !size || !repeats ||
        size > SIZE_MAX / sizeof(*keys) / repeats)
        return 2;
    length = size;
    batches = repeats;
#ifdef TIER_BENCH
    size_t one = (size_t)size * sizeof(*keys);
    size_t hist = RADIX_THREADS * sizeof(*bins);
    if (one % 64 || repeats > (SIZE_MAX - one - hist) / one)
        return 2;
    keys = tier_arena(one * repeats + one + hist);
    if (!keys)
        return 2;
    scratch = keys + (size_t)size * repeats;
    bins = (unsigned (*)[BUCKETS])(scratch + size);
#else
    keys = malloc((size_t)size * repeats * sizeof(*keys));
    scratch = malloc((size_t)size * sizeof(*scratch));
    if (!keys || !scratch) {
        free(keys);
        free(scratch);
        return 2;
    }
#endif

    // First-touch scratch pages before other cores scatter into them in SE.
    memset(scratch, 0, (size_t)size * sizeof(*scratch));
    for (unsigned b = 0; b < batches; b++)
        for (unsigned i = 0; i < length; i++)
            keys[(size_t)b * length + i] = (i * MULTIPLIER) ^ b;

    int rc = run_threads(threads, sort_worker);
    if (!rc) {
        size_t errors = 0;
        uint64_t checksum = 0;
        for (unsigned b = 0; b < batches; b++) {
            const uint32_t *sorted = keys + (size_t)b * length;
            // Strict order proves uniqueness. All n distinct keys must
            // invert to the n original indices, so none can be missing.
            for (unsigned i = 0; i < length; i++) {
                uint32_t key = sorted[i];
                errors += (i > 0 && sorted[i - 1] >= key) ||
                          ((key ^ b) * INVERSE >= length);
                checksum += (uint64_t)(i + 1) * key;
            }
        }
        printf("RESULT radix checksum=%llu errors=%zu\n",
               (unsigned long long)checksum, errors);
        rc = errors != 0;
    }
    release_data(keys);
    release_data(scratch);
    return rc;
}
