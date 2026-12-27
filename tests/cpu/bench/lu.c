// Dense, in-place Doolittle LU with cyclic row ownership and no pivoting.
#include "bench.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static double *matrix;
static unsigned n, stride, rounds;

// Construct A = L U in O(n^2). For i > j, L[i,j] = p(i) s(j) / D,
// U[j,i] = p(i) s(j). The diagonals are 1 and D, respectively. Each
// earlier column contributes p(i) p(j) / D because s(k)^2 = 1.
// D is a power of two, so all intermediate results are exact in binary64.
// For n <= 1024, each off-diagonal entry has magnitude < 11, and A is
// strictly diagonally dominant.
static const double D = 16384.0;

static double
p(unsigned i)
{
    return 1 + i % 7;
}

static double
s(unsigned i)
{
    return (i & 1) ? -1.0 : 1.0;
}

static void
factor(unsigned id, unsigned threads)
{
    for (unsigned r = 0; r < rounds; r++) {
        double *a = matrix + (size_t)r * n * stride;
        unsigned first = id;
        for (unsigned k = 0; k + 1 < n; k++) {
            // Only the owning thread writes a row. Once published at
            // the previous barrier, the pivot row is read-only.
            if (first == k)
                first += threads;
            const double *pivot = a + k * stride;
            const double inverse = 1.0 / pivot[k];
            for (unsigned i = first; i < n; i += threads) {
                double *row = a + i * stride;
                const double multiplier = row[k] * inverse;
                row[k] = multiplier;
                for (unsigned j = k + 1; j < n; j++)
                    row[j] -= multiplier * pivot[j];
            }
            sync_threads();
        }
    }
}

int
benchmark(unsigned threads, unsigned size, unsigned repeats)
{
    if (!threads || size < 2 || size > 1024 || !repeats)
        return 2;
    n = size;
    rounds = repeats;
    // Align each row to a 64-byte cache line. Keep every result for
    // verification outside the measured parallel region.
    stride = (n + 7u) & ~7u;
    const size_t bytes = (size_t)n * stride * sizeof(double);
    if (rounds > SIZE_MAX / bytes)
        return 2;
#ifdef TIER_BENCH
    matrix = tier_arena(rounds * bytes);
#else
    matrix = aligned_alloc(64, rounds * bytes);
#endif
    if (!matrix)
        return 2;

    for (unsigned r = 0; r < rounds; r++) {
        double *a = matrix + (size_t)r * n * stride;
        for (unsigned i = 0; i < n; i++) {
            for (unsigned j = 0; j < n; j++) {
                unsigned k = i < j ? i : j;
                unsigned last = i < j ? j : i;
                double edge = i == j ? D : p(last + r) * s(k + r);
                a[i * stride + j] = edge + k * p(i + r) * p(j + r) / D;
            }
        }
    }

    int rc = run_threads(threads, factor);
    if (rc) {
        release_data(matrix);
        return rc;
    }

    size_t errors = 0;
    uint64_t checksum = 0;
    for (unsigned r = 0; r < rounds; r++) {
        const double *a = matrix + (size_t)r * n * stride;
        for (unsigned i = 0; i < n; i++) {
            for (unsigned j = 0; j < n; j++) {
                double expected = D;
                if (i > j)
                    expected = p(i + r) * s(j + r) / D;
                if (i < j)
                    expected = s(i + r) * p(j + r);
                double actual = a[i * stride + j];
                errors += actual != expected;
                uint64_t bits;
                memcpy(&bits, &actual, sizeof(bits));
                checksum = checksum * 31 + (bits ^ (bits >> 32));
            }
        }
    }
    release_data(matrix);
    printf("RESULT lu checksum=%" PRIu64 " errors=%zu\n", checksum, errors);
    return errors != 0;
}
