#!/usr/bin/env python3
"""Replay system-port probes between clock edges of an unmodified timing run."""

import argparse
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from benchmarks import counters
from numa import CLOCK
from numa_bi_forward import OUT as FORWARD
from numa_lru_cxl import BASE, BIN
from numa_migration import write_csv
from numa_unified import CASES, CONFIG, OFFSET, ROOT, published
from numa_unified import OUT as NORMAL
from numa_unified_llc import GUEST, LINES, expected
from numa_unified_llc import OUT as LLC

OUT = ROOT / ".build/numa-cxl-functional"
RESULT = ROOT / "results/numa-cxl-functional.csv"


@dataclass(order=True, frozen=True)
class Probe:
    tick: int
    addr: int
    data: bytes
    stage: str
    poke: bool = False

    def command(self):
        suffix = f" {self.data[0]}" if self.poke else ""
        return f"{self.tick} {self.addr - BASE} {len(self.data)}{suffix}\n"


def schedule(path, llc):
    plan = []
    versions = Counter()
    blocks = {}
    poked = set()

    def sample(t, addr, stage):
        block = blocks[addr]
        plan.append(Probe(t + 100, addr, block, stage))
        plan.append(Probe(t + 200, addr + 3, block[3:14], stage))
        # Restore the original byte before the next clock edge.
        if addr == BASE + OFFSET and stage not in poked:
            poked.add(stage)
            plan.extend(
                (
                    Probe(t + 300, addr + 63, b"Z", stage, True),
                    Probe(t + 400, addr, block[:63] + b"Z", stage),
                    Probe(t + 500, addr + 63, block[63:], stage, True),
                    Probe(t + 600, addr, block, stage),
                )
            )

    with path.open() as trace:
        for row in trace:
            if row.startswith("PORT "):
                _, t, ctrl, pa, rd, _ = row.split()
                addr = int(pa, 16) & ~63
                if rd == "1" or ctrl != "2" or addr not in blocks:
                    continue
                tick = int(t)
                if int(pa, 16) % 64:
                    lane = (addr - BASE - OFFSET) // 64
                    assert not llc and int(pa, 16) % 64 == 4 and versions[addr] % 2 == 0
                    sample(tick - CLOCK, addr, "partial_pending")
                    data = bytearray(blocks[addr])
                    data[4:8] = (0x66000000 + 16 * versions[addr] + lane).to_bytes(
                        4, "little"
                    )
                    blocks[addr] = bytes(data)
                    sample(tick, addr, "partial_accepted")
                else:
                    sample(tick - CLOCK, addr, "memory_queue")
                    sample(tick, addr, "accepted")
                continue
            if (
                llc
                and "system.ruby.home1.toBackend: Enqueue" in row
                and " Type = MemWr " in row
            ):
                addr = int(row.split(", line ")[1].split("]")[0], 16)
                if addr in LINES:
                    assert versions[addr] in (1, 2)
                    blocks[addr] = expected(addr, versions[addr] - 1)
                    sample(int(row.split(":")[0]), addr, "llc_evict")
                continue
            if (
                llc
                and " Seq " in row
                and " Begin " in row
                and row.strip().endswith(" ST")
            ):
                f = row.split()
                addr = int(f[5][1:-1], 16)
                if addr in LINES:
                    versions[addr] += 1
                continue
            if " L2Cache " not in row and " SnoopFilter " not in row:
                continue
            f = row.split()
            t, m, e, edge, addr = int(f[0]), f[2], f[3], f[4], int(f[7][:-1], 16)
            if llc:
                if (
                    addr in blocks
                    and m == "SnoopFilter"
                    and e == "MemWr"
                    and edge == "A>WrI"
                ):
                    sample(t, addr, "llc_sf")
                if e == "Cmp":
                    blocks.pop(addr, None)
                continue
            if not BASE + OFFSET <= addr < BASE + OFFSET + 256:
                continue
            if m == "L2Cache":
                if e == "DirtyOwner":
                    versions[addr] += 1
                    blocks[addr] = published(
                        versions[addr], (addr - BASE - OFFSET) // 64
                    )
                if e in {
                    "DirtyOwner",
                    "Decide",
                    "OwnerPut",
                    "Migrate",
                    "Adopted",
                    "HoldBI",
                    "ParkData",
                    "OwnerData",
                }:
                    sample(t, addr, e)
            elif m == "SnoopFilter":
                if e == "BIRspData":
                    sample(t, addr, "sf_ingress")
                if e == "MemWrShared" and edge == "A>WrS":
                    sample(t, addr, "sf_release")
                if e == "DeviceWrite" and edge == "BI_Ready>DevWr":
                    sample(t, addr, "partial_sf")
    assert plan
    return sorted(plan)


