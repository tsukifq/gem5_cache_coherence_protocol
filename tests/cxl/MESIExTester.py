from m5.objects.ClockedObject import ClockedObject
from m5.params import Param, VectorParam, VectorRequestPort
from m5.proxy import Parent


class MESIExTester(ClockedObject):
    type = "MESIExTester"
    cxx_header = "cpu/testers/cxl/MESIExTester.hh"
    cxx_class = "gem5::MESIExTester"

    system = Param.System(Parent.any, "System that owns the requestor")
    ports = VectorRequestPort("Host sequencers followed by an optional device")
    operations = VectorParam.String(
        "Batch, port, R/W, address and written or expected bytes"
    )
