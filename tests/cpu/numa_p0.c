// CPU-only RV64 dual-socket data and LR/SC checks.  Each context's peer
// is the corresponding core on the opposite socket (id xor 4).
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
    THREADS = 8, SOCKET = 4, NODES = 2, REGION = 65536, LINE = 64, PAGE = 4096,
    VERSION = 0x100, LANES = 0x140, TICKET = 0x180, DIRECT_D = 0x200,
    OTHER = 0x300, DIRECT_W = 0x400, RETIRE = 0x580,
    PROGRESS_D = 0x600, PROGRESS_W = 0x700,
    WRONG = 0x800, TRAIN = 0x900, TRAIN_RUNS = 12,
    MAX_ROUNDS = 1024, WAIT_LIMIT = 200000, RETRY_LIMIT = 4096,
};

typedef _Atomic uint64_t U64;
typedef _Atomic uint32_t U32;
typedef struct { _Alignas(LINE) atomic_uint seq; } Flag;
typedef struct {
    _Alignas(LINE) unsigned versions, progress, retries, max_retry;
    unsigned reads, observed, tickets, ticket_retries, ticket_max;
    unsigned conflict_fail, read_fail, other_fail, same_line_fail;
    unsigned wrong_path, errors;
} Result;

static unsigned rounds;
static unsigned char *arena;
static Flag barrier_seq[THREADS];
#ifdef P0_L1_XOR_INDEX
// In the direct-mapped 1 KiB pressure case, the payloads use sets
// lane and 8+lane. Keep both handshakes for each writer one set past
// these stripes modulo four, regardless of changes to the ELF layout.
static _Alignas(1024) Flag handshakes[1 + 2*THREADS];
static Flag *const go = &handshakes[1];
static Flag *const ack = &handshakes[1 + THREADS];
#else
static Flag go[THREADS], ack[THREADS];
#endif
static Result results[THREADS];
static unsigned ticket[NODES][THREADS][MAX_ROUNDS];
static unsigned char seen[NODES][THREADS * MAX_ROUNDS];

static void *
at(unsigned node, unsigned offset)
{
    return arena + node * REGION + offset;
}

static _Noreturn void
timeout(unsigned id, const char *where, unsigned seq)
{
    fprintf(stderr, "P0 TIMEOUT core=%u where=%s seq=%u\n", id, where, seq);
    _Exit(7);
}

static inline void
publish(Flag *flag, unsigned seq)
{
    atomic_store_explicit(&flag->seq, seq, memory_order_release);
}

static inline void
await(unsigned id, Flag *flag, unsigned seq)
{
    for (unsigned i = 0; i < WAIT_LIMIT; ++i)
        if (atomic_load_explicit(&flag->seq, memory_order_acquire) >= seq)
            return;
    timeout(id, "handshake", seq);
}

// Release/acquire orders all payload writes before verification and all
// verification before reuse. No two harts write the same non-atomic word.
static void
barrier(unsigned id, unsigned seq)
{
    publish(&barrier_seq[id], seq);
    for (unsigned j = 0; j < THREADS; ++j)
        await(id, &barrier_seq[j], seq);
}

static uint64_t
probe_word(unsigned node, unsigned page, unsigned word)
{
    return UINT64_C(0xa17e000000000001) | ((uint64_t)node << 32) |
           ((uint64_t)page << 16) | ((uint64_t)word << 8);
}

static void
evict(unsigned node)
{
    // One writer per socket. All probe lines share an L0D and LLC set.
    // No later store can change these words during an in-flight spill.
    for (unsigned j = 0; j < REGION / PAGE; ++j) {
        volatile uint64_t *p = at(node, j * PAGE + RETIRE);
        // Alternate load-then-store (clean exclusive to silently dirty)
        // with a store miss so both paths can feed the eviction probe.
        if (!(j & 1)) {
            (void)p[0];
            atomic_thread_fence(memory_order_seq_cst);
        }
        for (unsigned k = 0; k < 8; ++k)
            p[k] = probe_word(node, j, k);
        atomic_thread_fence(memory_order_seq_cst);
    }
#ifdef P0_L1_XOR_INDEX
    // With PA[10:6] XOR PA[15:11], the 16 consecutive physical pages
    // spread RETIRE over all 16 even sets. Each offset below also has
    // PA[6] == PA[11], so each sweep adds one distinct line per such set.
    // Fill all four ways through real loads, leaving the probe words intact.
    for (unsigned k = 0; k < 4; ++k)
        for (unsigned j = 0; j < REGION / PAGE; ++j)
            (void)*(volatile uint64_t *)at(node, j * PAGE + 0xa40 + k * 0x80);
    atomic_thread_fence(memory_order_seq_cst);
#endif
}

