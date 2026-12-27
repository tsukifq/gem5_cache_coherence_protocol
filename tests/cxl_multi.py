#!/usr/bin/env python3
"""Match concurrent device packets, per-line BI handshakes and O3 LR/SC."""

import argparse
import csv
import os
import re
import subprocess
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from cxl_audit import transfers
from cxl_c2c import check_forwards
from cxl_o3 import Case as O3Case
from cxl_o3 import Trace, check_config
from regression import ROOT, check_topology, controller_stats

OUT = ROOT / ".build/cxl-multi"
RESULT = ROOT / "results/cxl-multi.csv"
BASE = 1024
WIDTH = 16
LIMIT = 10000


@dataclass(frozen=True)
class Case(O3Case):
    depth: int = 8
    credits: int = 64


CASES = (
    *(Case(f"depth-{d}", 4, 16, depth=d) for d in (1, 2, 4, 8, 16)),
    Case("fast", 2, 16, latency=1),
    Case("pressure", 8, 32, depth=16),
    Case("slow", 8, 16, latency=80, depth=16),
    Case("ddr", 4, 16, memory="DDR3_1600_8x8"),
    Case("backpressure", 4, 16, depth=16, credits=3),
    Case("long", 8, 256, depth=16, credits=5),
    Case("long-full", 8, 256, depth=16),
)


def run(case, *, out=OUT, mode="cxl", extra=()):
    cmd = [
        ROOT / "tools/run-cpu",
        "--cpu-type=RiscvO3CPU",
        f"--memory-mode={mode}",
        "--shared-c2c",
        "--cxl-multi",
        "-n",
        str(case.cores),
        f"--rounds={case.rounds}",
        f"--mem-type={case.memory}",
        f"--cxl-latency={case.latency}",
        f"--cxl-dma-depth={case.depth}",
        f"--cxl-dma-credits={case.credits}",
        f"--cxl-dma-timeout={LIMIT}",
        "--abs-max-tick=1000000000",
        *extra,
    ]
    log = out / f"{case.name}.log"
    flags = "ProtocolTrace,SyscallBase,LLSC,LSQUnit"
    if mode == "mixed":
        flags += ",NoncoherentXBar"
    with log.open("w") as stream:
        result = subprocess.run(
            cmd,
            env={
                **os.environ,
                "OUTDIR": str(out / case.name),
                "DEBUG_FLAGS": flags,
            },
            stdout=stream,
            stderr=subprocess.STDOUT,
            timeout=480,
            check=False,
        )
    if result.returncode or "MULTI PASS" not in log.read_text():
        raise RuntimeError(f"{case.name} failed, see {log}\n{log.read_text()[-1000:]}")
    print("Guest passed", case.name, flush=True)


def commands(case):
    # opcode, seed, operation count, number of independent cache lines
    return {
        1: (6, 0, WIDTH, WIDTH),
        2: (7, 0x22000000, WIDTH, WIDTH),
        3: (8, 0x33000000, WIDTH * case.rounds, WIDTH),
        4: (8, 0x44000000, case.cores, case.cores),
        5: (9, 0x55000000, 32, 1),
        6: (6, 0, WIDTH, WIDTH),
        7: (5, 0, 1, 1),
    }


@dataclass
class Packet:
    seq: int
    index: int
    off: int
    read: bool
    issued: int
    returned: int = 0


def guest(case, out=OUT):
    log = (out / f"{case.name}.log").read_text()
    expected = (
        f"MULTI PASS threads={case.cores} rounds={case.rounds} "
        f"sc_fail={case.cores} errors=0"
    )
    samples = re.findall(r"MULTI core=(\d+) progress=(\d+) changes=(\d+)", log)
    if (
        expected not in log
        or "exiting with last active thread context (code 0)" not in log
        or [int(i) for i, _, _ in samples] != list(range(case.cores))
        or any(not 0 < int(changes) <= int(n) for _, n, changes in samples)
    ):
        raise AssertionError(f"Incomplete or inactive guest in {case.name}")
    va, pa = (
        int(s, 16) for s in re.search(r"CXL page VA=(\w+) PA=(\w+)", log).groups()
    )
    return log, va, pa


