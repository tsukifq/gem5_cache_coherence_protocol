"""Legacy three-Home test and common two-socket device configuration.

Run in-place from this overlay, via tests/numa_lru_cxl.py. The device
partition has its own host victim bank and uses the existing I/S/A + BI
protocol. The mesi_ex_unified entry point replaces the separate bank
with a shared Home through the setup_home callback.
"""

import argparse
from pathlib import Path
from types import SimpleNamespace

import m5
from m5.defines import buildEnv
from m5.objects import (
    LRURP,
    AddrRange,
    DDR3_1600_8x8,
    Directory_Controller,
    DMA_Controller,
    DMASequencer,
    L2Cache_Controller,
    MemCtrl,
    MESIExDevice,
    MESIExPageDriver,
    MessageBuffer,
    Process,
    RiscvO3CPU,
    Root,
    RubyCache,
    RubyDirectoryMemory,
    RubyPortProxy,
    RubySystem,
    SEWorkload,
    SnoopFilter_Controller,
    SrcClockDomain,
    System,
    VoltageDomain,
)
from m5.util import addToPath

ROOT = Path(__file__).resolve().parents[2]
addToPath(str(ROOT / ".build/gem5/configs"))
from common import FileSystemConfig, Options
from network import Network

from ruby import MESI_Ex, Ruby

SIZE = 64 << 20
BASE = 2 * SIZE
MAILBOX = 0x40040000


def hardware(args):
    parser = argparse.ArgumentParser()
    Options.addNoISAOptions(parser)
    Ruby.define_options(parser)
    parser.set_defaults(
        cpu_type="RiscvO3CPU",
        num_sockets=2,
        num_cpus=8,
        num_dirs=2,
        num_l2caches=2,
        sys_clock="1GHz",
        ruby_clock="1GHz",
        cpu_clock="1GHz",
        memory_mode="local",
        mem_size="64MiB",
        mem_type="DDR3_1600_8x8",
        l0i_size="4KiB",
        l0d_size="4KiB",
        l0i_assoc=2,
        l0d_assoc=2,
        l1d_size="8KiB",
        l1d_assoc=4,
        l2_size="32KiB",
        l2_assoc=8,
        l2_transitions_per_cycle=32,
        socket_link_latency=20,
        cxl_latency=args.cxl_latency,
        owned=True,
        lru_owner_migration=True,
    )
    return parser.parse_args([])


def attach_device(system, opts, credits, shared_home=None):
    ruby = system.ruby
    region = system.mem_ranges[2]
    profile = getattr(opts, "device_profile", None)
    bound = profile.ingress_depth if profile else 0

    def incoming():
        return MessageBuffer(in_port=ruby.network.out_port)

    def outgoing():
        return MessageBuffer(out_port=ruby.network.in_port)

    def link():
        return MessageBuffer(
            ordered=True, randomization="disabled", max_dequeue_rate=opts.cxl_rate
        )

    if shared_home is not None:
        # Shared-bank configuration retains both existing socket homes.
        home = shared_home
        extra = []
    else:
        # Device lines retain the original CXL dirty-data
        # responses even though these same eight private caches use Owned for DRAM.
        for i in range(8):
            getattr(ruby, f"l1_cntrl{i}").cxl_start = BASE
        home = L2Cache_Controller(
            version=2,
            ruby_system=ruby,
            addr_ranges=[region],
            L2cache=RubyCache(
                size=opts.l2_size,
                assoc=opts.l2_assoc,
                start_index_bit=6,
                replacement_policy=LRURP(),
            ),
            directory=RubyDirectoryMemory(addr_ranges=[region]),
            requests=incoming(),
            responses=incoming(),
            unblocks=incoming(),
            probes=outgoing(),
            grants=outgoing(),
            use_cxl=True,
            shared_c2c=True,
            cxl_base=BASE,
            cxl_end=BASE + region.size(),
            backend_latency=opts.cxl_latency,
            toBackend=link(),
            fromBackend=link(),
            toLocal=MessageBuffer(),
            fromLocal=MessageBuffer(),
        )
        ruby.home2 = home
        extra = [home]
    backend = Directory_Controller(
        version=2,
        ruby_system=ruby,
        cxl_base=BASE,
        cxl_end=BASE + region.size(),
        # In the shared case these two Home queues already belong to
        # backend1. No CXL request is permitted on the local path.
        fromLocal=home.toLocal if shared_home is None else MessageBuffer(),
        toLocal=home.fromLocal if shared_home is None else MessageBuffer(),
        requestToDir=incoming(),
        requestToMemory=MessageBuffer(buffer_size=bound),
        responseFromMemory=MessageBuffer(),
        deviceRequests=MessageBuffer(),
        fromClient=MessageBuffer(buffer_size=bound),
        cxlHostWrites=home.toBackend,
        toClient=MessageBuffer(),
    )
    ruby.backend2 = backend
    ruby.sf = SnoopFilter_Controller(
        version=0,
        ruby_system=ruby,
        bi_read_forward=getattr(opts, "bi_read_forward", False),
        cxl_latency=opts.cxl_latency,
        directory=RubyDirectoryMemory(addr_ranges=[region]),
        fromHost=home.toBackend,
        toHost=home.fromBackend,
        deviceRequests=backend.deviceRequests,
        deviceResponses=outgoing(),
        toBackend=backend.fromClient,
        fromBackend=backend.toClient,
    )
    seq = DMASequencer(version=0, ruby_system=ruby, max_outstanding_requests=credits)
    ruby.dma_cntrl0 = DMA_Controller(
        version=0,
        ruby_system=ruby,
        dma_sequencer=seq,
        mandatoryQueue=MessageBuffer(),
        requestToDir=outgoing(),
        responseFromDir=incoming(),
    )
    seq.in_ports = system.device.port
    return [*extra, backend, ruby.dma_cntrl0, ruby.sf]


