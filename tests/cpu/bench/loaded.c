// Socket-1 core 4 follows a single cold pointer chain. Other workers
// access disjoint lines on both sides of the chain in the same CXL mapping.
#include "bench.h"

#include <inttypes.h>
#include <stdio.h>

enum { THREADS = 8, WORDS = 8, MAX_LINES = 65536, READER = 4 };

static volatile uint64_t *data, *ring;
static unsigned active, chase_lines, background, width;
static _Alignas(64) uint32_t plan[MAX_LINES];
static _Alignas(64) uint64_t result[THREADS][WORDS];
static _Alignas(64) uintptr_t tail;

static uint64_t
stamp(unsigned word)
{
    return UINT64_C(0x31c0ffee00000000) | word;
}

static void
schedule(unsigned read_pct, unsigned random)
{
    // Keep sequential and randomized modes on the same instruction path.
    // The central ring is reserved exclusively for core 4.
    const unsigned chunk = background / active;
    for (unsigned i = 0; i < background; ++i)
        plan[i] = i + (i >= background / 2 ? chase_lines : 0);
    for (unsigned rank = 0; random && rank < active; ++rank) {
        uint32_t seed = UINT32_C(0xc71d29af) ^ rank;
        uint32_t *p = plan + rank * chunk;
        for (unsigned i = chunk - 1; i; --i) {
            seed ^= seed << 13;
            seed ^= seed >> 17;
            seed ^= seed << 5;
            unsigned j = seed % (i + 1);
            unsigned t = p[i];
            p[i] = p[j];
            p[j] = t;
        }
    }
    for (unsigned i = 0; i < background; ++i) {
        unsigned before = i * read_pct + 50;
        unsigned store = before / 100 == (before + read_pct) / 100;
        plan[i] = (plan[i] << 1) | store;
    }
}

static void
exercise(unsigned id, unsigned threads)
{
    if (id == READER) {
        const volatile uint64_t *cursor = ring;
        uint64_t hash = 0;
        for (unsigned i = 0; i < chase_lines; ++i) {
            uintptr_t next = *cursor;
            cursor = (const volatile uint64_t *)next;
            hash = hash * 31 + next;
        }
        result[threads - 1][0] = hash;
        tail = (uintptr_t)cursor;
        return;
    }
    const unsigned rank = (id + threads - READER - 1) % threads;
    if (rank >= active)
        return;
    const unsigned chunk = background / active;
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
    unsigned errors = tail != (uintptr_t)ring;
    uint64_t expected[THREADS - 1][WORDS] = {0};
    // The SE driver initialized only the central chain. Every other
    // byte started at zero. Check writes and their untouched neighbors.
    for (unsigned i = 0; i < background; ++i) {
        if (plan[i] & 1) {
            unsigned rank = i / (background / active);
            unsigned base = (plan[i] >> 1) * WORDS;
            for (unsigned k = 0; k < WORDS; ++k) {
                uint64_t word = k < width ? stamp(base + k) : 0;
                expected[rank][k] += word;
                errors += data[base + k] != word;
            }
        }
    }
    // The independent trace verifier checks the rolling hash as well as
    // every pointer value and the issue dependency between successive loads.
    uint64_t checksum = result[THREADS - 1][0];
    for (unsigned rank = 0; rank < THREADS - 1; ++rank)
        for (unsigned k = 0; k < WORDS; ++k) {
            errors += expected[rank][k] != result[rank][k];
            checksum += result[rank][k];
        }
    printf("RESULT loaded checksum=%" PRIu64 " errors=%u\n", checksum, errors);
    return errors != 0;
}

int
benchmark(unsigned threads, unsigned size, unsigned mode)
{
    unsigned pct = mode & 127, random = (mode >> 7) & 1;
    active = (mode >> 8) & 15;
    width = mode & 4096 ? 1 : WORDS;
    if (threads != THREADS || !active || active >= threads || pct > 100
        || mode >= 8192 || size < 1024 || size > MAX_LINES || size % 64)
        return 2;
    chase_lines = size / 4;
    background = (size - chase_lines) / (2 * active) * (2 * active);
    ring = tier_arena(64 * chase_lines);
    if (!ring)
        return 2;
    // tier_arena returns the center of a full 4 MiB mapping. Round down
    // to equal chunks, leaving up to 2*active-1 unused boundary lines.
    data = ring - (background / 2) * WORDS;
    schedule(pct, random);
    printf("LOADED threads=%u read_pct=%u pattern=%s chase=%u background=%u bytes_per_line=%u\n",
           active, pct, random ? "rand" : "seq", chase_lines, background, width * 8);
    int rc = run_threads(threads, exercise);
    return rc ? rc : verify();
}