static void
verify_evictions(unsigned node, Result *out)
{
    for (unsigned j = 0; j < REGION / PAGE; ++j) {
        volatile uint64_t *p = at(node, j * PAGE + RETIRE);
        for (unsigned k = 0; k < 8; ++k)
            out->errors += p[k] != probe_word(node, j, k);
    }
}

// Encode the home, generation and lane in every word. The odd multiplier
// makes the encoding bijective and exercises both halves of the word.
static uint64_t
version(unsigned node, unsigned generation, unsigned lane)
{
    uint64_t code = ((uint64_t)generation << 8) | (node << 4) | lane;
    return code * UINT64_C(0x9e3779b97f4a7c15);
}

static void
check_versions(unsigned id, unsigned *phase, Result *out)
{
    for (unsigned r = 0; r < rounds; ++r) {
        unsigned generation = 3*r + 1;
        for (unsigned n = 0; n < NODES; ++n) {
            volatile uint64_t *p = at(n, VERSION);
            if (id == n * SOCKET + r % SOCKET)
                for (unsigned k = 0; k < 8; ++k)
                    p[k] = version(n, generation, k);
        }
        barrier(id, ++*phase);
        for (unsigned n = 0; n < NODES; ++n) {
            volatile uint64_t *p = at(n, VERSION);
            for (unsigned k = 0; k < 8; ++k)
                out->errors += p[k] != version(n, generation, k);
            ++out->versions;
        }
        barrier(id, ++*phase);
        for (unsigned i = 0; i < NODES; ++i) {
            unsigned n = (id + i) % NODES;
            volatile uint64_t *p = at(n, VERSION);
            volatile uint64_t *lanes = at(n, LANES);
            if (id == (1-n) * SOCKET + (r+1) % SOCKET)
                p[r % 8] = version(n, generation+1, r % 8);
            lanes[id] = version(n, generation+2, id);
        }
        barrier(id, ++*phase);
        for (unsigned n = 0; n < NODES; ++n) {
            volatile uint64_t *p = at(n, VERSION);
            volatile uint64_t *lanes = at(n, LANES);
            for (unsigned k = 0; k < 8; ++k) {
                out->errors += p[k] != version(n, generation+(k == r % 8), k);
                out->errors += lanes[k] != version(n, generation+2, k);
            }
            out->versions += 2;
        }
        barrier(id, ++*phase);
    }
}

static inline uint64_t
load_word(void *p, int narrow)
{
    if (narrow)
        return atomic_load_explicit((U32 *)p, memory_order_relaxed);
    return atomic_load_explicit((U64 *)p, memory_order_relaxed);
}

static inline void
store_word(void *p, int narrow, uint64_t value)
{
    if (narrow)
        atomic_store_explicit((U32 *)p, (uint32_t)value, memory_order_relaxed);
    else
        atomic_store_explicit((U64 *)p, value, memory_order_relaxed);
}

enum { PEER_READ, PEER_STORE, PEER_OTHER, PEER_LANE, ACTIONS };

