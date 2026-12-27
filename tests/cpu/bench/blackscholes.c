// PARSEC Black-Scholes adapter. Use its original worker and test data,
// with the same pthread launcher and timed region as the other kernels.
#include "bench.h"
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

static void worker(unsigned id, unsigned threads)
{
    (void)threads;
    int tid = (int)id;
    for (unsigned r = 0; r < batches; ++r)
        bs_thread(&tid);
}

int benchmark(unsigned threads, unsigned size, unsigned repeats)
{
    if (!size || size > sizeof(samples) / sizeof(samples[0]) || size % threads)
        return 2;
    numOptions = (int)size;
    nThreads = (int)threads;
    batches = repeats;
    // Align the output so each worker owns whole lines at 128 options.
    size_t count = (size + 15u) & ~15u;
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
        sptprice[i] = samples[i].spot;
        strike[i] = samples[i].exercise;
        rate[i] = samples[i].interest;
        volatility[i] = samples[i].vol;
        otime[i] = samples[i].years;
        otype[i] = samples[i].kind[0] == 'P';
        prices[i] = NAN;
    }
    int rc = run_threads(threads, worker);
    if (rc)
        return rc;
    unsigned errors = 0;
    uint64_t checksum = 0;
    for (unsigned i = 0; i < size; ++i) {
        // PARSEC's absolute error tolerance. Reject NaNs too.
        errors += !(fabs(prices[i] - samples[i].reference) < 1e-4);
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
