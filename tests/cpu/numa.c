#define _GNU_SOURCE
#include <fcntl.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

enum {
    NODES = 2, CORES = 4, THREADS = NODES * CORES, MAX_ROUNDS = 1024,
    REGION = 65536, LINE = 64, WORDS = LINE / sizeof(uint64_t), COLD = 16,
    LOCAL = 0x100, REMOTE = 0x180, SHARED = 0x200, DIRTY = 0x280,
    COUNTER = 0x300, LOCAL_STREAM = 0x1000, REMOTE_STREAM = 0x2000,
    VICTIM = 0x500, RETIRE = 0x580, PAGE = 4096,
};

static unsigned rounds;
static unsigned char *arena;
_Alignas(4096) static atomic_uint turn;
_Alignas(64) static atomic_uint ready;
_Alignas(64) static atomic_uint start_cas;
_Alignas(64) static unsigned tickets[NODES][THREADS][MAX_ROUNDS];
static unsigned char seen[NODES][THREADS * MAX_ROUNDS];

static void
barrier(atomic_uint *arrived)
{
    atomic_fetch_add_explicit(arrived, 1, memory_order_acq_rel);
    while (atomic_load_explicit(arrived, memory_order_acquire) != THREADS)
        ;
}

// Fresh SE frames are zero. Serialize each probe and make its address
// depend on the preceding value. Keep wrong data inside the test page.
static unsigned
cold(unsigned char *base, unsigned one, unsigned stream)
{
    atomic_thread_fence(memory_order_seq_cst);
    uint64_t last = *(volatile uint64_t *)(base + one);
    unsigned errors = last != 0;
    for (unsigned i = 0; i < COLD; ++i) {
        unsigned index = (i + (unsigned)last) % COLD;
        atomic_thread_fence(memory_order_seq_cst);
        last = *(volatile uint64_t *)(base + stream + index * LINE);
        errors += last != 0;
    }
    return errors;
}

static uint64_t
word(unsigned generation, unsigned index)
{
    return UINT64_C(0x9e3779b97f4a7c15) * generation ^
           UINT64_C(0x01030507090b0d0f) * (index + 1);
}

static void
write_line(volatile uint64_t *line, unsigned generation)
{
    for (unsigned i = 0; i < WORDS; ++i)
        line[i] = word(generation, i);
}

static unsigned
check_line(volatile uint64_t *line, unsigned generation, int partial)
{
    atomic_thread_fence(memory_order_seq_cst);
    unsigned errors = 0;
    for (unsigned i = 0; i < WORDS; ++i)
        errors += line[i] != word(generation + (partial && i == 3), i);
    return errors;
}

// Thread creation order equals context order in gem5 SE. The host-side
// trace checker verifies the actual sequencer for each directed transfer.
static const unsigned actor[] = {0, 4, 0, 1, 4, 5, 0, 1, 4, 0, 4, 0, 0, 4};
enum { STEPS = sizeof(actor) / sizeof(actor[0]) };

static unsigned
exercise(unsigned id, unsigned node)
{
    unsigned char *base = arena + REGION * node;
    volatile uint64_t *shared = (volatile uint64_t *)(base + SHARED);
    volatile uint64_t *dirty = (volatile uint64_t *)(base + DIRTY);
    unsigned generation = 1 + 4 * node, errors = 0;
    for (unsigned i = 0; i < STEPS; ++i) {
        // Mirror all actors for the second home.
        if (id != (actor[i] ^ (node * CORES)))
            continue;
        unsigned step = STEPS * node + i;
        while (atomic_load_explicit(&turn, memory_order_acquire) != step)
            ;
        switch (i) {
          case 0: errors += cold(base, LOCAL, LOCAL_STREAM); break;
          case 1: errors += cold(base, REMOTE, REMOTE_STREAM); break;
          // Local owner -> two local sharers -> first remote reader.
          case 2: write_line(shared, generation); break;
          case 3:
          case 4: errors += check_line(shared, generation, 0); break;
          // A new writer invalidates copies on both sockets. Every old
          // sharer must subsequently see the replacement generation.
          case 5: write_line(shared, generation + 1); break;
          case 6:
          case 7:
          case 8: errors += check_line(shared, generation + 1, 0); break;
          // Transfer ownership without a read by the second writer.
          // The original owner checks both changed and untouched bytes.
          case 9: write_line(dirty, generation + 2); break;
          case 10: dirty[3] = word(generation + 3, 3); break;
          case 11: errors += check_line(dirty, generation + 2, 1); break;
          // Two independent sets. Six conflicting lines spill from the
          // four-way private cache. Sixteen also overflow the eight-way
          // victim bank. Serialize the stores to fix replacement order.
          case 12:
            for (unsigned j = 0; j < REGION / PAGE; ++j) {
                if (j < 6)
                    write_line((volatile uint64_t *)(base + VICTIM + j * PAGE),
                               generation + 10 + j);
                write_line((volatile uint64_t *)(base + RETIRE + j * PAGE),
                           generation + 30 + j);
                atomic_thread_fence(memory_order_seq_cst);
            }
            break;
          case 13:
            errors += check_line((volatile uint64_t *)(base + VICTIM),
                                 generation + 10, 0);
            errors += check_line((volatile uint64_t *)(base + RETIRE),
                                 generation + 30, 0);
            break;
        }
        atomic_store_explicit(&turn, step + 1, memory_order_release);
    }
    return errors;
}