// These are intentionally *unconstrained* LR/SC pairs. An intervening
// same-address store must cause failure. Other failures are permitted, but
// in all cases an unsuccessful SC must leave the target unchanged.
static void
directed(unsigned id, unsigned writer, Result *out)
{
    unsigned node = writer/SOCKET, lane = writer%SOCKET, seq = 0;
    U64 *other = at(node, OTHER + LINE*lane);
    for (unsigned r = 0; r < rounds; ++r) {
        for (int narrow = 0; narrow <= 1; ++narrow) {
            void *p = at(node, (narrow ? DIRECT_W : DIRECT_D) + LINE*lane);
            void *adjacent = (unsigned char *)p + 8;
            for (unsigned op = 0; op < ACTIONS; ++op) {
                ++seq;
                uint64_t base = ((uint64_t)(writer + 1) << 24) + 4*seq;
                if (!narrow)
                    base |= UINT64_C(0xf00d567800000000);
                if (id == writer) {
                    store_word(p, narrow, base);
                    if (op == PEER_LANE)
                        store_word(adjacent, narrow, base);
                    atomic_store_explicit(other, base, memory_order_relaxed);
                    atomic_thread_fence(memory_order_seq_cst);
                    uint64_t value, rc;
                    if (narrow)
                        __asm__ volatile("lr.w.aq %0, (%1)" : "=r"(value)
                                         : "r"(p) : "memory");
                    else
                        __asm__ volatile("lr.d.aq %0, (%1)" : "=r"(value)
                                         : "r"(p) : "memory");
                    publish(&go[writer], seq);
                    await(id, &ack[writer], seq);
                    if (narrow)
                        __asm__ volatile("sc.w.rl %0, %1, (%2)" : "=r"(rc)
                                         : "r"(base+2), "r"(p) : "memory");
                    else
                        __asm__ volatile("sc.d.rl %0, %1, (%2)" : "=r"(rc)
                                         : "r"(base+2), "r"(p) : "memory");
                    atomic_thread_fence(memory_order_seq_cst);
                    out->errors += value != base;
                    uint64_t expected = rc ? base + (op == PEER_STORE) : base+2;
                    out->errors += load_word(p, narrow) != expected;
                    out->errors += atomic_load_explicit(other, memory_order_relaxed)
                                   != base + (op == PEER_OTHER);
                    if (op == PEER_STORE) {
                        out->errors += !rc;
                        out->conflict_fail += !!rc;
                    } else if (op == PEER_READ) {
                        out->read_fail += !!rc;
                    } else if (op == PEER_LANE) {
                        // A reservation may cover the entire line. Either
                        // SC outcome must preserve the peer's distinct word.
                        out->same_line_fail += !!rc;
                        out->errors += load_word(adjacent, narrow) != base+3;
                    } else {
                        out->other_fail += !!rc;
                    }
                } else {
                    await(id, &go[writer], seq);
                    if (op == PEER_READ)
                        out->errors += load_word(p, narrow) != base;
                    else if (op == PEER_STORE)
                        store_word(p, narrow, base+1);
                    else if (op == PEER_LANE)
                        store_word(adjacent, narrow, base+3);
                    else
                        atomic_store_explicit(other, base+1, memory_order_relaxed);
                    publish(&ack[writer], seq);
                }
            }
        }
    }
}

// Six instructions in the constrained loop. The retry path uses integer
// instructions only, with its backward branch after SC. The counter and
// watchdog live in registers. No helper calls, spills or memory operands
// intervene between LR and SC.
#define STEP(width)                                                           \
    __asm__ volatile(                                                         \
        "li %[tries], 0\n"                                                    \
        "1: lr." width ".aq %[old], (%[p])\n"                                 \
        "addi %[next], %[old], 1\n"                                           \
        "sc." width ".rl %[status], %[next], (%[p])\n"                        \
        "beqz %[status], 2f\n"                                                \
        "addi %[tries], %[tries], 1\n"                                        \
        "bltu %[tries], %[limit], 1b\n"                                       \
        "2:\n"                                                                \
        : [old] "=&r"(old), [next] "=&r"(next), [status] "=&r"(status),         \
          [tries] "=&r"(tries)                                                \
        : [p] "r"(p), [limit] "r"((unsigned long)RETRY_LIMIT)                 \
        : "memory")

static unsigned
increment(void *p, int narrow, unsigned id, unsigned *total, unsigned *maximum)
{
    unsigned long old, next, status, tries;
    if (narrow) {
        STEP("w");
    } else {
        STEP("d");
    }
    if (status)
        timeout(id, "lrsc", tries);
    *total += tries;
    if (tries > *maximum)
        *maximum = tries;
    if (old > UINT32_MAX)
        timeout(id, "counter", old);
    return (unsigned)old;
}

