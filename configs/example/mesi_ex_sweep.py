"""Paced or window-limited traffic and a serial probe at the CXL media port."""

import argparse
from pathlib import Path

import m5
from m5.objects import (
    AddrRange,
    CXLSweep,
    Root,
    SrcClockDomain,
    System,
    VoltageDomain,
)
from m5.util import addToPath

addToPath(str(Path(__file__).resolve().parent))
from cxl_profile import dual_media, load_profile, make_controller


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--profile", required=True)
    for name in (
        "reads",
        "writes",
        "spacing",
        "window",
        "monitor",
        "count",
        "shuffled",
    ):
        ap.add_argument("--" + name, type=int, required=True)
    a = ap.parse_args()
    p = load_profile(a.profile)
    if (
        not p.dual
        or a.count not in (4096, 8192, 16384, 32768)
        or min(a.window, a.spacing, a.monitor) < 1
        or min(a.reads, a.writes) < 0
        or not a.reads + a.writes
    ):
        ap.error("Invalid load sweep parameters")
    region = AddrRange(128 << 20, size=p.capacity_bytes)
    s = System(mem_mode="timing", cache_line_size=64, mem_ranges=[region])
    s.voltage_domain = VoltageDomain()
    s.clk_domain = SrcClockDomain(clock="1GHz", voltage_domain=s.voltage_domain)
    s.cxl_ctrl = make_controller(p)
    s.mem_ctrls2 = dual_media(s, region)
    s.mem_ctrls2.port = s.cxl_ctrl.downstream
    s.source = CXLSweep(
        base=int(region.start) + p.cxl_offset,
        count=a.count,
        reads=a.reads,
        writes=a.writes,
        spacing=f"{a.spacing}ps",
        window=a.window,
        monitor_gap=f"{a.monitor}ps",
        shuffled=bool(a.shuffled),
    )
    s.source.port = s.cxl_ctrl.upstream
    Root(full_system=False, system=s)
    m5.instantiate()
    event = m5.simulate(50_000_000_000)
    if event.getCause() != "CXL sweep complete" or not s.cxl_ctrl.quiescent():
        raise RuntimeError(event.getCause())
    finish = m5.curTick()
    m5.drain()
    print(f"SWEEP replies={finish} drained={m5.curTick()}")


if __name__ == "__m5_main__":
    main()
