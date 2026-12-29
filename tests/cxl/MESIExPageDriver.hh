#ifndef __CPU_TESTERS_MESI_EX_PAGE_DRIVER_HH__
#define __CPU_TESTERS_MESI_EX_PAGE_DRIVER_HH__

#include <vector>

#include "params/MESIExPageDriver.hh"
#include "sim/emul_driver.hh"

namespace gem5
{

// One SE allocation shared by all pthreads in the workload.
class MESIExPageDriver final : public EmulatedDriver
{
  private:
    bool mapped = false;
    Process *serverProcess = nullptr;
    std::vector<Addr> serverFrames;
    bool initialized = false;
    int initializeRing(ThreadContext *tc, Addr buf);
    void scheduleProbes(Process *proc);
    bool checkPages(Process *proc, Addr va, bool cxl, Addr first = 0) const;

  public:
    PARAMS(MESIExPageDriver);
    explicit MESIExPageDriver(const Params &p);
    int open(ThreadContext *tc, int mode, int flags) override;
    int ioctl(ThreadContext *tc, unsigned req, Addr buf) override;
    Addr mmap(ThreadContext *tc, Addr start, uint64_t length, int prot,
              int flags, int fd, off_t offset) override;
};

} // namespace gem5
#endif
