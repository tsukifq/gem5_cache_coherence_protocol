#include "cpu/testers/cxl/MESIExTester.hh"

#include <algorithm>
#include <sstream>

#include "base/logging.hh"
#include "mem/packet.hh"
#include "sim/sim_exit.hh"
#include "sim/system.hh"

namespace gem5
{

MESIExTester::MESIExTester(const MESIExTesterParams &p)
    : ClockedObject(p), requestor(p.system->getRequestorId(this)),
      advance([this] { runBatch(); }, name() + ".advance")
{
    for (int i = 0; i < p.port_ports_connection_count; ++i)
        endpoints.emplace_back(std::make_unique<Endpoint>(*this, i));
    for (const auto &line : p.operations) {
        std::istringstream input(line);
        Operation op{};
        input >> op.batch >> op.port >> op.kind >> op.addr;
        unsigned value;
        while (input >> value) {
            fatal_if(value > 255, "Invalid byte in %s", line);
            op.data.push_back(value);
        }
        fatal_if(!input.eof() || op.port < 0 || op.port >= endpoints.size() ||
                 (op.kind != 'W' && op.kind != 'R') || op.data.empty() ||
                 (op.addr % 64) + op.data.size() > 64 ||
                 (!program.empty() && op.batch < program.back().batch),
                 "Invalid MESI_Ex test operation %s", line);
        program.push_back(op);
    }
    fatal_if(program.empty(), "Empty MESI_Ex test");
}

Port &
MESIExTester::getPort(const std::string &name, PortID idx)
{
    if (name == "ports")
        return *endpoints.at(idx);
    return ClockedObject::getPort(name, idx);
}

void
MESIExTester::startup()
{
    schedule(advance, nextCycle());
}

void
MESIExTester::runBatch()
{
    if (next == program.size()) {
        inform("MESI_Ex PASS: %d operations with checked reads", next);
        exitSimLoop("MESI_Ex test completed");
        return;
    }
    const auto batch = program[next].batch;
    while (next < program.size() && program[next].batch == batch) {
        const auto &op = program[next++];
        ++inflight;
        endpoints[op.port]->enqueue(op);
    }
}

MESIExTester::Endpoint::Endpoint(MESIExTester &owner, int i)
    : RequestPort(csprintf("%s.port%d", owner.name(), i), i), tester(owner),
      advance([this] {
          const auto *next = queued.front();
          queued.pop_front();
          issue(*next);
      }, csprintf("%s.next%d", owner.name(), i))
{}

void
MESIExTester::Endpoint::enqueue(const Operation &next)
{
    if (busy || !queued.empty())
        queued.push_back(&next);
    else
        issue(next);
}

void
MESIExTester::Endpoint::issue(const Operation &next)
{
    assert(!busy);
    busy = true;
    op = next;
    auto req = std::make_shared<Request>(op.addr, op.data.size(), 0, tester.requestor);
    pending = op.kind == 'W' ? Packet::createWrite(req) : Packet::createRead(req);
    pending->allocate();
    if (op.kind == 'W')
        std::copy(op.data.begin(), op.data.end(), pending->getPtr<uint8_t>());
    recvReqRetry();
}

void
MESIExTester::Endpoint::recvReqRetry()
{
    assert(pending);
    if (sendTimingReq(pending))
        pending = nullptr;
}

bool
MESIExTester::Endpoint::recvTimingResp(PacketPtr pkt)
{
    fatal_if(!busy || pkt->isError() || pkt->getAddr() != op.addr ||
             pkt->getSize() != op.data.size() ||
             pkt->isRead() != (op.kind == 'R'), "Bad response in batch %d", op.batch);
    if (pkt->isRead()) {
        const auto *got = pkt->getConstPtr<uint8_t>();
        for (size_t i = 0; i < op.data.size(); ++i) {
            fatal_if(got[i] != op.data[i],
                     "Batch %d port %d addr %#x expected %#x, got %#x",
                     op.batch, id, op.addr + i, unsigned(op.data[i]), unsigned(got[i]));
        }
    }
    delete pkt;
    busy = false;
    // inflight includes queued operations on every port in this batch.
    if (--tester.inflight == 0)
        tester.schedule(tester.advance, tester.nextCycle());
    else if (!queued.empty())
        tester.schedule(advance, tester.nextCycle());
    return true;
}

} // namespace gem5
