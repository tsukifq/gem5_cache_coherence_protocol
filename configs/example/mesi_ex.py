"""Checked MESI_Ex timing traffic with local or CXL.mem backing memory."""

import argparse
import random
from pathlib import Path

import m5
from m5.objects import (
    AddrRange,
    MESIExTester,
    Root,
    SrcClockDomain,
    System,
    VoltageDomain,
)
from m5.util import addToPath
from m5.util.convert import toMemorySize

addToPath("../")
from common import Options

from ruby import Ruby


def workload(hosts, rounds, seed, use_cxl):
    """CXL mode adds one device port after all host ports. Values are byte-sized."""
    ops = []
    expected = {}

    def issue(*accesses):
        batch = len(ops)
        for port, addr, *data in accesses:
            if data:
                expected[addr] = data[0]
            kind = "W" if data else "R"
            ops.append(f"{batch} {port} {kind} {addr} {expected.get(addr, 0)}")

    dev = hosts
    x = 0x1000
    if use_cxl:
        issue((dev, x, 0x11))
        issue((0, x))
        issue((0, x, 0x22))
        issue((dev, x))  # A -> recall modified owner
        issue((0, x, 0x33))
        issue((0, x + 7, 0x44))
        issue((dev, x + 7, 0x55))  # must not lose dirty byte at offset 0
        issue((1, x))
        issue((1, x + 7))
        issue((0, x))  # downgrade to S
        issue((dev, x))  # read clean data without BI
        issue((dev, x, 0x66))  # invalidate both sharers
        issue((0, x))
        issue((1, x))
        issue((1, x, 0x77))  # shared upgrade
        issue((0, x, 0x88))  # direct owner transfer
        issue((dev, x))
        issue((dev, x + 7))
    else:
        # Walk a dirty line through L0, private L1 and the exclusive LLC.
        # With the default sizes, all of these addresses map to one set.
        issue((0, x, 0x11))
        issue((0, x))
        issue((0, x + 1024))
        issue((0, x))
        issue((0, x + 1024))
        issue((0, x + 2048, 0x22))
        issue((0, x))
        if hosts > 1:
            issue((1, x))  # dirty owner downgrade
            issue((0, x, 0x33))  # invalidate other sharer
            issue((1, x, 0x44))  # transfer between private caches
            issue((0, x))
            issue((1, x + 64))
            issue((0, x + 64))  # clean owner downgrade

    # Same-set addresses evict private data into the victim LLC, then
    # force it out to memory. Reuse clean and dirty victims.
    for i in range(12):
        issue((0, x + i * 1024, 51 + i))
    for i in [9, 8, 7, 0, 1, 2, 11, 10]:
        issue((0, x + i * 1024))
    if use_cxl:
        for i in range(12):
            issue((dev, x + i * 1024))

    # Clean evictions are silent locally and notify the SF in CXL mode.
    for i in range(12):
        issue((0, x + i * 1024))

    # A concurrent batch has at most one writer per byte. Different
    # offsets on the same line exercise crossed fills, upgrades and BI.
    rng = random.Random(seed)
    for i in range(rounds):
        base = x + 1024 * rng.randrange(8)
        accesses = []
        for port in range(hosts + int(use_cxl)):
            # Periodically access independent lines in parallel as well.
            offset = port if i % 4 != 3 else 64 * port
            access = (port, base + offset)
            if rng.randrange(2):
                access += (rng.randrange(256),)
            accesses.append(access)
        issue(*accesses)
    for addr in sorted(expected):
        issue((0, addr))
        if use_cxl:
            issue((dev, addr))
    return ops


def read_trace(path, hosts, memory_size, use_cxl, streams=False):
    """Parse ordered batches. A read payload is the expected data."""
    ops = []
    previous = -1
    active = set()
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.partition("#")[0].strip()
        if not line:
            continue
        try:
            batch, endpoint, kind, address, payload = line.split()
            batch = int(batch)
            address = int(address, 0)
            data = bytes.fromhex(payload)
            if endpoint == "dev":
                if not use_cxl:
                    raise ValueError("dev accesses require --memory-mode cxl")
                port = hosts
            elif endpoint.startswith("h") and 0 <= int(endpoint[1:]) < hosts:
                port = int(endpoint[1:])
            else:
                raise ValueError("invalid endpoint")
            if batch < 0 or batch < previous or kind not in ("R", "W"):
                raise ValueError("invalid batch or operation")
            if batch != previous:
                active.clear()
            if not streams and port in active:
                raise ValueError("port appears twice in a batch")
            if not data or address < 0 or address + len(data) > memory_size:
                raise ValueError("empty or out-of-range access")
            if address % 64 + len(data) > 64:
                raise ValueError("split the request at the cache-line boundary")
            active.add(port)
            previous = batch
            ops.append(f"{batch} {port} {kind} {address} " + " ".join(map(str, data)))
        except ValueError as exc:
            raise ValueError(f"{path}, line {number} - {exc}") from exc
    if not ops:
        raise ValueError("empty access trace")
    return ops


