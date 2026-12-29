// Force two private PUTX requests to race the directory's adoption probe.
#define _GNU_SOURCE
#include <fcntl.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

enum { THREADS = 8, REGION = 65536, PAGE = 4096, FIRST = 0x440 };
typedef struct { _Alignas(64) _Atomic uint64_t value; } Flag;
typedef struct { Flag init, first, second, cycle, retired, updated; } Gates;
_Alignas(2048) static Gates gates[2];
static unsigned char *arena;

static uint64_t
cycle(void)
{
    uint64_t now;
    __asm__ volatile ("rdcycle %0" : "=r"(now) :: "memory");
    return now;
}

static void
wait_until(uint64_t goal)
{
    while (cycle() < goal)
        ;
    atomic_thread_fence(memory_order_seq_cst);
}

static void
signal(Flag *flag, uint64_t value)
{
    atomic_store_explicit(&flag->value, value, memory_order_release);
}

static uint64_t
await(Flag *flag)
{
    for (unsigned n = 0; n < 200000; ++n) {
        uint64_t value = atomic_load_explicit(&flag->value, memory_order_acquire);
        if (value)
            return value;
    }
    _exit(7);
}

static uint64_t
word(unsigned lane, unsigned i)
{
    return UINT64_C(0x5a91750391) * (lane + 1) +
           UINT64_C(0xfefdfcfbfaf9f8f7) * (i + 1);
}

static unsigned
verify(volatile uint64_t *p, unsigned lane, unsigned changed)
{
    unsigned errors = 0;
    for (unsigned i = 0; i < 8; ++i)
        errors += p[i] != word(lane + (changed && i == 3 ? 2 : 0), i);
    return errors;
}

static void *
worker(void *arg)
{
    unsigned id = (uintptr_t)arg, lane = id % 2, errors = 0;
    unsigned offset = FIRST + lane * 128;
    Gates *g = &gates[lane];
    volatile uint64_t *p = (volatile uint64_t *)(arena + offset);
    if (id < 2 || (id >= 4 && id < 6)) {
        // Cores 0/1 own dirty lines. Their first readers are 4/5. Only
        // line 1 has another reader (7), who will keep the line resident.
        if (id < 2) {
            for (unsigned i = 0; i < 8; ++i)
                p[i] = word(lane, i);
            signal(&g->init, 1);
            await(&g->second);
        } else {
            await(&g->init);
            errors += verify(p, lane, 0);
            signal(&g->first, 1);
        }
        // Two local data misses plus code in the unified 4-way L1 put
        // replacement pressure on the target. Align the next misses using
        // each O3's cycle CSR and verify actual overlap in the Ruby trace.
        volatile uint64_t *fill =
            (volatile uint64_t *)(arena + (id / 4) * REGION + offset);
        for (unsigned j = 1; j <= 2; ++j) {
            errors += fill[j * PAGE / 8] != 0;
            atomic_thread_fence(memory_order_seq_cst);
        }
        if (id < 2)
            signal(&g->cycle, cycle() + 2500);
        uint64_t start = await(&g->cycle);
        wait_until(start);
        errors += fill[3 * PAGE / 8] != 0;
        atomic_thread_fence(memory_order_seq_cst);
        if (id < 2) {
            await(&g->retired);
            wait_until(start + 1500);
            if (lane == 0) {
                // All readers evicted. Reacquire the dirty victim in the LLC.
                p[3] = word(lane + 2, 3);
                signal(&g->updated, 1);
            }
        } else {
            signal(&g->retired, 1);
        }
    } else if (id >= 6) {
        await(&g->first);
        if (lane == 1) {
            errors += verify(p, lane, 0);
            // Neither dirty responsibility nor a departing reader writes
            // the line. This model should preserve hart 7's reservation.
            // This is an unconstrained LR/SC test, not an ISA guarantee.
            uint64_t prior, status;
            __asm__ volatile ("lr.d.aq %0, (%1)" : "=r"(prior)
                              : "r"(&p[3]) : "memory");
            errors += prior != word(lane, 3);
            signal(&g->second, 1);
            await(&g->retired);
            wait_until(await(&g->cycle) + 1500);
            __asm__ volatile ("sc.d.rl %0, %1, (%2)" : "=r"(status)
                              : "r"(word(lane + 2, 3)), "r"(&p[3]) : "memory");
            errors += status != 0;
            signal(&g->updated, 1);
        } else {
            signal(&g->second, 1);
        }
    } else {
        await(&g->updated);
        errors += verify(p, lane, 1);
    }
    return (void *)(uintptr_t)errors;
}

int
main(int argc, char **argv)
{
    if (argc != 3 || atoi(argv[1]) != THREADS || atoi(argv[2]) != 1)
        return 2;
    int fd = open("/dev/numa", O_RDWR);
    if (fd < 0)
        return 3;
    void *where = (void *)(uintptr_t)0x40000000;
    arena = mmap(where, 2 * REGION, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (arena != where)
        return 4;
    pthread_t threads[THREADS];
    for (unsigned j = 1; j < THREADS; ++j)
        if (pthread_create(&threads[j], NULL, worker, (void *)(uintptr_t)j))
            return 5;
    unsigned errors = (uintptr_t)worker(NULL);
    for (unsigned j = 1; j < THREADS; ++j) {
        void *result;
        if (pthread_join(threads[j], &result))
            return 6;
        errors += (uintptr_t)result;
    }
    printf("MIGRATION %s threads=8 lines=2 errors=%u\n",
           errors ? "FAIL" : "PASS", errors);
    return errors ? 1 : 0;
}
