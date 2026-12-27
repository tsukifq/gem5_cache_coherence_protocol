// Exercise the read fanout threshold, history suppression and epoch reset.
#define _GNU_SOURCE
#include <fcntl.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

enum { THREADS = 8, REGION = 65536, PAGE = 4096, FIRST = 0x940 };
typedef struct { _Alignas(64) atomic_uint phase; } Gate;
_Alignas(2048) static Gate gates[2];
static unsigned char *arena;

static void
await(Gate *gate, unsigned phase)
{
    for (unsigned i = 0; i < 200000; ++i)
        if (atomic_load_explicit(&gate->phase, memory_order_acquire) == phase)
            return;
    _exit(7);
}

static uint64_t
word(unsigned node, unsigned i)
{
    return UINT64_C(0x1a5b65f22ea6bcf9) * (node + 1) ^
           UINT64_C(0x030507090b0d0f11) * (i + 1);
}

static unsigned
verify(volatile uint64_t *p, unsigned node, unsigned changed)
{
    unsigned errors = 0;
    for (unsigned i = 0; i < 8; ++i)
        errors += p[i] != word(node, i + (changed && i == 3 ? 8 : 0));
    return errors;
}

static unsigned
evict(unsigned core, unsigned offset)
{
    // Separate regions for private spills. Six conflicting lines suffice
    // even when all four ways of the unified L1 initially contain data.
    unsigned errors = 0, first = core == 2 ? 7 : 1;
    volatile uint64_t *fill =
        (volatile uint64_t *)(arena + REGION * (core / 4) + offset);
    for (unsigned j = first; j < first + 6; ++j) {
        errors += fill[j * PAGE / 8] != 0;
        atomic_thread_fence(memory_order_seq_cst);
    }
    return errors;
}

// Both lanes use four harts. Release/acquire gates serialize accesses to
// one target line. The checker independently requires each Home decision.
static void *
worker(void *arg)
{
    unsigned core = (uintptr_t)arg, node = core % 2, errors = 0;
    Gate *gate = &gates[node];
    unsigned offset = FIRST + 128 * node;
    volatile uint64_t *p = (volatile uint64_t *)(arena + REGION * node + offset);
    if (core == node) {
        for (unsigned i = 0; i < 8; ++i)
            p[i] = word(node, i);
        atomic_store_explicit(&gate->phase, 1, memory_order_release);
        await(gate, 4);
        errors += evict(core, offset);
        // Lane 0 migrates 0 -> 4. Lane 1 has three other readers and
        // must make memory current before core 1 can reacquire the line.
        if (node) {
            p[3] = word(node, 11);
            atomic_store_explicit(&gate->phase, 5, memory_order_release);
        } else {
            atomic_store_explicit(&gate->phase, 5, memory_order_release);
            await(gate, 9);
            errors += verify(p, node, 1);
        }
    } else if (node) {
        unsigned phase = (core - 1) / 2;
        await(gate, phase);
        errors += verify(p, node, 0);
        atomic_store_explicit(&gate->phase, phase + 1, memory_order_release);
        if (core == 3) {
            await(gate, 5);
            errors += verify(p, node, 1);
        }
    } else if (core == 4) {
        await(gate, 1);
        errors += verify(p, node, 0);
        atomic_store_explicit(&gate->phase, 2, memory_order_release);
        await(gate, 5);
        // As the successor, leave a single eligible reader behind.
        // Without the remembered handoff, this would migrate 4 -> 6.
        errors += evict(core, offset);
        atomic_store_explicit(&gate->phase, 6, memory_order_release);
    } else if (core == 6) {
        await(gate, 2);
        errors += verify(p, node, 0);
        atomic_store_explicit(&gate->phase, 4, memory_order_release);
        await(gate, 7);
        errors += verify(p, node, 1);
        atomic_store_explicit(&gate->phase, 8, memory_order_release);
    } else {
        await(gate, 6);
        // Refill from the history-forced writeback and start a new dirty
        // sharing phase. This time core 6 must be allowed to adopt.
        p[3] = word(node, 11);
        atomic_store_explicit(&gate->phase, 7, memory_order_release);
        await(gate, 8);
        errors += evict(core, offset);
        atomic_store_explicit(&gate->phase, 9, memory_order_release);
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
    printf("SELECTIVE %s threads=8 lines=2 errors=%u\n",
           errors ? "FAIL" : "PASS", errors);
    return errors ? 1 : 0;
}
