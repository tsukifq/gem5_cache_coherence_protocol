from m5.objects.Process import EmulatedDriver
from m5.params import Param


class MESIExPageDriver(EmulatedDriver):
    type = "MESIExPageDriver"
    cxx_header = "cpu/testers/cxl/MESIExPageDriver.hh"
    cxx_class = "gem5::MESIExPageDriver"

    vaddr = Param.Addr("Guest address for the shared mapping")
    cxl_base = Param.Addr("Start of the target SE physical page pool")
    cxl_size = Param.Addr("Size of the target SE physical page pool in bytes")
    cxl_offset = Param.Addr(0, "Byte offset of the server arena in the CXL pool")
    length = Param.Unsigned("Size in bytes of each guest test allocation")
    placement = Param.String(
        "none", "Placement for local, CXL, NUMA or unified benchmark mappings"
    )
    probe_schedule = Param.String(
        "", "Test-only functional schedule for numa or dual-cxl"
    )
