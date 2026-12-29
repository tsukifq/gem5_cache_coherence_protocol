// Exercise the last owner, writer and replacement paths of dirty sharing.
#define _GNU_SOURCE
#include <fcntl.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

enum { NODES = 2, LANES = 4, THREADS = 8, REGION = 65536, LINE = 64,
       WORDS = 8, PAGE = 4096, FIRST = 0x240 };
enum { TRANSFER, UPGRADE, VICTIM, WRITEBACK };
typedef struct { _Alignas(LINE) atomic_uint phase; } Gate;
_Alignas(2048) static Gate gates[THREADS];
static unsigned char *arena;
static atomic_uint ready;

static void
await(atomic_uint *flag, unsigned value)
{
    for (unsigned n = 0; n < 200000; ++n)
        if (atomic_load_explicit(flag, memory_order_acquire) >= value)
            return;
    fprintf(stderr, "Owned timeout waiting for %u\n", value);
    _exit(7);
}

// Six distinct conflicting lines evict the target from the 4-way L1.
// Reader and owner use disjoint pages. Check every fill against fresh DRAM.
static unsigned
evict(volatile uint64_t *p, unsigned first_page)
{
    unsigned errors = 0;
    for (unsigned j = first_page; j < first_page + 6; ++j) {
        errors += p[j * PAGE / sizeof(*p)] != 0;
        atomic_thread_fence(memory_order_seq_cst);
    }
    return errors;
}

static uint64_t
word(unsigned slot, unsigned i)
{
    return UINT64_C(0x9e3779b97f4a7c15) * (slot + 1) ^
           UINT64_C(0x01030507090b0d0f) * (i + 1);
}

static unsigned
verify(volatile uint64_t *p, unsigned slot, int changed)
{
    unsigned errors = 0;
    for (unsigned i = 0; i < WORDS; ++i)
        errors += p[i] != word(slot + (changed && i == 3 ? THREADS : 0), i);
    return errors;
}

// Each lane is a pair of cores on opposite sockets. A release/acquire
// handshake orders every conflicting use of the same non-atomic data.
static void *
worker(void *arg)
{
    unsigned id = (uintptr_t)arg, lane = id % LANES, errors = 0;
    atomic_fetch_add_explicit(&ready, 1, memory_order_acq_rel);
    await(&ready, THREADS);
    for (unsigned node = 0; node < NODES; ++node) {
        unsigned slot = node * LANES + lane;
        atomic_uint *gate = &gates[slot].phase;
        volatile uint64_t *p = (volatile uint64_t *)(
            arena + node * REGION + FIRST + lane * 2 * LINE);
        if (id == slot) {
            for (unsigned i = 0; i < WORDS; ++i)
                p[i] = word(slot, i);
            atomic_store_explicit(gate, 1, memory_order_release);
            await(gate, 2);
            if (lane == TRANSFER) {
                // The reader evicted its copy before acquiring the dirty
                // line directly from us. Read back the partial update.
                await(gate, 3);
                errors += verify(p, slot, 1);
            } else {
                if (lane == VICTIM || lane == WRITEBACK)
                    errors += evict(p, 7);
                // UPGRADE still holds the only private copy. WRITEBACK
                // must reacquire after its OwnerPut while a reader remains.
                if (lane != VICTIM)
                    p[3] = word(slot + THREADS, 3);
                atomic_store_explicit(gate, 3, memory_order_release);
            }
        } else {
            await(gate, 1);
            errors += verify(p, slot, 0);
            if (lane != WRITEBACK)
                errors += evict(p, 1);
            atomic_store_explicit(gate, 2, memory_order_release);
            if (lane == TRANSFER) {
                p[3] = word(slot + THREADS, 3);
                atomic_store_explicit(gate, 3, memory_order_release);
            } else {
                await(gate, 3);
                errors += verify(p, slot, lane != VICTIM);
            }
        }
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
    arena = mmap(where, NODES * REGION, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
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
    printf("OWNED %s threads=8 lines=8 errors=%u\n",
           errors ? "FAIL" : "PASS", errors);
    return errors ? 1 : 0;
}