static atomic_uint *
counter(unsigned node)
{
    return (atomic_uint *)(arena + node * REGION + COUNTER);
}

static void *
worker(void *arg)
{
    unsigned id = (uintptr_t)arg, errors = 0;
    barrier(&ready);
    for (unsigned n = 0; n < NODES; ++n)
        errors += exercise(id, n);
    barrier(&start_cas);
    // Keep both homes active. Check the complete sequence of successful
    // LR/SC operations after joining, including any repeated old values.
    for (unsigned r = 0; r < rounds; ++r) {
        for (unsigned k = 0; k < NODES; ++k) {
            unsigned n = (id + r + k) % NODES;
            atomic_uint *p = counter(n);
            unsigned old = atomic_load_explicit(p, memory_order_relaxed);
            while (!atomic_compare_exchange_weak_explicit(
                    p, &old, old + 1, memory_order_relaxed, memory_order_relaxed))
                ;
            tickets[n][id][r] = old;
        }
    }
    return (void *)(uintptr_t)errors;
}

int
main(int argc, char **argv)
{
    if (argc != 3 || atoi(argv[1]) != THREADS)
        return 2;
    rounds = (unsigned)atoi(argv[2]);
    if (!rounds || rounds > MAX_ROUNDS)
        return 2;
    int fd = open("/dev/numa", O_RDWR);
    if (fd < 0) {
        perror("open /dev/numa");
        return 3;
    }
    void *where = (void *)(uintptr_t)0x40000000;
    arena = mmap(where, REGION * NODES, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (arena != where) {
        perror("map NUMA arena");
        return 4;
    }
    close(fd);
    for (unsigned n = 0; n < NODES; ++n)
        atomic_init(counter(n), 0);
    pthread_t workers[THREADS];
    for (unsigned j = 1; j < THREADS; ++j)
        if (pthread_create(&workers[j], NULL, worker, (void *)(uintptr_t)j))
            return 5;
    unsigned errors = (uintptr_t)worker(NULL);
    for (unsigned j = 1; j < THREADS; ++j) {
        void *result;
        if (pthread_join(workers[j], &result))
            return 6;
        errors += (uintptr_t)result;
    }
    errors += atomic_load(&turn) != STEPS * NODES;
    for (unsigned n = 0; n < NODES; ++n) {
        errors += atomic_load(counter(n)) != THREADS * rounds;
        for (unsigned j = 0; j < THREADS; ++j) {
            for (unsigned i = 0; i < rounds; ++i) {
                unsigned old = tickets[n][j][i];
                if (old >= THREADS * rounds || seen[n][old])
                    ++errors;
                else
                    seen[n][old] = 1;
            }
        }
    }
    printf("NUMA %s threads=%u rounds=%u cold=%u shared=%u dirty=%u "
           "cas0=%u cas1=%u errors=%u\n",
           errors ? "FAIL" : "PASS", (unsigned)THREADS, rounds,
           2u * NODES * (COLD + 1), (unsigned)NODES, (unsigned)NODES,
           atomic_load(counter(0)), atomic_load(counter(1)), errors);
    return errors ? 1 : 0;
}
