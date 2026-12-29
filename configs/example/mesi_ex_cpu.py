"""Run a multithreaded RISC-V ELF on MESI_Ex or MESI_Three_Level in SE."""

import argparse
from pathlib import Path

import m5
from m5.defines import buildEnv
from m5.objects import (
    LRURP,
    AddrRange,
    Process,
    RiscvO3CPU,
    RiscvTimingSimpleCPU,
    Root,
    SEWorkload,
    SrcClockDomain,
    System,
    VoltageDomain,
)
from m5.util import addToPath

addToPath("../")
from common import Options

from ruby import Ruby

CPU_MODELS = {
    "RiscvTimingSimpleCPU": RiscvTimingSimpleCPU,
    "RiscvO3CPU": RiscvO3CPU,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    Options.addNoISAOptions(parser)
    Ruby.define_options(parser)
    native = buildEnv["PROTOCOL"] == "MESI_Three_Level"
    if native:
        parser.add_argument("--memory-mode", choices=("local",), default="local")
        parser.set_defaults(num_clusters=None)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=64)
    parser.add_argument("--numa-probes", type=Path, help="P0 functional probe schedule")
    parser.add_argument(
        "--initialize-only",
        action="store_true",
        help="Inspect SE loader address mappings without executing the guest",
    )
    parser.add_argument(
        "--num-sockets",
        type=int,
        choices=(1, 2),
        default=1,
        help="Two sockets select 4 cores and --mem-size of DRAM per socket",
    )
    parser.add_argument(
        "--socket-link-latency",
        type=int,
        default=20,
        help="One-way latency of the coherent inter-socket link in Ruby cycles",
    )
    parser.add_argument(
        "--numa-test",
        action="store_true",
        help="Run the two-pool directed ccNUMA guest",
    )
    parser.add_argument(
        "--cxl-mem-size",
        default="64MiB",
        help="Extra CXL range following --mem-size in mixed mode",
    )
    parser.add_argument("--benchmark-size", type=int, help="Run a marked benchmark")
    parser.add_argument("--placement", choices=("local", "cxl", "split"))
    parser.add_argument("--bench-traffic", choices=("idle", "dma", "bi"))
    parser.add_argument(
        "--cxl-device",
        action="store_true",
        help="Connect the SE command mailbox to the CXL device DMA sequencer",
    )
    parser.add_argument(
        "--cxl-multi",
        action="store_true",
        help="Use the multi-request DMA mailbox guest and device",
    )
    parser.add_argument(
        "--cxl-dma-depth",
        type=int,
        help="Maximum concurrent payload packets for --cxl-multi (default 8)",
    )
    parser.add_argument(
        "--cxl-dma-credits",
        type=int,
        default=64,
        help="Ruby DMASequencer slots, reduce to inject backpressure",
    )
    parser.add_argument(
        "--cxl-dma-timeout",
        type=int,
        default=10000,
        help="Per-request wait or service limit in device cycles",
    )
    parser.add_argument(
        "--cxl-burst-gap",
        type=int,
        default=1,
        help="Device cycles between one burst write response and the next request",
    )
    parser.add_argument(
        "--snapshot-roi",
        action="store_true",
        help="Dump cumulative counters at both work markers for differencing",
    )
    parser.add_argument("--cpu-type", choices=CPU_MODELS)
    parser.set_defaults(
        cpu_type=None,
        num_cpus=None,
        num_dirs=None,
        num_l2caches=None,
        sys_clock="1GHz",
        ruby_clock="1GHz",
        memory_mode="local",
        mem_size="64MiB",
        mem_type=None,
        l0i_size="4KiB",
        l0d_size="4KiB",
        l0i_assoc=2,
        l0d_assoc=2,
        l1d_size="8KiB",
        l1d_assoc=4,
        l2_size="32KiB",
        l2_assoc=8,
        l2_transitions_per_cycle=32,
        abs_max_tick=2_000_000_000,
    )
    args = parser.parse_args()
    dual = args.num_sockets == 2
    if args.numa_probes and (
        not args.numa_test or not dual or native or not args.numa_probes.is_file()
    ):
        parser.error("--numa-probes requires a dual MESI_Ex --numa-test and a schedule")
    if native and args.num_clusters is None:
        args.num_clusters = args.num_sockets
    if args.num_cpus is None:
        args.num_cpus = 8 if dual else 2
    if args.num_dirs is None:
        args.num_dirs = args.num_sockets
    if args.num_l2caches is None:
        args.num_l2caches = args.num_sockets
    if args.cpu_type is None:
        args.cpu_type = "RiscvO3CPU" if dual else "RiscvTimingSimpleCPU"
    if dual and (
        (not native and buildEnv["PROTOCOL"] != "MESI_Ex")
        or (native and args.num_clusters != 2)
        or args.memory_mode != "local"
        or args.num_cpus != 8
        or args.socket_link_latency < 1
        or args.num_dirs != 2
        or args.num_l2caches != 2
        or args.topology != "Crossbar"
    ):
        parser.error(
            "ccNUMA requires local MESI with two 4-core crossbars, "
            "one home per socket and a positive link latency"
        )
    if args.numa_test and (not dual or args.benchmark_size is not None):
        parser.error("--numa-test requires --num-sockets=2 without --benchmark-size")
    if dual:
        # The cores inherit system.clk_domain. FileSystemConfig uses a
        # separate option to report the clock in SE /proc/cpuinfo.
        args.cpu_clock = args.sys_clock
    mixed = args.memory_mode == "mixed"
    if args.mem_type is None:
        args.mem_type = "DDR3_1600_8x8" if mixed or dual else "SimpleMemory"
    if mixed:
        args.cxl_multi = True
    args.cxl_device = args.cxl_device or args.cxl_multi
    if not args.cxl_multi and (
        args.cxl_dma_depth is not None or args.cxl_dma_credits != 64
    ):
        parser.error("DMA depth and credit overrides require --cxl-multi")
    if args.cxl_dma_depth is None:
        args.cxl_dma_depth = 8 if args.cxl_multi else 1
    if not 1 <= args.cxl_dma_depth <= 16 or not 1 <= args.cxl_dma_credits <= 64:
        parser.error("Select 1..16 outstanding packets and 1..64 Ruby credits")
    if args.cxl_dma_timeout < 1:
        parser.error("The DMA timeout must be positive")
    if args.cxl_multi and args.cxl_burst_gap != 1:
        parser.error("--cxl-burst-gap applies to the serial burst guest")
    if args.cxl_burst_gap < 1 or (not args.cxl_device and args.cxl_burst_gap != 1):
        parser.error("--cxl-burst-gap requires a positive delay and --cxl-device")
    protocol = buildEnv["PROTOCOL"]
    benchmark = args.benchmark_size is not None
    tier = mixed and benchmark
    if tier:
        if not args.placement or not args.bench_traffic:
            parser.error("Mixed benchmarks need --placement and --bench-traffic")
        args.snapshot_roi = True
    elif args.placement or args.bench_traffic:
        parser.error("Placement and device traffic require a mixed benchmark")
    if args.cxl_device and (
        protocol != "MESI_Ex"
        or args.memory_mode not in ("cxl", "mixed")
        or (benchmark and not tier)
    ):
        parser.error(
            "--cxl-device requires MESI_Ex, CXL or mixed memory and a mailbox guest"
        )
    minimum = 1 if benchmark else 2
    if not minimum <= args.num_cpus <= 8 or not 1 <= args.rounds <= 1024:
        parser.error(f"Select {minimum}..8 cores and 1..1024 rounds")
    if benchmark and args.benchmark_size <= 0:
        parser.error("Select a positive benchmark size")
    if not args.binary.is_file():
        parser.error(f"No workload at {args.binary}")

    exe = str(args.binary.resolve())
    cpu_class = CPU_MODELS[args.cpu_type]
    ranges = [AddrRange(args.mem_size)]
    if mixed or dual:
        size = args.mem_size if dual else args.cxl_mem_size
        ranges.append(AddrRange(ranges[0].size(), size=size))
        if any(r.size() % 4096 or r.size() < 1024 * 1024 for r in ranges):
            parser.error("Memory ranges must be page-aligned and at least 1 MiB each")
    system = System(
        cpu=[
            cpu_class(cpu_id=i, socket_id=i // 4 if dual else 0)
            for i in range(args.num_cpus)
        ],
        mem_mode="timing",
        mem_ranges=ranges,
        cache_line_size=args.cacheline_size,
        exit_on_work_items=benchmark,
    )
    system.voltage_domain = VoltageDomain(voltage=args.sys_voltage)
    system.clk_domain = SrcClockDomain(
        clock=args.sys_clock, voltage_domain=system.voltage_domain
    )
    system.workload = SEWorkload.init_compatible(exe)
    # Start one program. Linux clone allocates the remaining CPU contexts
    # on pthread_create, sharing this process's address space.
    cmd = [exe, str(args.num_cpus)]
    if benchmark:
        cmd.append(str(args.benchmark_size))
    cmd.append(str(args.rounds))
    mailbox = 0x40000000
    if args.cxl_device and not tier:
        cmd.append(str(mailbox))
    process = Process(executable=exe, cmd=cmd)
    if mixed or dual:
        from m5.objects import MESIExPageDriver

        process.drivers = [
            MESIExPageDriver(
                filename="numa" if dual else "cxl0",
                vaddr=mailbox,
                cxl_base=int(ranges[1].start),
                cxl_size=ranges[1].size(),
                length=(2 if dual else 3 if tier else 1) * 65536,
                placement="numa" if dual else args.placement or "none",
            )
        ]
        if args.numa_probes:
            process.drivers[0].probe_schedule = str(args.numa_probes.resolve())
    for cpu in system.cpu:
        cpu.workload = process
        cpu.createThreads()
        cpu.createInterruptController()

    dma_ports = []
    if args.cxl_device:
        from m5.objects import MESIExDevice

        system.device = MESIExDevice(
            process=process,
            vaddr=mailbox,
            cxl_base=int(ranges[-1].start),
            cxl_size=args.cxl_mem_size if mixed else args.mem_size,
            burst_gap=args.cxl_burst_gap,
            depth=args.cxl_dma_depth,
            timeout=args.cxl_dma_timeout,
            bench_mode=args.bench_traffic or "none",
        )
        dma_ports.append(system.device.port)
    Ruby.create_system(args, False, system, dma_ports=dma_ports)
    if args.cxl_device:
        system.ruby.dma_cntrl0.dma_sequencer.max_outstanding_requests = (
            args.cxl_dma_credits
        )
    if protocol == "MESI_Three_Level":
        # Stock send_evicts() misses the RISC-V O3 string in v23.1.
        # Match Ex's LRU and two-cycle LLC-to-private message latency.
        for i in range(args.num_cpus):
            getattr(system.ruby, f"l0_cntrl{i}").send_evictions = True
            getattr(system.ruby, f"l1_cntrl{i}").cache.replacement_policy = LRURP()
        for i in range(args.num_l2caches):
            llc = getattr(system.ruby, f"l2_cntrl{i}")
            llc.L2cache.replacement_policy = LRURP()
            llc.to_l1_latency = 2
    system.ruby.clk_domain = SrcClockDomain(
        clock=args.ruby_clock, voltage_domain=system.voltage_domain
    )
    for i, cpu in enumerate(system.cpu):
        system.ruby._cpu_ports[i].connectCpuPorts(cpu)

    Root(full_system=False, system=system)
    m5.instantiate()
    if args.initialize_only:
        return
    if dual:
        print(
            f"ccNUMA 2x4, {args.mem_size} per socket, "
            f"link={args.socket_link_latency} cycles one-way",
            flush=True,
        )
    print(
        f"{protocol} {args.memory_mode}, {args.num_cpus} {args.cpu_type} cores, {args.mem_type}",
        flush=True,
    )

    def simulate_to_marker(marker):
        event = m5.simulate(args.abs_max_tick - m5.curTick())
        if event.getCause() != marker:
            raise RuntimeError(f"Expected {marker}, got {event.getCause()}")
        return m5.curTick()

    if benchmark:
        start = simulate_to_marker("workbegin")
        # SimpleNetwork Switch::resetStats() in v23.1 does not reset all
        # throttle counters. Use two cumulative snapshots for network studies.
        if args.snapshot_roi:
            m5.stats.dump()
        else:
            m5.stats.reset()
        if tier:
            system.device.startBench()
            # Capture the burst and its responses without tracing millions
            # of unrelated kernel transitions. A tick-limit exit does not
            # drain the hierarchy or reset statistics.
            m5.debug.flags["ProtocolTrace"].enable()
            window = min(8_000_000, args.abs_max_tick - start)
            stop = m5.simulate(window)
            m5.debug.flags["ProtocolTrace"].disable()
            if stop.getCause() != "simulate() limit reached":
                raise RuntimeError(f"Short benchmark ROI: {stop.getCause()}")
        end = simulate_to_marker("workend")
        m5.stats.dump()
        print(f"ROI start={start} end={end} ticks={end - start}", flush=True)

    event = m5.simulate(args.abs_max_tick - m5.curTick())
    print(f"Exit at tick {m5.curTick()} - {event.getCause()} (code {event.getCode()})")
    if event.getCause() != "exiting with last active thread context" or event.getCode():
        raise RuntimeError("The guest did not exit successfully")
    if mixed or dual:
        # Process exit can precede the last writeback or grant acknowledgement.
        # Report guest time separately. The trace audit checks for quiescence.
        settle = 2_000_000
        end = m5.curTick() + settle
        if end > args.abs_max_tick:
            raise RuntimeError("Insufficient time for outstanding completions")
        event = m5.simulate(settle)
        if m5.curTick() != end or event.getCause() != "simulate() limit reached":
            raise RuntimeError(f"Unexpected exit while settling: {event.getCause()}")
        mode = "NUMA" if dual else "MIXED"
        print(f"{mode} settled at tick {end}")


if __name__ == "__m5_main__":
    main()
