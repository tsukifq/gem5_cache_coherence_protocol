#include "cpu/testers/cxl/MESIExPageDriver.hh"

#include <fcntl.h>
#include <sys/mman.h>

#include <cerrno>
#include <climits>
#include <fstream>
#include <memory>
#include <numeric>
#include <set>
#include <sstream>
#include <utility>

#include "arch/riscv/linux/linux.hh"
#include "base/logging.hh"
#include "cpu/thread_context.hh"
#include "mem/page_table.hh"
#include "mem/packet.hh"
#include "mem/physical.hh"
#include "mem/se_translating_port_proxy.hh"
#include "sim/byteswap.hh"
#include "sim/fd_entry.hh"
#include "sim/eventq.hh"
#include "sim/process.hh"
#include "sim/se_workload.hh"
#include "sim/system.hh"

namespace gem5
{

MESIExPageDriver::MESIExPageDriver(const Params &p) : EmulatedDriver(p)
{
    fatal_if(!p.length || p.length > INT_MAX || !p.cxl_base ||
             p.cxl_size < p.length || p.cxl_base + p.cxl_size < p.cxl_base ||
             p.cxl_offset > p.cxl_size - p.length ||
             !p.vaddr || p.vaddr + p.length < p.vaddr,
             "Invalid SE device allocation parameters");
}

int
MESIExPageDriver::open(ThreadContext *tc, int mode, int flags)
{
    if ((flags & O_ACCMODE) != O_RDWR)
        return -EACCES;
    auto entry = std::make_shared<DeviceFDEntry>(this, filename);
    return tc->getProcessPtr()->fds->allocFD(entry);
}

bool
MESIExPageDriver::checkPages(Process *proc, Addr va, bool cxl, Addr first) const
{
    auto *pt = proc->pTable;
    const auto &p = params();
    const Addr page = pt->pageSize();
    if (!va || va % page || p.length % page || va + p.length < va)
        return false;

    // Local pages may be noncontiguous. Neither allocation may alias a
    // frame within itself, and the two pools must be physically disjoint.
    std::set<Addr> frames;
    for (Addr off = 0; off < p.length; off += page) {
        Addr pa;
        const auto *pte = pt->lookup(va + off);
        if (!pte || (pte->flags & (EmulationPageTable::Uncacheable |
                                  EmulationPageTable::ReadOnly)) ||
            !pt->translate(va + off, pa) || pa % page ||
            !frames.insert(pa).second)
            return false;
        if (cxl ? (pa != first + off || pa < p.cxl_base ||
                   pa >= p.cxl_base + p.cxl_size) : pa >= p.cxl_base)
            return false;
        inform("MIXED %s VA=%#x PA=%#x", cxl ? "cxl" : "local", va + off, pa);
    }
    return true;
}

// Deterministic replay through the functional system port after mapping.
void
MESIExPageDriver::scheduleProbes(Process *proc)
{
    const auto &p = params();
    if (p.probe_schedule.empty())
        return;
    const bool cxl = p.placement == "dual-cxl";
    fatal_if(!cxl && p.placement != "numa",
             "Functional probes require a NUMA or dual-CXL test arena");
    std::ifstream in(p.probe_schedule);
    fatal_if(!in, "Cannot open NUMA probe schedule");
    std::string line;
    while (std::getline(in, line)) {
        std::istringstream fields(line);
        Tick when;
        Addr delta;
        unsigned size;
        fatal_if(!(fields >> when >> delta >> size) || !size || size > 64 ||
                 delta >= p.length || size > p.length - delta ||
                 delta % 64 + size > 64 ||
                 when <= curTick(), "Invalid NUMA probe");
        int value = -1;
        fields >> std::ws;
        if (!fields.eof()) {
            fatal_if(!(fields >> value) || size != 1,
                     "Invalid NUMA test write");
            // The dual-CXL test writes and restores only byte 63 of
            // its first shared line. Keep the original DRAM P0 allowlist.
            if (cxl) {
                fatal_if(delta != 1024 + 63 || value < 0 || value > 255,
                         "Invalid CXL test write");
            } else {
                fatal_if(delta % 4096 != 0x583 || (value != 0 && value != 90),
                         "Invalid NUMA test write");
            }
            fields >> std::ws;
            fatal_if(!fields.eof(), "Invalid NUMA write suffix");
        }
        Addr pa;
        fatal_if(!proc->pTable->translate(p.vaddr + delta, pa),
                 "Missing NUMA probe page");
        auto *sys = proc->system;
        auto probe = [sys, pa, size, value] {
            auto request = std::make_shared<Request>(
                pa, size, 0, Request::funcRequestorId);
            Packet pkt(request, value < 0 ? MemCmd::ReadReq : MemCmd::WriteReq);
            uint8_t bytes[64] = {};
            if (value >= 0)
                bytes[0] = value;
            pkt.dataStatic(bytes);
            pkt.setSuppressFuncError();
            sys->getSystemPort().sendFunctional(&pkt);
            constexpr char hex[] = "0123456789abcdef";
            std::string data;
            for (unsigned i = 0; i < size; ++i) {
                data += hex[bytes[i] >> 4];
                data += hex[bytes[i] & 15];
            }
            inform("%s %llu %#x %u %d %s", value < 0 ? "PROBE" : "POKE",
                   curTick(), pa, size,
                   int(pkt.isResponse() && !pkt.isError()), data);
        };
        schedule(new EventFunctionWrapper(probe, name()+".probe", true),
                 when);
    }
    fatal_if(!in.eof(), "Malformed NUMA probe schedule");
}

int
MESIExPageDriver::initializeRing(ThreadContext *tc, Addr buf)
{
    // One pre-run initialization for the original server mmap only. The
    // guest supplies a line count, never a destination or physical address.
    auto *proc = tc->getProcessPtr();
    const auto &p = params();
    if (!mapped || serverProcess != proc || p.vaddr != 0x40000000 ||
        p.length != (4ULL << 20) || serverFrames.size() != 1024)
        return -ENOTTY;
    if (initialized)
        return -EEXIST;
    SETranslatingPortProxy proxy(tc, SETranslatingPortProxy::Never);
    uint64_t lines;
    if (!buf || buf % sizeof(lines) ||
        !proxy.tryReadBlob(buf, &lines, sizeof(lines)))
        return -EFAULT;
    lines = letoh(lines);
    if (lines < 8 || lines % 8 || lines > p.length / 64)
        return -EINVAL;
    // Check every translation before writing anything. Never follow a
    // replacement mapping or allocate a page on behalf of the caller.
    for (size_t i = 0; i < serverFrames.size(); ++i) {
        const Addr va = p.vaddr + i * 4096;
        const auto *pte = proc->pTable->lookup(va);
        Addr pa;
        if (!pte || (pte->flags & (EmulationPageTable::Uncacheable |
                                   EmulationPageTable::ReadOnly)) ||
            !proc->pTable->translate(va, pa) || pa != serverFrames[i])
            return -EFAULT;
    }

    // Shuffle positions 1..N-1 with a fixed xorshift32 stream, leaving
    // line zero as the entry point of a single Hamiltonian cycle.
    std::vector<uint32_t> order(lines);
    std::iota(order.begin(), order.end(), 0U);
    uint32_t seed = 0x12345678;
    for (uint32_t i = lines - 1; i > 1; --i) {
        seed ^= seed << 13;
        seed ^= seed >> 17;
        seed ^= seed << 5;
        std::swap(order[i], order[1 + seed % i]);
    }
    const Addr first = (p.length - 64 * lines) / 2;
    const Addr base = p.vaddr + first;
    for (uint32_t i = 0; i < lines; ++i) {
        const Addr off = first + 64 * order[i];
        const Addr pa = serverFrames[off / 4096] + off % 4096;
        uint64_t words[8];
        words[0] = htole(base + 64 * order[(i + 1) % lines]);
        for (unsigned j = 1; j < 8; ++j)
            words[j] = htole(uint64_t(8 * order[i] + j));
        // Use the same functional port as the SE loader. This generates
        // no timing requests and allocates no lines in the CPU caches.
        proc->system->physProxy.writeBlob(pa, words, sizeof(words));
    }
    initialized = true;
    inform("SERVER ring VA=%#x lines=%llu", base, lines);
    return 0;
}

int
MESIExPageDriver::ioctl(ThreadContext *tc, unsigned req, Addr buf)
{
    if (req == 0xc702)
        return initializeRing(tc, buf);
    if (req != 0xc701)
        return -ENOTTY;
    // The application must fault in every anonymous page itself.
    return checkPages(tc->getProcessPtr(), buf, false) ? 0 : -EFAULT;
}

Addr
MESIExPageDriver::mmap(ThreadContext *tc, Addr start, uint64_t length,
                       int prot, int flags, int fd, off_t offset)
{
    auto *proc = tc->getProcessPtr();
    const auto &p = params();
    const Addr page = proc->pTable->pageSize();
    if (offset || length != p.length || start != p.vaddr ||
        flags != RiscvLinux64::TGT_MAP_SHARED ||
        prot != (PROT_READ | PROT_WRITE) || start % page || length % page)
        return -EINVAL;
    if (mapped || !proc->pTable->isUnmapped(start, length) ||
        !proc->memState->isUnmapped(start, length))
        return -EEXIST;

    // Mirror SEWorkload::setSystem before indexing MemPools. Pool indices
    // are unchecked, and an m5ops aperture can split physical ranges.
    auto ranges = proc->system->getPhysMem().getConfAddrRanges();
    const auto &hole = proc->system->m5opRange();
    if (hole.valid())
        ranges -= hole;
    auto *se = proc->seWorkload;
    // The directed ccNUMA guest maps two arenas. Benchmarks map one
    // arena with explicit placement. Only /dev/cxl0 can allocate in
    // pool 2, and only this last pool is accessible to DMA.
    const bool dualCxl = p.placement == "dual-cxl";
    const bool dualDram = p.placement == "dual-dram";
    const bool bench = p.placement == "bench-dram" ||
                       p.placement == "bench-dram1" ||
                       p.placement == "bench-split" ||
                       p.placement == "bench-cxl";
    const bool server = p.placement == "server-dram" ||
                        p.placement == "server-dram1" ||
                        p.placement == "server-split" ||
                        p.placement == "server-cxl";
    const int devicePool = (dualCxl || bench || server) ? 2 : 1;
    fatal_if((!server && p.cxl_offset) || p.cxl_offset % page,
             "CXL offset requires a page-aligned server arena");
    if (dualCxl || dualDram || bench || server) {
        constexpr Addr size = 64ULL << 20;
        fatal_if(ranges.size() != 3 || page != 4096 ||
                 p.cxl_base != devicePool * size ||
                 (!bench && !server && p.length != (dualCxl ? 65536 : 131072)) ||
                 (!dualCxl && !p.probe_schedule.empty()),
                 "Invalid dual-socket CXL arena");
        int index = 0;
        for (const auto &range : ranges) {
            // Both DRAM pools stay fixed. The /dev/numa driver describes
            // pool 1, while /dev/cxl0 supplies the capacity of pool 2.
            fatal_if(range.start() != index * size || !range.size() ||
                     range.size() % page || range.interleaved() ||
                     (index < 2 && range.size() != size) ||
                     (index == devicePool && range.size() != p.cxl_size) ||
                     se->memSize(index) != range.size(),
                     "Invalid dual-socket CXL physical pool");
            ++index;
        }
        if (bench || server) {
            // Small benchmarks have a third 64 KiB for sideband traffic.
            // The server arena consists entirely of application data.
            const Addr half = server ? (2ULL << 20) : 65536;
            fatal_if(start != 0x40000000 || length != (server ? 2 : 3) * half,
                     "Invalid unified benchmark arena");
            const bool single = p.placement == "bench-dram1" ||
                                p.placement == "server-dram1";
            const bool split = p.placement == "bench-split" ||
                               p.placement == "server-split";
            const bool allCxl = p.placement == "bench-cxl" ||
                                p.placement == "server-cxl";
            // SE allocates the ELF and stacks from pool 0. Pad up to a
            // 4 MiB boundary, then reserve a complete arena in each pool
            // even when unused. Keep subsequent allocations identical.
            const Addr used = size - se->freeMemSize(0);
            const Addr padding = server ? (length - used % length) % length : 0;
            const Addr first = server ? length : half;
            const Addr second = (server || single) ? 2 * half : half;
            // The SE allocator is monotonic. Reserve any skipped pages as
            // well so no later allocation can alias a high-offset window.
            const Addr reserved = p.cxl_offset + length;
            if (se->freeMemSize(0) < padding + first ||
                se->freeMemSize(1) < second || se->freeMemSize(2) < reserved ||
                reserved / page > INT_MAX)
                return -ENOMEM;
            const Addr dram0 =
                se->allocPhysPages((padding + first) / page, 0) + padding;
            const Addr dram1 = se->allocPhysPages(second / page, 1);
            const Addr cxl =
                se->allocPhysPages(reserved / page, 2) + p.cxl_offset;
            fatal_if(dram0 + first > size || (server && dram0 % length) ||
                     dram1 != size || cxl != p.cxl_base + p.cxl_offset ||
                     cxl + length > p.cxl_base + p.cxl_size,
                     "Unexpected unified benchmark pool allocation");
            proc->memState->mapRegion(start, length, "tier");
            std::set<Addr> frames;
            for (Addr off = 0; off < length; off += page) {
                // A 4 MiB aligned CXL offset preserves all 22 low PA bits.
                // The small split-DRAM baseline packs its upper half at
                // the start of pool 1, as in earlier releases.
                Addr pa = dram0 + off;
                if (allCxl || off >= 2 * half || (split && off >= half))
                    pa = cxl + off;
                else if (single || off >= half)
                    pa = dram1 + ((server || single) ? off : off - half);
                proc->map(start + off, pa, page, true);
                const auto *pte = proc->pTable->lookup(start + off);
                Addr actual;
                fatal_if(!pte || (pte->flags & (EmulationPageTable::Uncacheable |
                                                EmulationPageTable::ReadOnly)) ||
                         !proc->pTable->translate(start + off, actual) ||
                         actual != pa || actual % page ||
                         !frames.insert(actual).second,
                         "Invalid unified benchmark translation");
                inform("TIER page VA=%#x PA=%#x", start + off, actual);
                if (server)
                    serverFrames.push_back(actual);
            }
            if (server)
                serverProcess = proc;
            mapped = true;
            return start;
        }
    } else {
        fatal_if(ranges.size() != 2 || ranges.front().start() != 0 ||
                 ranges.front().end() != p.cxl_base ||
                 ranges.back().start() != p.cxl_base ||
                 ranges.back().size() != p.cxl_size ||
                 p.cxl_base % page || p.cxl_size % page,
                 "Expected two separate SE physical page pools");
        fatal_if(se->memSize(0) != p.cxl_base || se->memSize(1) != p.cxl_size,
                 "SE page pool sizes disagree with the address map");
    }
    if (!dualCxl && p.placement != "none") {
        // Reserve both pools identically in every run. Never relocate
        // later allocations (thread stacks etc.) when moving the arrays.
        constexpr Addr half = 65536;
        const bool numa = dualDram || p.placement == "numa";
        const Addr firstSize = numa ? half : 2 * half;
        const Addr secondSize = numa ? half : length;
        fatal_if(length != (numa ? 2 : 3) * half || page != 4096 ||
                 (p.placement != "local" && p.placement != "cxl" &&
                  p.placement != "split" && !numa), "Invalid two-pool arena");
        if (se->freeMemSize(0) <= firstSize || se->freeMemSize(1) <= secondSize)
            return -ENOMEM;
        Addr first = se->allocPhysPages(firstSize / page, 0);
        Addr second = se->allocPhysPages(secondSize / page, 1);
        fatal_if(first + firstSize > p.cxl_base || second != p.cxl_base,
                 "Unexpected benchmark page pool");
        proc->memState->mapRegion(start, length, numa ? "numa" : "tier");
        for (Addr off = 0; off < length; off += page) {
            bool remote = off >= 2 * half || p.placement == "cxl" ||
                          (off >= half && (numa || p.placement == "split"));
            Addr pa = remote ? second + off - (numa ? half : 0) : first + off;
            proc->map(start + off, pa, page, true);
            auto *pte = proc->pTable->lookup(start + off);
            Addr actual;
            fatal_if(!pte || (pte->flags & (EmulationPageTable::Uncacheable |
                                            EmulationPageTable::ReadOnly)) ||
                     !proc->pTable->translate(start + off, actual) ||
                     actual != pa, "Invalid benchmark translation");
            inform("%s page VA=%#x PA=%#x", numa ? "NUMA" : "TIER",
                   start + off, actual);
        }
        scheduleProbes(proc);
        mapped = true;
        return start;
    }
    if (se->freeMemSize(devicePool) < length)
        return -ENOMEM;
    const Addr pa = se->allocPhysPages(length / page, devicePool);
    fatal_if(pa < p.cxl_base || pa > p.cxl_base + p.cxl_size - length,
             "CXL allocation outside the device pool");
    proc->memState->mapRegion(start, length, "cxl");
    proc->map(start, pa, length, true);
    fatal_if(!checkPages(proc, start, true, pa), "Invalid CXL page mapping");
    if (dualCxl)
        scheduleProbes(proc);
    mapped = true;
    return start;
}

} // namespace gem5
