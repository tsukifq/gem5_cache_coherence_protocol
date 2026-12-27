#!/usr/bin/env python3
"""Force DRAM1 and CXL to replace each other in the same socket-1 LLC sets."""

import argparse
import configparser
import hashlib
import re
import struct
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from benchmarks import counters
from numa import CLOCK
from numa_lru_cxl import BASE, BIN, SIZE
from numa_migration import write_csv
from numa_unified import CONFIG, POLICIES, Case, config, mapping
from regression import ROOT

OUT = ROOT / ".build/numa-unified-llc"
RESULT = ROOT / "results/numa-unified-llc.csv"
GUEST = ROOT / ".build/numa_unified_llc-rv64"
CASES = tuple(Case(p, p, rounds=1) for p in POLICIES)
LINES = {
    pool + 4096 * page + 0xC00 + 64 * owner: (tier, owner, page)
    for tier, pool in enumerate([SIZE, BASE])
    for owner in range(8)
    for page in range(16)
}


def simulate(job):
    case, tracing = job
    out = OUT if tracing else OUT / "control"
    out.mkdir(parents=True, exist_ok=True)
    folder = out / case.name
    cmd = [BIN, "-d", folder]
    if tracing:
        cmd += [
            "--debug-flags=ProtocolTrace,NumaTransactions,RubyQueue",
            "--debug-activate=global,system.ruby.home1.toBackend,system.ruby.home1.toLocal,system.ruby.backend2.fromClient",
            "--debug-file=cpu.trace",
        ]
    cmd += [CONFIG, "--policy", case.policy, "--rounds=1", "--binary", GUEST]
    sha = hashlib.sha256(GUEST.read_bytes()).hexdigest()
    path = out / f"{case.name}.log"
    with path.open("w") as log:
        subprocess.run(
            cmd, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=900
        )
    assert hashlib.sha256(GUEST.read_bytes()).hexdigest() == sha
    (folder / "elf.sha256").write_text(sha + "\n")
    print("Traced" if tracing else "Control", case.name, flush=True)


def run(jobs):
    subprocess.run(
        [ROOT / "tools/build-workload", "numa_unified_llc"], cwd=ROOT, check=True
    )
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        list(
            pool.map(
                simulate, [(case, trace) for case in CASES for trace in (True, False)]
            )
        )


def snapshot(out, case):
    folder = out / case.name
    log = (out / f"{case.name}.log").read_text()
    assert log.count("LLC PASS threads=8 lines=256 errors=0") == 1
    assert "exiting with last active thread context (code 0)" in log
    assert log.count("CXL command id=") == 1 and "CXL command id=1 op=5" in log
    assert "CXL complete id=1 value=0" in log
    mapping(log)
    tick = int(re.search(r"Exit at tick (\d+)", log)[1])
    assert f"MIXED settled at tick {tick + 2000 * CLOCK}" in log
    stats = {
        k: v
        for k, v in counters((folder / "stats.txt").read_text()).items()
        if not k.startswith("host")
    }
    config(case, folder, stats)
    ini = (folder / "config.ini").read_text()
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(ini)
    llc = cfg["system.ruby.home1.L2cache"]
    assert not llc.getboolean("xor_index") and llc.getint("start_index_bit") == 6
    assert cfg[llc["replacement_policy"]]["type"] == "LRURP"
    return (
        tick,
        stats,
        ini.replace(f"{folder}/fs/", "/fs/"),
        (folder / "elf.sha256").read_text().strip(),
    )


def expected(pa, version):
    tier, owner, page = LINES[pa]
    prefix = 0x5AA55AA500000000 | version << 24 | tier << 20 | owner << 16 | page << 8
    return struct.pack("<8Q", *(prefix | word for word in range(8)))


