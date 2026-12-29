#define _GNU_SOURCE
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <unistd.h>

enum { MAX_THREADS = 8, MAX_ROUNDS = 1024 };
static unsigned threads, rounds;

// Keep synchronization words off the cache lines containing the data.
_Alignas(64) static atomic_uint ready, finished, ticket, turn, cas_count;
_Alignas(64) static volatile uint64_t payload;
_Alignas(64) static volatile unsigned lanes[MAX_THREADS];
_Alignas(64) static unsigned tickets[MAX_THREADS][MAX_ROUNDS];
static unsigned char seen[MAX_THREADS * MAX_ROUNDS];
static long tids[MAX_THREADS];

// A page stride aliases one set in each of the default caches. Bring a
// victim back up, then overflow the LLC and verify every dirty word.
_Alignas(4096) static volatile uint64_t lines[32][4096 / sizeof(uint64_t)];

static uint64_t
value(unsigned i)
{
    return UINT64_C(0x1122334455667788) + UINT64_C(0x100000001) * i;
}

static int
check_eviction(void)
{
    // The O3 core can issue the reload before the earlier stores reach
    // Ruby. Order only the phases of this single-threaded replacement
    // probe. Leave independent accesses within each phase concurrent.
    for (unsigned i = 0; i < 6; i++)
        lines[i][0] = value(i);
    atomic_thread_fence(memory_order_seq_cst);
    if (lines[0][0] != value(0))
        return 1;
    atomic_thread_fence(memory_order_seq_cst);
    for (unsigned i = 6; i < 32; i++)
        lines[i][0] = value(i);
    atomic_thread_fence(memory_order_seq_cst);
    for (unsigned i = 0; i < 32; i++)
        if (lines[i][0] != value(i))
            return 1;
    return 0;
}

static void
barrier(atomic_uint *arrivals)
{
    atomic_fetch_add_explicit(arrivals, 1, memory_order_acq_rel);
    while (atomic_load_explicit(arrivals, memory_order_acquire) != threads)
        ;
}

static void *
worker(void *arg)
{
    unsigned id = (uintptr_t)arg;
    unsigned errors = 0;
    tids[id] = syscall(SYS_gettid);
    barrier(&ready);
    for (unsigned i = 0; i < rounds; i++) {
        // An atomic RMW plus independent stores to words on the same line.
        tickets[id][i] = atomic_fetch_add_explicit(&ticket, 1, memory_order_relaxed);
        lanes[id] = i + 1;

        // RV64GC uses LR/SC here. If two cores reserve the same value,
        // an invalidated reservation must fail and retry the increment.
        unsigned old = atomic_load_explicit(&cas_count, memory_order_relaxed);
        while (!atomic_compare_exchange_weak_explicit(
                &cas_count, &old, old + 1, memory_order_relaxed,
                memory_order_relaxed))
            ;
    }
    barrier(&finished);
    for (unsigned j = 0; j < threads; j++)
        errors += lanes[j] != rounds;

    // Publish data to the next core. Check every transfer, including
    // wraparound, with a distinct value on a separate shared line.
    for (unsigned i = 0; i < rounds; i++) {
        unsigned step = i * threads + id;
        while (atomic_load_explicit(&turn, memory_order_acquire) != step)
            ;
        errors += payload != value(step);
        payload = value(step + 1);
        atomic_store_explicit(&turn, step + 1, memory_order_release);
    }
    return (void *)(uintptr_t)errors;
}

int
main(int argc, char **argv)
{
    if (argc != 3)
        return 2;
    threads = (unsigned)atoi(argv[1]);
    rounds = (unsigned)atoi(argv[2]);
    if (threads < 2 || threads > MAX_THREADS || !rounds || rounds > MAX_ROUNDS)
        return 2;
    if (check_eviction()) {
        puts("FAIL dirty line readback");
        return 3;
    }
    payload = value(0);
    pthread_t workers[MAX_THREADS];
    for (unsigned j = 1; j < threads; j++) {
        int rc = pthread_create(&workers[j], NULL, worker, (void *)(uintptr_t)j);
        if (rc) {
            printf("FAIL pthread_create %d\n", rc);
            return 4;
        }
    }
    unsigned errors = (uintptr_t)worker(NULL);
    for (unsigned j = 1; j < threads; j++) {
        void *result;
        if (pthread_join(workers[j], &result))
            return 5;
        errors += (uintptr_t)result;
    }
    unsigned total = threads * rounds;
    for (unsigned j = 0; j < threads; j++) {
        errors += tids[j] <= 0;
        for (unsigned k = 0; k < j; k++)
            errors += tids[j] == tids[k];
        for (unsigned i = 0; i < rounds; i++) {
            unsigned t = tickets[j][i];
            if (t >= total || seen[t])
                errors++;
            else
                seen[t] = 1;
        }
    }
    errors += ticket != total || cas_count != total || turn != total ||
              payload != value(total);
    printf("PTHREAD %s threads=%u rounds=%u tickets=%u cas=%u transfers=%u errors=%u\n",
           errors ? "FAIL" : "PASS", threads, rounds, (unsigned)ticket,
           (unsigned)cas_count, (unsigned)turn, errors);
    return errors ? 1 : 0;
}
