"""Drive only the CXL endpoint scheduler and DDR backend to saturation."""

import argparse
from pathlib import Path

import m5
from m5.objects import (
    AddrRange,
    DDR5_4400_4x8,
    MemCtrl,
    PyTrafficGen,
    Root,
    SrcClockDomain,
    System,
    VoltageDomain,
)
from m5.util import addToPath

addToPath(str(Path(__file__).resolve().parent))
from cxl_profile import dual_media, load_profile, make_controller


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--device-profile", type=Path, required=True)
    p.add_argument("--read-pct", type=int, choices=(0, 50, 100), required=True)
    p.add_argument("--count", type=int, choices=(4096, 8192, 16384), default=8192)
    args = p.parse_args()
    profile = load_profile(args.device_profile)
    base = 128 << 20
    region = AddrRange(base, size=profile.capacity_bytes)
    system = System(mem_mode="timing", cache_line_size=64, mem_ranges=[region])
    system.voltage_domain = VoltageDomain(voltage="1V")
    system.clk_domain = SrcClockDomain(
        clock="1GHz", voltage_domain=system.voltage_domain
    )
    system.cxl_ctrl = make_controller(profile)
    system.mem_ctrls2 = (
        dual_media(system, region)
        if profile.dual
        else MemCtrl(
            dram=DDR5_4400_4x8(range=region),
            static_frontend_latency="43ns",
            static_backend_latency="10ns",
        )
    )
    system.tgen = PyTrafficGen(elastic_req=True)
    system.tgen.port = system.cxl_ctrl.upstream
    system.cxl_ctrl.downstream = system.mem_ctrls2.port
    Root(full_system=False, system=system)
    m5.instantiate()

    # One distinct address per transfer, therefore no merged writes or
    # reads forwarded by the DDR write queue. Supply up to 64 GB/s.
    count = args.count
    first = base + profile.cxl_offset
    gen = system.tgen
    gen.start(
        [
            gen.createLinear(
                0,
                first,
                first + count * 64 - 1,
                64,
                1000,
                1000,
                args.read_pct,
                count * 64,
            ),
            gen.createExit(0),
        ]
    )
    # A finite byte limit terminates generation after the last acceptance.
    # Replies and any acknowledged writes still below the DDR drain
    # threshold must also complete before measuring final conservation.
    deadline = 1_000_000_000_000
    stop = m5.simulate(deadline)
    if stop.getCause() == "simulate() limit reached":
        raise RuntimeError(
            f"Media generator did not issue {count} requests within 1 simulated second"
        )
    if "encountered the exit state" not in stop.getCause():
        raise RuntimeError(stop.getCause())
    accepted = m5.curTick()
    while not system.cxl_ctrl.quiescent():
        if m5.curTick() >= deadline:
            raise RuntimeError(
                "CXL media queue did not drain within 1 simulated second"
            )
        stop = m5.simulate(min(deadline - m5.curTick(), 1_000_000))
        if stop.getCause() != "simulate() limit reached":
            raise RuntimeError(stop.getCause())
    m5.drain()
    print(
        f"MEDIA requests={count} reads_pct={args.read_pct} accepted={accepted} drained={m5.curTick()}"
    )


if __name__ == "__m5_main__":
    main()
