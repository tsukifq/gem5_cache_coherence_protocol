#!/usr/bin/env python3
"""Audit CXL device writes against real O3 LR/SC and speculative loads."""

import argparse
import csv
import os
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from benchmarks import counters
from cpu_regression import check_o3
from cxl_audit import transfers
from cxl_c2c import check_forwards
from regression import ROOT, check_topology, controller_stats

OUT = ROOT / ".build/cxl-o3/suite"
RESULT = ROOT / "results/cxl-o3.csv"
CMD, DONE, DOUBLE, WORD, SHARED, STREAM, OTHER, LANES, RACE = range(0, 576, 64)
RACES = 16


@dataclass(frozen=True)
class Case:
    name: str
    cores: int
    rounds: int
    latency: int = 20
    gap: int = 1
    memory: str = "SimpleMemory"


CASES = (
    Case("diag", 2, 2),
    Case("fast", 2, 4, 1),
    Case("edge", 2, 2, 17),
    Case("four", 4, 8),
    Case("eight", 8, 8),
    Case("slow", 4, 4, 80),
    Case("ddr", 4, 4, memory="DDR3_1600_8x8"),
    Case("paced", 8, 4, gap=160),
)


def run(case):
    flags = "ProtocolTrace,SyscallBase,LLSC,LSQUnit,IEW"
    with (OUT / f"{case.name}.log").open("w") as log:
        subprocess.run(
            [
                ROOT / "tools/run-cpu",
                "--memory-mode",
                "cxl",
                "--shared-c2c",
                "--cxl-device",
                "--cpu-type",
                "RiscvO3CPU",
                "-n",
                str(case.cores),
                "--rounds",
                str(case.rounds),
                "--mem-type",
                case.memory,
                f"--cxl-latency={case.latency}",
                f"--cxl-burst-gap={case.gap}",
                "--abs-max-tick=2000000000",
            ],
            env={**os.environ, "OUTDIR": str(OUT / case.name), "DEBUG_FLAGS": flags},
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=480,
            check=True,
        )


def check_guest(case):
    log = (OUT / f"{case.name}.log").read_text()
    n, rounds = case.cores, case.rounds
    burst = 16 + 4 * rounds
    expected = (
        f"CXL PASS threads={n} rounds={rounds} control_ok=2 conflict_fail=2 "
        f"shared_sc={n * rounds} burst={burst} errors=0"
    )
    if (
        expected not in log
        or "exiting with last active thread context (code 0)" not in log
    ):
        raise AssertionError(f"{case.name} did not pass\n{log[-1200:]}")
    samples = re.findall(r"CXL core=(\d+) pairs=(\d+) changes=(\d+)", log)
    if [int(i) for i, _, _ in samples] != list(range(n)) or any(
        not 0 < int(changes) <= int(pairs) for _, pairs, changes in samples
    ):
        raise AssertionError("Missing thread or no concurrent reads")
    va, pa = (
        int(x, 16) for x in re.search(r"CXL page VA=(\w+) PA=(\w+)", log).groups()
    )
    mask = int(re.search(r"CXL race success_mask=(\w+)", log)[1], 16)
    if mask >= 1 << RACES or pa % 4096:
        raise AssertionError("Invalid SC mask or unaligned page")

    # Independently reconstruct every command, including partial-write offsets.
    device = 0x778899AA
    commands = [
        (2, OTHER, device, 1),
        (1, DOUBLE, 0, 1),
        (2, DOUBLE, device, 1),
        (3, OTHER, device, 1),
        (1, WORD, 0, 1),
        (3, WORD + 4, device, 1),
    ]
    for r in range(rounds):
        commands.extend([(2, SHARED, 101 + r, 1), (3, LANES + 4, 0x12340000 + r, 1)])
    commands.extend((3, RACE + 4, 0x3000 + r, 1) for r in range(RACES))
    commands.extend([(4, STREAM, 1, burst), (1, STREAM, 0, 1), (5, OTHER, 0, 1)])
    reads = {2: 0x33445566, 5: 0x3344556655AACCEE, len(commands) - 1: burst}
    messages, requests = [], []
    for seq, (op, off, value, count) in enumerate(commands, 1):
        messages.append(
            f"CXL command id={seq} op={op} PA={pa + off:#x} value={value} count={count}"
        )
        messages.append(
            f"CXL complete id={seq} value={reads.get(seq, value + count - 1)}"
        )
        if op != 5:
            requests.extend(
                [("ReadRequest" if op == 1 else "WriteRequest", off & ~63)] * count
            )
        requests.append(("WriteRequest", DONE))
    if re.findall(r"CXL (?:command|complete) .*", log) != messages:
        raise AssertionError("Device command, partial address or returned bytes differ")
    return va, pa, mask, sum(int(p) for _, p, _ in samples), requests


