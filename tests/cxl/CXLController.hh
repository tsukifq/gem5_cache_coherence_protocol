#ifndef __CPU_TESTERS_CXL_CONTROLLER_HH__
#define __CPU_TESTERS_CXL_CONTROLLER_HH__

#include <deque>
#include <map>
#include <unordered_map>
#include <utility>

#include "base/statistics.hh"
#include "mem/port.hh"
#include "params/CXLController.hh"
#include "sim/clocked_object.hh"

namespace gem5
{

class CXLController : public ClockedObject
{
    class Input : public ResponsePort
    {
        CXLController &ctrl;
      public:
        explicit Input(CXLController &c)
            : ResponsePort(c.name()+".upstream", &c), ctrl(c) {}
        AddrRangeList getAddrRanges() const override;
        bool recvTimingReq(PacketPtr pkt) override { return ctrl.accept(pkt); }
        void recvRespRetry() override { ctrl.retryResponse(); }
        void recvFunctional(PacketPtr pkt) override { ctrl.functional(pkt); }
        Tick recvAtomic(PacketPtr pkt) override;
    } input;

    class Output : public RequestPort
    {
        CXLController &ctrl;
      public:
        Output(CXLController &c, const std::string &suffix)
            : RequestPort(c.name()+suffix, &c), ctrl(c) {}
        void recvReqRetry() override { ctrl.retrySend(); }
        bool recvTimingResp(PacketPtr pkt) override { return ctrl.receive(pkt); }
        void recvRangeChange() override { ctrl.input.sendRangeChange(); }
    } output, channel1;

    Output &mediaPort(Addr addr)
    {
        return channel1.isConnected() && (addr & 64) ? channel1 : output;
    }

    struct Transfer {
        PacketPtr pkt;
        uint64_t id;
        Addr addr;
        unsigned size;
        bool read;
        Tick accepted;
        Tick serviceEnd = 0;
        Tick residual = 0;
    };

    std::deque<Transfer> reads, writes;
    std::deque<std::pair<Tick, bool>> history;
    unsigned historyWrites = 0;
    Tick loadDelay(bool read);
    // Each admission reserves a return slot. Never withhold a DDR
    // response while waiting for an unrelated read or write to issue.
    std::unordered_map<PacketPtr, Transfer> issued;
    using Key = std::pair<Tick, uint64_t>;
    std::map<Key, Transfer> ready;
    Key responseKey{};
    uint64_t nextId = 0;
    bool retryNeeded = false, rejectedRead = false;
    bool sendBlocked = false, locked = false, lockedRead = false;
    bool responseBlocked = false, responseLocked = false;
    bool lastRead = false;
    uint64_t run = 0;
    Tick freeAt = 0;
    EventFunctionWrapper sendEvent, responseEvent, retryEvent;

    struct Counters : public statistics::Group {
        explicit Counters(CXLController &ctrl);
        statistics::Scalar admitted, denied, dispatched, mediaRetries;
        statistics::Scalar replies, completions, switches, waitTicks;
    } counters;

    size_t outstanding() const;
    bool room(bool read) const;
    bool selectRead() const;
    bool accept(PacketPtr pkt);
    bool receive(PacketPtr pkt);
    void promote();
    void retrySend();
    void send();
    void scheduleResponse();
    void retryResponse();
    void complete();
    void maybeRetry();
    void retry();
    void functional(PacketPtr pkt);
    void logEvent(const char *op, const Transfer &t) const;

  public:
    PARAMS(CXLController);
    explicit CXLController(const Params &p);
    Port &getPort(const std::string &name, PortID id=InvalidPortID) override;
    void init() override;
    bool quiescent() const;
};
} // namespace gem5
#endif
