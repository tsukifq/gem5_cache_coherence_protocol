#!/usr/bin/env python3
"""Check real RISC-V guest threads, core activity and MESI_Ex local traffic."""

import argparse
import os
import subprocess
from collections import Counter, defaultdict

from regression import OUT, ROOT, check_topology, controller_stats, require

CPU_TYPES = {
    "RiscvTimingSimpleCPU": "BaseTimingSimpleCPU",
    "RiscvO3CPU": "BaseO3CPU",
}


def check_o3(config, counts, cores, outstanding):
    # The Sequencer samples its own queue at non-aliased request insertions.
    # This includes instruction and data requests, not just cache misses.
    if outstanding <= 1 or not counts.get("system.ruby.m_outstandReqHistSeqr::samples"):
        raise AssertionError("No overlapping requests observed at the Ruby sequencers")
    multi = []
    for i in range(cores):
        name = f"system.cpu{i}"
        cpu = config[name]
        if not cpu.getboolean("LSQCheckLoads") or not counts.get(
            f"{name}.iew.dispatchedInsts", 0
        ):
            raise AssertionError(
                f"{name} must dispatch instructions with LSQ checks on"
            )
        cycles = sum(
            counts.get(f"{name}.commit.numCommittedDist::{width}", 0)
            for width in range(2, cpu.getint("commitWidth") + 1)
        )
        if not cycles:
            raise AssertionError(f"{name} never committed multiple ops in a cycle")
        multi.append(cycles)
    return (
        f"\n  O3 multi-commit cycles per core {multi}, "
        f"sampled outstanding requests per sequencer {outstanding:.3f}"
    )


def check_trace(path, rejections):
    # Guest pages can land at different physical addresses. Find the line
    # exercised by check_eviction() by its transitions, not its address.
    history = defaultdict(list)
    failed = Counter()
    lost = Counter()
    with path.open() as stream:
        for line in stream:
            fields = line.split()
            if len(fields) < 8 or fields[6] != "line":
                continue
            tick, core, machine, event, transition = fields[:5]
            address = fields[7].rstrip("]")
            if machine == "L2Cache":
                history[address].append(transition)
            elif machine == "Directory" and event == "MemoryRequest":
                history[address].append("memory")
            elif machine == "Seq" and event == "SC_Failed":
                failed[tick, core, address] += 1
            elif machine == "L0Cache" and event == "LostUpgrade":
                lost[tick, core, address] += 1
    # Early SC failures have no upgrade. Every rejected upgrade must
    # report failure to the correct sequencer in the very same cycle.
    if len(lost) != rejections or any(
        count != 1 or failed[key] != 1 for key, count in lost.items()
    ):
        raise AssertionError(f"Missing or duplicate SC failure in {path}")
    expected = (
        "O>V V>Grant Grant>O O>V V>Retire memory Retire>I "
        "I>Fill memory Fill>Grant Grant>O"
    )
    for address, events in history.items():
        if expected in " ".join(events):
            return (
                f"\n  exclusive hit, writeback and refill on {address}, "
                f"{rejections} rejected upgrades matched to SC failures"
            )
    raise AssertionError(f"No exclusive hit followed by writeback and refill in {path}")


