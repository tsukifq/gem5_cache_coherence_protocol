from m5.objects.ClockedObject import ClockedObject
from m5.params import Param, RequestPort
from m5.proxy import Parent
from m5.util.pybind import PyBindMethod


class MESIExDevice(ClockedObject):
    type = "MESIExDevice"
    cxx_header = "cpu/testers/cxl/MESIExDevice.hh"
    cxx_class = "gem5::MESIExDevice"
    # SimObject's metaclass extends this list with generated methods.
    cxx_exports = [  # noqa: RUF012
        PyBindMethod("startBench"),
        PyBindMethod("stopBench"),
        PyBindMethod("benchDrained"),
    ]

    bench_mode = Param.String(
        "none", "none (mailbox), idle, dma, bi, read, shared or stream"
    )
    bench_offset = Param.Unsigned(0, "Shared benchmark byte offset from VA 0x40000000")
    bench_lines = Param.Unsigned(0, "Consecutive shared benchmark lines to gather")
    bench_gap = Param.Cycles(1, "Minimum cycles between accepted stream reads")
    bench_trace_limit = Param.Unsigned(0, "Trace first N stream reads, 0 traces all")
    system = Param.System(Parent.any, "System owning the DMA requestor")
    process = Param.Process("SE process sharing a cacheable page with the device")
    vaddr = Param.Addr("Guest virtual address of the shared page")
    cxl_base = Param.Addr(0, "CXL physical boundary, nonzero for SE mmap")
    cxl_size = Param.MemorySize("CXL physical memory size")
    burst_gap = Param.Cycles(1, "Delay after each burst write response")
    depth = Param.Unsigned(1, "Payload window on the single timing port")
    timeout = Param.Cycles(10000, "Watchdog for ready and in-flight requests")
    port = RequestPort("Timing connection to the CXL device DMA sequencer")