class Trace:
    """Match protocol events at line granularity, ISA LRs at byte granularity."""

    def __init__(self, folder, va, pa, shift):
        self.protocol = []
        self.requests = []
        self.clones = 0
        self.lrsc = defaultdict(list)
        self.monitor = defaultdict(list)
        self.cleared = set()
        self.accepted = set()
        self.snoops = set()
        self.locked = set()
        self.invalidations = defaultdict(list)
        self.writes = defaultdict(list)
        self.sc = {}
        self.hits = {}
        self.faults = {}
        self.loads = {}
        self.squash = {}
        self.violations = set()
        self.lost = set()
        self.failed_local = set()
        self.start = pa
        self.stream = (va + STREAM) >> shift
        self.pair = {}
        self.recall = set()
        self.request_tick = {}
        self.inflight = {}
        with (folder / "cpu.trace").open() as stream:
            for line in stream:
                if ", line 0x" in line:
                    self.protocol.append(line)
                    self.ruby(line)
                elif "LLSC Monitor -" in line:
                    reason, fields = line.split("LLSC Monitor - ")[1].split(" - addr=")
                    addr, core = fields.split(" - cpu=")
                    tick = int(line.split(":")[0])
                    off = int(addr, 16) - pa
                    key = (tick, int(core), off)
                    if reason == "inserting load linked":
                        self.monitor[int(core), off].append(tick)
                    elif reason == "clearing due to store":
                        self.cleared.add(key)
                    elif reason == "clearing due to store conditional":
                        self.accepted.add(key)
                elif "syscall Calling clone(" in line:
                    self.clones += 1
                elif (
                    ".isa: " in line
                    or "snoop for address" in line
                    or "HitExternal Snoop" in line
                    or "Detected fault with inst" in line
                ):
                    self.cpu(line)
                elif (
                    "Executing load PC" in line
                    or "Memory violation, squashing" in line
                    or "LDSTQ detected a violation" in line
                ):
                    self.iew(line)
        if self.pair or self.recall or self.inflight or self.request_tick:
            raise AssertionError("Incomplete reservation, recall or store conditional")

    def ruby(self, line):
        f = line.split()
        off = int(f[7].rstrip("]"), 16) - self.start
        if not 0 <= off < 4096:
            return
        tick, core, machine, event, edge = int(f[0]), int(f[1]), *f[2:5]
        if machine == "DMA":
            if event in ("WriteRequest", "ReadRequest"):
                if (event, off) != ("ReadRequest", CMD):
                    self.requests.append((event, off))
                if off in self.request_tick:
                    raise AssertionError(f"Two concurrent DMA requests on line {off}")
                self.request_tick[off] = tick
            elif event in ("Ack", "Data"):
                start = self.request_tick.pop(off)
                if event == "Ack":
                    self.writes[off].append((start, tick))
        # Normal downgrades and CPU writers also produce InvElse. Only
        # attribute invalidations to a device during an actual Home recall.
        elif machine == "L2Cache":
            before, after = edge.split(">")
            if after in ("RecallS", "RecallO") and before != after:
                self.recall.add(off)
            if before in ("RecallS", "RecallO") and before != after:
                self.recall.remove(off)
        elif machine == "L0Cache" and event == "InvElse" and off in self.recall:
            self.invalidations[core, off].append((tick, edge))
        elif machine == "L0Cache" and event == "LostUpgrade":
            self.lost.add((tick, core, off))
        elif machine == "L0Cache" and event == "Failed_SC":
            self.failed_local.add((tick, core, off))
        elif machine == "Seq":
            key = (core, off)
            if event == "Begin" and f[-1] == "Store_Conditional":
                if key in self.inflight:
                    raise AssertionError("Duplicate SC")
                self.inflight[key] = tick
            elif event in ("Done", "SC_Failed") and key in self.inflight:
                self.sc[self.inflight.pop(key), core, off] = (tick, event)

    def cpu(self, line):
        tick, name, msg = line.split(": ", 2)
        core = int(name.split(".")[1].removeprefix("cpu"))
        tick = int(tick)
        if "Reserved address " in msg:
            if core in self.pair:
                raise AssertionError("Unexpected LR between tested LR and SC")
            off = int(msg.split()[-1].rstrip("."), 16) - self.start
            if 0 <= off < 4096:
                self.pair[core] = tick, off
        elif "load_reservation_addrs empty?" in msg and core in self.pair:
            start, off = self.pair.pop(core)
            self.lrsc[core, off].append((start, tick, "yes." in msg))
        elif "Locked snoop on address" in msg:
            self.locked.add((tick, core, int(msg.split()[-1][:-1], 16) - self.start))
        elif "Got snoop for address" in msg:
            self.snoops.add((tick, core, int(msg.split()[-1], 16) - self.start))
        elif "HitExternal Snoop" in msg:
            if int(msg.split()[-2], 16) == self.start + STREAM:
                self.hits[core, int(msg.split(":")[-1].rstrip("]\n"))] = tick
        elif "Detected fault with inst" in msg and msg.rstrip().endswith(
            f" {self.stream:#x}"
        ):
            older, younger = map(int, re.findall(r"\[sn:(\d+)\]", msg))
            self.faults[core, younger] = (tick, older)

    def iew(self, line):
        tick, name, msg = line.split(": ", 2)
        core = int(name.split(".")[1].removeprefix("cpu"))
        sn = int(re.search(r"\[sn:(\d+)\]", msg)[1])
        if "LDSTQ detected" in msg:
            if msg.rstrip().endswith(f" {self.start + STREAM:#x}."):
                self.violations.add((core, sn))
        else:
            pc = re.search(r"\((0x\w+)=>", msg)[1]
            table = self.loads if "Executing load PC" in msg else self.squash
            table[core, sn] = (int(tick), pc)


