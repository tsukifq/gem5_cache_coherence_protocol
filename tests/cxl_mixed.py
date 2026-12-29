#!/usr/bin/env python3
"""Verify O3 mixed DRAM/CXL page placement, routing, coherence and BI scope."""

import argparse
import csv
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from cxl_multi import BASE, ROOT, Case, Trace, analyze, run

OUT = ROOT / ".build/mixed"
RESULT = ROOT / "results/cxl-mixed.csv"
PAGE, PAGES = 4096, 16
MIB = 1 << 20


@dataclass(frozen=True)
class Mixed(Case):
    memory: str = "DDR3_1600_8x8"
    local: int = 64
    cxl: int = 64


CASES = (
    Mixed("serial", 2, 8, depth=1),
    Mixed("four", 4, 16),
    Mixed("eight", 8, 32, depth=16),
    Mixed("asymmetric", 4, 16, local=48, cxl=32),
    Mixed("fast", 4, 16, latency=1, local=32),
    Mixed("slow", 8, 16, latency=80, depth=16, cxl=32),
    Mixed("throttle", 4, 32, depth=16, credits=3, local=32, cxl=32),
    Mixed("long", 8, 128, depth=16, credits=5, local=32),
)


def simulate(case):
    run(
        case,
        out=OUT,
        mode="mixed",
        extra=(
            f"--mem-size={case.local}MiB",
            f"--cxl-mem-size={case.cxl}MiB",
        ),
    )


def placement(case, cfg, log, mailbox):
    split, end = case.local * MIB, (case.local + case.cxl) * MIB
    ranges = [f"0:{split}", f"{split}:{end}"]
    home = cfg["system.ruby.home"]
    backend = cfg["system.ruby.backend"]
    sf = cfg["system.ruby.sf"]
    dev = cfg["system.device"]
    driver = cfg[cfg[dev["process"]]["drivers"]]
    if (
        cfg["system"]["mem_ranges"].split() != ranges
        or cfg[home["directory"]]["addr_ranges"].split() != ranges
        or backend["addr_ranges"].split() != ranges
        or cfg[sf["directory"]]["addr_ranges"] != ranges[1]
        or any(
            c.getint("cxl_base") != split or c.getint("cxl_end") != end
            for c in (home, backend)
        )
        or any(
            c.getint("cxl_base") != split or c.getint("cxl_size") != end - split
            for c in (dev, driver)
        )
        or driver["type"] != "MESIExPageDriver"
        or driver["filename"] != "cxl0"
        or driver.getint("length") != PAGE * PAGES
        or driver.getint("vaddr") != dev.getint("vaddr")
        or backend["memory_out_port"] != "system.ruby.crossbars.cpu_side_ports[0]"
    ):
        raise AssertionError("Inconsistent physical ranges, SF scope or SE mapping")
    for port, region in enumerate(ranges):
        ctrl = cfg[f"system.mem_ctrls{port}"]
        dram = cfg[ctrl["dram"]]
        if (
            ctrl["port"] != f"system.ruby.crossbars.mem_side_ports[{port}]"
            or dram["range"] != region
            or dram["type"] != "DRAMInterface"
            or dram.getint("tCK") != 1250
        ):
            raise AssertionError(f"Wrong backing DRAM on memory port {port}")
    if (
        f"MIXED local_sc={case.cores} pages={PAGES} errors=0" not in log
        or "MIXED settled at tick " not in log
    ):
        raise AssertionError("Missing local SC, readback or settling phase")
    pages = defaultdict(list)
    frames = set()
    for name, va, pa in re.findall(r"MIXED (local|cxl) VA=(\w+) PA=(\w+)", log):
        va, pa = int(va, 0), int(pa, 0)
        if (
            va % PAGE
            or pa % PAGE
            or pa in frames
            or pa >= end
            or (name == "cxl") != (pa >= split)
        ):
            raise AssertionError(f"Aliased or misplaced {name} frame {pa:#x}")
        frames.add(pa)
        pages[name].append((va, pa))
    local, cxl = pages["local"], pages["cxl"]
    if (
        len(frames) != 2 * PAGES
        or len(local) != PAGES
        or mailbox != split
        or cxl
        != [(driver.getint("vaddr") + i * PAGE, split + i * PAGE) for i in range(PAGES)]
        or any(va != local[0][0] + i * PAGE for i, (va, _) in enumerate(local))
        or {va for va, _ in local} & {va for va, _ in cxl}
    ):
        raise AssertionError("Incomplete or overlapping guest maps")
    return local[0], {pa + 3072 for pa in frames}


