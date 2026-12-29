"""Server-cache experiments on the two-Home MESI_Ex machine."""

import argparse
from pathlib import Path

from m5.defines import buildEnv
from m5.util import addToPath

addToPath(str(Path(__file__).resolve().parent))
from cxl_profile import load_profile
from mesi_ex_numa_cxl import hardware, run
from mesi_ex_unified import setup_home


def setup(system, opts):
    home = setup_home(system, opts)
    for q in (home.toBackend, home.fromBackend):
        q.cxl_data_service = f"{opts.service}ns"
        q.cxl_control_service = "1ns"
    for i in range(2):
        bank = getattr(system.ruby, f"home{i}")
        bank.home_latency = 6
    for i in range(8):
        l1 = getattr(system.ruby, f"l1_cntrl{i}")
        l1.l1_request_latency = 4
        l1.l1_response_latency = 4
    return home


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--binary", type=Path, required=True)
    p.add_argument("--benchmark-size", type=int)
    p.add_argument(
        "--directed",
        action="store_true",
        help="Run the numa_unified DMA and LR/SC mailbox guest",
    )
    p.add_argument("--rounds", type=int, default=1)
    p.add_argument("--placement", choices=("dram", "dram1", "cxl", "split"))
    p.add_argument("--activity", choices=("clean", "stream"), default="clean")
    p.add_argument(
        "--policy", choices=("owned", "migrate", "selective", "lru"), default="owned"
    )
    p.add_argument("--xor", action="store_true")
    p.add_argument("--bench-offset", type=int, default=0)
    p.add_argument("--bench-lines", type=int, default=0)
    p.add_argument("--device-profile", type=Path, help="CXL.mem profile JSON")
    p.add_argument("--gap", type=int)
    p.add_argument("--depth", type=int)
    p.add_argument("--credits", type=int)
    p.add_argument("--frontend", type=int)
    p.add_argument("--socket-latency", type=int)
    p.add_argument("--cxl-latency", type=int)
    p.add_argument("--service", type=int)
    p.add_argument("--bi-read-forward", action="store_true")
    p.add_argument(
        "--compact", action="store_true", help="Additional capacity-pressure experiment"
    )
    a = p.parse_args()
    if a.directed:
        if (
            a.placement
            or a.benchmark_size is not None
            or a.activity != "clean"
            or a.rounds > 128
            or not a.device_profile
        ):
            p.error(
                "Directed tests require a device profile, 1–128 rounds and no benchmark options"
            )
    elif not a.placement or not a.benchmark_size:
        p.error("Specify benchmark-size and placement")
    profile = None
    if a.device_profile:
        try:
            profile = load_profile(a.device_profile)
        except (OSError, ValueError) as err:
            p.error(str(err))
    for k, field, fallback in (
        ("gap", "issue_gap_ns", 64),
        ("depth", "dma_depth", 8),
        ("credits", "dma_credits", 64),
        ("cxl_latency", "link_latency_ns", 73),
        ("service", "link_service_ns", 4),
        ("frontend", "host_frontend_ns", 43),
        ("socket_latency", "socket_latency_ns", 34),
    ):
        if getattr(a, k) is None:
            setattr(a, k, getattr(profile, field, fallback))
        elif profile:
            p.error(f"Specify {field} in the device profile only")
    if (
        buildEnv["PROTOCOL"] != "MESI_Ex"
        or not a.binary.is_file()
        or not 1 <= a.depth <= 16
        or not (1 if profile else a.depth) <= a.credits <= 64
        or min(
            a.gap,
            a.rounds,
            a.benchmark_size if not a.directed else 1,
            a.service,
            a.frontend,
            a.socket_latency,
            a.cxl_latency,
        )
        < 1
    ):
        p.error("Invalid workload or server parameters")
    if a.activity == "stream":
        if (
            a.placement not in ("cxl", "split")
            or a.bench_offset % 64
            or a.bench_offset < (2 << 20 if a.placement == "split" else 0)
            or not 1 <= a.bench_lines <= ((4 << 20) - a.bench_offset) // 64
        ):
            p.error("Device reads must stay in mapped CXL memory")
    elif a.bench_lines or a.bench_offset or a.bi_read_forward:
        p.error("Device options require --activity stream")
    a.no_window_trace = True
    opts = hardware(a)
    opts.device_profile = profile
    opts.server = True
    opts.mem_type = "DDR5_4400_4x8"
    opts.l0i_size = opts.l0d_size = "32KiB"
    opts.l0i_assoc = opts.l0d_assoc = 8
    opts.l1d_size = "64KiB" if a.compact else "512KiB"
    opts.l1d_assoc = 8
    opts.l2_size = "256KiB" if a.compact else "16MiB"
    opts.l2_assoc = 16
    opts.socket_width = 32
    opts.frontend = a.frontend
    opts.service = a.service
    opts.socket_link_latency = a.socket_latency
    opts.owner_migration = a.policy == "migrate"
    opts.selective_owner_migration = a.policy == "selective"
    opts.lru_owner_migration = a.policy == "lru"
    opts.l1_xor_index = a.xor
    opts.bi_read_forward = a.bi_read_forward
    run(
        a,
        opts,
        a.binary.resolve(),
        setup_home=setup,
        extra_args=[str(int(a.xor))] if a.directed else [],
    )


if __name__ == "__m5_main__":
    main()
