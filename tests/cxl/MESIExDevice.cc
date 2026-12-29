#include "cpu/testers/cxl/MESIExDevice.hh"

#include <algorithm>
#include <cstring>
#include <set>

#include "base/logging.hh"
#include "mem/packet.hh"
#include "mem/page_table.hh"
#include "sim/byteswap.hh"
#include "sim/process.hh"
#include "sim/system.hh"

namespace gem5
{

static constexpr Addr StreamPageBytes = 4096;

MESIExDevice::MESIExDevice(const Params &p)
    : ClockedObject(p), port(*this), requestor(p.system->getRequestorId(this)),
      step([this] { issue(); }, name() + ".issue"),
      watchdog([this] { checkProgress(); }, name() + ".watchdog")
{}

Port &
MESIExDevice::getPort(const std::string &name, PortID idx)
{
    if (name == "port")
        return port;
    return ClockedObject::getPort(name, idx);
}

void
MESIExDevice::startup()
{
    // Reserve the page in SE's physical allocator before translating it.
    // Pthreads share this process's page table via CLONE_VM.
    fatal_if(!params().depth || params().depth > 16 || !params().timeout,
             "Invalid CXL DMA limits");
    const auto &p = params();
    const auto &mode = p.bench_mode;
    if (mode == "shared") {
        constexpr unsigned span = 0x20000;
        fatal_if(!p.bench_lines || p.bench_lines > 256 ||
                 p.bench_offset % 64 || p.bench_offset >= span ||
                 p.bench_lines > (span - p.bench_offset) / 64,
                 "Invalid shared benchmark range");
    } else if (mode == "stream") {
        fatal_if(!p.bench_lines || p.bench_offset % 64 ||
                 p.bench_lines > p.cxl_size / 64 ||
                 !p.bench_gap || p.bench_gap > MaxTick / clockPeriod(),
                 "Invalid CXL stream range or interval");
    } else {
        fatal_if(p.bench_offset || p.bench_lines,
                 "Application range requires shared or stream mode");
    }
    if (mode != "none") {
        fatal_if((mode != "idle" && mode != "dma" && mode != "bi" &&
                  mode != "read" && mode != "shared" && mode != "stream") ||
                 !p.cxl_base, "Invalid CXL benchmark setup");
        return; // No mailbox polling, including during guest initialization.
    }
    auto *proc = params().process;
    auto *pt = proc->pTable;
    const Addr va = params().vaddr;
    fatal_if(pt->pageSize() != 4096 || va % 4096 ||
             !pt->isUnmapped(va, 4096), "Bad CXL mailbox mapping");
    if (params().cxl_base) {
        // The guest allocates its CXL pages via /dev/cxl0 before cloning.
        schedule(step, nextCycle());
        return;
    }
    proc->allocateMem(va, 4096);
    fatal_if(!pt->translate(va, base) || base % 4096 ||
             pt->lookup(va)->flags & (EmulationPageTable::Uncacheable |
                                      EmulationPageTable::ReadOnly),
             "Expected a writable, cacheable CXL page");
    inform("CXL page VA=%#x PA=%#x", va, base);
    schedule(step, nextCycle());
}

void
MESIExDevice::startBench()
{
    const auto &p = params();
    fatal_if(p.bench_mode == "none" || sequence,
             "Unexpected or repeated benchmark start");
    sequence = 1;
    inform("CXL bench start mode=%s tick=%llu", p.bench_mode, curTick());
    if (p.bench_mode == "idle")
        return;
    if (p.bench_mode == "stream") {
        startStream();
        return;
    }

    // Shared reads target the application's own lines. The other modes
    // use either the primed or the untouched disjoint sideband array.
    const bool shared = p.bench_mode == "shared";
    const Addr va = shared ? 0x40000000 + p.bench_offset :
                    (p.bench_mode == "dma" ? 0x40028000 : 0x40020000);
    auto *pt = p.process->pTable;
    std::set<Addr> seen;
    count = remaining = shared ? p.bench_lines : 256;
    for (unsigned i = 0; i < count; ++i) {
        const Addr line = va + 64 * i;
        const auto *pte = pt->lookup(line);
        Addr pa;
        fatal_if(!pte || !pt->translate(line, pa) || pa % 64 ||
                 (pte->flags & (EmulationPageTable::Uncacheable |
                                EmulationPageTable::ReadOnly)) ||
                 pa < p.cxl_base || p.cxl_size < 64 ||
                 pa - p.cxl_base > p.cxl_size - 64 ||
                 !seen.insert(pa).second,
                 "Invalid CXL benchmark mapping at VA=%#x", line);
        benchLines.push_back(pa);
        lanes.push_back({i, curTick()});
    }
    phase = Phase::Vector;
    opcode = (shared || p.bench_mode == "read") ? Gather : Scatter;
    value = 0x12340000;
    inform("CXL batch id=%llu tick=%llu lanes=%u", sequence, curTick(), count);
    schedule(step, nextCycle());
}

void
MESIExDevice::startStream()
{
    // The benchmark mapping stays fixed throughout the kernel. Translate
    // each page once, including both partially covered boundary pages.
    const auto &p = params();
    auto *pt = p.process->pTable;
    const Addr start = Addr(0x40000000) + p.bench_offset;
    const Addr end = start + Addr(64) * p.bench_lines;
    fatal_if(pt->pageSize() != StreamPageBytes || p.cxl_size < StreamPageBytes,
             "Invalid page size or CXL stream pool");
    std::set<Addr> seen;
    for (Addr va = start - start % StreamPageBytes; va < end;
         va += StreamPageBytes) {
        const auto *pte = pt->lookup(va);
        Addr pa;
        fatal_if(!pte || !pt->translate(va, pa) || pa % StreamPageBytes ||
                 (pte->flags & (EmulationPageTable::Uncacheable |
                                EmulationPageTable::ReadOnly)) ||
                 pa < p.cxl_base ||
                 pa - p.cxl_base > p.cxl_size - StreamPageBytes ||
                 !seen.insert(pa).second,
                 "Invalid CXL stream mapping at VA=%#x", va);
        stream.pages.push_back(pa);
    }
    phase = Phase::Stream;
    stream.ready = curTick();
    inform("CXL batch id=%llu tick=%llu lanes=%u",
           sequence, curTick(), p.bench_lines);
    advanceStream();
}

Addr
MESIExDevice::streamAddr(uint64_t index) const
{
    const auto &p = params();
    const Addr delta = p.bench_offset % StreamPageBytes +
                       64 * (index % p.bench_lines);
    return stream.pages.at(delta / StreamPageBytes) + delta % StreamPageBytes;
}

bool
MESIExDevice::traceStream(uint64_t index) const
{
    return !params().bench_trace_limit || index < params().bench_trace_limit;
}

void
MESIExDevice::stopBench()
{
    fatal_if(phase != Phase::Stream || stream.stopped,
             "Expected a running CXL stream");
    stream.stopped = true;
    if (step.scheduled())
        deschedule(step);
    // A rejected offer is still ours. Its eventual recvReqRetry cannot
    // issue another read after workend. Accepted packets must all return.
    if (pending) {
        inform("CXL stream cancel id=%llu index=%llu tick=%llu PA=%#x",
               sequence, offer.index, curTick(), offer.addr);
        delete pending;
        pending = nullptr;
    }
    inform("CXL stream stop tick=%llu issued=%llu returned=%llu active=%u",
           curTick(), stream.issued, stream.returned, outstanding.size());
    advanceStream();
}

void
MESIExDevice::advanceStream()
{
    fatal_if(stream.returned + outstanding.size() != stream.issued,
             "Lost CXL stream transaction");
    if (stream.stopped) {
        if (!outstanding.empty())
            return;
        fatal_if(pending || step.scheduled() || stream.drained,
                 "Invalid CXL stream drain");
        if (watchdog.scheduled())
            deschedule(watchdog);
        stream.drained = true;
        inform("CXL bench complete mode=stream tick=%llu count=%llu",
               curTick(), stream.returned);
        inform("CXL stream summary issued=%llu returned=%llu peak=%u "
               "blocked=%llu checksum=%llu latency_sum=%llu latency_max=%llu",
               stream.issued, stream.returned, stream.peak, stream.blocked,
               checksum, stream.latencySum, stream.latencyMax);
        return;
    }
    if (pending || step.scheduled() || outstanding.size() >= params().depth)
        return;
    // Strict cyclic order, even when there are fewer lines than credits.
    // The completing packet will recheck the head if this line is busy.
    const Addr addr = streamAddr(stream.issued);
    for (const auto &entry : outstanding) {
        if (entry.second.addr == addr)
            return;
    }
    schedule(step, std::max(nextCycle(), stream.ready));
}

void
MESIExDevice::issue()
{
    assert(!pending);
    if (phase == Phase::Stream) {
        assert(!stream.stopped && curTick() >= stream.ready);
        send(streamAddr(stream.issued), true, 8, 0, stream.issued);
        return;
    }
    if (params().cxl_base && !base && benchLines.empty()) {
        auto *pt = params().process->pTable;
        const Addr va = params().vaddr;
        if (!pt->lookup(va)) {
            schedule(step, clockEdge(Cycles(128)));
            return;
        }
        fatal_if(!pt->translate(va, base) || base % 4096 ||
                 base < params().cxl_base ||
                 base + 4096 > params().cxl_base + params().cxl_size ||
                 pt->lookup(va)->flags & (EmulationPageTable::Uncacheable |
                                          EmulationPageTable::ReadOnly),
                 "Mailbox is not a cacheable CXL allocation");
        inform("CXL page VA=%#x PA=%#x", va, base);
    }
    if (phase == Phase::Vector) {
        pump();
        return;
    }
    assert(outstanding.empty());
    if (phase == Phase::Poll) {
        send(base, true, 48, 0, 0);
    } else if (phase == Phase::Complete) {
        send(base + 64, false, 16, sequence, 0);
    } else {
        send(base + offset, opcode == Read, opcode == Write32 ? 4 : 8,
             value, 0);
    }
}

void
MESIExDevice::startCommand(PacketPtr pkt)
{
    uint64_t words[6];
    std::memcpy(words, pkt->getConstPtr<uint8_t>(), sizeof(words));
    for (auto &word : words)
        word = letoh(word);
    fatal_if(words[0] != sequence + 1, "Lost CXL doorbell");
    sequence = words[0];
    opcode = words[1];
    offset = words[2];
    value = words[3];
    remaining = words[4];
    const unsigned size = opcode == Write32 ? 4 : 8;
    fatal_if(opcode < Read || opcode > Alias ||
             offset < 128 || offset > 4096 - size || offset % size ||
             !remaining || remaining > 65536 ||
             (opcode < Gather && opcode != Burst && remaining != 1),
             "Invalid CXL command");
    inform("CXL command id=%llu op=%llu PA=%#x value=%llu count=%llu",
           sequence, opcode, base + offset, value, remaining);
    if (opcode < Gather) {
        phase = opcode == Stop ? Phase::Complete : Phase::Access;
        return;
    }

    const auto width = words[5];
    fatal_if(!width || width > 16 || width > remaining || offset % 64 ||
             offset + 64 * width > 4096 || (opcode == Alias && width != 1) ||
             (opcode != Gather && value > UINT32_MAX - (remaining - 1)),
             "Invalid CXL vector command");
    phase = Phase::Vector;
    cursor = 0;
    count = remaining;
    checksum = 0;
    lanes.clear();
    for (unsigned i = 0; i < width; ++i)
        lanes.push_back({i, curTick()});
    inform("CXL batch id=%llu tick=%llu lanes=%llu", sequence, curTick(), width);
}

// A lane is a FIFO for one physical line. Ruby matches by line, so never
// release that line until its packet has actually returned to the device.
// Advance the round-robin cursor only on a successful send.
void
MESIExDevice::pump()
{
    if (outstanding.size() >= params().depth)
        return;
    for (unsigned n = 0; n < lanes.size(); ++n) {
        unsigned i = (cursor + n) % lanes.size();
        const auto &lane = lanes[i];
        if (lane.busy || lane.next >= count)
            continue;
        bool read = opcode == Gather ||
            ((opcode == Mixed || opcode == Alias) && lane.next % 2);
        const Addr line = benchLines.empty() ? base + offset + 64 * i :
                                              benchLines[i];
        send(line + (read ? 0 : 4), read, read ? 8 : 4,
             read ? 0 : value + lane.next, lane.next);
        return;
    }
}

void
MESIExDevice::send(Addr addr, bool read, unsigned size, uint64_t data,
                   uint64_t index)
{
    assert(!pending && (addr & 63) + size <= 64);
    fatal_if(addr < params().cxl_base ||
             addr + size > params().cxl_base + params().cxl_size,
             "DMA outside CXL range at %#x", addr);
    auto req = std::make_shared<Request>(addr, size, 0, requestor);
    pending = read ? Packet::createRead(req) : Packet::createWrite(req);
    pending->allocate();
    if (!read) {
        uint64_t words[2] = {htole(data), htole(value)};
        std::memcpy(pending->getPtr<uint8_t>(), words, size);
    }
    offer = {index, addr, size, read, curTick()};
    retry();
}

void
MESIExDevice::retry()
{
    if (phase == Phase::Stream && stream.stopped)
        return;
    assert(pending && outstanding.size() < params().depth);
    checkProgress();
    // A rejected packet owns the port until recvReqRetry. Ruby can call
    // retry before delivering the response that freed a sequencer credit.
    if (!port.sendTimingReq(pending)) {
        if (phase == Phase::Stream)
            ++stream.blocked;
        if (phase != Phase::Stream || traceStream(offer.index))
            inform("CXL blocked id=%llu index=%llu tick=%llu PA=%#x",
                   sequence, offer.index, curTick(), offer.addr);
        return;
    }
    offer.issued = curTick();
    const bool inserted = outstanding.emplace(pending, offer).second;
    fatal_if(!inserted, "Duplicate DMA packet");
    pending = nullptr;
    if (phase == Phase::Stream) {
        fatal_if(offer.index != stream.issued || curTick() < stream.ready,
                 "Out-of-order CXL stream issue");
        if (traceStream(offer.index))
            inform("CXL issued id=%llu index=%llu tick=%llu PA=%#x size=8 "
                   "read=1 ready=%llu", sequence, offer.index, curTick(),
                   offer.addr, stream.ready);
        ++stream.issued;
        stream.peak = std::max(stream.peak, unsigned(outstanding.size()));
        stream.ready = clockEdge(params().bench_gap);
        fatal_if(stream.ready <= curTick(), "CXL stream interval overflow");
        advanceStream();
    } else if (phase == Phase::Vector) {
        unsigned i = offer.index % lanes.size();
        auto &lane = lanes[i];
        assert(!lane.busy && lane.next == offer.index);
        lane.busy = true;
        lane.next += lanes.size();
        cursor = (i + 1) % lanes.size();
        inform("CXL issued id=%llu index=%llu tick=%llu PA=%#x size=%u "
               "read=%d ready=%llu", sequence, offer.index, curTick(),
               offer.addr, offer.size, int(offer.read), lane.ready);
        if (outstanding.size() < params().depth)
            schedule(step, nextCycle());
    }
}

void
MESIExDevice::checkProgress()
{
    const Tick limit = cyclesToTicks(params().timeout);
    Tick oldest = pending ? offer.issued : MaxTick;
    for (const auto &item : outstanding) {
        const auto &tx = item.second;
        oldest = std::min(oldest, tx.issued);
        fatal_if(curTick() - tx.issued > limit,
                 "CXL DMA timeout id=%llu index=%llu PA=%#x",
                 sequence, tx.index, tx.addr);
    }
    fatal_if(pending && curTick() - offer.issued > limit,
             "CXL retry timeout id=%llu index=%llu", sequence, offer.index);
    if (phase == Phase::Vector) {
        for (const auto &lane : lanes) {
            if (lane.busy || lane.next >= count)
                continue;
            oldest = std::min(oldest, lane.ready);
            fatal_if(curTick() - lane.ready > limit,
                     "CXL grant timeout id=%llu index=%u", sequence, lane.next);
        }
    }
    // A younger completion must never extend an older request's deadline.
    // If the oldest retired, the existing (early) wakeup rechecks the rest.
    if (!watchdog.scheduled() && oldest != MaxTick)
        schedule(watchdog, oldest + limit + 1);
}

bool
MESIExDevice::receive(PacketPtr pkt)
{
    checkProgress();
    auto it = outstanding.find(pkt);
    fatal_if(it == outstanding.end() || pkt->isError() || !pkt->isResponse(),
             "Unexpected device response");
    const auto tx = it->second;
    fatal_if(pkt->getAddr() != tx.addr || pkt->getSize() != tx.size ||
             pkt->isRead() != tx.read || pkt->isWrite() == tx.read,
             "Mismatched DMA response id=%llu index=%llu", sequence, tx.index);
    outstanding.erase(it);
    if (phase == Phase::Stream) {
        fatal_if(!tx.read || tx.size != 8 || tx.index >= stream.issued ||
                 tx.addr != streamAddr(tx.index) || curTick() <= tx.issued,
                 "Invalid CXL stream response index=%llu", tx.index);
        const Tick latency = curTick() - tx.issued;
        fatal_if(latency > MaxTick - stream.latencySum,
                 "CXL stream latency counter overflow");
        stream.latencySum += latency;
        stream.latencyMax = std::max(stream.latencyMax, latency);
        const uint64_t result = pkt->getLE<uint64_t>();
        checksum ^= result;
        ++stream.returned;
        if (traceStream(tx.index))
            inform("CXL returned id=%llu index=%llu tick=%llu PA=%#x value=%llu",
                   sequence, tx.index, curTick(), tx.addr, result);
        delete pkt;
        advanceStream();
        return true;
    }
    Cycles delay(1);
    if (phase == Phase::Poll) {
        if (pkt->getLE<uint64_t>() == sequence)
            delay = Cycles(128);
        else
            startCommand(pkt);
    } else if (phase == Phase::Vector) {
        auto &lane = lanes[tx.index % lanes.size()];
        fatal_if(!lane.busy || lane.next != tx.index + lanes.size(),
                 "Wrong DMA line owner");
        lane.busy = false;
        lane.ready = curTick();
        // A write ACK retains the original payload in this packet. It
        // is checked separately from the guest's actual memory readback.
        const uint64_t result = tx.read ? pkt->getLE<uint64_t>() :
                                          pkt->getLE<uint32_t>();
        // Check each primed line before aggregation. An XOR checksum alone
        // would miss swapped replies or pairs of identical errors.
        fatal_if(tx.read && params().bench_mode == "read" &&
                 result != 0xabcdef1200000000ULL + tx.index,
                 "Stale CXL benchmark read index=%llu PA=%#x value=%#x",
                 tx.index, tx.addr, result);
        if (tx.read)
            checksum ^= result;
        inform("CXL returned id=%llu index=%llu tick=%llu PA=%#x value=%llu",
               sequence, tx.index, curTick(), tx.addr, result);
        if (--remaining == 0) {
            fatal_if(!outstanding.empty() || pending, "Undrained DMA batch");
            if (!benchLines.empty()) {
                if (step.scheduled())
                    deschedule(step);
                if (watchdog.scheduled())
                    deschedule(watchdog);
                inform("CXL bench complete mode=%s tick=%llu count=%u",
                       params().bench_mode, curTick(), count);
                delete pkt;
                return true;
            }
            value = opcode == Scatter ? value + count - 1 : checksum;
            phase = Phase::Complete;
        }
    } else if (phase == Phase::Access) {
        if (opcode == Read)
            value = pkt->getLE<uint64_t>();
        if (--remaining) {
            ++value;
            delay = params().burst_gap;
        } else {
            phase = Phase::Complete;
        }
    } else {
        inform("CXL complete id=%llu value=%llu", sequence, value);
        phase = Phase::Poll;
        if (opcode == Stop) {
            delete pkt;
            return true;
        }
    }
    delete pkt;
    if (!pending && !step.scheduled())
        schedule(step, clockEdge(delay));
    return true;
}

} // namespace gem5
