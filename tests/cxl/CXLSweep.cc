#include "cpu/testers/cxl/CXLSweep.hh"

#include <algorithm>
#include <cstring>
#include "base/logging.hh"
#include "debug/NumaTransactions.hh"
#include "mem/packet.hh"
#include "sim/sim_exit.hh"
#include "sim/system.hh"

namespace gem5
{

CXLSweep::CXLSweep(const Params &p)
    : ClockedObject(p), output(*this), requestor(p.system->getRequestorId(this)),
      issueEvent([this]{ issue(); }, name()+".issue")
{
    fatal_if(!p.window || !p.spacing || !p.monitor_gap || !p.count ||
             p.count > 32768 || (p.count & (p.count - 1)) ||
             (p.base & 63) || !(p.reads + p.writes),
             "Invalid finite load sweep");
}

Port &
CXLSweep::getPort(const std::string &name, PortID id)
{
    if (name == "port")
        return output;
    return ClockedObject::getPort(name, id);
}

void
CXLSweep::startup()
{
    ClockedObject::startup();
    scheduleIssue();
}

void
CXLSweep::scheduleIssue()
{
    if (waiting)
        return;
    if (issued == params().count) {
        if (active.empty())
            exitSimLoop("CXL sweep complete");
        return;
    }
    Tick at = serialBusy ? MaxTick : nextMonitor;
    if (inflight < params().window)
        at = std::min(at, nextStream);
    if (at == MaxTick)
        return;
    at = std::max(at, curTick()+1);
    if (!issueEvent.scheduled())
        schedule(issueEvent, at);
    else if (at < issueEvent.when())
        reschedule(issueEvent, at);
}

// Bijective avalanche within a power-of-two ring, no duplicate addresses.
static unsigned
permute(unsigned i, unsigned mask)
{
    unsigned x = (i * 16717U + 2137U) & mask;
    x ^= x >> 7;
    x = (x * 15349U) & mask;
    return x ^ (x >> 5);
}

void
CXLSweep::issue()
{
    const auto &p = params();
    bool monitor = !serialBusy && curTick() >= nextMonitor;
    bool read = monitor || issued % (p.reads+p.writes) < p.reads;
    unsigned line;
    if (monitor) {
        // Reserved upper half of the 4 MiB window. No stream can touch it.
        line = 32768 + permute(monitors, 32767);
    } else {
        panic_if(inflight >= p.window || curTick() < nextStream,
                 "Background source exceeded its window or issue rate");
        // Two dense streams growing from opposite ends. Avoid pinning
        // all writes to a single channel with alternating reads/writes.
        line = read ? numReads : p.count-1-(issued-numReads);
        if (p.shuffled)
            line = permute(line, p.count-1);
    }
    Addr a = p.base + 64 * line;
    auto req = std::make_shared<Request>(a, 64, 0, requestor);
    waiting = read ? Packet::createRead(req) : Packet::createWrite(req);
    waiting->allocate();
    if (!read)
        std::memset(waiting->getPtr<uint8_t>(), 0xa5, 64);
    tx = {monitor ? nextMonitor : curTick(), a, monitor, read};
    send();
}

void
CXLSweep::send()
{
    panic_if(!waiting, "Spurious retry");
    if (!output.sendTimingReq(waiting))
        return;
    panic_if(!active.emplace(waiting, tx).second, "Duplicate issue");
    waiting = nullptr;
    if (tx.monitor) {
        serialBusy = true;
        ++monitors;
    } else {
        ++issued;
        numReads += tx.read;
        ++inflight;
        nextStream = curTick() + params().spacing;
    }
    scheduleIssue();
}

bool
CXLSweep::receive(PacketPtr pkt)
{
    auto i = active.find(pkt);
    panic_if(i == active.end() || pkt->isError() || !pkt->isResponse(),
             "Stray or failed CXL completion");
    const Tx done = i->second;
    panic_if(done.addr != pkt->getAddr() || pkt->getSize() != 64 ||
             done.read != pkt->isRead(), "Mismatched CXL completion");
    if (done.monitor) {
        panic_if(!serialBusy, "Two monitors completed concurrently");
        serialBusy = false;
        nextMonitor = curTick() + params().monitor_gap;
        DPRINTFR(NumaTransactions,"SAMPLE %llu %llu %#x\n",
                 done.ready, curTick(), done.addr);
    } else {
        panic_if(!inflight, "Unmatched background completion");
        --inflight;
    }
    active.erase(i);
    delete pkt;
    scheduleIssue();
    return true;
}
}