def expected_value(case, seq, index, lane):
    # Independently check every single word. Several legal XORs are zero.
    if seq <= 2:
        high = 0xAABB0000 + lane
    elif seq == 5:
        high = 0x55000000 + index - 1
    elif lane == 0:
        high = 0x55000000 + 30
    elif lane < case.cores:
        high = 0x44000000 + lane
    else:
        high = 0x33000000 + WIDTH * (case.rounds - 1) + lane
    return (high << 32) | (0x11000000 + lane)


def audit_port(case, log, pa, clock):
    """Replay the scheduler independently, including frozen retries."""
    packets = []
    stats = Counter()
    active = {}
    blocked = None
    current = 0
    previous = 0
    complete = True
    for kind, raw in re.findall(
        r"CXL (command|batch|issued|blocked|returned|complete) (.*)", log
    ):
        fields = {k: int(v, 0) for k, v in (word.split("=") for word in raw.split())}
        seq = fields["id"]
        if kind == "command":
            if not complete or seq != current + 1:
                raise AssertionError(f"Overlapping or lost command: {raw}")
            current, complete = seq, False
            op, seed, count, width = commands(case)[seq]
            if (fields["op"], fields["value"], fields["count"], fields["PA"]) != (
                op,
                seed,
                count,
                pa + BASE,
            ):
                raise AssertionError(f"Bad mailbox: {raw}")
            checksum = finished = cursor = 0
            ready = []
            continue
        if complete or seq != current:
            raise AssertionError(f"Response for wrong command: {raw}")
        if kind == "complete":
            want = seed + count - 1 if op == 8 else checksum
            if (
                active
                or blocked is not None
                or fields["value"] != want
                or finished != (0 if op == 5 else count)
            ):
                raise AssertionError(f"Unfinished/wrong batch: {raw}")
            complete = True
            continue
        tick = fields["tick"]
        if tick < previous:
            raise AssertionError(f"Device time went backwards: {raw}")
        previous = tick
        if kind == "batch":
            if ready or fields["lanes"] != width or op == 5:
                raise AssertionError(f"Unexpected batch: {raw}")
            ready = [tick] * width
            next_index = list(range(width))
            bypass = [0] * width
            done = [0] * width
            continue
        index = fields["index"]
        lane = index % width
        off = BASE + 64 * lane
        read = op == 6 or (op in (7, 9) and index % 2 == 1)
        if not ready or index >= count or fields["PA"] != pa + off + (0 if read else 4):
            raise AssertionError(f"Wrong transaction or physical byte: {raw}")
        if kind == "returned":
            packet = active.pop(lane)
            value = expected_value(case, seq, index, lane) if read else seed + index
            if (
                packet.index != index
                or fields["value"] != value
                or tick <= packet.issued
            ):
                raise AssertionError(f"Misdirected response: {raw}")
            if read:
                checksum ^= value
            packet.returned = tick
            stats["overtakes"] += any(p.issued < packet.issued for p in active.values())
            stats["service"] = max(stats["service"], tick - packet.issued)
            ready[lane] = tick
            done[lane] += 1
            finished += 1
            if seq == 3 and done[lane] == case.rounds and done.count(case.rounds) == 1:
                stats["min_done"] = min(done)
            continue

        # A request held by recvReqRetry cannot be replaced by a new winner.
        candidates = [(cursor + i) % width for i in range(width)]
        eligible = [i for i in candidates if i not in active and next_index[i] < count]
        if blocked is None:
            blocked = next_index[eligible[0]]
        if index != blocked or lane not in eligible or len(active) >= case.depth:
            raise AssertionError(f"Retry changed packet, alias or skipped turn: {raw}")
        if kind == "blocked":
            stats["blocked"] += 1
            continue
        blocked = None
        if (fields["ready"], fields["size"], fields["read"]) != (
            ready[lane],
            8 if read else 4,
            int(read),
        ):
            raise AssertionError(f"Wrong operation or eligibility time: {raw}")
        for other in eligible:
            if other != lane:
                bypass[other] += 1
        stats["bypass"] = max(stats["bypass"], bypass[lane])
        bypass[lane] = 0
        stats["wait"] = max(stats["wait"], tick - ready[lane])
        next_index[lane] += width
        cursor = (lane + 1) % width
        active[lane] = Packet(seq, index, off, read, tick)
        packets.append(active[lane])
        stats["window"] = max(stats["window"], len(active))
    if (
        not complete
        or current != 7
        or max(stats["wait"], stats["service"]) > LIMIT * clock
    ):
        raise AssertionError("Missing command completion or watchdog violation")
    if stats["bypass"] >= WIDTH or bool(stats["blocked"]) != (
        case.credits < case.depth
    ):
        raise AssertionError(f"Unexpected arbitration/backpressure: {stats}")
    return packets, stats


