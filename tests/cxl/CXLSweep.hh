#ifndef __CPU_TESTERS_CXL_SWEEP_HH__
#define __CPU_TESTERS_CXL_SWEEP_HH__

#include <unordered_map>
#include "mem/port.hh"
#include "params/CXLSweep.hh"
#include "sim/clocked_object.hh"

namespace gem5
{

// Direct controller test. Each background address is visited once, so
// bypassing the host caches and SF cannot expose two conflicting requests.
class CXLSweep : public ClockedObject
{
    class Output : public RequestPort
    {
        CXLSweep &owner;
      public:
        explicit Output(CXLSweep &o) : RequestPort(o.name()+".port", &o),
                                      owner(o) {}
        void recvReqRetry() override { owner.send(); }
        bool recvTimingResp(PacketPtr p) override { return owner.receive(p); }
        void recvRangeChange() override {}
    } output;

    struct Tx {
        Tick ready;
        Addr addr;
        bool monitor;
        bool read;
    };
    std::unordered_map<PacketPtr, Tx> active;
    RequestorID requestor;
    EventFunctionWrapper issueEvent;
    PacketPtr waiting = nullptr;
    Tx tx{};
    Tick nextStream = 1000, nextMonitor = 1000;
    unsigned issued = 0, numReads = 0, monitors = 0, inflight = 0;
    bool serialBusy = false;
    void scheduleIssue();
    void issue();
    void send();
    bool receive(PacketPtr pkt);

  public:
    PARAMS(CXLSweep);
    explicit CXLSweep(const Params &p);
    Port &getPort(const std::string &name, PortID id=InvalidPortID) override;
    void startup() override;
};
}
#endif
