#ifndef __CPU_TESTERS_MESI_EX_DEVICE_HH__
#define __CPU_TESTERS_MESI_EX_DEVICE_HH__

#include <unordered_map>
#include <vector>

#include "mem/port.hh"
#include "params/MESIExDevice.hh"
#include "sim/clocked_object.hh"

namespace gem5
{

// One timing port. Doorbell and completion are serialized around each batch.
class MESIExDevice : public ClockedObject
{
    class PortImpl : public RequestPort
    {
        MESIExDevice &device;

      public:
        explicit PortImpl(MESIExDevice &d)
            : RequestPort(d.name() + ".port"), device(d) {}
        void recvReqRetry() override { device.retry(); }
        bool recvTimingResp(PacketPtr pkt) override { return device.receive(pkt); }
    } port;

    enum class Phase { Poll, Access, Vector, Complete };
    enum Opcode : uint64_t {
        Read = 1, Write, Write32, Burst, Stop, Gather, Mixed, Scatter, Alias
    };
    struct Lane {
        unsigned next;
        Tick ready;
        bool busy = false;
    };
    struct Transfer {
        unsigned index;
        Addr addr;
        unsigned size;
        bool read;
        Tick issued;
    };
    Phase phase = Phase::Poll;
    RequestorID requestor;
    EventFunctionWrapper step;
    EventFunctionWrapper watchdog;
    std::vector<Lane> lanes;
    std::vector<Addr> benchLines;
    unsigned cursor = 0;
    unsigned count = 0;
    uint64_t checksum = 0;
    PacketPtr pending = nullptr;
    Transfer offer{};
    std::unordered_map<PacketPtr, Transfer> outstanding;
    Addr base = 0;
    uint64_t sequence = 0;
    uint64_t opcode = 0;
    uint64_t offset = 0;
    uint64_t value = 0;
    uint64_t remaining = 0;
    void checkProgress();
    void startCommand(PacketPtr pkt);
    void send(Addr addr, bool read, unsigned size, uint64_t data, unsigned index);
    void pump();
    void issue();
    void retry();
    bool receive(PacketPtr pkt);

  public:
    PARAMS(MESIExDevice);
    explicit MESIExDevice(const MESIExDeviceParams &p);
    void startup() override;
    void startBench();
    Port &getPort(const std::string &name, PortID idx) override;
};

} // namespace gem5
#endif
