// Alternate DRAM1 and CXL lines in the same host LLC sets. Each of
// eight workers owns a distinct set. A peer checks final data remotely.
#define _GNU_SOURCE
#include <fcntl.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>

enum { N = 8, SIZE = 65536, PAGE = 4096, LINE = 64, OFFSET = 0xc00, STOP = 5 };
typedef struct {
    _Alignas(LINE) atomic_uint step;
    unsigned errors;
    long tid;
} Record;
static Record worker_state[N];
static uintptr_t pool[2];

static void
barrier(unsigned id, unsigned phase)
{
    atomic_store_explicit(&worker_state[id].step, phase, memory_order_release);
    for (unsigned i = 0; i < N; ++i) {
        unsigned limit = 200000;
        while (atomic_load_explicit(&worker_state[i].step, memory_order_acquire) < phase)
            if (!--limit)
                _exit(7);
    }
}

static uint64_t
value(unsigned version, unsigned pool_id, unsigned owner, unsigned page, unsigned word)
{
    return 0x5aa55aa500000000ull | ((uint64_t)version << 24) | (pool_id << 20) |
           (owner << 16) | (page << 8) | word;
}

static void *
worker(void *arg)
{
    unsigned id = (uintptr_t)arg;
    unsigned errors = 0;
    worker_state[id].tid = syscall(SYS_gettid);
    barrier(id, 1);
    for (unsigned step = 0; step < 6; ++step) {
        unsigned tier = step % 2, version = step / 2;
        unsigned owner = version == 2 ? id ^ 4u : id;
        for (unsigned page = 0; page < SIZE / PAGE; ++page) {
            uintptr_t line = pool[tier] + PAGE * page + OFFSET + owner * LINE;
            volatile uint64_t *p = (volatile uint64_t *)line;
            for (unsigned i = 0; i < LINE / sizeof(*p); ++i) {
                if (version != 0)
                    errors += p[i] != value(version - 1, tier, owner, page, i);
                if (version != 2)
                    p[i] = value(version, tier, owner, page, i);
            }
            atomic_thread_fence(memory_order_seq_cst);
        }
        barrier(id, 2 + step);
    }
    worker_state[id].errors = errors;
    return NULL;
}

static int
map_at(const char *path, uintptr_t start, unsigned length)
{
    int fd = open(path, O_RDWR);
    if (fd < 0)
        return 1;
    void *p = mmap((void *)start, length, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    return (uintptr_t)p != start;
}

static int
stop_device(void)
{
    // Isolate capacity interference from concurrent mailbox traffic.
    volatile uint64_t *p = (volatile uint64_t *)pool[1];
    p[1] = STOP;
    p[2] = 128;
    p[3] = 0;
    p[4] = 1;
    p[5] = 1;
    atomic_store_explicit((_Atomic uint64_t *)pool[1], 1, memory_order_release);
    _Atomic uint64_t *ack = (_Atomic uint64_t *)(pool[1] + LINE);
    for (unsigned i = 0; i < 200000; ++i)
        if (atomic_load_explicit(ack, memory_order_acquire) == 1)
            return 0;
    return 1;
}

int
main(int argc, char **argv)
{
    if (argc != 5 || atoi(argv[1]) != N || atoi(argv[2]) != 1 || atoi(argv[4]))
        return 2;
    pool[0] = 0x40000000 + SIZE;
    pool[1] = strtoull(argv[3], NULL, 0);
    if (pool[1] != 0x40040000 || map_at("/dev/numa", pool[0] - SIZE, 2 * SIZE) ||
        map_at("/dev/cxl0", pool[1], SIZE) || stop_device())
        return 3;

    pthread_t threads[N];
    for (unsigned i = 1; i < N; ++i)
        if (pthread_create(&threads[i], NULL, worker, (void *)(uintptr_t)i))
            return 4;
    worker(NULL);
    for (unsigned i = 1; i < N; ++i)
        if (pthread_join(threads[i], NULL))
            return 5;
    unsigned errors = 0;
    for (unsigned i = 0; i < N; ++i) {
        errors += worker_state[i].tid <= 0;
        for (unsigned j = 0; j < i; ++j)
            errors += worker_state[i].tid == worker_state[j].tid;
        errors += worker_state[i].errors;
    }
    printf("LLC %s threads=8 lines=256 errors=%u\n", errors ? "FAIL" : "PASS", errors);
    return errors != 0;
}
