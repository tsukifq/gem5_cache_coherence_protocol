// RV64 pthread guest for the multi-outstanding MESIExDevice mailbox.
#define _GNU_SOURCE
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <unistd.h>

enum { STOP = 5, VECTOR_READ, MIXED, STREAM, ALIAS };
enum { CMD = 0, DONE = 64, READY = 128, DATA = 1024, STRIDE = 64,
       LANES = 16, MAX_THREADS = 8 };
static uintptr_t page;
static unsigned threads, rounds;
static unsigned progress[MAX_THREADS], changes[MAX_THREADS], failed[MAX_THREADS];
static long tids[MAX_THREADS];

static inline volatile uint64_t *word(unsigned off)
{
    return (volatile uint64_t *)(page + off);
}

static inline unsigned line(unsigned lane)
{
    return DATA + lane * STRIDE;
}

// Pairs of threads contend for one line without overwriting one another.
static inline volatile uint32_t *counter(unsigned id)
{
    return (volatile uint32_t *)(page + line(id / 2) + 16 + 4 * id);
}

static inline void publish(unsigned off, uint64_t value)
{
    atomic_store_explicit((_Atomic uint64_t *)(page + off), value, memory_order_release);
}

static inline uint64_t acquire(unsigned off)
{
    return atomic_load_explicit((_Atomic uint64_t *)(page + off), memory_order_acquire);
}

// One slot per core, outside the data lines. No LR or AMO in this barrier.
static void barrier(unsigned id, unsigned step)
{
    publish(READY + STRIDE * id, step);
    for (unsigned j = 0; j < threads; ++j)
        while (acquire(READY + STRIDE * j) < step)
            ;
}

static void prepare(unsigned op, unsigned value, unsigned count, unsigned lanes)
{
    *word(CMD + 8) = op;
    *word(CMD + 16) = DATA;
    *word(CMD + 24) = value;
    *word(CMD + 32) = count;
    *word(CMD + 40) = lanes;
}

static uint64_t wait_for(unsigned seq)
{
    while (acquire(DONE) < seq)
        ;
    return *word(DONE + 8);
}

static uint64_t command(unsigned seq, unsigned op, unsigned value, unsigned count,
                        unsigned lanes)
{
    prepare(op, value, count, lanes);
    publish(CMD, seq);
    return wait_for(seq);
}

static uint64_t payload(unsigned lane, unsigned high)
{
    return ((uint64_t)high << 32) | (0x11000000u + lane);
}

static uint64_t canary(unsigned lane)
{
    return UINT64_C(0xdeadbeefcafe0000) + lane;
}

static unsigned mixed_high(unsigned lane)
{
    return ((lane & 1) ? 0xaabb0000u : 0x22000000u) + lane;
}

static unsigned stream_high(unsigned lane)
{
    return 0x33000000u + LANES * (rounds - 1) + lane;
}

static void dirty(unsigned id)
{
    for (unsigned lane = id; lane < LANES; lane += threads) {
        *word(line(lane)) = payload(lane, 0xaabb0000u + lane);
        *word(line(lane) + 8) = canary(lane);
    }
}

#ifdef MIXED_MEMORY
#include "cxl_mixed.h"
#ifdef DUAL_CXL
#include "numa_lru_cxl.h"
#endif
#endif

static unsigned pressure(unsigned id)
{
    unsigned last[LANES] = {0};
    unsigned n = 0, seen = 0, errors = 0;
    do {
        unsigned lane = (n + id) % LANES;
        uint64_t value = *word(line(lane));
        unsigned high = value >> 32;
        errors += value != payload(lane, high);
        // The odd initial words are numerically greater than the stream.
        // Compare generations, treating the pre-stream value as generation 0.
        unsigned generation = 0;
        if (high != mixed_high(lane)) {
            unsigned index = high - 0x33000000u;
            errors += index >= LANES * rounds || index % LANES != lane;
            generation = index / LANES + 1;
        }
        errors += generation < last[lane];
        seen += generation > last[lane];
        last[lane] = generation;
        *counter(id) = ++n;
#ifdef MIXED_MEMORY
        *local_counter(id) = n;
        errors += *local_word((id + n) % threads) != local_value((id + n) % threads);
#endif
    } while (acquire(DONE) < 3);
    progress[id] = n;
    changes[id] = seen;
    return errors;
}