def reservations(case, local, cxl, packets):
    """Match a *real* BI of a dirty CXL line to every live local reservation."""
    writes = {p.index: p for p in packets if p.seq == 2 and not p.read}
    if len(local.lrsc) != case.cores or len(local.sc) != case.cores:
        raise AssertionError("Missing DRAM reservation or SC")
    for core in range(case.cores):
        p = writes[2 * core]
        key = core, BASE + 128 * core
        [(lr, sc, empty)] = local.lrsc[key]
        [monitor] = local.monitor[key]
        done, result = local.sc[(sc, *key)]
        # The dirty twin was initialized by the thread owning this lane.
        [(inv, edge)] = [
            (t, e)
            for t, e in cxl.invalidations[p.index % case.cores, p.off]
            if p.issued < t < p.returned
        ]
        if (
            empty
            or p.off != key[1]
            or edge != "M>I"
            or not lr <= monitor < p.issued < inv < p.returned < sc < done
            or result != "Done"
            or (done, *key) not in local.accepted
            or any(
                (cpu, off) == key and lr <= tick <= done
                for tick, cpu, off in local.cleared | local.snoops | local.locked
            )
        ):
            raise AssertionError(f"Local reservation affected by BI on twin {key}")


def stable(state, split, cores):
    # Check all lines including the program, stacks, page data and mailbox.
    permission = {"I": "I", "O": "A", "V": "A", "S": "S", "VS": "S"}
    for addr, line in state.items():
        home = line.get(("L2Cache", 0), "I")
        sf = line.get(("SnoopFilter", 0), "I")
        if (
            home not in permission
            or line.get(("DMA", 0), "READY") != "READY"
            or sf != (permission[home] if addr >= split else "I")
        ):
            raise AssertionError(
                f"Unsettled or inconsistent Home/SF/DMA at {addr:#x}: {line}"
            )
        owners = sharers = 0
        for core in range(cores):
            l0 = line.get(("L0Cache", core), "I")
            l1 = line.get(("L1Cache", core), "I")
            if l1 in ("S", "SS"):
                sharers += 1
                # A clean S replacement at L0 is silent. L1 S permits
                # either case, while SS explicitly excludes an L0 copy.
                ok = l0 == "I" or (l1 == "S" and l0 == "S")
            elif l1 in ("M", "E", "MM", "EE"):
                owners += 1
                ok = l0 in ("M", "E") if len(l1) == 1 else l0 == "I"
            else:
                ok = l0 == l1 == "I"
            if not ok:
                raise AssertionError(
                    f"Inconsistent private caches at {addr:#x}: {line}"
                )
        if owners != int(home == "O") or bool(sharers) != (home == "S"):
            raise AssertionError(
                f"Lost inclusion or LLC exclusivity at {addr:#x}: {line}"
            )


def check_link(protocol, split, latency):
    """Match every host operation crossing the link, including clean releases."""
    requests = {
        "Fill": ("MemRd",),
        "SharedFill": ("MemRdShared",),
        "Promote": ("MemInv",),
        "Acquire": ("MemInv",),
        "Retire": ("MemWr", "MemClnEvct"),
    }
    launches, replies = {}, {}
    for line in protocol:
        f = line.split()
        addr = int(f[7][:-1], 16)
        if addr < split or f[2] not in ("L2Cache", "SnoopFilter"):
            continue
        tick, event = int(f[0]), f[3]
        before, after = f[4].split(">")
        if before == after:
            continue
        if f[2] == "L2Cache":
            kinds = requests.get(after)
            if event == "OwnerData" and before in ("Downgrade", "ShareData"):
                kinds = ("MemWrShared",)
            if kinds:
                if addr in launches or addr in replies:
                    raise AssertionError(f"Repeated host link request: {line}")
                launches[addr] = tick, kinds
            if event in ("Data", "Cmp"):
                at, expected = replies.pop(addr)
                if tick < at + latency or event != expected:
                    raise AssertionError(f"Early or mismatched CXL return: {line}")
        elif event.startswith("Mem") and event not in ("MemoryData", "MemoryAck"):
            at, kinds = launches.pop(addr)
            if tick < at + latency or event not in kinds:
                raise AssertionError(f"Early or mismatched CXL request: {line}")
            if event in ("MemClnEvct", "MemInv"):
                replies[addr] = tick, "Cmp"
        elif before in ("RdA", "RdS", "WrI", "WrS"):
            replies[addr] = tick, "Data" if event == "MemoryData" else "Cmp"
    if launches or replies:
        raise AssertionError(f"Unfinished host link: {launches}, {replies}")