// An active opposite-socket reader participates before, halfway through,
// and after every sequence. Only the writer modifies the tested line.
// Handshakes live on separate lines, outside each constrained loop.
static void
progress(unsigned id, unsigned writer, Result *out)
{
    unsigned lane = writer % SOCKET, node = writer/SOCKET ^ (lane & 1);
    unsigned goal = 4*rounds, seq = 2*ACTIONS*rounds;
    for (int narrow = 0; narrow <= 1; ++narrow) {
        void *p = at(node, (narrow ? PROGRESS_W : PROGRESS_D) + LINE*lane);
        ++seq;
        if (id == writer) {
            store_word(p, narrow, 0);
            publish(&go[writer], seq);
            await(id, &ack[writer], seq);
            for (unsigned i = 0; i < goal; ++i) {
                unsigned old = increment(p, narrow, id, &out->retries,
                                         &out->max_retry);
                out->errors += old != i;
                ++out->progress;
                if (i+1 == goal/2)
                    await(id, &ack[writer], seq+1);
            }
            out->errors += load_word(p, narrow) != goal;
        } else {
            await(id, &go[writer], seq);
            out->errors += load_word(p, narrow) != 0;
            publish(&ack[writer], seq);
            unsigned prev = 0, idle = 0;
            while (prev != goal) {
                uint64_t current = load_word(p, narrow);
                ++out->reads;
                if (current < prev || current > goal)
                    timeout(id, "nonmonotonic", prev);
                if (current != prev) {
                    ++out->observed;
                    idle = 0;
                    if (current == goal/2)
                        publish(&ack[writer], seq+1);
                } else if (++idle == WAIT_LIMIT) {
                    timeout(id, "reader", prev);
                }
                prev = (unsigned)current;
            }
        }
        ++seq;
    }
}

// Use the same branch PC for training and testing. Delay resolution with
// a chain of dependent DIVUs while the LR's address is ready. The actual
// prediction and whether a wrong-path LR issues depend on the O3 model.
static __attribute__((noinline)) uint64_t
guarded_lr(U64 *p, uint64_t skip)
{
    uint64_t value = 0;
    __asm__ volatile(
        ".rept 6\n"
        "divu %[dep], %[dep], %[one]\n"
        ".endr\n"
        "bnez %[dep], 1f\n"
        "lr.d.aq %[value], (%[addr])\n"
        "1:\n"
        : [dep] "+&r"(skip), [value] "+&r"(value)
        : [one] "r"(UINT64_C(1)), [addr] "r"(p)
        : "memory");
    return value;
}

static inline uint64_t
try_sc(U64 *p, uint64_t value)
{
    uint64_t rc;
    __asm__ volatile("sc.d.rl %0, %1, (%2)" : "=r"(rc)
                     : "r"(value), "r"(p) : "memory");
    return rc;
}

static void
wrong_path(unsigned id, unsigned writer, Result *out)
{
    unsigned node = writer / SOCKET, lane = writer % SOCKET;
    U64 *p = at(node, WRONG + LINE*lane);
    U64 *scratch = at(node, TRAIN + LINE*lane);
    // progress() consumed two sequence numbers for each width.
    unsigned seq = 2*ACTIONS*rounds + 4;
    for (unsigned r = 0; r < rounds; ++r) {
        ++seq;
        uint64_t base = UINT64_C(0x5a11000000000000) |
                        ((uint64_t)writer << 32) | (4*r);
        if (id == writer) {
            store_word(scratch, 0, base+3);
            for (unsigned i = 0; i < TRAIN_RUNS; ++i) {
                uint64_t v = guarded_lr(scratch, 0);
                (void)try_sc(scratch, base+3);
                out->errors += v != base+3;
            }
            store_word(p, 0, base);
            atomic_thread_fence(memory_order_seq_cst);
            uint64_t before;
            __asm__ volatile("lr.d.aq %0, (%1)" : "=r"(before)
                             : "r"(p) : "memory");
            publish(&go[writer], seq);
            await(id, &ack[writer], seq);
            // Bring the remote value back into cache with a plain load.
            // Only the skipped LR could establish a new reservation here.
            uint64_t after = load_word(p, 0);
            uint64_t skipped = guarded_lr(p, 1);
            uint64_t rc = try_sc(p, base+2);
            atomic_thread_fence(memory_order_seq_cst);
            out->errors += before != base || after != base+1 || skipped != 0;
            out->errors += !rc;
            out->errors += load_word(p, 0) != base+1;
            ++out->wrong_path;
        } else {
            await(id, &go[writer], seq);
            store_word(p, 0, base+1);
            publish(&ack[writer], seq);
        }
    }
}

