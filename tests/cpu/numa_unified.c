// Eight pinned SE threads drive the actual MESIExDevice mailbox. The two
// address pools below are physically contiguous at 64 MiB and 128 MiB.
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

enum { N = 8, PAIRS = 4, REGION = 65536, PAGE = 4096, LINE = 64,
       DATA = 0x400, LOCAL = 0x300, STOP = 5, GATHER = 6, SCATTER = 8 };
typedef struct { _Alignas(LINE) atomic_uint state; } Flag;
typedef struct { _Alignas(LINE) unsigned passes, local_sc, cxl_fail, errors; long tid; } Stats;

_Alignas(2048) static Flag ready[N], go, completed;
_Alignas(2048) static Stats result[N];
static unsigned rounds, hashed;
static uintptr_t dram, cxl;

static inline void
publish(Flag *flag, unsigned step)
{
    atomic_store_explicit(&flag->state, step, memory_order_release);
}

static inline void
await(Flag *flag, unsigned step)
{
    for (unsigned n = 0; n < 200000; ++n)
        if (atomic_load_explicit(&flag->state, memory_order_acquire) >= step)
            return;
    _exit(7);
}

static inline void
barrier(unsigned id, unsigned step)
{
    publish(&ready[id], step);
    for (unsigned i = 0; i < N; ++i)
        await(&ready[i], step);
}

static inline uint64_t
pattern(unsigned seq, unsigned lane, unsigned i)
{
    return ((uint64_t)(0xa5000000u + 16 * seq + lane) << 32) |
           (0x1f000000u + 256 * seq + lane * 16 + i);
}

static inline unsigned
seed(unsigned seq)
{
    return 0x66000000u + 16 * seq;
}

static inline unsigned
verify(volatile uint64_t *p, unsigned seq, unsigned lane, int after)
{
    unsigned errors = 0;
    for (unsigned i = 0; i < 8; ++i) {
        uint64_t expected = pattern(seq, lane, i);
        if (after && !(seq & 1) && i == 0)
            expected = ((uint64_t)(seed(seq) + lane) << 32) | (uint32_t)expected;
        errors += p[i] != expected;
    }
    return errors;
}

static inline uint64_t
lr(volatile uint64_t *p)
{
    uint64_t value;
    __asm__ volatile("lr.d.aq %0, (%1)" : "=r"(value) : "r"(p) : "memory");
    return value;
}

static inline unsigned
sc(volatile uint64_t *p, uint64_t value)
{
    uint64_t status;
    __asm__ volatile("sc.d.rl %0, %1, (%2)" : "=r"(status)
                     : "r"(value), "r"(p) : "memory");
    return status == 0;
}

static inline void
prepare(unsigned seq, unsigned op)
{
    volatile uint64_t *p = (volatile uint64_t *)cxl;
    p[1] = op;
    p[2] = DATA;
    p[3] = op == SCATTER ? seed(seq) : 0;
    p[4] = op == STOP ? 1 : PAIRS;
    p[5] = op == STOP ? 1 : PAIRS;
}

static inline void
issue(unsigned seq)
{
    atomic_store_explicit((_Atomic uint64_t *)cxl, seq, memory_order_release);
}

static uint64_t
wait_reply(unsigned seq)
{
    _Atomic uint64_t *ack = (_Atomic uint64_t *)(cxl + LINE);
    for (unsigned i = 0; i < 200000; ++i)
        if (atomic_load_explicit(ack, memory_order_acquire) == seq)
            return *(volatile uint64_t *)(cxl + LINE + 8);
    _exit(8);
}

// These DRAM1 lines compete with the CXL target in the same 4-way
// private L1. Correct the low index field for the optional XOR hash.
static inline unsigned
conflict(unsigned lane, unsigned index)
{
    unsigned offset = DATA + LINE * lane;
    if (hashed)
        offset ^= index << 7;
    volatile uint64_t *addr = (volatile uint64_t *)(dram + index * PAGE + offset);
    uint64_t observed = *addr;
    atomic_thread_fence(memory_order_seq_cst);
    return observed != 0;
}

static inline void
delay(unsigned cycles)
{
    // Sweep real dependent instructions without using simulator tick APIs.
    if (cycles)
        __asm__ volatile("1: addi %0, %0, -1\n"
                         "bnez %0, 1b\n"
                         : "+r"(cycles) :: "memory");
    atomic_thread_fence(memory_order_seq_cst);
}

