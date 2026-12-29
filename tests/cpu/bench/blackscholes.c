// PARSEC Black-Scholes adapter, with the same pthread launcher and timed
// region as the other kernels.
#include "bench.h"
#include <limits.h>
#include <stdint.h>

#define main parsec_unused_main
#include <blackscholes.c>
#undef main

static const struct {
    float spot, exercise, interest, dividend, vol, years;
    const char *kind;
    float divs;
    double reference;
} samples[] = {
#include <optionData.txt>
};

static unsigned batches;

static unsigned sample_index(unsigned i)
{
#ifdef SERVER_BENCH
    return i % (sizeof(samples) / sizeof(samples[0]));
#else
    return i;
#endif
}

static void worker(unsigned id, unsigned threads)
{
#ifdef SERVER_BENCH
    // Keep PARSEC's formula and contiguous partitions, but run one pass
    // per requested batch instead of NUM_RUNS passes per batch.
    unsigned span = (unsigned)numOptions / threads;
    for (unsigned r = 0; r < batches; ++r)
        for (unsigned i = id * span; i < (id + 1) * span; ++i)
            prices[i] = BlkSchlsEqEuroNoDiv(sptprice[i], strike[i], rate[i],
                                             volatility[i], otime[i], otype[i], 0);
#else
    (void)threads;
    int tid = (int)id;
    for (unsigned r = 0; r < batches; ++r)
        bs_thread(&tid);
#endif
}

int benchmark(unsigned threads, unsigned size, unsigned repeats)
{
#ifdef SERVER_BENCH
    if (!size || size > INT_MAX || size % threads || !repeats)
#else
    if (!size || size > sizeof(samples) / sizeof(samples[0]) || size % threads)
#endif
        return 2;
    numOptions = (int)size;
    nThreads = (int)threads;
    batches = repeats;
    // Align the output so each worker owns whole lines at 128 options.
#ifdef SERVER_BENCH
    // The arena requires equal halves of whole cache lines (28 B/option).
    size_t count = (size + 31u) & ~31u;
#else
    size_t count = (size + 15u) & ~15u;
#endif
#ifdef TIER_BENCH
    float *buffer = tier_arena(count * (6 * sizeof(*buffer) + sizeof(*otype)));
    if (!buffer)
        return 2;
    otype = (int *)(buffer + 6 * count);
#else
    float *buffer = aligned_alloc(64, 6 * count * sizeof(*buffer));
    otype = aligned_alloc(64, count * sizeof(*otype));
    if (!buffer || !otype)
        return 2;
#endif
    sptprice = buffer;
    strike = sptprice + count;
    rate = strike + count;
    volatility = rate + count;
    otime = volatility + count;
    prices = otime + count;
    for (unsigned i = 0; i < size; ++i) {
        unsigned k = sample_index(i);
        sptprice[i] = samples[k].spot;
        strike[i] = samples[k].exercise;
        rate[i] = samples[k].interest;
        volatility[i] = samples[k].vol;
        otime[i] = samples[k].years;
        otype[i] = samples[k].kind[0] == 'P';
        prices[i] = NAN;
    }
    int rc = run_threads(threads, worker);
    if (rc)
        return rc;
    unsigned errors = 0;
    uint64_t checksum = 0;
    for (unsigned i = 0; i < size; ++i) {
        // PARSEC's absolute error tolerance. Reject NaNs too.
        errors += !(fabs(prices[i] - samples[sample_index(i)].reference) < 1e-4);
        uint32_t bits;
        memcpy(&bits, &prices[i], sizeof(bits));
        checksum = checksum * 31 + bits;
    }
    printf("RESULT blackscholes checksum=%llu errors=%u\n",
           (unsigned long long)checksum, errors);
    release_data(buffer);
    release_data(otype);
    return errors != 0;
}