def run(cores, rounds, memory, *, cpu_type="RiscvTimingSimpleCPU", trace=False):
    prefix = "cpu-o3" if cpu_type == "RiscvO3CPU" else "cpu"
    name = f"{prefix}-{cores}-{memory}"
    output = OUT / name
    output.mkdir(parents=True, exist_ok=True)
    log = output / "run.log"
    cmd = [
        ROOT / "tools/run-cpu",
        "--cpu-type",
        cpu_type,
        "-n",
        str(cores),
        "--rounds",
        str(rounds),
        "--mem-type",
        memory,
    ]
    flags = "SyscallBase,ProtocolTrace" if trace else "SyscallBase"
    with log.open("w") as stream:
        result = subprocess.run(
            cmd,
            env={**os.environ, "OUTDIR": str(output), "DEBUG_FLAGS": flags},
            stdout=stream,
            stderr=subprocess.STDOUT,
            timeout=180,
            check=False,
        )
    text = log.read_text()
    total = cores * rounds
    expected = (
        f"PTHREAD PASS threads={cores} rounds={rounds} "
        f"tickets={total} cas={total} transfers={total} errors=0"
    )
    if result.returncode or expected not in text:
        raise RuntimeError(f"{name} failed, see {log}\n{text[-2000:]}")

    config = check_topology(output, "local")
    directory = config[config["system.ruby.home"]["directory"]]
    if (
        directory["type"] != "RubyDirectoryMemory"
        or directory["addr_ranges"] != config["system"]["mem_ranges"]
    ):
        raise AssertionError("Home directory must cover the full memory range")
    with (output / "cpu.trace").open() as calls:
        if sum("Calling clone(" in line for line in calls) != cores - 1:
            raise AssertionError(
                f"Unexpected thread creation in {output / 'cpu.trace'}"
            )
    counts = {}
    outstanding = 0.0
    for line in (output / "stats.txt").read_text().splitlines():
        fields = line.split()
        if fields and fields[0] == "system.ruby.m_outstandReqHistSeqr::mean":
            outstanding = float(fields[1])
        if len(fields) >= 2 and fields[1].isdigit():
            counts[fields[0]] = int(fields[1])
    insts = []
    hits = {
        "L0I": 0,
        "L0D": 0,
        "L1": 0,
        "L2": counts["system.ruby.home.L2cache.m_demand_hits"],
    }
    for i in range(cores):
        cpu = config[f"system.cpu{i}"]
        if (
            cpu["type"] != CPU_TYPES[cpu_type]
            or config[cpu["isa"]]["type"] != "RiscvISA"
            or cpu.getint("numThreads") != 1
            or cpu["workload"] != config["system.cpu0"]["workload"]
        ):
            raise AssertionError(f"Core {i} must run the shared timing workload")
        l0 = config[f"system.ruby.l0_cntrl{i}"]
        if not l0.getboolean("send_evictions"):
            raise AssertionError(f"Core {i} cannot cancel invalidated LR reservations")
        seq = l0["sequencer"]
        for port in ("icache_port", "dcache_port"):
            if not cpu[port].startswith(seq + ".in_ports"):
                raise AssertionError(f"Core {i} {port} bypasses Ruby")
        committed = counts.get(f"system.cpu{i}.commitStats0.numInsts", 0)
        if not committed:
            raise AssertionError(f"No committed instructions on core {i}")
        insts.append(committed)
        hits["L0I"] += counts[f"system.ruby.l0_cntrl{i}.Icache.m_demand_hits"]
        hits["L0D"] += counts[f"{seq}.dcache.m_demand_hits"]
        hits["L1"] += counts[f"system.ruby.l1_cntrl{i}.cache.m_demand_hits"]
    if not all(hits.values()):
        raise AssertionError(f"Not all cache levels exercised: {hits}")

    events = controller_stats(output)
    require(
        events,
        "L2Cache.O.PutLast",
        "L2Cache.V.GetS",
        "L2Cache.V.Evict",
        "L2Cache.Retire.Cmp",
        "L2Cache.O.GetS",
        "L2Cache.S.GetX",
        "L2Cache.Upgrade.LocalLastUpgrade",
        "Directory.Ready.MemoryResponse",
    )
    if events.get("L2Cache.BI", 0) or events.get("Directory.DeviceAccess", 0):
        raise AssertionError("Local CPU run used the device path")
    # In local mode each S -> Upgrade ends with a final response. A writer
    # already holding the line needs only permission (LocalLastUpgrade).
    # A new writer needs a fill after the last invalidation (LastAck).
    final = events["L2Cache.Upgrade.LocalLastUpgrade"] + events.get(
        "L2Cache.Upgrade.LastAck", 0
    )
    invalidations = events["L1Cache.Inv::total"]
    if final != events["L2Cache.S.GetX"] or invalidations != final + events.get(
        "L2Cache.Upgrade.Ack", 0
    ):
        raise AssertionError("Invalidations and home acknowledgements do not balance")
    if events["L2Cache.V.Evict"] != events["L2Cache.Retire.Cmp"]:
        raise AssertionError("Dirty victim writebacks did not all complete")
    # A losing SC must fail once at L0, whether the rejection came from
    # the home or an invalidation had already reached the private L1.
    rejected = events.get("L2Cache.LostUpgrade", 0)
    local = events.get("L1Cache.I.LostUpgrade::total", 0)
    if cores >= 4:
        require(events, "L2Cache.LostUpgrade", "L2Cache.Upgrade.Ack")
    if (
        events.get("L1Cache.IM.LostUpgrade::total", 0) != rejected
        or events.get("L0Cache.IM.LostUpgrade::total", 0) != rejected + local
    ):
        raise AssertionError("Lost or duplicated conditional-store failure")
    detail = check_trace(output / "cpu.trace", rejected + local) if trace else ""
    if cpu_type == "RiscvO3CPU":
        detail += check_o3(config, counts, cores, outstanding)
    print(
        f"{name} {cpu_type} {expected}\n  committed instructions {insts}, hits {hits}\n  "
        f"victim reads {events['L2Cache.V.GetS']}, "
        f"dirty evictions {events['L2Cache.V.Evict']}, "
        f"acknowledged invalidations {invalidations}, "
        f"completed upgrades {events['L2Cache.Upgrade.LocalLastUpgrade']}, "
        f"rejected SC upgrades {rejected} at home + {local} at L1{detail}",
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cpu-type", choices=CPU_TYPES, help="default: run both models"
    )
    args = parser.parse_args()
    for model in [args.cpu_type] if args.cpu_type else CPU_TYPES:
        run(2, 64, "SimpleMemory", cpu_type=model)
        run(4, 64, "DDR3_1600_8x8", cpu_type=model, trace=True)
        run(8, 64, "DDR3_1600_8x8", cpu_type=model)
