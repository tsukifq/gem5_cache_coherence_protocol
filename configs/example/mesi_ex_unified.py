"""Two RISC-V sockets sharing DRAM and CXL.mem through two Home/LLC banks.

This overlay entry point is run directly from the checkout. The legacy
mesi_ex_numa_cxl.py launcher's default remains the three-bank experiment.
"""

import argparse
from pathlib import Path

from m5.defines import buildEnv
from m5.objects import AddrRange, MessageBuffer
from m5.util import addToPath

addToPath(str(Path(__file__).resolve().parent))
from mesi_ex_numa_cxl import BASE, ROOT, SIZE, hardware, run


def setup_home(system, opts):
    """Extend Home 1's full map, leaving its eight-way 32 KiB LLC intact."""
    ruby = system.ruby
    home = ruby.home1
    local = ruby.backend1

    # Ruby Network resolves L2Cache and Directory independently by range.
    # The combined directory therefore uses a single PA-relative index
    # starting at 64 MiB. The three memory ports keep disjoint ranges.
    profile = getattr(opts, "device_profile", None)
    capacity = profile.capacity_bytes if profile else SIZE
    if len(system.mem_ranges) != 3 or any(
        int(r.start) != i * SIZE
        or r.size() != (capacity if i == 2 else SIZE)
        or r.intlvBits
        for i, r in enumerate(system.mem_ranges)
    ):
        raise ValueError("Expected two contiguous DRAM pools followed by CXL memory")
    region = AddrRange(SIZE, size=SIZE + capacity)
    home.addr_ranges = [region]
    home.directory.addr_ranges = [region]
    home.use_cxl = True
    home.cxl_base = BASE
    home.cxl_end = BASE + capacity
    home.backend_latency = opts.cxl_latency

    # In DRAM-only mode backend1 was also the client of toBackend. Keep
    # its existing fromLocal/toLocal pair and disconnect the client pair
    # before installing the device's ordered CXL queues on the same Home.
    local.cxl_base = BASE
    local.cxl_end = BASE + capacity
    local.fromClient = MessageBuffer()
    local.toClient = MessageBuffer()
    for queue in (home.toBackend, home.fromBackend):
        queue.ordered = True
        queue.randomization = "disabled"
        queue.max_dequeue_rate = opts.cxl_rate
    return home


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    policy = parser.add_mutually_exclusive_group()
    policy.add_argument("--policy", choices=("owned", "migrate", "selective", "lru"))
    for name, mode in (
        ("--owner-migration", "migrate"),
        ("--selective-owner-migration", "selective"),
        ("--lru-owner-migration", "lru"),
    ):
        policy.add_argument(name, action="store_const", dest="policy", const=mode)
    parser.set_defaults(policy="owned")
    parser.add_argument("--xor", "--l1-xor-index", action="store_true")
    parser.add_argument(
        "--bi-read-forward",
        action="store_true",
        help="Return recalled data to DMA reads after writeback ACK",
    )
    parser.add_argument("--guest", choices=("unified", "legacy"), default="unified")
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--benchmark-size", type=int)
    parser.add_argument("--placement", choices=("dram", "split", "cxl", "dram1"))
    parser.add_argument(
        "--activity", choices=("clean", "idle", "dma", "bi", "read", "shared")
    )
    parser.add_argument("--bench-offset", type=int, default=0)
    parser.add_argument("--bench-lines", type=int, default=0)
    parser.add_argument("--no-window-trace", action="store_true")
    parser.add_argument(
        "--cxl-probes", type=Path, help="Replay functional probes on /dev/cxl0"
    )
    parser.add_argument(
        "--initialize-only",
        action="store_true",
        help="Instantiate and dump routing/configuration without executing guest instructions",
    )
    parser.add_argument("--rounds", type=int, default=16)
    parser.add_argument("--cxl-latency", type=int, default=20)
    parser.add_argument("--credits", type=int, default=64)
    parser.add_argument("--depth", type=int, default=8)
    parser.add_argument("--owner-decision-latency", type=int)
    parser.add_argument("--lru-latency", type=int)
    args = parser.parse_args()
    if args.activity == "shared":
        if (
            args.placement != "cxl"
            or not 1 <= args.bench_lines <= 256
            or args.bench_offset < 0
            or args.bench_offset % 64
            or args.bench_offset + 64 * args.bench_lines > 131072
        ):
            parser.error("Shared reads require aligned, in-range CXL application lines")
    elif args.bench_offset or args.bench_lines:
        parser.error("An application read range requires --activity shared")
    if (args.placement or args.activity or args.benchmark_size is not None) and (
        not args.placement
        or not args.activity
        or not args.binary
        or not args.benchmark_size
        or args.benchmark_size < 1
        or args.cxl_probes
        or args.guest == "legacy"
    ):
        parser.error("Benchmarks need a binary, size, placement and device activity")
    if args.cxl_probes and not args.cxl_probes.is_file():
        parser.error("Missing CXL probe schedule")
    if (
        buildEnv["PROTOCOL"] != "MESI_Ex"
        or not 1 <= args.rounds <= 128
        or not 1 <= args.cxl_latency <= 100
        or not 1 <= args.credits <= 64
        or not 1 <= args.depth <= 16
    ):
        parser.error("Invalid dual-socket MESI_Ex device setup")
    if args.guest == "legacy" and args.xor:
        parser.error("The legacy directed guest assumes a linear index")
    return args


def main():
    args = options()
    opts = hardware(args)
    opts.owner_migration = args.policy == "migrate"
    opts.selective_owner_migration = args.policy == "selective"
    opts.lru_owner_migration = args.policy == "lru"
    opts.l1_xor_index = args.xor
    opts.bi_read_forward = args.bi_read_forward
    opts.owner_decision_latency = args.owner_decision_latency
    opts.lru_latency = args.lru_latency
    legacy = args.guest == "legacy"
    target = "numa_lru_cxl" if legacy else "numa_unified"
    binary = args.binary or ROOT / ".build" / f"{target}-rv64"
    if not binary.is_file():
        raise FileNotFoundError(
            f"Missing {binary}. Build with tools/build-workload {target}"
        )
    extra = [] if legacy else [str(int(args.xor))]
    run(
        args,
        opts,
        binary.resolve(),
        extra_args=extra,
        setup_home=setup_home,
        initialize_only=args.initialize_only,
    )


if __name__ == "__m5_main__":
    main()
