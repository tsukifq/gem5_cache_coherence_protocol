// One independent cold access per cache line. Both patterns use the same
// descriptor stream in ordinary DRAM. A 64 B operation is eight RV64 words,
// with normal write allocation, not a non-temporal write or an atomic line.
#include "bench.h"

#include <inttypes.h>
#include <stdio.h>

enum { THREADS = 8, WORDS = 8, MAX_LINES = 65536 };
_Static_assert(sizeof(uint64_t) * WORDS == 64, "requires 64 B lines");

static volatile uint64_t *data;
static unsigned active, lines, width;
static _Alignas(64) uint32_t plan[MAX_LINES];
static _Alignas(64) uint64_t result[THREADS][WORDS];

static uint32_t
next_seed(uint32_t seed)
{
    seed ^= seed << 13;
    seed ^= seed >> 17;
    return seed ^ (seed << 5);
}

static void
schedule(unsigned read_pct, unsigned random)
{
    const unsigned chunk = lines / active;
    for (unsigned i = 0; i < lines; ++i)
        plan[i] = i;
    for (unsigned rank = 0; random && rank < active; ++rank) {
        // A deterministic Fisher-Yates permutation per disjoint chunk.
        uint32_t seed = UINT32_C(0xc71d29af) ^ rank;
        uint32_t *p = plan + rank * chunk;
        for (unsigned i = chunk - 1; i; --i) {
            seed = next_seed(seed);
            unsigned j = seed % (i + 1);
            unsigned t = p[i];
            p[i] = p[j];
            p[j] = t;
        }
    }
    // Every prefix of k instructions has round(k * read_pct / 100) reads.
    for (unsigned i = 0; i < lines; ++i) {
        unsigned before = i * read_pct + 50;
        unsigned store = before / 100 == (before + read_pct) / 100;
        plan[i] = (plan[i] << 1) | store;
    }
}

static uint64_t
stamp(unsigned word)
{
    return UINT64_C(0x31c0ffee00000000) | word;
}

static void
exercise(unsigned id, unsigned threads)
{
    // Fill the socket attached to the CXL home first.
    const unsigned rank = (id + 4) % threads;
    if (rank >= active)
        return;
    const unsigned chunk = lines / active;
    const unsigned begin = rank * chunk;
    uint64_t sum[WORDS] = {0};
    for (unsigned i = begin; i < begin + chunk; ++i) {
        unsigned item = plan[i];
        unsigned base = (item >> 1) * WORDS;
        if (item & 1) {
            for (unsigned k = 0; k < width; ++k) {
                uint64_t word = stamp(base + k);
                data[base + k] = word;
                sum[k] += word;
            }
        } else {
            for (unsigned k = 0; k < width; ++k)
                sum[k] += data[base + k];
        }
    }
    for (unsigned k = 0; k < WORDS; ++k)
        result[rank][k] = sum[k];
}

static int
verify(void)
{
    // Reuse the plan after workend to reconstruct the original SE ring.
    static unsigned char dirty[MAX_LINES];
    for (unsigned i = 0; i < lines; ++i) {
        dirty[plan[i] >> 1] = plan[i] & 1;
        plan[i] = i;
    }
    uint32_t seed = UINT32_C(0x12345678);
    for (unsigned i = lines - 1; i > 1; --i) {
        seed = next_seed(seed);
        unsigned j = 1 + seed % i;
        unsigned t = plan[i];
        plan[i] = plan[j];
        plan[j] = t;
    }
    uint64_t expected[THREADS][WORDS] = {0};
    unsigned errors = 0;
    for (unsigned i = 0; i < lines; ++i) {
        unsigned line = plan[i], base = line * WORDS;
        unsigned rank = line / (lines / active);
        unsigned next = plan[(i + 1) % lines];
        for (unsigned k = 0; k < width; ++k) {
            uint64_t word = k ? base + k : (uintptr_t)(data + next * WORDS);
            expected[rank][k] += dirty[line] ? stamp(base + k) : word;
        }
    }
    // Check every written line end-to-end, including untouched neighbors.
    for (unsigned line = 0; line < lines; ++line) {
        if (dirty[line]) {
            for (unsigned k = 0; k < WORDS; ++k) {
                unsigned off = line * WORDS + k;
                errors += data[off] != (k < width ? stamp(off) : off);
            }
        }
    }
    uint64_t checksum = 0;
    for (unsigned rank = 0; rank < THREADS; ++rank) {
        for (unsigned k = 0; k < WORDS; ++k) {
            errors += expected[rank][k] != result[rank][k];
            checksum += result[rank][k];
        }
    }
    printf("RESULT p1 checksum=%" PRIu64 " errors=%u\n", checksum, errors);
    return errors != 0;
}

int
benchmark(unsigned threads, unsigned size, unsigned mode)
{
    const unsigned read_pct = mode & 127;
    const unsigned random = (mode >> 7) & 1;
    active = (mode >> 8) & 15;
    width = mode & 4096 ? 1 : WORDS;
    if (threads != THREADS || !active || active > threads || (active & (active - 1))
        || read_pct > 100 || mode >= 8192 || size < 64 || size > MAX_LINES
        || size % 64)
        return 2;
    lines = size;
    data = tier_arena(64 * lines);
    if (!data)
        return 2;
    schedule(read_pct, random);
    printf("P1 threads=%u read_pct=%u pattern=%s lines=%u bytes_per_line=%u\n",
           active, read_pct, random ? "rand" : "seq", lines, width * 8);
    int rc = run_threads(threads, exercise);
    return rc ? rc : verify();
}
