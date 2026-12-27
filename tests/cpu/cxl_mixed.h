// Additional phases of the same multi-DMA guest, compiled for mixed mode.
#include <errno.h>
#include <fcntl.h>
#include <sys/ioctl.h>
#include <sys/mman.h>

enum { PAGE_BYTES = 4096, PAGES = 16, LENGTH = PAGE_BYTES * PAGES };
static uintptr_t local;
static unsigned local_ok[MAX_THREADS];

static int map_regions(void)
{
    void *anon = mmap(NULL, LENGTH, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (anon == MAP_FAILED)
        return 1;
    local = (uintptr_t)anon;
    // Fault in the anonymous pages before requesting the physical map.
    for (unsigned i = 0; i < PAGES; ++i)
        *(volatile uint64_t *)(local + PAGE_BYTES * i) = 0x1100 + i;
    int fd = open("/dev/cxl0", O_RDWR);
    if (fd < 0 || ioctl(fd, 0xc701, anon)) {
        perror("register DRAM");
        return 1;
    }
    // Invalid offset and duplicate mappings must not allocate another frame.
    int prot = PROT_READ | PROT_WRITE;
    if (mmap((void *)page, LENGTH, prot, MAP_SHARED, fd, PAGE_BYTES) != MAP_FAILED ||
        errno != EINVAL)
        return 1;
    if (mmap((void *)page, LENGTH, prot, MAP_SHARED, fd, 0) != (void *)page) {
        perror("map CXL");
        return 1;
    }
    if (mmap((void *)page, LENGTH, prot, MAP_SHARED, fd, 0) != MAP_FAILED ||
        errno != EEXIST)
        return 1;
    close(fd);
    return 0;
}

// Same set in L0D, L1 and the exclusive LLC. Alternate regions so a PUT
// from one region can evict a victim belonging to the other.
static unsigned check_victims(int initialize)
{
    unsigned errors = 0;
    for (unsigned j = 0; j < 2 * PAGES; ++j) {
        unsigned k = initialize ? j : 2 * PAGES - j - 1;
        // Reverse each pair after eight fills (the LLC associativity).
        unsigned i = k ^ ((k / 8) & 1);
        uintptr_t where = (i & 1) ? page : local;
        volatile uint64_t *target =
            (volatile uint64_t *)(where + (i / 2) * PAGE_BYTES + 3072);
        uint64_t data = UINT64_C(0x7654000000) + i;
        if (initialize)
            *target = data;
        else
            errors += *target != data;
        atomic_thread_fence(memory_order_seq_cst);
    }
    return errors;
}

static volatile uint64_t *local_word(unsigned id)
{
    return (volatile uint64_t *)(local + line(2 * id));
}

static uint64_t local_value(unsigned id)
{
    return UINT64_C(0x9988000000000000) + id;
}

static volatile uint32_t *local_counter(unsigned id)
{
    return (volatile uint32_t *)(local + line(id / 2) + 16 + 4 * id);
}

static unsigned local_reservation(unsigned id, uint64_t expected)
{
    // The mixed batch will write the upper word at exactly this offset
    // in *CXL*. A matching DRAM reservation must survive those snoops.
    volatile uint64_t *addr = local_word(id);
    uint64_t before = 0x8800 + id, prior, rc;
    *addr = before;
    if (!id)
        prepare(MIXED, 0x22000000u, LANES, LANES);
    atomic_thread_fence(memory_order_seq_cst);
    __asm__ volatile("lr.d.aq %0, (%1)" : "=r"(prior) : "r"(addr) : "memory");
    barrier(id, 3);
    if (!id)
        publish(CMD, 2);
    uint64_t ack = wait_for(2);
    __asm__ volatile("sc.d.rl %0, %1, (%2)" : "=r"(rc)
                     : "r"(local_value(id)), "r"(addr) : "memory");
    local_ok[id] = !rc;
    return prior != before || rc || ack != expected || *addr != local_value(id);
}

static unsigned local_successes(void)
{
    unsigned n = 0;
    for (unsigned i = 0; i < threads; ++i)
        n += local_ok[i];
    return n;
}