def connect(system, opts, credits, *, setup_home=None):
    # Follow Ruby.create_system, extending the topology before initialization.
    system.ruby = RubySystem()
    ruby = system.ruby
    FileSystemConfig.config_filesystem(system, opts)
    network, int_link, ext_link, router, iface = Network.create_network(opts, ruby)
    ruby.network = network
    dram = SimpleNamespace(mem_ranges=system.mem_ranges[:2])
    seqs, dirs, topology = MESI_Ex.create_system(
        opts, False, dram, [], None, ruby, system.cpu
    )
    shared_home = setup_home(system, opts) if setup_home is not None else None
    extra = attach_device(system, opts, credits, shared_home)
    topology.sockets[1].extend(extra)
    topology.makeTopology(opts, network, int_link, ext_link, router)
    topology.registerTopology(opts)
    Network.init_network(opts, network, iface)
    system.sys_port_proxy = RubyPortProxy(ruby_system=ruby)
    system.system_port = system.sys_port_proxy.in_ports
    ruby.block_size_bytes = 64
    ruby.memory_size_bits = 48
    controllers = []
    for i, directory in enumerate([*dirs, ruby.backend2]):
        region = system.mem_ranges[i]
        directory.addr_ranges = [region]
        if getattr(opts, "server", False):
            from m5.objects import DDR5_4400_4x8

            controller = MemCtrl(
                dram=DDR5_4400_4x8(range=region),
                static_frontend_latency=f"{opts.frontend}ns",
                static_backend_latency="10ns",
            )
        else:
            controller = MemCtrl(dram=DDR3_1600_8x8(range=region))
        if i == 2 and getattr(opts, "device_profile", None):
            from cxl_profile import dual_media, make_controller

            system.cxl_ctrl = make_controller(opts.device_profile)
            if opts.device_profile.dual:
                controller = dual_media(system, region)
            system.cxl_ctrl.upstream = directory.memory_out_port
            controller.port = system.cxl_ctrl.downstream
        else:
            controller.port = directory.memory_out_port
        controllers.append(controller)
    system.mem_ctrls = controllers
    ruby.number_of_virtual_networks = network.number_of_virtual_networks
    ruby._cpu_ports = seqs
    ruby.num_of_sequencers = len(seqs)
    ruby.clk_domain = SrcClockDomain(
        clock=opts.ruby_clock, voltage_domain=system.voltage_domain
    )
    for cpu, seq in zip(system.cpu, seqs):
        seq.connectCpuPorts(cpu)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=32)
    parser.add_argument("--cxl-latency", type=int, default=20)
    parser.add_argument("--credits", type=int, default=64)
    parser.add_argument("--depth", type=int, default=8)
    args = parser.parse_args()
    if (
        buildEnv["PROTOCOL"] != "MESI_Ex"
        or not 1 <= args.rounds <= 1024
        or not 1 <= args.cxl_latency <= 100
        or not 1 <= args.credits <= 64
        or not 1 <= args.depth <= 16
    ):
        parser.error("Invalid dual-socket MESI_Ex device setup")
    opts = hardware(args)
    run(args, opts, ROOT / ".build/numa_lru_cxl-rv64")