def run(name, analyze):
    llc = name == "llc"
    forward = name == "forward"
    source = LLC if llc else FORWARD if forward else NORMAL
    key = "owned" if llc else "lru" if forward else name
    folder = source / key
    trace = folder / ("cpu.trace" if llc else "raw.trace")
    plan = schedule(trace, llc)
    target = OUT / name
    target.mkdir(parents=True, exist_ok=True)
    schedule_file = target / "probes.txt"
    log_file = target / "run.log"
    cmd = [BIN, "-d", target, CONFIG, "--cxl-probes", schedule_file]
    if llc:
        cmd += ["--rounds=1", "--binary", GUEST]
    else:
        case = next(c for c in CASES if c.name == key)
        cmd += [
            "--policy",
            case.policy,
            f"--cxl-latency={case.latency}",
            f"--depth={case.depth}",
            f"--credits={case.credits}",
            f"--rounds={case.rounds}",
        ]
        if forward:
            cmd.append("--bi-read-forward")
        if case.decision:
            cmd.append(f"--owner-decision-latency={case.decision}")
    signature = "".join(p.command() for p in plan)
    if not analyze:
        schedule_file.write_text(signature)
        with log_file.open("w") as stream:
            subprocess.run(
                cmd, stdout=stream, stderr=subprocess.STDOUT, timeout=600, check=True
            )
    assert schedule_file.read_text() == signature
    log = log_file.read_text()
    seen = re.findall(r"info: (PROBE|POKE) (\d+) (\w+) (\d+) (\d+) (\w+)", log)
    assert len(seen) == len(plan)
    # Ruby events on independent lines can share a tick. gem5 can run
    # equal-priority events in reverse insertion order within that tick.
    seen.sort(key=lambda r: (int(r[1]), int(r[2], 16)))
    probes = Counter()
    for p, (op, t, a, n, ok, data) in zip(plan, seen):
        actual = op, int(t), int(a, 16), int(n), int(ok), bytes.fromhex(data)
        desired = "POKE" if p.poke else "PROBE", p.tick, p.addr, len(p.data), 1, p.data
        assert actual == desired, (name, p, actual)
        probes[p.stage, op] += 1

    def markers(text):
        return re.findall(
            r"^.*(?:PASS threads=|info: CXL |Exit at tick|MIXED settled).*$",
            text,
            re.MULTILINE,
        )

    assert (
        "errors=0" in log and "exiting with last active thread context (code 0)" in log
    )
    assert markers(log) == markers((source / (key + ".log")).read_text())

    def statistics(d):
        return {
            k: v
            for k, v in counters((d / "stats.txt").read_text()).items()
            if not k.startswith("host")
        }

    assert statistics(folder) == statistics(target)
    stages = {p.stage for p in plan}
    if llc:
        assert {"llc_evict", "llc_sf"} <= stages
    else:
        assert {
            "DirtyOwner",
            "ParkData",
            "OwnerData",
            "sf_ingress",
            "partial_sf",
            "partial_pending",
            "partial_accepted",
        } <= stages
        if name == "owned":
            assert {"OwnerPut", "sf_release"} <= stages
        else:
            assert {"Decide", "Migrate", "Adopted"} <= stages
        if name in ("pressure", "decision"):
            assert "HoldBI" in stages
    print(name, len(plan), "functional accesses verified", flush=True)
    return [
        {
            "case": name,
            "stage": k,
            "reads": probes[k, "PROBE"],
            "writes": probes[k, "POKE"],
        }
        for k in sorted(stages)
    ]


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    with ThreadPoolExecutor(args.jobs) as pool:
        rows = list(
            pool.map(
                lambda key: run(key, args.analyze_only),
                ("llc", "owned", "lru", "forward", "pressure", "decision"),
            )
        )
    write_csv(RESULT, [row for group in rows for row in group])


if __name__ == "__main__":
    main()