def peak(intervals):
    # Half-open intervals. Retire an old transaction before counting a
    # different transaction beginning on the very same tick.
    now = high = 0
    for _, delta in sorted(
        (at, delta) for start, end in intervals for at, delta in ((start, 1), (end, -1))
    ):
        now += delta
        high = max(high, now)
    return high


def check_sc(t, case, packets):
    group = [p for p in packets if p.seq == 4]
    if len(group) != case.cores or len(t.lrsc) != case.cores or t.sc:
        raise AssertionError("Missing LR or a post-BI SC reached Ruby")
    for p in group:
        key = (p.index, p.off)
        [(lr, sc, empty)] = t.lrsc[key]
        [monitor] = t.monitor[key]
        [(inv, edge)] = [
            (tick, state)
            for tick, state in t.invalidations[key]
            if p.issued < tick < p.returned
        ]
        event = (inv, *key)
        if (
            not empty
            or not lr <= monitor < group[0].issued
            or max(other.returned for other in group) >= sc
            or edge != "S>I"
            or event not in t.cleared
            or event not in t.locked
            or event not in t.snoops
        ):
            raise AssertionError(f"Missing BI or premature SC on {key} at {sc}")


def audit_protocol(case, t, packets, clock):
    """Correlate each port ID with Ruby by the unique active line.

    Existing per-transaction BI checks are applicable on each line because
    the sequencer cannot accept two live transactions on the same line.
    Check overlapping intervals and the ordering across lines separately.
    """
    stream = [p for p in packets if p.seq == 3]
    start = stream[0].issued
    end = max(p.returned for p in stream)
    by_line = defaultdict(list)
    active, snooping, waiting, hosts = {}, {}, {}, defaultdict(deque)
    # In batch 4 every core first reads every target. Match the private
    # replies and LastAck independently for each simultaneous recall.
    private = defaultdict(set)
    acks = Counter()
    simultaneous = []
    intervals, dmas = [], []
    cursor = complete = previous_response = 0
    counts = Counter()
    progress = Counter()
    events = Counter()
    targets = {p.off for p in packets}
    for line in t.protocol:
        f = line.split()
        off = int(f[7][:-1], 16) - t.start
        tick, cpu, machine, event, edge = int(f[0]), int(f[1]), *f[2:5]
        if machine == "DMA" and off not in targets and off not in (0, 64):
            raise AssertionError(f"Unexpected DMA outside buffers: {line}")
        if off not in targets and off not in (0, 64):
            continue
        if machine in ("DMA", "SnoopFilter", "L2Cache"):
            by_line[off].append(line)
        if machine == "Seq" and off in targets:
            key = cpu, f[5]
            if event == "Begin":
                hosts[key].append((tick, f[8]))
            elif event == "Done":
                begin, op = hosts[key].popleft()
                counts["host_max"] = max(counts["host_max"], tick - begin)
                if start <= begin < tick <= end and op == "ST":
                    progress[cpu] += 1
        if machine == "DMA":
            if event in ("ReadRequest", "WriteRequest"):
                if off in active or cpu != 0:
                    raise AssertionError(f"DMA alias or wrong port: {line}")
                packet = None
                if off in targets:
                    packet = packets[cursor]
                    cursor += 1
                    if (
                        packet.seq != complete + 1
                        or packet.off != off
                        or packet.read != (event == "ReadRequest")
                        or tick != packet.issued + clock
                    ):
                        raise AssertionError(f"Wrong payload: {line}")
                elif active or event != ("ReadRequest" if not off else "WriteRequest"):
                    raise AssertionError(f"Mailbox overlaps payload: {line}")
                elif off == 64:
                    complete += 1
                    if any(
                        p.returned >= tick or not p.returned
                        for p in packets
                        if p.seq == complete
                    ):
                        raise AssertionError(f"Early completion doorbell: {line}")
                active[off] = (tick, packet)
            elif event in ("Data", "Ack"):
                issued, packet = active.pop(off)
                # v23.1 RubyPort queues every callback at curTick(). Its
                # PacketQueue delivers at most one response per tick, FIFO
                # for a tie, even if Ruby completes several in one cycle.
                previous_response = max(tick, previous_response) + 1
                if packet is not None:
                    if packet.returned != previous_response or packet.read != (
                        event == "Data"
                    ):
                        raise AssertionError(f"Wrong response or timestamp: {line}")
                    dmas.append((issued, tick))
            continue
        if off in active and active[off][1] and active[off][1].seq == 4:
            if machine == "L1Cache" and event == "Inv":
                if off not in snooping or cpu in private[off] or edge != "SS>I":
                    raise AssertionError(f"Unexpected private invalidation: {line}")
                private[off].add(cpu)
            if machine == "L2Cache" and edge.startswith("RecallS>"):
                acks[off] += 1
                expected = "LastAck" if acks[off] == case.cores else "Ack"
                if acks[off] > len(private[off]) or event != expected:
                    raise AssertionError(f"Wrong acknowledgement for line: {line}")
            if machine == "SnoopFilter" and event == "BIRspI":
                if private[off] != set(range(case.cores)) or acks[off] != case.cores:
                    raise AssertionError(f"Early response on shared line: {line}")
                simultaneous.append((snooping[off][0], tick))
        if machine == "L2Cache" and event == "BI":
            launched, home = snooping[off]
            if home or tick < launched + clock * case.latency:
                raise AssertionError(f"Unmatched BI at Home: {line}")
            snooping[off] = launched, tick
        if machine != "SnoopFilter":
            continue
        before, after = edge.split(">")
        if event in {
            "MemRd",
            "MemRdShared",
            "MemInv",
            "MemWr",
            "MemWrShared",
            "MemClnEvct",
        }:
            if before == after:
                waiting.setdefault(off, tick)
            elif off in waiting:
                counts["host_yields"] += 1
                counts["yield_max"] = max(counts["yield_max"], tick - waiting.pop(off))
        if edge in ("A>BI_A", "S>BI_S"):
            if off in snooping or off not in active or off in waiting:
                raise AssertionError(f"Repeated BI or host bypass: {line}")
            snooping[off] = (tick, 0)
        elif event in ("Retry", "BIRspI", "BIRspData"):
            launched, home = snooping.pop(off)
            if not home or tick < home + clock * case.latency:
                raise AssertionError(f"Unmatched or early BI response: {line}")
            intervals.append((launched, tick))
            events[event] += 1
            if event == "Retry":
                waiting.setdefault(off, tick)
        elif (
            after in ("DevRdI", "DevRdS", "DevWr")
            and before != after
            and off in waiting
            and before != "BI_Ready"
        ):
            raise AssertionError(f"New device request overtook waiting host: {line}")
    if (
        cursor != len(packets)
        or complete != 7
        or active
        or snooping
        or waiting
        or any(hosts.values())
        or len(dmas) != cursor
        or len(progress) != case.cores
    ):
        raise AssertionError(
            f"Incomplete DMA or host progress: {cursor}, {complete}, {active}, {snooping}, {waiting}, {progress}"
        )
    completed = []
    responses = Counter()
    for lines in by_line.values():
        per_line, totals = transfers(lines, clock, False)
        completed.extend(per_line)
        responses.update(totals)
    if responses != events or max(b for _, _, b in completed) > 1:
        raise AssertionError("Lost BI response or repeated successful recall")
    depth = min(case.depth, case.credits)
    if len(simultaneous) != case.cores or peak(simultaneous) != min(case.cores, depth):
        raise AssertionError("Did not recall all reserved lines at the expected depth")
    if max(counts["host_max"], counts["yield_max"]) > LIMIT * clock:
        raise AssertionError("Host service exceeded progress bound")
    if peak(dmas) != depth or peak(intervals) != depth:
        raise AssertionError(
            f"Did not exercise requested concurrency: DMA={peak(dmas)}, BI={peak(intervals)}, depth={depth}"
        )
    counts.update(
        dma=len(completed),
        dma_peak=peak(dmas),
        bi_peak=peak(intervals),
        sc_peak=peak(simultaneous),
        bi=events["BIRspI"] + events["BIRspData"],
        bi_retry=events["Retry"],
        max_retry=max(r for _, r, _ in completed),
        min_host=min(progress.values()),
        stream=end - start,
        bi_max=max(end - start for start, end in intervals),
    )
    return counts