def run(args, opts, binary, *, extra_args=(), setup_home=None, initialize_only=False):
    exe = str(binary)
    bench = bool(getattr(args, "placement", None))
    server = getattr(opts, "server", False)
    profile = getattr(opts, "device_profile", None)
    capacity = profile.capacity_bytes if profile else SIZE
    streaming = server and args.activity == "stream"
    system = System(
        exit_on_work_items=bench,
        cpu=[RiscvO3CPU(cpu_id=i, socket_id=i // 4) for i in range(8)],
        mem_mode="timing",
        cache_line_size=64,
        mem_ranges=[
            AddrRange(0, size=SIZE),
            AddrRange(SIZE, size=SIZE),
            AddrRange(BASE, size=capacity),
        ],
    )
    system.voltage_domain = VoltageDomain(voltage=opts.sys_voltage)
    system.clk_domain = SrcClockDomain(
        clock=opts.sys_clock, voltage_domain=system.voltage_domain
    )
    system.workload = SEWorkload.init_compatible(exe)
    cmd = [exe, "8", str(args.rounds), str(MAILBOX), *extra_args]
    if bench:
        cmd = [exe, "8", str(args.benchmark_size), str(args.rounds)]
    process = Process(executable=exe, cmd=cmd)
    if bench:
        process.drivers = [
            MESIExPageDriver(
                filename="cxl0",
                vaddr=0x40000000,
                cxl_base=BASE,
                cxl_size=capacity,
                cxl_offset=profile.cxl_offset if profile else 0,
                length=4 << 20 if server else 3 * 65536,
                placement=("server-" if server else "bench-") + args.placement,
            )
        ]
    else:
        process.drivers = [
            MESIExPageDriver(
                filename="numa",
                vaddr=0x40000000,
                cxl_base=SIZE,
                cxl_size=SIZE,
                length=131072,
                placement="dual-dram",
            ),
            MESIExPageDriver(
                filename="cxl0",
                vaddr=MAILBOX,
                cxl_base=BASE,
                cxl_size=capacity,
                length=65536,
                placement="dual-cxl",
                probe_schedule=str(getattr(args, "cxl_probes", None) or ""),
            ),
        ]
    for cpu in system.cpu:
        cpu.workload = process
        cpu.createThreads()
        cpu.createInterruptController()
    system.device = MESIExDevice(
        bench_mode=("idle" if args.activity == "clean" else args.activity)
        if bench
        else "none",
        process=process,
        vaddr=MAILBOX,
        cxl_base=BASE,
        cxl_size=f"{capacity}B",
        depth=args.depth,
        timeout=profile.dma_timeout_ns if profile else 10000,
    )
    if bench and (args.activity == "shared" or streaming):
        system.device.bench_offset = args.bench_offset
        system.device.bench_lines = args.bench_lines
        if streaming:
            system.device.bench_gap = args.gap
    connect(system, opts, args.credits, setup_home=setup_home)
    Root(full_system=False, system=system)
    m5.instantiate()
    if initialize_only:
        return
    if bench:

        def marker(name):
            event = m5.simulate(20_000_000_000 - m5.curTick())
            if event.getCause() != name:
                raise RuntimeError(f"Expected {name}, got {event.getCause()}")
            return m5.curTick()

        start = marker("workbegin")
        m5.stats.dump()
        # Sample the working arrays after workers have reached the kernel.
        # Keep the detailed protocol window aligned with the device burst.
        delay = 20_000_000 if args.activity == "shared" else 0
        if delay and m5.simulate(delay).getCause() != "simulate() limit reached":
            raise RuntimeError("Unexpected exit before the application read")
        if not args.no_window_trace:
            m5.debug.flags["ProtocolTrace"].enable()
        system.device.startBench()
        event = m5.simulate(8_000_000)
        m5.debug.flags["ProtocolTrace"].disable()
        if event.getCause() != "simulate() limit reached":
            raise RuntimeError(f"Short benchmark ROI: {event.getCause()}")
        end = marker("workend")
        if streaming:
            system.device.stopBench()
        m5.stats.dump()
        print(f"ROI start={start} end={end} ticks={end - start}", flush=True)
    event = m5.simulate(20_000_000_000 if bench else 2_000_000_000)
    print(f"Exit at tick {m5.curTick()} - {event.getCause()} (code {event.getCode()})")
    if event.getCause() != "exiting with last active thread context" or event.getCode():
        raise RuntimeError("Guest failed")
    settle = 10_000_000 if server else 2_000_000
    event = m5.simulate(profile.settle_ticks if profile else settle)
    if event.getCause() != "simulate() limit reached":
        raise RuntimeError("Failed to settle")
    if streaming and not system.device.benchDrained():
        raise RuntimeError("CXL stream did not drain")
    if profile and not system.cxl_ctrl.quiescent():
        raise RuntimeError("CXL controller did not drain")
    print(f"MIXED settled at tick {m5.curTick()}")


if __name__ == "__m5_main__":
    main()
