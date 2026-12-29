#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

enum { THREADS = 4, STEPS = 7, WORDS = 64 / sizeof(uint64_t) };
static unsigned rounds;
_Alignas(64) static atomic_uint turn;
_Alignas(4096) static volatile uint64_t line[WORDS];
_Alignas(4096) static volatile uint64_t conflicts[6][4096 / sizeof(uint64_t)];

static uint64_t
word(unsigned generation, unsigned offset)
{
    return UINT64_C(0x9e3779b97f4a7c15) * generation ^
           UINT64_C(0x01030507090b0d0f) * (offset + 1);
}

static void
publish(unsigned generation)
{
    for (unsigned i = 0; i < WORDS; ++i)
        line[i] = word(generation, i);
}

static unsigned
check(unsigned generation)
{
    unsigned errors = 0;
    for (unsigned i = 0; i < WORDS; ++i)
        errors += line[i] != word(generation, i);
    return errors;
}

static void
await_turn(unsigned step)
{
    while (atomic_load_explicit(&turn, memory_order_acquire) != step)
        ;
}

static void
advance(unsigned step)
{
    atomic_store_explicit(&turn, step + 1, memory_order_release);
}

static void *
worker(void *arg)
{
    unsigned id = (uintptr_t)arg;
    unsigned errors = 0;
    for (unsigned r = 0; r < rounds; ++r) {
        unsigned base = STEPS * r, generation = 2 * r + 1;
        // Core 0 writes, core 1 causes a downgrade, cores 2 and 3 read
        // the shared line. Core 3 then upgrades and replaces every byte.
        await_turn(base + id);
        if (id == 0)
            publish(generation);
        else
            errors += check(generation);
        if (id == 3)
            publish(generation + 1);
        advance(base + id);

        if (id == 0 && (r & 1)) {
            // Once core 1 has read, race new readers with eviction of the
            // lowest-numbered sharer. The other cores do not wait for this
            // pressure phase. Only core 0 accesses these congruent lines.
            while (atomic_load_explicit(&turn, memory_order_acquire) < base + 2)
                ;
            for (unsigned i = 0; i < 6; ++i)
                conflicts[i][0] = word(generation, i);
        }

        // Every former sharer must observe the new owner's generation
        // before core 0 may start the next round.
        if (id < 3) {
            await_turn(base + 4 + id);
            errors += check(generation + 1);
            advance(base + 4 + id);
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
    if (!rounds || rounds > 1024)
        return 2;
    pthread_t workers[THREADS];
    for (unsigned i = 1; i < THREADS; ++i)
        if (pthread_create(&workers[i], NULL, worker, (void *)(uintptr_t)i))
            return 3;
    unsigned errors = (uintptr_t)worker(NULL);
    for (unsigned i = 1; i < THREADS; ++i) {
        void *result;
        if (pthread_join(workers[i], &result))
            return 4;
        errors += (uintptr_t)result;
    }
    errors += atomic_load(&turn) != STEPS * rounds;
    printf("C2C %s threads=%u rounds=%u generations=%u line_checks=%u errors=%u\n",
           errors ? "FAIL" : "PASS", (unsigned)THREADS, rounds, 2 * rounds,
           6 * rounds, errors);
    return errors ? 1 : 0;
}
