#ifndef __CPU_TESTERS_MESI_EX_TESTER_HH__
#define __CPU_TESTERS_MESI_EX_TESTER_HH__

#include <deque>
#include <memory>
#include <vector>

#include "mem/port.hh"
#include "params/MESIExTester.hh"
#include "sim/clocked_object.hh"

namespace gem5
{

// Ports run independently within a batch, in program order per port.
// A completion barrier separates batches so final values can be checked.
class MESIExTester : public ClockedObject
{
    struct Operation
    {
        unsigned batch;
        int port;
        char kind;
        Addr addr;
        std::vector<uint8_t> data;
    };

    struct Endpoint : public RequestPort
    {
        MESIExTester &tester;
        Operation op{};
        PacketPtr pending = nullptr;
        bool busy = false;
        // program is immutable after construction.
        std::deque<const Operation *> queued;
        EventFunctionWrapper advance;
        Endpoint(MESIExTester &owner, int i);
        void enqueue(const Operation &next);
        void issue(const Operation &next);
        void recvReqRetry() override;
        bool recvTimingResp(PacketPtr pkt) override;
    };

    std::vector<std::unique_ptr<Endpoint>> endpoints;
    std::vector<Operation> program;
    size_t next = 0;
    unsigned inflight = 0;
    RequestorID requestor;
    EventFunctionWrapper advance;
    void runBatch();

  public:
    explicit MESIExTester(const MESIExTesterParams &p);
    void startup() override;
    Port &getPort(const std::string &name, PortID idx) override;
};

} // namespace gem5
#endif