def check_fanout(t, case):
    """Each simultaneous reservation must contribute one private response."""
    line = f", line {t.start + SHARED:#x}]"
    invalidated = set()
    acks = completed = 0
    for entry in t.protocol:
        if line not in entry:
            continue
        _, core, machine, event, edge = entry.split()[:5]
        if machine == "L1Cache" and event == "Inv":
            if edge != "SS>I" or int(core) in invalidated:
                raise AssertionError(f"Wrong private invalidation: {entry}")
            invalidated.add(int(core))
        elif machine == "L2Cache" and edge.startswith("RecallS>"):
            acks += 1
            expected = "LastAck" if acks == case.cores else "Ack"
            if event != expected or acks > len(invalidated):
                raise AssertionError(f"Early or missing acknowledgement: {entry}")
        elif machine == "SnoopFilter" and event == "BIRspI":
            if acks != case.cores or invalidated != set(range(case.cores)):
                raise AssertionError(f"Incomplete BI fanout: {entry}")
            completed += 1
            invalidated.clear()
            acks = 0
    if completed != case.rounds or acks or invalidated:
        raise AssertionError("Wrong number of shared recalls")


def check_reservations(t, case, mask):
    """Match each result bit to the *same* LR, DMA write, snoop and SC."""
    outcomes = Counter()
    expected = {(0, DOUBLE): 2, (0, WORD + 4): 2, (0, RACE): RACES}
    expected.update({(i, SHARED): case.rounds for i in range(case.cores)})
    if {key: len(v) for key, v in t.lrsc.items()} != expected:
        raise AssertionError("Wrong core, byte address or number of LRs")
    for (core, off), count in expected.items():
        target = off & ~63
        monitors = t.monitor[core, target]
        if len(monitors) != count:
            raise AssertionError("Missing Ruby reservation")
        for i, (lr, sc, empty) in enumerate(t.lrsc[core, off]):
            control = target in (DOUBLE, WORD) and not i
            race = target == RACE
            success = control or (race and bool(mask & (1 << i)))
            line = OTHER if control else target
            index = i if race or target == SHARED else 0
            if control:
                index = int(target == WORD)
            begin, ack = t.writes[line][index]
            hits = [
                (at, edge)
                for at, edge in t.invalidations[core, line]
                if begin < at < ack
            ]
            if len(hits) != 1 or not lr <= monitors[i] < min(begin, sc):
                raise AssertionError(f"Expected one BI after LR at {lr}, got {hits}")
            inv, edge = hits[0]
            key = (inv, core, line)
            if key not in t.snoops:
                raise AssertionError(f"Missing O3 snoop at {key}")
            if not race:
                want = "S>I" if target == SHARED else "M>I"
                if not ack < sc or edge != want or key not in t.locked:
                    raise AssertionError(f"Wrong recall or SC too early at {key}")
            issued = t.sc.get((sc, core, target))
            if success:
                if (
                    empty
                    or not issued
                    or issued[1] != "Done"
                    or (issued[0], core, target) not in t.accepted
                ):
                    raise AssertionError(f"Unconfirmed successful SC at {sc}")
                if race and issued[0] >= inv:
                    raise AssertionError("Successful SC after conflicting BI")
                outcomes["control" if control else "race_ok"] += 1
            else:
                if key not in t.cleared:
                    raise AssertionError(
                        f"BI did not clear the Ruby reservation at {key}"
                    )
                if empty:
                    if issued or inv > sc or key not in t.locked:
                        raise AssertionError("Inconsistent early ISA rejection")
                    outcomes["race_isa" if race else "forced_fail"] += 1
                else:
                    if (
                        not race
                        or not issued
                        or issued[1] != "SC_Failed"
                        or not sc <= inv <= issued[0]
                    ):
                        raise AssertionError(f"Expected Ruby to reject SC at {sc}")
                    response = (issued[0], core, target)
                    lost = response in t.lost
                    if lost != (edge == "SM>IM") or lost == (
                        response in t.failed_local
                    ):
                        raise AssertionError(
                            "Lost upgrade did not complete as failed SC"
                        )
                    outcomes["race_lost" if lost else "race_l0"] += 1
    if (
        len(t.lost) != outcomes["race_lost"]
        or len(t.failed_local) != outcomes["race_l0"]
        or len(t.sc) != 2 + RACES - outcomes["race_isa"]
    ):
        raise AssertionError("Unpaired conditional store or lost upgrade")
    return outcomes


