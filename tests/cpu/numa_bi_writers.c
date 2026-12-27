// Race the return of a dirty line with new CPU requests. Reuse the exact
// mailbox layout, mappings and RV64 primitives of the migration guest.
#define main migration_main
#include "numa_unified.c"
#undef main

enum { RESERVATION, UPGRADE, MISS_STORE, MISS_READ };
static unsigned accepted[129];

static inline volatile uint64_t *
line(unsigned lane)
{
    return (volatile uint64_t *)(cxl + DATA + lane * LINE);
}

static inline uint64_t
token(unsigned seq, unsigned lane)
{
    return UINT64_C(0x8877000000000000) + seq * 16 + lane;
}

static unsigned
check_line(unsigned seq, unsigned lane)
{
    unsigned role = (seq + lane) % PAIRS;
    unsigned written = role == UPGRADE || role == MISS_STORE ||
                       (role == RESERVATION && accepted[seq]);
    unsigned errors = 0;
    for (unsigned i = 0; i < 8; ++i) {
        uint64_t value = pattern(seq, lane, i);
        if (i == 0)
            value = ((uint64_t)(seed(seq) + lane) << 32) | (uint32_t)value;
        if (i == 3 && written)
            value = token(seq, lane);
        errors += line(lane)[i] != value;
    }
    return errors;
}

static void *
race(void *arg)
{
    unsigned id = (uintptr_t)arg;
    unsigned step = 0, errors = 0;
    result[id].tid = syscall(SYS_gettid);

    for (unsigned seq = 1; seq <= rounds; ++seq) {
        unsigned role = (seq + id) % PAIRS;
        if (id == PAIRS) {
            for (unsigned lane = 0; lane < PAIRS; ++lane)
                for (unsigned i = 0; i < 8; ++i)
                    line(lane)[i] = pattern(seq, lane, i);
            prepare(seq, SCATTER);
        }
        barrier(id, ++step);

        // At least three local readers and one remote reader per line.
        // Leave the two miss requesters without their own lines.
        if (id > PAIRS) {
            for (unsigned lane = 0; lane < PAIRS; ++lane)
                errors += verify(line(lane), seq, lane, 0);
        } else if (id < PAIRS) {
            unsigned next = (id + 1) % PAIRS;
            errors += verify(line(next), seq, next, 0);
            if (role == UPGRADE || role == RESERVATION)
                errors += verify(line(id), seq, id, 0);
            if (role == RESERVATION)
                errors += lr(line(id) + 3) != pattern(seq, id, 3);
        }
        barrier(id, ++step);

        // The device writes bytes 4..7 while the host touches bytes 24..31.
        // The two operations must commute, regardless of Home arbitration.
        if (id == PAIRS) {
            publish(&go, seq);
            delay(((seq - 1) % 16) * 20);
            issue(seq);
            errors += wait_reply(seq) != seed(seq) + PAIRS - 1;
        } else if (id < PAIRS) {
            await(&go, seq);
            delay(0);
            volatile uint64_t *target = line(id) + 3;
            if (role == RESERVATION)
                accepted[seq] = sc(target, token(seq, id));
            else if (role == MISS_READ)
                errors += *target != pattern(seq, id, 3);
            else
                *target = token(seq, id);
        }
        barrier(id, ++step);

        for (unsigned lane = 0; lane < PAIRS; ++lane)
            errors += check_line(seq, lane);
        barrier(id, ++step);
    }
    if (id == PAIRS) {
        prepare(rounds + 1, STOP);
        issue(rounds + 1);
        errors += wait_reply(rounds + 1) != 0;
    }
    result[id].passes = rounds;
    result[id].errors = errors;
    return NULL;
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
        if (pthread_create(&threads[i], NULL, race, (void *)(uintptr_t)i))
            return 4;
    race(NULL);
    for (unsigned i = 1; i < N; ++i)
        if (pthread_join(threads[i], NULL))
            return 5;
    unsigned errors = 0, successes = 0;
    for (unsigned i = 0; i < N; ++i) {
        errors += result[i].tid <= 0 || result[i].passes != rounds;
        for (unsigned j = 0; j < i; ++j)
            errors += result[i].tid == result[j].tid;
        errors += result[i].errors;
        printf("WRITERS core=%u passes=%u errors=%u\n",
               i, result[i].passes, result[i].errors);
    }
    for (unsigned seq = 1; seq <= rounds; ++seq) {
        printf("WRITERS seq=%u sc=%u\n", seq, accepted[seq]);
        successes += accepted[seq];
    }
    printf("WRITERS %s threads=8 rounds=%u successes=%u errors=%u\n",
           errors ? "FAIL" : "PASS", rounds, successes, errors);
    return errors != 0;
}
