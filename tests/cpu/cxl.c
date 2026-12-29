// RV64 SE guest for MESIExDevice. All mailbox and target traffic is cacheable.
#define _GNU_SOURCE
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <unistd.h>

enum { READ = 1, WRITE, WRITE32, BURST, STOP };
enum { CMD = 0, DONE = 64, DOUBLE = 128, WORD = 192, SHARED = 256,
       STREAM = 320, OTHER = 384, LANES = 448, RACE = 512,
       MAX_THREADS = 8, RACES = 16 };
static uintptr_t page;
static unsigned threads, rounds;
static long tids[MAX_THREADS];
static unsigned pairs[MAX_THREADS], changes[MAX_THREADS];
static unsigned wins, losses, race_mask;
static uint64_t race_expected;

typedef struct { _Alignas(64) atomic_uint step; } Slot;
static Slot ready[MAX_THREADS];

static inline volatile uint64_t *word(unsigned off)
{
    return (volatile uint64_t *)(page + off);
}

static inline void publish(unsigned off, uint64_t value)
{
    atomic_store_explicit((_Atomic uint64_t *)(page + off), value, memory_order_release);
}

static inline uint64_t acquire(unsigned off)
{
    return atomic_load_explicit((_Atomic uint64_t *)(page + off), memory_order_acquire);
}

// A different cache line per thread. No extra LR or AMO in the tested interval.
static void barrier(unsigned id, unsigned step)
{
    atomic_store_explicit(&ready[id].step, step, memory_order_release);
    for (unsigned j = 0; j < threads; ++j)
        while (atomic_load_explicit(&ready[j].step, memory_order_acquire) < step)
            ;
}

static void prepare(unsigned op, unsigned offset, uint64_t value, unsigned count)
{
    *word(CMD + 8) = op;
    *word(CMD + 16) = offset;
    *word(CMD + 24) = value;
    *word(CMD + 32) = count;
}

static inline uint64_t wait_for(unsigned seq)
{
    while (acquire(DONE) < seq)
        ;
    return *word(DONE + 8);
}

static uint64_t command(unsigned seq, unsigned op, unsigned off, uint64_t data)
{
    prepare(op, off, data, 1);
    publish(CMD, seq);
    return wait_for(seq);
}

static inline uint64_t lr_d(uintptr_t addr)
{
    uint64_t result;
    __asm__ volatile("lr.d.aq %0, (%1)" : "=r"(result) : "r"(addr) : "memory");
    return result;
}

static inline uint64_t sc_d(uintptr_t addr, uint64_t data)
{
    uint64_t rc;
    __asm__ volatile("sc.d.rl %0, %1, (%2)" : "=r"(rc) : "r"(data), "r"(addr) : "memory");
    return rc;
}

// Matched unconstrained LR/SC tests. The doorbell and the wait are identical.
// A same-address device write must invalidate the reservation. The high-word
// test also checks that four untouched dirty bytes survive both writers.
static unsigned check_pair(unsigned seq, int narrow, int conflict)
{
    const unsigned base = narrow ? WORD : DOUBLE;
    const unsigned offset = base + (narrow ? 4 : 0);
    const uintptr_t addr = page + offset;
    const uint64_t old = UINT64_C(0x1234567855aaccee);
    const uint64_t host = 0x33445566, dev = 0x778899aa;
    *word(base) = old;
    *word(OTHER) = old;  // Require an actual dirty recall even in the control.
    prepare(narrow ? WRITE32 : WRITE, conflict ? offset : OTHER, dev, 1);
    atomic_thread_fence(memory_order_seq_cst);
    uint64_t seen, rc;
    if (narrow)
        __asm__ volatile("lr.w.aq %0, (%1)" : "=r"(seen) : "r"(addr) : "memory");
    else
        seen = lr_d(addr);
    publish(CMD, seq);
    uint64_t ack = wait_for(seq);
    if (narrow)
        __asm__ volatile("sc.w.rl %0, %1, (%2)" : "=r"(rc) : "r"(host), "r"(addr) : "memory");
    else
        rc = sc_d(addr, host);
    const uint64_t expected = conflict ? dev : host;
    const uint64_t line = narrow ? (expected << 32) | (uint32_t)old : expected;
    const uint64_t other = conflict ? old : (narrow ? (old >> 32 << 32) | dev : dev);
    unsigned errors = (seen != (narrow ? old >> 32 : old)) +
                      (ack != dev) + ((rc != 0) != conflict) + (*word(base) != line) +
                      (*word(OTHER) != other);
    if (rc) ++losses;
    else ++wins;
    if (errors)
        printf("PAIR FAIL seq=%u lr=%lx sc=%lu got=%lx expected=%lx\n",
               seq, (unsigned long)seen, (unsigned long)rc,
               (unsigned long)*word(base), (unsigned long)line);
    return errors;
}

// An older load has a long address dependency. The younger same-address
// load is independent, so it can issue before the older one on O3.
static inline void ordered_pair(uint64_t *a, uint64_t *b)
{
    uint64_t dep, first, second;
    __asm__ volatile(
        "li %[dep], 0\n"
        ".rept 6\n divu %[dep], %[dep], %[addr]\n .endr\n"
        "add %[dep], %[addr], %[dep]\n"
        "ld %[first], 0(%[dep])\n"
        "ld %[second], 0(%[addr])\n"
        : [dep] "=&r"(dep), [first] "=&r"(first), [second] "=r"(second)
        : [addr] "r"(page + STREAM) : "memory");
    *a = first;
    *b = second;
}