def replay(path):
    # All test lines use 8 selected sets. Every tier contributes sixteen
    # pages to each of these sets. In this workload an exclusive LLC line
    # is allocated on PutLast and deallocated on eviction.
    sets = defaultdict(dict)
    versions = Counter()
    readers = defaultdict(set)
    evictions = Counter()
    writes = Counter()
    cxl = Counter()
    pending = {}
    wait_port = {}
    submitted = {}
    waiting = None
    with path.open() as trace:
        for row in trace:
            if row.startswith("PORT "):
                _, tick, port, addr, rd, src = row.split()
                pa = int(addr, 16)
                assert int(port) == int(src) == pa // SIZE
                if pa in LINES and rd == "0":
                    assert wait_port.pop(pa) < int(tick)
                    writes[int(port)] += 1
                    assert pending[pa][0] != "clean"
                    pending[pa] = ("accepted", int(tick))
                continue
            if "Enqueue arrival_time:" in row:
                pa = int(row.split(", line ")[1].split("]")[0], 16)
                if pa not in LINES:
                    continue
                tick, queue = row.split()[:2]
                tick = int(tick[:-1])
                kind = row.split("Type = ")[1].split()[0]
                if queue == "system.ruby.home1.toBackend:":
                    assert pa >= BASE
                    if kind == "MemClnEvct":
                        assert pa not in submitted
                        submitted[pa] = ("clean", tick)
                        continue
                    if kind == "MemRd":
                        continue
                    assert kind in ("MemWr", "MemWrShared")
                else:
                    expected_queue = (
                        "backend2.fromClient" if pa >= BASE else "home1.toLocal"
                    )
                    assert queue == f"system.ruby.{expected_queue}:"
                    if kind == "MEMORY_READ":
                        continue
                    assert kind == "MEMORY_WB"
                    assert pa not in wait_port
                    wait_port[pa] = tick
                    if pa >= BASE:
                        status, issued = pending[pa]
                        assert status == "dirty" and tick - issued >= 20 * CLOCK
                payload = row.split("DataBlk = [")[1].split("]")[0]
                block = bytes(int(x, 16) for x in payload.split())
                assert versions[pa] in (1, 2) and block == expected(
                    pa, versions[pa] - 1
                ), (tick, hex(pa))
                if "home1." in queue:
                    assert pa not in submitted
                    submitted[pa] = ("dirty", tick)
                continue
            if ", line " not in row or not (" Seq " in row or " L2Cache " in row):
                continue
            tick, node, unit, event, state, word, _, raw, *tag = row.split()
            pa = int(raw[:-1], 16)
            if unit == "Seq":
                if pa in LINES and event == "Begin":
                    owner = LINES[pa][1]
                    if tag == ["ST"]:
                        assert int(node) == owner
                        # A Ruby sequencer may merge several stores after
                        # a miss. The first store of each pass is at +0.
                        if int(word[1:-1], 16) == pa:
                            versions[pa] += 1
                    elif tag == ["LD"]:
                        readers[pa].add(int(node))
                continue
            assert int(node) == int(pa >= SIZE)
            if node == "0":
                continue
            tick = int(tick)
            bank = sets[(pa // 64) % 64]
            if pa in LINES and pa >= BASE:
                cxl[event] += 1
            if event == "PutLast" and state == "OwnerWB>OwnerWB":
                # An early sharer eviction retries after the writeback.
                assert pa in pending
                continue
            if event == "PutLast":
                assert state in ("O>V", "S>VS", "Owned>V")
                assert len(bank) < 8 and pa not in bank
                way = min(set(range(8)) - {w for _, w in bank.values()})
                bank[pa] = (tick, way)
                if waiting is not None:
                    evicted, victim, old_way = waiting
                    assert tick == evicted and way == old_way
                    assert (pa // 64) % 64 == (victim // 64) % 64
                    evictions[(pa // SIZE, victim // SIZE)] += 1
                    waiting = None
                continue
            elif event in ("Evict", "CleanEvict"):
                assert waiting is None and pa in LINES and len(bank) == 8
                # Ruby LRURP compares ticks, retaining the lowest way on ties.
                assert pa == min(bank, key=bank.get)
                waiting = (tick, pa, bank.pop(pa)[1])
                if event == "CleanEvict":
                    assert (
                        pa < BASE and state in ("V>I", "VS>I") and pa not in submitted
                    )
                    continue
                assert state in ("V>Retire", "VS>Retire")
            elif event == "OwnerPut" and state in ("Owned>OwnerWB", "Fallback>OwnerWB"):
                assert pa in LINES
            elif event == "Cmp" and pa in LINES:
                assert state in ("Retire>I", "OwnerWB>S")
                status, issued = pending.pop(pa)
                assert status in ("clean", "accepted") and issued < tick
                continue
            else:
                # No silent removal, non-inclusive hit or BI in the
                # eight sets reserved for the conflict experiment.
                assert state.split(">")[0] not in ("V", "VS")
                if pa in LINES:
                    assert event != "BI"
                continue
            assert pa not in pending
            pending[pa] = submitted.pop(pa)
            assert pending[pa][1] == tick
    assert waiting is None and not submitted and not pending and not wait_port
    assert versions == Counter(dict.fromkeys(LINES, 2))
    assert all((owner ^ 4) in readers[pa] for pa, (_, owner, _) in LINES.items())
    assert all(writes[t] and evictions[t, 3 - t] for t in (1, 2))
    return {
        "llc_evictions": sum(evictions.values()),
        "cxl_dirty_downgrades": cxl["DirtyOwner"],
        "cxl_migrated": cxl["Adopted"],
        "cxl_rejected_cold": cxl["FallCold"],
        "cxl_shared_wb": cxl["OwnerPut"],
        "dram_displaces_cxl": evictions[1, 2],
        "cxl_displaces_dram": evictions[2, 1],
        "dram_verified_writes": writes[1],
        "cxl_verified_writes": writes[2],
    }


def analyze(case):
    traced = snapshot(OUT, case)
    assert traced == snapshot(OUT / "control", case)
    row = dict(
        policy=case.policy,
        cycles=traced[0] // CLOCK,
        lines=len(LINES),
        **replay(OUT / case.name / "cpu.trace"),
        guest_sha256=traced[3],
    )
    print(case.name, row, flush=True)
    return row


def main():
    if not __debug__:
        raise RuntimeError("Checks require Python assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if not args.analyze_only:
        run(args.jobs)
    rows = [analyze(case) for case in CASES]
    assert len({row["guest_sha256"] for row in rows}) == 1
    write_csv(RESULT, rows)


if __name__ == "__main__":
    main()
