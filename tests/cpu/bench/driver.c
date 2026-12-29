// Shared RV64 Linux driver. Measure only the parallel phase, including
// releasing the workers, inter-worker synchronization and completion.
#include "bench.h"
#include <gem5/m5ops.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#ifdef TIER_BENCH
#include <fcntl.h>
#include <sys/mman.h>
#include <unistd.h>
#ifdef SERVER_PROBE
#include <sys/ioctl.h>
#endif

#ifdef SERVER_BENCH
enum { HALF = 2 * 1024 * 1024, LINE_SIZE = 64 };
#else
enum { HALF = 65536, LINES = 256, LINE_SIZE = 64 };
#endif
static unsigned char *mapping;

#ifdef SERVER_BENCH
#define ARENA_DEVICE "cxl0"
enum { MAP_BYTES = 2 * HALF };
#elif defined(NUMA_BENCH)
// Exactly two DRAM pools. Never reserve a device sideband area here.
#define ARENA_DEVICE "numa"
enum { MAP_BYTES = 2 * HALF };
#else
#define ARENA_DEVICE "cxl0"
enum { MAP_BYTES = 3 * HALF };
#endif

void *tier_arena(size_t bytes)
{
    if (mapping || !bytes || bytes > 2 * HALF || bytes % (2 * LINE_SIZE))
        return NULL;
    int fd = open("/dev/" ARENA_DEVICE, O_RDWR);
    if (fd < 0) {
        perror("open " ARENA_DEVICE);
        return NULL;
    }
    void *base = (void *)0x40000000;
    void *p = mmap(base, MAP_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
#ifdef SERVER_PROBE
    // Functional initialization by the SE driver keeps the CPU caches cold.
    uint64_t lines = bytes / LINE_SIZE;
    if (p == base && ioctl(fd, 0xc702, &lines) != 0) {
        perror("probe initialization");
        close(fd);
        return NULL;
    }
#endif
    close(fd);
    if (p != base) {
        fprintf(stderr, "Unexpected tier mapping %p\n", p);
        return NULL;
    }
    mapping = p;
    // Center the work set on the mapping split. Each half consists
    // of complete cache lines even for arrays smaller than one page.
    void *arena = mapping + HALF - bytes / 2;
    printf("ARENA base=%p bytes=%zu\n", arena, bytes);
    return arena;
}

#ifndef TIER_CLEAN
static volatile uint64_t *side_line(unsigned cold, unsigned i)
{
    return (volatile uint64_t *)(mapping + 2 * HALF + cold * (HALF / 2)
                                 + i * LINE_SIZE);
}

static void prime_sideband(void)
{
    for (unsigned i = 0; i < LINES; ++i)
        *side_line(0, i) = UINT64_C(0xabcdef1200000000) + i;
    atomic_thread_fence(memory_order_seq_cst);
}

static int check_sideband(void)
{
    // The simulator independently checks the requested mode. Infer it
    // here and require both regions to obey it on every single line.
    unsigned bi = (*side_line(0, 0) >> 32) == 0x12340000u;
    unsigned dma = (*side_line(1, 0) >> 32) == 0x12340000u;
    unsigned errors = bi && dma;
    for (unsigned i = 0; i < LINES; ++i) {
        uint64_t upper = (UINT64_C(0x12340000) + i) << 32;
        uint64_t primed = (bi ? upper : UINT64_C(0xabcdef1200000000)) | i;
        errors += *side_line(0, i) != primed;
        errors += *side_line(1, i) != (dma ? upper : 0);
    }
    printf("SIDEBAND mode=%s errors=%u\n", bi ? "bi" : dma ? "dma" : "idle", errors);
    return errors != 0;
}
#endif
#endif

enum { MAX_THREADS = 8 };
static void (*task)(unsigned, unsigned);
static unsigned workers;
_Alignas(64) static atomic_uint ready, start, done, finish;
_Alignas(64) static atomic_uint arrived, generation;

void sync_threads(void)
{
    if (workers == 1)
        return;
    unsigned phase = atomic_load_explicit(&generation, memory_order_relaxed);
    if (atomic_fetch_add_explicit(&arrived, 1, memory_order_acq_rel) == workers - 1) {
        atomic_store_explicit(&arrived, 0, memory_order_relaxed);
        atomic_store_explicit(&generation, phase + 1, memory_order_release);
    } else {
        while (atomic_load_explicit(&generation, memory_order_acquire) == phase)
            ;
    }
}

static void *entry(void *arg)
{
    atomic_fetch_add_explicit(&ready, 1, memory_order_acq_rel);
    while (!atomic_load_explicit(&start, memory_order_acquire))
        ;
    task((unsigned)(uintptr_t)arg, workers);
    atomic_fetch_add_explicit(&done, 1, memory_order_acq_rel);
    while (!atomic_load_explicit(&finish, memory_order_acquire))
        ;
    return NULL;
}

int run_threads(unsigned threads, void (*worker)(unsigned, unsigned))
{
    pthread_t handles[MAX_THREADS];
    workers = threads;
    task = worker;
    for (unsigned i = 1; i < workers; ++i) {
        int err = pthread_create(&handles[i], NULL, entry, (void *)(uintptr_t)i);
        if (err) {
            fprintf(stderr, "pthread_create failed (%d)\n", err);
            exit(2);
        }
    }
    while (atomic_load_explicit(&ready, memory_order_acquire) != workers - 1)
        ;
#if defined(TIER_BENCH) && !defined(TIER_CLEAN)
    prime_sideband();
#endif
    m5_work_begin(0, 0);
    atomic_store_explicit(&start, 1, memory_order_release);
    task(0, workers);
    while (atomic_load_explicit(&done, memory_order_acquire) != workers - 1)
        ;
    m5_work_end(0, 0);
    atomic_store_explicit(&finish, 1, memory_order_release);
    for (unsigned i = 1; i < workers; ++i)
        if (pthread_join(handles[i], NULL))
            return 2;
#if defined(TIER_CLEAN)
    printf("PLACEMENT ONLY\n");
#elif defined(TIER_BENCH)
    if (check_sideband())
        return 1;
#endif
    return 0;
}

int main(int argc, char **argv)
{
    if (argc != 4)
        return 2;
    unsigned n = (unsigned)atoi(argv[1]);
    if (n < 1 || n > MAX_THREADS)
        return 2;
    return benchmark(n, (unsigned)atoi(argv[2]), (unsigned)atoi(argv[3]));
}
