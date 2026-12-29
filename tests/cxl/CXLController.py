from m5.objects.ClockedObject import ClockedObject
from m5.params import Param, RequestPort, ResponsePort
from m5.util.pybind import PyBindMethod


class CXLController(ClockedObject):
    """A shared, finite admission and scheduling point before CXL media."""

    type = "CXLController"
    cxx_header = "cpu/testers/cxl/CXLController.hh"
    cxx_class = "gem5::CXLController"
    cxx_exports = [PyBindMethod("quiescent")]  # noqa: RUF012
    upstream = ResponsePort("Requests from the CXL directory")
    downstream = RequestPort("Timing requests to the device MemCtrl")
    channel1 = RequestPort("Optional second channel, line interleaved")
    read_queue_depth = Param.Unsigned("Pending reads, including a blocked head")
    write_queue_depth = Param.Unsigned("Pending writes, including a blocked head")
    max_outstanding = Param.Unsigned("All admitted requests until response transfer")
    policy = Param.String("fcfs or batch")
    batch_size = Param.Unsigned("Maximum consecutive grants under contention")
    read_service = Param.Latency("Shared datapath occupancy per 64 B read")
    write_service = Param.Latency("Shared datapath occupancy per 64 B write")
    turnaround = Param.Latency("Additional shared datapath turnaround")
    read_delay = Param.Cycles("Additional pipelined read completion latency")
    write_delay = Param.Cycles("Additional pipelined write acknowledgement latency")
    curve_linear_ps = Param.Unsigned(0, "Residual read delay per GB/s of total load")
    curve_write_ps = Param.Unsigned(0, "Residual read delay per excess GB/s of writes")
    curve_knee_ps = Param.Unsigned(0, "Residual read delay near saturation")
    curve_limit_mbps = Param.Unsigned(0, "Reference mixed saturation, decimal MB/s")
