// Five-point Jacobi smoothing on a square grid with fixed boundaries.
#include "bench.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

static uint32_t *grid[2];
static size_t side, stride;
static unsigned steps;

static uint32_t
initial(size_t y, size_t x)
{
    if (y == 0 || x == 0 || y + 1 == side || x + 1 == side)
        return 65535;
    // The sum of five 16-bit values fits comfortably in uint32_t.
    return (2897u * y + 1021u * x + 73u * x * y) & 65535u;
}

static void
smooth(unsigned id, unsigned threads)
{
    const size_t begin = 1 + (side - 2) * id / threads;
    const size_t end = 1 + (side - 2) * (id + 1) / threads;
    for (unsigned t = 0; t < steps; t++) {
        const uint32_t *restrict src = grid[t & 1];
        uint32_t *restrict dst = grid[(t + 1) & 1];
        for (size_t y = begin; y < end; y++) {
            const uint32_t *row = src + y * stride;
            const uint32_t *north = row - stride;
            const uint32_t *south = row + stride;
            uint32_t *out = dst + y * stride;
            for (size_t x = 1; x + 1 < side; x++)
                out[x] = (north[x] + south[x] + row[x - 1] + row[x] +
                          row[x + 1]) / 5u;
        }
        // The next step reads the rows just published by adjacent workers.
        sync_threads();
    }
}

static int
verify(void)
{
    // Rebuild the initial grid independently. Use packed rows, reverse
    // traversal and a wider accumulator for the serial reference.
    const size_t cells = side * side;
    uint32_t *storage = malloc(2 * cells * sizeof(*storage));
    if (!storage)
        return 2;
    uint32_t *a = storage, *b = storage + cells;
    for (size_t y = 0; y < side; y++)
        for (size_t x = 0; x < side; x++)
            a[y * side + x] = b[y * side + x] = initial(y, x);
    for (unsigned t = 0; t < steps; t++) {
        for (size_t y = side - 2; y > 0; y--) {
            for (size_t x = side - 2; x > 0; x--) {
                size_t i = y * side + x;
                uint64_t sum = a[i];
                sum += a[i - 1] + a[i + 1];
                sum += a[i - side] + a[i + side];
                b[i] = (uint32_t)(sum / 5);
            }
        }
        uint32_t *tmp = a;
        a = b;
        b = tmp;
    }

    size_t errors = 0;
    uint64_t checksum = 0;
    for (size_t y = 0; y < side; y++) {
        for (size_t x = 0; x < side; x++) {
            size_t i = y * side + x;
            uint32_t value = grid[steps & 1][y * stride + x];
            errors += value != a[i];
            checksum += (uint64_t)(i + 1) * value;
        }
    }
    free(storage);
    printf("RESULT jacobi checksum=%llu errors=%zu\n",
           (unsigned long long)checksum, errors);
    return errors != 0;
}

int
benchmark(unsigned threads, unsigned size, unsigned repeats)
{
    if (!threads || size < 3 || !repeats)
        return 2;
    side = size;
    steps = repeats;
    // A row occupies an integer number of 64-byte cache lines.
    stride = (side + 15) & ~(size_t)15;
    if (side > SIZE_MAX / sizeof(uint32_t) / 2 / stride)
        return 2;
    size_t plane = side * stride;
#ifdef TIER_BENCH
    grid[0] = tier_arena(2 * plane * sizeof(uint32_t));
#else
    grid[0] = aligned_alloc(64, 2 * plane * sizeof(uint32_t));
#endif
    if (!grid[0])
        return 2;
    grid[1] = grid[0] + plane;
    for (size_t y = 0; y < side; y++) {
        for (size_t x = 0; x < side; x++) {
            size_t i = y * stride + x;
            grid[0][i] = grid[1][i] = initial(y, x);
        }
    }
    int rc = run_threads(threads, smooth);
    if (!rc)
        rc = verify();
    release_data(grid[0]);
    return rc;
}
