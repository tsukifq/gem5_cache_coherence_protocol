// Additional phases for the dual-socket ordinary DRAM + CXL guest.
// Four independent cross-socket pairs each make a line dirty, share it,
// evict the original owner while its remote reader still has the line,
// and check every byte before and after a partial write by that reader.
typedef struct { _Alignas(64) atomic_uint stage; } DualGate;
_Alignas(2048) static DualGate dual_gate[4];
static volatile uint8_t *numa_region;

static int
map_numa(void)
{
    void *base = (void *)(uintptr_t)0x40000000;
    int fd = open("/dev/numa", O_RDWR);
    if (threads != 8 || fd < 0)
        return 1;
    numa_region = mmap(base, 2 * LENGTH, PROT_READ | PROT_WRITE,
                       MAP_SHARED, fd, 0);
    close(fd);
    return numa_region != base;
}

static void
wait_stage(atomic_uint *gate, unsigned target)
{
    for (unsigned i = 0; i < 200000; ++i)
        if (atomic_load_explicit(gate, memory_order_acquire) == target)
            return;
    _exit(7);
}

static uint64_t
dram_pattern(unsigned slot, unsigned index)
{
    return UINT64_C(0x1a5b65f22ea6bcf9) * (slot + 1) ^
           UINT64_C(0x030507090b0d0f11) * (index + 1);
}

static unsigned
migrate_dram(unsigned id)
{
    unsigned slot = id % 4, node = slot % 2, errors = 0;
    atomic_uint *gate = &dual_gate[slot].stage;
    // The first two slots use the same physical L1 sets as DMA lanes
    // 0 and 2. The last two have separate CXL fills to age a clean reader.
    unsigned off = slot < 2 ? 0xc00 + 128 * slot : 0xb40 - 128 * (slot - 2);
    volatile uint64_t *p =
        (volatile uint64_t *)(numa_region + node * LENGTH + off);
    if (node == id / 4) {
        for (unsigned i = 0; i < 8; ++i)
            p[i] = dram_pattern(slot, i);
        atomic_store_explicit(gate, 1, memory_order_release);
        wait_stage(gate, 2);
        // Force the private 4-way set to retire this owner. Each line
        // belongs to the same DRAM pool as the original data.
        for (unsigned i = 1; i <= 6; ++i) {
            errors += p[i * PAGE_BYTES / 8] != 0;
            atomic_thread_fence(memory_order_seq_cst);
        }
        atomic_store_explicit(gate, 3, memory_order_release);
        wait_stage(gate, 4);
        for (unsigned i = 0; i < 8; ++i)
            errors += p[i] != dram_pattern(slot, i == 3 ? 11 : i);
    } else {
        wait_stage(gate, 1);
        for (unsigned i = 0; i < 8; ++i)
            errors += p[i] != dram_pattern(slot, i);
        if (slot >= 2) {
            // Exactly three other private ways in the same set, on
            // uncached CXL pages. The candidate remains resident but is
            // next in replacement order when the Home probe arrives.
            for (unsigned i = 1; i <= 3; ++i) {
                errors += *word(off + i * PAGE_BYTES) != 0;
                atomic_thread_fence(memory_order_seq_cst);
            }
        }
        atomic_store_explicit(gate, 2, memory_order_release);
        wait_stage(gate, 3);
        for (unsigned i = 0; i < 8; ++i)
            errors += p[i] != dram_pattern(slot, i);
        p[3] = dram_pattern(slot, 11);
        atomic_store_explicit(gate, 4, memory_order_release);
    }
    return errors;
}