static void *worker(void *arg)
{
    unsigned id = (uintptr_t)arg, errors = 0;
    tids[id] = syscall(SYS_gettid);
    uint64_t all = 0, odd = 0;
    for (unsigned i = 0; i < LANES; ++i) {
        uint64_t value = payload(i, 0xaabb0000u + i);
        all ^= value;
        if (i & 1)
            odd ^= value;
    }

    dirty(id);
    barrier(id, 1);
    if (!id)
        errors += command(1, VECTOR_READ, 0, LANES, LANES) != all;
    barrier(id, 2);
    dirty(id);
#ifdef MIXED_MEMORY
    errors += local_reservation(id, odd);
#else
    barrier(id, 3);
    if (!id)
        errors += command(2, MIXED, 0x22000000u, LANES, LANES) != odd;
#endif
    barrier(id, 4);
    for (unsigned i = 0; i < LANES; ++i) {
        errors += *word(line(i)) != payload(i, mixed_high(i));
        errors += *word(line(i) + 8) != canary(i);
    }
    barrier(id, 5);
    if (!id) {
        prepare(STREAM, 0x33000000u, LANES * rounds, LANES);
        publish(CMD, 3);
    }
#ifdef DUAL_CXL
    errors += migrate_dram(id);
#endif
    errors += pressure(id);
    errors += wait_for(3) != stream_high(LANES - 1);
    barrier(id, 6);
#ifdef MIXED_MEMORY
    for (unsigned i = 0; i < threads; ++i)
        errors += *local_counter(i) != progress[i] || *local_word(i) != local_value(i);
#endif
    for (unsigned i = 0; i < threads; ++i)
        errors += !progress[i] || *counter(i) != progress[i];
    for (unsigned i = 0; i < LANES; ++i) {
        errors += *word(line(i)) != payload(i, stream_high(i));
        errors += *word(line(i) + 8) != canary(i);
    }

    // Every core holds a different reservation. Start the batch only after
    // all LRs. The device must retire every write before signalling DONE.
    if (!id)
        prepare(STREAM, 0x44000000u, threads, threads);
    barrier(id, 7);
    uintptr_t addr = page + line(id);
    uint64_t prior, rc;
    __asm__ volatile("lr.d.aq %0, (%1)" : "=r"(prior) : "r"(addr) : "memory");
    barrier(id, 8);
    if (!id)
        publish(CMD, 4);
    uint64_t ack = wait_for(4);
    __asm__ volatile("sc.d.rl %0, %1, (%2)" : "=r"(rc)
                     : "r"(UINT64_C(0xbad00000) + id), "r"(addr) : "memory");
    failed[id] = rc != 0;
    errors += !rc || prior != payload(id, stream_high(id)) ||
              ack != 0x44000000u + threads - 1;
    barrier(id, 9);
    for (unsigned i = 0; i < threads; ++i)
        errors += *word(line(i)) != payload(i, 0x44000000u + i);
    barrier(id, 10);

    if (!id) {
        uint64_t expected = 0;
        for (unsigned i = 0; i < 32; i += 2)
            expected ^= payload(0, 0x55000000u + i);
        errors += command(5, ALIAS, 0x55000000u, 32, 1) != expected;
    }
    barrier(id, 11);
    uint64_t final = 0;
    for (unsigned i = 0; i < LANES; ++i) {
        unsigned high = i < threads ? 0x44000000u + i : stream_high(i);
        uint64_t expected = payload(i, i ? high : 0x55000000u + 30);
        final ^= expected;
        errors += *word(line(i)) != expected;
        errors += *word(line(i) + 8) != canary(i);
    }
    for (unsigned i = 0; i < threads; ++i)
        errors += *counter(i) != progress[i];
    barrier(id, 12);
    if (!id) {
        errors += command(6, VECTOR_READ, 0, LANES, LANES) != final;
        command(7, STOP, 0, 1, 1);
    }
    return (void *)(uintptr_t)errors;
}

int main(int argc, char **argv)
{
    if (argc != 4)
        return 2;
    threads = (unsigned)atoi(argv[1]);
    rounds = (unsigned)atoi(argv[2]);
    page = strtoull(argv[3], NULL, 0);
    if (threads < 2 || threads > MAX_THREADS || !rounds || rounds > 1024 || !page)
        return 2;
#ifdef MIXED_MEMORY
#ifdef DUAL_CXL
    if (map_numa())
        return 8;
#endif
    if (map_regions() || check_victims(1))
        return 5;
#endif
    pthread_t workers[MAX_THREADS];
    for (unsigned i = 1; i < threads; ++i)
        if (pthread_create(&workers[i], NULL, worker, (void *)(uintptr_t)i))
            return 3;
    unsigned errors = (uintptr_t)worker(NULL), rejected = 0;
    for (unsigned i = 1; i < threads; ++i) {
        void *result;
        if (pthread_join(workers[i], &result))
            return 4;
        errors += (uintptr_t)result;
    }
    for (unsigned i = 0; i < threads; ++i) {
        errors += tids[i] <= 0;
        for (unsigned j = 0; j < i; ++j)
            errors += tids[i] == tids[j];
        rejected += failed[i];
        printf("MULTI core=%u progress=%u changes=%u\n", i, progress[i], changes[i]);
    }
#ifdef MIXED_MEMORY
    errors += check_victims(0);
    printf("MIXED local_sc=%u pages=16 errors=%u\n", local_successes(), errors);
#endif
    printf("MULTI %s threads=%u rounds=%u sc_fail=%u errors=%u\n",
           errors ? "FAIL" : "PASS", threads, rounds, rejected, errors);
    return errors ? 1 : 0;
}