static void *
worker(void *arg)
{
    unsigned id = (uintptr_t)arg;
    unsigned owner = id >= PAIRS, lane = id % PAIRS;
    volatile uint64_t *p = (volatile uint64_t *)(cxl + DATA + lane * LINE);
    volatile uint64_t *control = (volatile uint64_t *)(dram + LOCAL + lane * LINE);
    unsigned errors = 0, local_ok = 0, failed = 0, step = 0;
    result[id].tid = syscall(SYS_gettid);

    for (unsigned seq = 1; seq <= rounds; ++seq) {
        unsigned write = !(seq & 1);
        unsigned phase = (seq - 1) % 16;
        unsigned token = 16 * seq + lane;
        if (owner) {
            for (unsigned i = 0; i < 8; ++i)
                p[i] = pattern(seq, lane, i);
            *control = 0x90000000u + token;
        }
        if (id == PAIRS)
            prepare(seq, write ? SCATTER : GATHER);
        barrier(id, ++step);

        if (!owner) {
            errors += verify(p, seq, lane, 0);
            if (write)
                errors += lr(p) != pattern(seq, lane, 0);
        }
        barrier(id, ++step);

        // First access the dirty shared line in place. The next two
        // batches force the owner out before starting DMA. Later batches
        // place the final conflict close to the device's snoop.
        if (owner) {
            if (phase >= 2)
                for (unsigned i = 1; i <= 3; ++i)
                    errors += conflict(lane, i);
            if (phase == 2 || phase == 3)
                errors += conflict(lane, 4);
            errors += lr(control) != 0x90000000u + token;
        }
        barrier(id, ++step);

        if (id == PAIRS) {
            issue(seq);
            publish(&go, seq);
        } else if (owner) {
            await(&go, seq);
        }
        if (owner && phase >= 4) {
            delay(((phase - 4) / 2) * 48 + lane * 20);
            errors += conflict(lane, 4);
        }

        if (id == PAIRS) {
            uint64_t ack = wait_reply(seq);
            uint64_t expected = 0;
            if (write)
                expected = seed(seq) + PAIRS - 1;
            else
                for (unsigned i = 0; i < PAIRS; ++i)
                    expected ^= pattern(seq, i, 0);
            errors += ack != expected;
            publish(&completed, seq);
        } else {
            await(&completed, seq);
        }

        if (owner) {
            unsigned accepted = sc(control, 0x91000000u + token);
            local_ok += accepted;
            errors += !accepted || *control != 0x91000000u + token;
        } else if (write) {
            unsigned accepted = sc(p, 0xbad00000u + token);
            failed += !accepted;
            errors += accepted;
        }
        barrier(id, ++step);
        errors += verify(p, seq, lane, 1);
        barrier(id, ++step);
    }

    if (id == PAIRS) {
        prepare(rounds + 1, STOP);
        issue(rounds + 1);
        errors += wait_reply(rounds + 1) != 0;
    }
    result[id].passes = rounds;
    result[id].local_sc = local_ok;
    result[id].cxl_fail = failed;
    result[id].errors = errors;
    return NULL;
}

static int
map_at(const char *path, uintptr_t start, unsigned bytes)
{
    int fd = open(path, O_RDWR);
    if (fd < 0)
        return 1;
    void *p = mmap((void *)start, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    return (uintptr_t)p != start;
}

int
main(int argc, char **argv)
{
    if (argc != 5 || atoi(argv[1]) != N)
        return 2;
    rounds = atoi(argv[2]);
    cxl = strtoull(argv[3], NULL, 0);
    hashed = atoi(argv[4]);
    dram = 0x40000000 + REGION;
    if (!rounds || rounds > 128 || cxl != 0x40040000 || hashed > 1)
        return 2;
    if (map_at("/dev/numa", dram - REGION, 2 * REGION) ||
        map_at("/dev/cxl0", cxl, REGION))
        return 3;

    pthread_t threads[N];
    for (unsigned i = 1; i < N; ++i)
        if (pthread_create(&threads[i], NULL, worker, (void *)(uintptr_t)i))
            return 4;
    worker(NULL);
    for (unsigned i = 1; i < N; ++i)
        if (pthread_join(threads[i], NULL))
            return 5;
    unsigned local = 0, failed = 0, errors = 0;
    for (unsigned i = 0; i < N; ++i) {
        errors += result[i].tid <= 0;
        for (unsigned j = 0; j < i; ++j)
            errors += result[i].tid == result[j].tid;
        local += result[i].local_sc;
        failed += result[i].cxl_fail;
        errors += result[i].errors;
        printf("UNIFIED core=%u passes=%u local_sc=%u cxl_fail=%u errors=%u\n",
               i, result[i].passes, result[i].local_sc, result[i].cxl_fail, result[i].errors);
    }
    printf("UNIFIED %s threads=8 rounds=%u local_sc=%u cxl_fail=%u errors=%u\n",
           errors ? "FAIL" : "PASS", rounds, local, failed, errors);
    return errors != 0;
}
