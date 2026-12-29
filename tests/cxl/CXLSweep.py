from m5.objects.ClockedObject import ClockedObject
from m5.params import Param, RequestPort
from m5.proxy import Parent


class CXLSweep(ClockedObject):
    """Finite mixed traffic and a one-outstanding load monitor."""

    type = "CXLSweep"
    cxx_header = "cpu/testers/cxl/CXLSweep.hh"
    cxx_class = "gem5::CXLSweep"
    system = Param.System(Parent.any, "Requestor owner")
    port = RequestPort("Device-side timing port")
    base = Param.Addr("First of four MiB of disjoint addresses")
    count = Param.Unsigned("Power of two background cache lines")
    reads = Param.Unsigned("Read bursts per group")
    writes = Param.Unsigned("Write bursts per group")
    spacing = Param.Latency("Minimum issue interval for background traffic")
    window = Param.Unsigned("Maximum outstanding background transactions")
    monitor_gap = Param.Latency("Return and reissue delay of serial monitor")
    shuffled = Param.Bool("Permute each directional stream")
