#include "cpu/testers/cxl/MESIExPageDriver.hh"

#include <fcntl.h>
#include <sys/mman.h>

#include <cerrno>
#include <climits>
#include <fstream>
#include <memory>
#include <set>
#include <sstream>

#include "arch/riscv/linux/linux.hh"
#include "base/logging.hh"
#include "cpu/thread_context.hh"
#include "mem/page_table.hh"
#include "mem/packet.hh"
#include "mem/physical.hh"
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
             p.cxl_size <= p.length || p.cxl_base + p.cxl_size < p.cxl_base ||
             !p.vaddr || p.vaddr + p.length < p.vaddr,
             "Invalid two-pool SE allocation parameters");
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
MESIExPageDriver::ioctl(ThreadContext *tc, unsigned req, Addr buf)
{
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
    const int devicePool = (dualCxl || bench) ? 2 : 1;
    if (dualCxl || dualDram || bench) {
        constexpr Addr size = 64ULL << 20;
        fatal_if(ranges.size() != 3 || page != 4096 ||
                 p.cxl_base != devicePool * size || p.cxl_size != size ||
                 (!bench && p.length != (dualCxl ? 65536 : 131072)) ||
                 (!dualCxl && !p.probe_schedule.empty()),
                 "Invalid dual-socket CXL arena");
        int index = 0;
        for (const auto &range : ranges) {
            fatal_if(range.start() != index * size || range.size() != size ||
                     se->memSize(index) != size,
                     "Invalid dual-socket CXL physical pool");
            ++index;
        }
        if (bench) {
            // Keep subsequent anonymous allocations independent of placement.
            // Both guests map all three regions. Only the tier guest uses
            // the third 64 KiB for sideband traffic.
            constexpr Addr half = 65536;
            fatal_if(start != 0x40000000 || length != 3 * half,
                     "Invalid unified benchmark arena");
            // For the single-Home control preserve the low physical bits
            // of the all-CXL mapping, including across the 64 KiB boundary.
            const bool single = p.placement == "bench-dram1";
            const Addr local = single ? 2 * half : half;
            if (se->freeMemSize(0) <= half || se->freeMemSize(1) <= local ||
                se->freeMemSize(2) <= 3 * half)
                return -ENOMEM;
            const Addr dram0 = se->allocPhysPages(half / page, 0);
            const Addr dram1 = se->allocPhysPages(local / page, 1);
            const Addr cxl = se->allocPhysPages(3 * half / page, 2);
            fatal_if(dram0 + half > size || dram1 != size || cxl != 2 * size,
                     "Unexpected unified benchmark pool allocation");
            proc->memState->mapRegion(start, length, "tier");
            std::set<Addr> frames;
            for (Addr off = 0; off < length; off += page) {
                const bool device = off >= 2 * half ||
                    p.placement == "bench-cxl" ||
                    (off >= half && p.placement == "bench-split");
                const Addr pa = device ? cxl + off :
                    single ? dram1 + off :
                    (off < half ? dram0 + off : dram1 + (off - half));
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
            }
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
    // v23.1 MemPool::allocate treats consuming the last frame as OOM.
    if (se->freeMemSize(devicePool) <= length)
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