static void *worker(void *arg)
{
    unsigned id = (uintptr_t)arg, errors = 0;
    tids[id] = syscall(SYS_gettid);
    barrier(id, 1);
    if (!id) {
        errors += check_pair(1, 0, 0);
        errors += command(2, READ, DOUBLE, 0) != 0x33445566;
        errors += check_pair(3, 0, 1);
        errors += check_pair(4, 1, 0);
        errors += command(5, READ, WORD, 0) != UINT64_C(0x3344556655aaccee);
        errors += check_pair(6, 1, 1);
        *word(SHARED) = 100;
        *word(STREAM) = 0;
    }
    barrier(id, 2);
    unsigned seq = 7, step = 3;
    for (unsigned r = 0; r < rounds; ++r) {
        // Establish clean shared copies before any thread executes LR.
        errors += *word(SHARED) != 100 + r;
        barrier(id, step++);
        if (!id)
            prepare(WRITE, SHARED, 101 + r, 1);
        uint64_t prior = lr_d(page + SHARED);
        barrier(id, step++);
        if (!id)
            publish(CMD, seq);
        uint64_t ack = wait_for(seq++);
        uint64_t rc = sc_d(page + SHARED, 0xbad00000 + id);
        errors += prior != 100 + r || ack != 101 + r || !rc || *word(SHARED) != 101 + r;
        barrier(id, step++);

        // Dirty false sharing. DMA changes the high half of lane zero.
        *word(LANES + 8 * id) = (UINT64_C(0xcafebabe) << 32) + 8 * r + id;
        barrier(id, step++);
        if (!id)
            command(seq, WRITE32, LANES + 4, 0x12340000 + r);
        wait_for(seq++);
        for (unsigned i = 0; i < threads; ++i) {
            uint64_t high = i ? 0xcafebabe : 0x12340000 + r;
            errors += *word(LANES + i * 8) != (high << 32) + 8 * r + i;
        }
        barrier(id, step++);
    }

    // Race an upgrade from S with an overlapping half-width device write.
    // Success orders the full SC before DMA. Failure leaves the old low
    // word. A late successful SC would overwrite the device's high word.
    for (unsigned r = 0; r < RACES; ++r) {
        const uint64_t old = 0x1000 + r, data = 0x2000 + r, dev = 0x3000 + r;
        if (!id) {
            *word(RACE) = old;
            prepare(WRITE32, RACE + 4, dev, 1);
        }
        barrier(id, step++);
        errors += *word(RACE) != old;
        barrier(id, step++);
        if (!id) {
            uint64_t prior = lr_d(page + RACE);
            publish(CMD, seq);
            uint64_t addr = page + RACE;
            // Vary SC issue time without waiting for a device response.
            for (unsigned i = 0; i < r; ++i)
                __asm__ volatile("divu %0, %0, %1" : "+r"(addr) : "r"(1UL));
            uint64_t rc = sc_d(addr, data);
            race_mask |= (unsigned)(!rc) << r;
            errors += wait_for(seq) != dev;
            errors += prior != old;
            race_expected = (dev << 32) + (rc ? old : data);
        }
        ++seq;
        barrier(id, step++);
        errors += *word(RACE) != race_expected;
        barrier(id, step++);
    }

    const unsigned count = 16 + rounds * 4;
    errors += *word(STREAM) != 0;
    barrier(id, step++);
    if (!id) {
        prepare(BURST, STREAM, 1, count);
        publish(CMD, seq);
    }
    uint64_t prev = 0;
    unsigned reads = 0, observed = 0;
    do {
        uint64_t first, second;
        ordered_pair(&first, &second);
        errors += prev > first || first > second || second > count;
        observed += prev < second;
        prev = second;
        ++reads;
    } while (acquire(DONE) < seq);
    errors += *word(STREAM) != count;
    errors += reads < 2 || !observed;
    pairs[id] = reads;
    changes[id] = observed;
    barrier(id, step++);
    if (!id) {
        errors += command(++seq, READ, STREAM, 0) != count;
        command(++seq, STOP, OTHER, 0);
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
    if (threads < 2 || threads > MAX_THREADS || !rounds || !page)
        return 2;
    pthread_t workers[MAX_THREADS];
    for (unsigned i = 1; i < threads; ++i)
        if (pthread_create(&workers[i], NULL, worker, (void *)(uintptr_t)i))
            return 3;
    unsigned errors = (uintptr_t)worker(NULL);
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
        printf("CXL core=%u pairs=%u changes=%u\n", i, pairs[i], changes[i]);
    }
    printf("CXL race success_mask=%x\n", race_mask);
    printf("CXL %s threads=%u rounds=%u control_ok=%u conflict_fail=%u "
           "shared_sc=%u burst=%u errors=%u\n", errors ? "FAIL" : "PASS",
           threads, rounds, wins, losses, threads * rounds, 16 + 4 * rounds, errors);
    return errors ? 1 : 0;
}