def check_loads(t):
    # The LSQ also reports snoops for ordinary host operations. Require a
    # matching BI at L0 and the instruction sequence number, not aggregate
    # memOrderViolationEvents (which includes unrelated stores and startup).
    hits = {}
    pcs = defaultdict(list)
    for (core, sn), (tick, pc) in t.loads.items():
        pcs[core, pc].append((tick, sn))
    for (core, sn), tick in t.hits.items():
        if (
            (tick, core, STREAM) in t.snoops
            and any(tick == at for at, _ in t.invalidations[core, STREAM])
            and any(begin < tick < ack for begin, ack in t.writes[STREAM])
        ):
            hits[core, sn] = tick
    recovered = 0
    for key, (fault, older) in t.faults.items():
        if key not in hits:
            continue
        core, younger = key
        issued, pc = t.loads[key]
        old_issue = t.loads[core, older][0]
        if (
            older >= younger
            or not issued <= hits[key] <= old_issue <= fault
            or key not in t.violations
            or t.squash.get(key) != (fault, pc)
            or not any(at > fault and sn > younger for at, sn in pcs[core, pc])
        ):
            raise AssertionError(f"Missing O3 re-execution for {key} at {fault}")
        recovered += 1
    return len(hits), recovered


def check_config(folder, case, va, mode="cxl"):
    cfg = check_topology(folder, mode)
    dev = cfg["system.device"]
    home = cfg["system.ruby.home"]
    clock = cfg["system.ruby.clk_domain"].getint("clock")
    if (
        dev["type"] != "MESIExDevice"
        or dev.getint("vaddr") != va
        or dev.getint("burst_gap") != case.gap
        or dev["port"] != "system.ruby.dma_cntrl0.dma_sequencer.in_ports[0]"
        or not home.getboolean("shared_c2c")
        or cfg[home["directory"]]["type"] != "RubyDirectoryMemory"
        or home.getint("backend_latency") != case.latency
        or cfg["system.ruby.sf"].getint("cxl_latency") != case.latency
        or cfg["system"].getint("cache_line_size") != 64
        or cfg["system.clk_domain"].getint("clock") != clock
        or clock != 1000
        or any(
            cfg[f"system.mem_ctrls{suffix}"]["type"]
            != ("SimpleMemory" if case.memory == "SimpleMemory" else "MemCtrl")
            for suffix in (("0", "1") if mode == "mixed" else ("",))
        )
    ):
        raise AssertionError(f"Incorrect CXL configuration in {folder}")
    raw = (folder / "stats.txt").read_text()
    stats = counters(raw)
    mean = float(re.search(r"m_outstandReqHistSeqr::mean\s+(\S+)", raw)[1])
    check_o3(cfg, stats, case.cores, mean)
    for i in range(case.cores):
        name = f"system.cpu{i}"
        cpu = cfg[name]
        l0 = cfg[f"system.ruby.l0_cntrl{i}"]
        if (
            cpu["type"] != "BaseO3CPU"
            or cfg[cpu["isa"]]["type"] != "RiscvISA"
            or cpu.getint("numThreads") != 1
            or cpu["workload"] != dev["process"]
            or not l0.getboolean("send_evictions")
            or not stats.get(f"{name}.commitStats0.numInsts")
            or any(
                not cpu[p].startswith(l0["sequencer"] + ".in_ports")
                for p in ("dcache_port", "icache_port")
            )
        ):
            raise AssertionError(f"Wrong core, workload or snoop connection at {name}")
    return clock, cfg["system.cpu0"].getint("LSQDepCheckShift")