def analyze(case, *, out=OUT, mode="cxl", extra_checks=None):
    folder = out / case.name
    log, va, pa = guest(case, out)
    clock, shift = check_config(folder, case, va, mode)
    cfg = check_topology(folder, mode)
    dev = cfg["system.device"]
    sequencer = cfg["system.ruby.dma_cntrl0.dma_sequencer"]
    if (
        dev.getint("depth") != case.depth
        or dev.getint("timeout") != LIMIT
        or sequencer.getint("max_outstanding_requests") != case.credits
        or sum(cfg[s].get("type") == "DMASequencer" for s in cfg.sections()) != 1
    ):
        raise AssertionError(f"Wrong window, credits or port count in {folder}")
    packets, port = audit_port(case, log, pa, clock)
    t = Trace(folder, va, pa, shift)
    check_sc(t, case, packets)
    ruby = audit_protocol(case, t, packets, clock)
    fwd = check_forwards(t.protocol)
    stats = controller_stats(folder)
    if (
        t.clones != case.cores - 1
        or ruby["dma"] != stats["Directory.DeviceAccess"]
        or ruby["dma"] != stats["DMA.ReadRequest"] + stats["DMA.WriteRequest"]
        or stats["DMA.ReadRequest"] != stats["DMA.Data"]
        or stats["DMA.WriteRequest"] != stats["DMA.Ack"]
        or ruby["bi"] + ruby["bi_retry"] != stats["L2Cache.BI"]
        or fwd["forwards"] != stats.get("L2Cache.ForwardShared", 0)
        or stats.get("SnoopFilter.MemRdShared")
    ):
        raise AssertionError(f"Incomplete threads, DMA or BI traffic in {folder}")

    extra = {}
    if extra_checks:
        extra = extra_checks(case, folder, cfg, log, t, packets, shift, clock)

    def cycles(ticks):
        return (ticks + clock - 1) // clock

    print(
        f"{case.name} PASS, {len(packets)} payloads, BI peak {ruby['bi_peak']}, "
        f"{port['overtakes']} out-of-order completions",
        flush=True,
    )
    return {
        "case": case.name,
        "cores": case.cores,
        "rounds": case.rounds,
        "memory": case.memory,
        "link_cycles": case.latency,
        "depth": case.depth,
        "credits": case.credits,
        "payloads": len(packets),
        "dma_total": ruby["dma"],
        "port_peak": port["window"],
        "ruby_peak": ruby["dma_peak"],
        "bi_peak": ruby["bi_peak"],
        "bi_completed": ruby["bi"],
        "bi_retry": ruby["bi_retry"],
        "max_retry": ruby["max_retry"],
        "blocked": port["blocked"],
        "out_of_order": port["overtakes"],
        "c2c_bi": fwd["bi_overlap"],
        "sc_fail": case.cores,
        "sc_bi_peak": ruby["sc_peak"],
        "stream_cycles": cycles(ruby["stream"]),
        "max_bypass": port["bypass"],
        "min_done_at_first": port["min_done"],
        "min_core_stores": ruby["min_host"],
        "host_yields": ruby["host_yields"],
        "max_ready_cycles": cycles(port["wait"]),
        "max_dma_cycles": cycles(port["service"]),
        "max_bi_cycles": cycles(ruby["bi_max"]),
        "max_host_cycles": cycles(ruby["host_max"]),
        "max_yield_cycles": cycles(ruby["yield_max"]),
        **extra,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if not args.analyze_only:
        OUT.mkdir(parents=True, exist_ok=True)
        subprocess.run([ROOT / "tools/build-workload", "cxl_multi"], check=True)
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(run, CASES))
    rows = [analyze(c) for c in CASES]
    for key in ("out_of_order", "bi_retry", "blocked", "c2c_bi", "host_yields"):
        if not any(row[key] for row in rows):
            raise AssertionError(f"Missing coverage: {key}")
    with RESULT.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"PASS {len(rows)} cases, wrote {RESULT}")


if __name__ == "__main__":
    main()
