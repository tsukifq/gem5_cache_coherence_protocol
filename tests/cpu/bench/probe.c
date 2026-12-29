// Cold read probes. Launch all eight workers as in the application kernels.
// The SE driver, not a CPU, initializes the array before workbegin.
#include "bench.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>

enum { CHASE_0 = 1, STREAM_ALL, CHASE_4, STREAM_4_7, LINES_ALL, LINES_4_7 };
enum { THREADS = 8, WORDS = 8, LINE_BYTES = 64, LANES = 8 };
_Static_assert(sizeof(uintptr_t) * WORDS == LINE_BYTES, "requires RV64");

static volatile uintptr_t *data;
static unsigned lines, first, readers, line_only;
static union {
    struct {
        uint64_t sum;
        const volatile uintptr_t *tail;
    };
    _Alignas(64) uint64_t partial[LANES];
} result[THREADS];

static void
probe(unsigned id, unsigned threads)
{
    (void)threads;
    if (id < first || id >= first + readers)
        return;
    if (readers == 1) {
        // A single dependent load per line. Accumulate the observed order
        // so a shortcut to an earlier node cannot pass a final-pointer test.
        const volatile uintptr_t *cursor = data;
        uint64_t hash = 0;
        for (unsigned i = 0; i < lines; i++) {
            uintptr_t next = *cursor;
            hash = hash * 31 + next;
            cursor = (const volatile uintptr_t *)next;
        }
        result[id].tail = cursor;
        result[id].sum = hash;
    } else if (line_only) {
        // Fetch a whole cache line for just one useful word. None of the
        // loaded addresses participates in forming the next load address.
        unsigned count = lines / readers;
        const volatile uintptr_t *p = data + (id - first) * count * WORDS;
        uint64_t a = 0, b = 0, c = 0, d = 0, e = 0, f = 0, g = 0, h = 0;
        for (unsigned i = 0; i < count; i += LANES, p += LANES * WORDS) {
            a += p[0 * WORDS];
            b += p[1 * WORDS];
            c += p[2 * WORDS];
            d += p[3 * WORDS];
            e += p[4 * WORDS];
            f += p[5 * WORDS];
            g += p[6 * WORDS];
            h += p[7 * WORDS];
        }
        result[id].partial[0] = a;
        result[id].partial[1] = b;
        result[id].partial[2] = c;
        result[id].partial[3] = d;
        result[id].partial[4] = e;
        result[id].partial[5] = f;
        result[id].partial[6] = g;
        result[id].partial[7] = h;
    } else {
        // Contiguous, non-overlapping chunks. Independent sums permit
        // multiple outstanding loads. Consume all eight words per line.
        unsigned count = lines / readers;
        const volatile uintptr_t *p = data + (id - first) * count * WORDS;
        uint64_t a = 0, b = 0, c = 0, d = 0;
        for (unsigned i = 0; i < count; i++, p += WORDS) {
            a += p[0];
            b += p[1];
            c += p[2];
            d += p[3];
            a += p[4];
            b += p[5];
            c += p[6];
            d += p[7];
        }
        result[id].sum = a + b + c + d;
    }
}

static int
verify(void)
{
    // Rebuild the permutation only after workend. Line zero starts the
    // cycle. The remaining words identify their absolute index in the array.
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

    unsigned errors = 0;
    uint64_t expected[THREADS][LANES] = {0};
    for (unsigned i = 0; i < lines; i++) {
        unsigned line = order[i];
        uintptr_t next = (uintptr_t)(data + WORDS * order[(i + 1) % lines]);
        unsigned offset = line * WORDS;
        errors += data[offset] != next;
        uint64_t sum = next;
        for (unsigned j = 1; j < WORDS; j++) {
            errors += data[offset + j] != offset + j;
            sum += offset + j;
        }
        unsigned id = first + line / (lines / readers);
        if (readers == 1)
            expected[first][0] = expected[first][0] * 31 + next;
        else if (line_only)
            expected[id][line % LANES] += next;
        else
            expected[id][0] += sum;
    }
    free(order);
    if (readers == 1)
        errors += result[first].tail != data;
    uint64_t checksum = 0;
    for (unsigned i = 0; i < THREADS; i++) {
        for (unsigned lane = 0; lane < (line_only ? LANES : 1); lane++) {
            uint64_t actual = line_only ? result[i].partial[lane] : result[i].sum;
            errors += actual != expected[i][lane];
            checksum += actual;
        }
    }
    printf("RESULT probe checksum=%" PRIu64 " errors=%u\n", checksum, errors);
    return errors != 0;
}

int
benchmark(unsigned threads, unsigned size, unsigned mode)
{
    if (threads != THREADS || !size || size > 65536 || size % THREADS ||
        mode < CHASE_0 || mode > LINES_4_7)
        return 2;
    line_only = mode == LINES_ALL || mode == LINES_4_7;
    if (line_only && size % (THREADS * LANES))
        return 2;
    lines = size;
    first = (mode == CHASE_4 || mode == STREAM_4_7 || mode == LINES_4_7) ? 4 : 0;
    readers = (mode == CHASE_0 || mode == CHASE_4) ? 1 : THREADS - first;
    data = tier_arena(lines * LINE_BYTES);
    if (!data)
        return 2;
    unsigned accesses = (readers == 1 || line_only) ? lines : lines * WORDS;
    printf("PROBE kind=%s core=%s lines=%u accesses=%u bytes=%zu\n",
           readers == 1 ? "chase" : line_only ? "lines" : "stream",
           readers == 1 ? (first ? "4" : "0") : (first ? "4-7" : "all"),
           lines, accesses, accesses * sizeof(*data));
    int rc = run_threads(threads, probe);
    return rc ? rc : verify();
}