static void *
worker(void *arg)
{
    unsigned id = (uintptr_t)arg, phase = 0;
    Result *out = &results[id];
    barrier(id, ++phase);
    if (!(id % SOCKET))
        evict(id / SOCKET);
    barrier(id, ++phase);
    if (id % SOCKET == 1)
        verify_evictions(1 - id / SOCKET, out);
    barrier(id, ++phase);
    check_versions(id, &phase, out);
    for (unsigned socket = 0; socket < NODES; ++socket) {
        unsigned writer = socket * SOCKET + id % SOCKET;
        directed(id, writer, out);
        progress(id, writer, out);
        wrong_path(id, writer, out);
        barrier(id, ++phase);
    }
    for (unsigned r = 0; r < rounds; ++r) {
        for (unsigned j = 0; j < NODES; ++j) {
            unsigned n = (id+r+j)%NODES;
            ticket[n][id][r] = increment(at(n, TICKET), 0, id,
                                         &out->ticket_retries, &out->ticket_max);
            ++out->tickets;
        }
    }
    return NULL;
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
    if (fd < 0)
        return 3;
    void *where = (void *)(uintptr_t)0x40000000;
    arena = mmap(where, NODES * REGION, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (arena != where)
        return 4;
    for (unsigned n = 0; n < NODES; ++n)
        atomic_init((U64 *)at(n, TICKET), 0);

    pthread_t threads[THREADS];
    for (unsigned i = 1; i < THREADS; ++i)
        if (pthread_create(&threads[i], NULL, worker, (void *)(uintptr_t)i))
            return 5;
    worker(NULL);
    for (unsigned i = 1; i < THREADS; ++i)
        if (pthread_join(threads[i], NULL))
            return 6;

    unsigned errors = 0, versions = 0, conflicts = 0, commits = 0, tickets = 0;
    unsigned same_line_fail = 0, wrong_paths = 0;
    for (unsigned n = 0; n < NODES; ++n) {
        errors += load_word(at(n, TICKET), 0) != THREADS*rounds;
        for (unsigned i = 0; i < THREADS; ++i)
            for (unsigned r = 0; r < rounds; ++r) {
                unsigned t = ticket[n][i][r];
                if (t >= THREADS*rounds || seen[n][t])
                    ++errors;
                else
                    seen[n][t] = 1;
            }
    }
    for (unsigned i = 0; i < THREADS; ++i) {
        Result *p = &results[i];
        p->errors += p->versions != 6*rounds || p->progress != 8*rounds ||
                     p->conflict_fail != 2*rounds || p->tickets != 2*rounds ||
                     p->wrong_path != rounds || p->same_line_fail > 2*rounds ||
                     p->observed < 4 || p->reads < p->observed;
        versions += p->versions;
        conflicts += p->conflict_fail;
        commits += p->progress;
        tickets += p->tickets;
        same_line_fail += p->same_line_fail;
        wrong_paths += p->wrong_path;
        errors += p->errors;
        printf("P0 core=%u progress=%u retries=%u max_retry=%u reads=%u "
               "observed=%u tickets=%u ticket_retries=%u ticket_max=%u "
               "conflict_fail=%u read_fail=%u other_fail=%u same_line_fail=%u "
               "wrong_path=%u errors=%u\n",
               i, p->progress, p->retries, p->max_retry, p->reads, p->observed,
               p->tickets, p->ticket_retries, p->ticket_max, p->conflict_fail,
               p->read_fail, p->other_fail, p->same_line_fail, p->wrong_path,
               p->errors);
    }
    printf("P0 %s threads=%u rounds=%u versions=%u conflict_fail=%u "
           "progress=%u tickets=%u same_line_fail=%u wrong_path=%u errors=%u\n",
           errors ? "FAIL" : "PASS", (unsigned)THREADS, rounds, versions,
           conflicts, commits, tickets, same_line_fail, wrong_paths, errors);
    return errors ? 1 : 0;
}
