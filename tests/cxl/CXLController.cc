#include "cpu/testers/cxl/CXLController.hh"

#include <algorithm>

#include "base/logging.hh"
#include "debug/NumaTransactions.hh"
#include "mem/packet.hh"

namespace gem5
{
using namespace statistics;

CXLController::Counters::Counters(CXLController &ctrl)
    : statistics::Group(&ctrl),
      ADD_STAT(admitted, units::Count::get(), "Accepted endpoint requests"),
      ADD_STAT(denied, units::Count::get(), "Upstream timing request refusals"),
      ADD_STAT(dispatched, units::Count::get(), "Requests accepted by MemCtrl"),
      ADD_STAT(mediaRetries, units::Count::get(), "MemCtrl refusals"),
      ADD_STAT(replies, units::Count::get(), "MemCtrl replies"),
      ADD_STAT(completions, units::Count::get(), "Responses delivered to Ruby"),
      ADD_STAT(switches, units::Count::get(), "Read/write direction changes"),
      ADD_STAT(waitTicks, units::Tick::get(), "Total admission to dispatch ticks")
{}

CXLController::CXLController(const Params &p)
    : ClockedObject(p), input(*this), output(*this, ".downstream"),
      channel1(*this, ".channel1"),
      sendEvent([this]{ send(); }, name()+".dispatch"),
      responseEvent([this]{ complete(); }, name()+".complete"),
      retryEvent([this]{ retry(); }, name()+".retry"), counters(*this)
{
    fatal_if(!p.read_queue_depth || !p.write_queue_depth || !p.batch_size ||
             !p.max_outstanding || !p.read_service || !p.write_service ||
             (p.policy != "fcfs" && p.policy != "batch"),
             "Invalid CXL controller limits or arbitration");
}

Port &
CXLController::getPort(const std::string &n, PortID id)
{
    if (n == "upstream")
        return input;
    if (n == "downstream")
        return output;
    if (n == "channel1")
        return channel1;
    return ClockedObject::getPort(n, id);
}

void
CXLController::init()
{
    ClockedObject::init();
    fatal_if(!input.isConnected() || !output.isConnected(),
             "Both CXL controller ports must be connected");
    input.sendRangeChange();
}

AddrRangeList
CXLController::Input::getAddrRanges() const
{
    auto ranges = ctrl.output.getAddrRanges();
    if (ctrl.channel1.isConnected()) {
        const auto other = ctrl.channel1.getAddrRanges();
        ranges.insert(ranges.end(), other.begin(), other.end());
    }
    return ranges;
}

Tick
CXLController::Input::recvAtomic(PacketPtr pkt)
{
    panic_if(!ctrl.quiescent(), "Atomic bypass with live timing packets");
    return ctrl.mediaPort(pkt->getAddr()).sendAtomic(pkt);
}

size_t
CXLController::outstanding() const
{
    return reads.size() + writes.size() + issued.size() + ready.size();
}

bool
CXLController::quiescent() const
{
    return !outstanding() && !retryNeeded && !sendBlocked && !responseBlocked;
}

void
CXLController::logEvent(const char *op, const Transfer &t) const
{
    DPRINTFR(NumaTransactions, "CTRL %llu %s %llu %#x %u %d %u %u %u\n",
             curTick(), op, t.id, t.addr, t.size, int(t.read),
             reads.size(), writes.size(), outstanding());
}

bool
CXLController::room(bool read) const
{
    return outstanding() < params().max_outstanding &&
        (read ? reads.size() < params().read_queue_depth :
                writes.size() < params().write_queue_depth);
}

bool
CXLController::accept(PacketPtr pkt)
{
    panic_if(retryNeeded || !pkt->needsResponse() ||
             pkt->isRead() == pkt->isWrite() || !pkt->getSize() ||
             (pkt->getAddr() & 63) + pkt->getSize() > 64,
             "Invalid CXL media request");
    Transfer t{pkt, 0, pkt->getAddr(), pkt->getSize(), pkt->isRead(), curTick()};
    if (!room(t.read)) {
        // AbstractController deletes the rejected packet and builds it
        // again on retry. Only remember which resource is needed.
        retryNeeded = true;
        rejectedRead = t.read;
        ++counters.denied;
        logEvent("reject", t);
        return false;
    }

    t.id = ++nextId;
    (t.read ? reads : writes).push_back(t);
    ++counters.admitted;
    logEvent("accept", t);
    promote();
    return true;
}

bool
CXLController::selectRead() const
{
    if (locked)
        return lockedRead;
    if (reads.empty() || writes.empty())
        return writes.empty();
    if (params().policy == "fcfs" || !run)
        return reads.front().id < writes.front().id;
    return run < params().batch_size ? lastRead : !lastRead;
}

void
CXLController::promote()
{
    if (sendBlocked || (reads.empty() && writes.empty()))
        return;
    const bool read = selectRead();
    const bool change = run && read != lastRead;
    const Tick eligible = (read ? reads : writes).front().accepted + clockPeriod();
    const Tick slot = freeAt + (change ? params().turnaround : 0);
    const Tick when = std::max(curTick(), std::max(eligible, slot));
    if (!sendEvent.scheduled())
        schedule(sendEvent, when);
    else if (when != sendEvent.when())
        reschedule(sendEvent, when);
}

void
CXLController::retrySend()
{
    panic_if(!sendBlocked, "Unexpected MemCtrl retry");
    sendBlocked = false;
    promote();
}

Tick
CXLController::loadDelay(bool read)
{
    // Optional empirical response term. Count only successful *prior*
    // transfers over 4096 ns at 1 ps/tick. 64 bursts per GB/s. No guest,
    // benchmark, future traffic, or measurement curve is consulted here.
    const auto &p = params();
    if (!p.curve_limit_mbps)
        return 0;
    while (!history.empty() && history.front().first + 4096000 <= curTick()) {
        historyWrites -= history.front().second;
        history.pop_front();
    }
    const double x = history.size()/64.0;
    const double w = historyWrites/64.0;
    history.emplace_back(curTick(), !read);
    historyWrites += !read;
    if (!read)
        return 0;
    const double limit = p.curve_limit_mbps/1000.0;
    const double u = std::min(0.98, x/limit);
    const double ps = x*p.curve_linear_ps +
        std::max(0.0, w - limit/3)*p.curve_write_ps +
        std::max(0.0, u/(1-u) - 1)*p.curve_knee_ps;
    // Bound this empirical correction outside its calibration domain.
    return Tick(std::min(1500000.0, ps) + 0.5);
}

void
CXLController::send()
{
    const bool read = selectRead();
    auto &queue = read ? reads : writes;
    Transfer t = queue.front();
    if (!mediaPort(t.addr).sendTimingReq(t.pkt)) {
        // Another arrival cannot displace a packet awaiting DDR retry.
        sendBlocked = locked = true;
        lockedRead = read;
        ++counters.mediaRetries;
        logEvent("busy", t);
        return;
    }
    locked = false;
    queue.pop_front();
    const bool change = run && lastRead != read;
    if (change)
        ++counters.switches;
    run = change ? 1 : run + 1;
    lastRead = read;
    // A partial write still occupies a media burst. A read and a write
    // cannot both consume the same slot, even on full-duplex host links.
    freeAt = curTick() + (read ? params().read_service : params().write_service);
    t.serviceEnd = freeAt;
    t.residual = loadDelay(t.read);
    panic_if(!issued.emplace(t.pkt, t).second, "Duplicate CXL request");
    ++counters.dispatched;
    counters.waitTicks += curTick() - t.accepted;
    logEvent("send", t);
    maybeRetry();
    promote();
}

bool
CXLController::receive(PacketPtr pkt)
{
    const auto i = issued.find(pkt);
    panic_if(i == issued.end(), "Stray CXL response");
    const Transfer t = i->second;
    panic_if(pkt->getAddr() != t.addr || pkt->isRead() != t.read ||
             pkt->getSize() != t.size, "CXL response mismatch");
    issued.erase(i);
    const Tick serviceEdge = ((t.serviceEnd + clockPeriod() - 1) /
                              clockPeriod()) * clockPeriod();
    const Tick response = clockEdge(t.read ? params().read_delay :
        params().write_delay) + t.residual;
    const Tick at = std::max(serviceEdge,
        ((response + clockPeriod()-1)/clockPeriod())*clockPeriod());
    ready.emplace(Key{at, t.id}, t);
    ++counters.replies;
    logEvent("return", t);
    scheduleResponse();
    return true;
}

void
CXLController::scheduleResponse()
{
    if (ready.empty() || responseBlocked)
        return;
    const Tick when = std::max(curTick(), (responseLocked ? responseKey :
                                          ready.begin()->first).first);
    if (!responseEvent.scheduled())
        schedule(responseEvent, when);
    else if (when < responseEvent.when())
        reschedule(responseEvent, when);
}

void
CXLController::retryResponse()
{
    panic_if(!responseBlocked, "Unexpected Ruby response retry");
    responseBlocked = false;
    scheduleResponse();
}

void
CXLController::complete()
{
    const auto i = responseLocked ? ready.find(responseKey) : ready.begin();
    const Transfer t = i->second;
    if (!input.sendTimingResp(t.pkt)) {
        responseKey = i->first;
        responseLocked = responseBlocked = true;
        return;
    }
    // Ruby already destroyed t.pkt. Only use the copied metadata.
    ready.erase(i);
    responseLocked = false;
    ++counters.completions;
    logEvent("done", t);
    maybeRetry();
    scheduleResponse();
}

void
CXLController::maybeRetry()
{
    if (retryNeeded && !retryEvent.scheduled() && room(rejectedRead))
        schedule(retryEvent, nextCycle());
}

void
CXLController::retry()
{
    panic_if(!retryNeeded || !room(rejectedRead), "Unexpected CXL retry");
    retryNeeded = false;
    input.sendRetryReq();
}

void
CXLController::functional(PacketPtr pkt)
{
    if (pkt->isRead()) {
        // Overlay even a partial write onto the backing bytes. The SF
        // serializes overlapping requests to the same cache line.
        mediaPort(pkt->getAddr()).sendFunctional(pkt);
        for (const auto &t : writes)
            pkt->trySatisfyFunctional(t.pkt);
    } else {
        for (auto &entry : ready)
            pkt->trySatisfyFunctional(entry.second.pkt);
        for (auto &t : writes)
            pkt->trySatisfyFunctional(t.pkt);
        mediaPort(pkt->getAddr()).sendFunctional(pkt);
    }
}
} // namespace gem5