def main(default_mode="local"):
    parser = argparse.ArgumentParser()
    Options.addNoISAOptions(parser)
    Ruby.define_options(parser)
    # Ruby defaults to an x86 CPU even in a RISC-V-only timing tester.
    # send_evicts() looks up the ISA before the tester is connected.
    if hasattr(m5.objects, "RiscvTimingSimpleCPU"):
        parser.set_defaults(cpu_type="RiscvTimingSimpleCPU")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--rounds", type=int, default=0)
    source.add_argument(
        "--access-trace", type=Path, help="Use a checked host/device trace"
    )
    source.add_argument(
        "--stream-trace",
        type=Path,
        help="Run each port's operations independently within a trace batch",
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--randomize", action="store_true")
    parser.add_argument(
        "--settle-ticks",
        type=int,
        default=0,
        help="Continue after checked completion to observe trailing Ruby messages",
    )
    parser.set_defaults(
        memory_mode=default_mode,
        num_cpus=2,
        sys_clock="1GHz",
        ruby_clock="1GHz",
        mem_size="4MiB",
        mem_type="SimpleMemory",
        l0i_size="128B",
        l0d_size="128B",
        l0d_assoc=1,
        l0i_assoc=1,
        l1d_size="256B",
        l1d_assoc=2,
        l2_size="512B",
        l2_assoc=4,
    )
    args = parser.parse_args()
    if args.memory_mode == "mixed":
        parser.error("Use tools/run-cpu for the mixed SE workload")
    use_cxl = args.memory_mode == "cxl"
    trace = args.access_trace or args.stream_trace
    minimum = 2 if use_cxl and not trace else 1
    if args.settle_ticks < 0:
        parser.error("The settling interval must be nonnegative")
    if not minimum <= args.num_cpus <= 63 or args.rounds < 0:
        parser.error(
            f"Select {minimum}..63 host ports and a nonnegative number of rounds"
        )

    if trace:
        try:
            operations = read_trace(
                trace,
                args.num_cpus,
                toMemorySize(args.mem_size),
                use_cxl,
                streams=args.stream_trace is not None,
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    else:
        if toMemorySize(args.mem_size) < 16384:
            parser.error("the built-in workload needs at least 16 KiB")
        operations = workload(args.num_cpus, args.rounds, args.seed, use_cxl)
    tester = MESIExTester(operations=operations)
    system = System(
        cpu=tester, mem_ranges=[AddrRange(args.mem_size)], mem_mode="timing"
    )
    system.voltage_domain = VoltageDomain(voltage=args.sys_voltage)
    system.clk_domain = SrcClockDomain(
        clock=args.sys_clock, voltage_domain=system.voltage_domain
    )
    Ruby.create_system(
        args,
        False,
        system,
        dma_ports=[tester.ports[args.num_cpus]] if use_cxl else [],
        cpus=[tester] * args.num_cpus,
    )
    system.ruby.clk_domain = SrcClockDomain(
        clock=args.ruby_clock, voltage_domain=system.voltage_domain
    )
    system.ruby.randomization = args.randomize
    for i, seq in enumerate(system.ruby._cpu_ports):
        tester.ports[i] = seq.in_ports

    Root(full_system=False, system=system)
    print(f"MESI_Ex memory mode = {args.memory_mode}, host ports = {args.num_cpus}")
    m5.instantiate()
    event = m5.simulate(min(args.abs_max_tick, 100_000_000_000))
    print(f"Exit at tick {m5.curTick()} - {event.getCause()}")
    if event.getCause() != "MESI_Ex test completed":
        raise RuntimeError("MESI_Ex timing workload failed to complete")
    if args.settle_ticks:
        end = m5.curTick() + args.settle_ticks
        settled = m5.simulate(args.settle_ticks)
        if m5.curTick() != end or settled.getCause() != "simulate() limit reached":
            raise RuntimeError(f"Unexpected exit while settling: {settled.getCause()}")
        print(f"Settled at tick {m5.curTick()}")


if __name__ == "__m5_main__":
    main()