def analyze(case):
    folder = OUT / case.name
    va, pa, mask, pairs, requests = check_guest(case)
    clock, shift = check_config(folder, case, va)
    t = Trace(folder, va, pa, shift)
    if t.clones != case.cores - 1 or t.requests != requests:
        raise AssertionError(
            "Missing pthread or out-of-order device payload/completion"
        )
    completions, replies = transfers(t.protocol, clock, False)
    fwd = check_forwards(t.protocol)
    stats = controller_stats(folder)
    if (
        len(completions) != stats["Directory.DeviceAccess"]
        or len(completions) != stats["DMA.ReadRequest"] + stats["DMA.WriteRequest"]
        or stats["DMA.ReadRequest"] != stats["DMA.Data"]
        or stats["DMA.WriteRequest"] != stats["DMA.Ack"]
        or max(recalls for _, _, recalls in completions) > 1
        or sum(replies.values()) != stats["L2Cache.BI"]
        or fwd["forwards"] != stats.get("L2Cache.ForwardShared", 0)
        or stats.get("SnoopFilter.MemRdShared")
    ):
        raise AssertionError("Missing DMA response, repeated recall or C2C mismatch")
    sc = check_reservations(t, case, mask)
    check_fanout(t, case)
    hits, recovered = check_loads(t)
    row = {
        "case": case.name,
        "cores": case.cores,
        "rounds": case.rounds,
        "memory": case.memory,
        "link_cycles": case.latency,
        "burst_gap": case.gap,
        "dma": len(completions),
        "bi_i": replies["BIRspI"],
        "bi_data": replies["BIRspData"],
        "retries": replies["Retry"],
        "c2c": fwd["forwards"],
        "c2c_bi": fwd["bi_overlap"],
        "c2c_bi_inv": fwd["overlap_invalidations"],
        "control_ok": sc["control"],
        "forced_fail": sc["forced_fail"],
        "race_ok": sc["race_ok"],
        "race_isa": sc["race_isa"],
        "race_l0": sc["race_l0"],
        "race_lost": sc["race_lost"],
        "pairs": pairs,
        "bi_lsq_hits": hits,
        "recovered": recovered,
    }
    print(row, flush=True)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if not args.analyze_only:
        OUT.mkdir(parents=True, exist_ok=True)
        subprocess.run([ROOT / "tools/build-workload", "cxl"], check=True)
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(run, CASES))
    rows = [analyze(case) for case in CASES]
    for col in ("race_ok", "race_isa", "race_l0", "race_lost", "c2c_bi", "recovered"):
        if not any(row[col] for row in rows):
            raise AssertionError(f"Missing coverage for {col}")
    with RESULT.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"PASS {len(rows)} CXL O3 cases, wrote {RESULT}")


if __name__ == "__main__":
    main()