def routing(lines, case, local, victims, packets, clock):
    """Independently replay the two MemoryMsg paths and actual IOXBar ports."""
    split = case.local * MIB
    end = split + case.cxl * MIB
    stream = [p for p in packets if p.seq == 3]
    begin, finish = stream[0].issued, max(p.returned for p in stream)
    state = defaultdict(dict)
    active, req, resp, returned = {}, {}, {}, {}
    evict, retiring = None, {}
    counters = Counter()
    outstanding = {}
    progress = Counter()
    reads = {"RdA", "RdS", "DevRdI", "DevRdS"}
    writes = {"WrI", "WrS", "BI_WB", "DevWr"}
    for line in lines:
        if " system.ruby.crossbars: recvTiming" in line:
            if line.rstrip().endswith(" BUSY"):
                continue  # the crossbar will retry this packet
            ts, _, kind, _, port, op, raw = line.split()
            tick, byte = int(ts[:-1]), int(raw, 16)
            addr = byte & ~63
            cxl = addr >= split
            if kind == "recvTimingReq:":
                if (
                    addr not in req
                    or tick <= req[addr]
                    or addr in resp
                    or op != active[addr][1] + "Req"
                ):
                    raise AssertionError(f"Unmatched memory port request: {line}")
                resp[addr] = tick, byte
            else:
                if (
                    kind != "recvTimingResp:"
                    or addr not in resp
                    or tick <= resp[addr][0]
                    or byte != resp[addr][1]
                    or addr in returned
                    or port != f"system.ruby.crossbars.mem_side_port[{int(cxl)}]"
                    or op != active[addr][1] + "Resp"
                ):
                    raise AssertionError(
                        f"Wrong memory response, address or port: {line}"
                    )
                returned[addr] = tick
                counters[
                    ("cxl_" if cxl else "local_") + active[addr][1].lower() + "s"
                ] += 1
            continue
        if ", line 0x" not in line:
            continue
        f = line.split()
        tick, core, addr = int(f[0]), int(f[1]), int(f[7][:-1], 16)
        machine, event, edge = f[2:5]
        before, after = edge.split(">")
        cxl = addr >= split
        if not 0 <= addr < end or addr % 64:
            raise AssertionError(f"Bad line: {line}")
        if not cxl and (
            machine in ("SnoopFilter", "DMA")
            or event in ("DeviceAccess", "BI")
            or "Recall" in edge
            or "BI" in edge
        ):
            raise AssertionError(f"Device path reached local memory: {line}")
        if machine == "Seq":
            byte = int(f[5][1:-1], 16)
            if byte == local + BASE + 64 * (core // 2) + 16 + 4 * core:
                if event == "Begin" and f[8] == "ST":
                    outstanding[core] = tick
                elif (
                    event == "Done"
                    and core in outstanding
                    and begin <= outstanding.pop(core) < tick <= finish
                ):
                    progress[core] += 1
            continue
        if machine == "Directory":
            if event == "DeviceAccess":
                continue
            path = "Memory" if cxl else "Local"
            if event == path + "Request":
                if addr not in active or tick < active[addr][0] + clock or addr in req:
                    raise AssertionError(
                        f"Missing or duplicate backend request: {line}"
                    )
                req[addr] = tick
            elif event == path + "Response":
                if addr not in returned or tick <= returned.pop(addr):
                    raise AssertionError(f"Early or unmatched backend response: {line}")
                del req[addr], resp[addr]
                active[addr] = tick, active[addr][1], True
            else:
                raise AssertionError(f"Wrong directory route: {line}")
            continue
        key = machine, core
        if state[addr].get(key, "READY" if machine == "DMA" else "I") != before:
            raise AssertionError(f"Broken state transition: {line}")
        state[addr][key] = after
        operation = completion = None
        if machine == "L2Cache":
            if event == "ForwardShared":
                counters["cxl_c2c" if cxl else "local_c2c"] += 1
            if evict:
                old, at = evict
                if event != "PutLast" or tick != at:
                    raise AssertionError(
                        f"Missing replacement after eviction at {old:#x}: {line}"
                    )
                if old in victims and addr in victims and (old >= split) != cxl:
                    retiring[old] = "local" if cxl else "cxl"
                evict = None
            if event == "Evict" and after == "Retire":
                evict = addr, tick
            if not cxl:
                if after in ("Fill", "SharedFill") and before != after:
                    operation = "Read"
                elif (event == "Evict" and after == "Retire") or (
                    event == "OwnerData" and before in ("Downgrade", "ShareData")
                ):
                    operation = "Write"
                elif event in ("Data", "Cmp"):
                    completion = "Read" if event == "Data" else "Write"
        elif machine == "SnoopFilter":
            if before != after and after in reads | writes:
                operation = "Read" if after in reads else "Write"
            if event in ("MemoryData", "MemoryAck"):
                completion = "Read" if event == "MemoryData" else "Write"
        if operation:
            if addr in active:
                raise AssertionError(f"Overlapping memory operations: {line}")
            active[addr] = tick, operation, False
        if completion:
            ts, op, received = active.pop(addr)
            if not received or completion != op or tick < ts + clock:
                raise AssertionError(f"Missing completion: {line}")
            if addr in retiring and op == "Write":
                counters["dirty_" + retiring[addr] + "_victims"] += 1
        if machine == "L2Cache" and edge == "Retire>I":
            retiring.pop(addr, None)
    if active or req or resp or returned or evict or retiring or outstanding:
        raise AssertionError(
            f"Outstanding memory operations at exit: {active}, {retiring}"
        )
    stable(state, split, case.cores)
    for region in ("local", "cxl"):
        if not (
            counters[region + "_reads"]
            and counters[region + "_writes"]
            and counters["dirty_" + region + "_victims"]
        ):
            raise AssertionError(
                f"No reads/writes or cross-region dirty victim for {region}"
            )
    if set(progress) != set(range(case.cores)):
        raise AssertionError(f"Missing concurrent DRAM stores: {progress}")
    return {
        key: counters[key]
        for key in (
            "local_reads",
            "local_writes",
            "cxl_reads",
            "cxl_writes",
            "local_c2c",
            "cxl_c2c",
            "dirty_local_victims",
            "dirty_cxl_victims",
        )
    } | {"min_local_stores": min(progress.values())}


def check_mixed(case, folder, cfg, log, t, packets, shift, clock):
    (va, pa), victims = placement(case, cfg, log, t.start)
    local = Trace(folder, va, pa, shift)
    reservations(case, local, t, packets)
    check_link(t.protocol, t.start, clock * case.latency)
    with (folder / "cpu.trace").open() as lines:
        routes = routing(lines, case, pa, victims, packets, clock)
    return dict(
        local_mib=case.local,
        cxl_mib=case.cxl,
        local_sc=case.cores,
        guest_cycles=int(re.search(r"Exit at tick (\d+)", log)[1]) // clock,
        **routes,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if not args.analyze_only:
        OUT.mkdir(parents=True, exist_ok=True)
        subprocess.run([ROOT / "tools/build-workload", "cxl_mixed"], check=True)
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(simulate, CASES))
    rows = [
        analyze(case, out=OUT, mode="mixed", extra_checks=check_mixed) for case in CASES
    ]
    for key in ("out_of_order", "blocked", "local_c2c", "cxl_c2c", "host_yields"):
        if not any(row[key] for row in rows):
            raise AssertionError(f"Missing coverage: {key}")
    with RESULT.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"PASS {len(rows)} mixed cases, wrote {RESULT}")


if __name__ == "__main__":
    main()
