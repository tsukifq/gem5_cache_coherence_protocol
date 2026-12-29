#!/usr/bin/env python3
"""Check BI against upgrades, new writers and speculative readers on shared CXL lines."""

import argparse
import hashlib
import re
import struct
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from benchmarks import counters
from numa import CLOCK
from numa_lru_cxl import BASE, BIN
from numa_migration import write_csv
from numa_unified import CONFIG, Case, config, mapping
from regression import ROOT

OUT = ROOT / ".build/unified-writers"
GUEST = ROOT / ".build/numa_bi_writers-rv64"
RESULT = ROOT / "results/numa-bi-writers.csv"
CASES = (
    Case("owned", policy="owned"),
    Case("migrate", policy="migrate"),
    Case("selective", policy="selective"),
    Case("lru"),
    Case("fast", policy="owned", latency=1),
    Case("pressure", xor=True, latency=60, credits=3, depth=16),
)
FIRST = BASE + 1024


def digest():
    return hashlib.sha256(GUEST.read_bytes()).hexdigest()


def simulate(case):
    OUT.mkdir(parents=True, exist_ok=True)
    folder = OUT / case.name
    sources = [
        "global",
        "system.ruby.home1.toBackend",
        "system.ruby.home1.fromBackend",
        "system.ruby.home1.responses",
        "system.ruby.backend2.fromClient",
        "system.ruby.backend2.toClient",
    ]
    for i in range(8):
        sources += [f"system.cpu{i}", f"system.ruby.l0_cntrl{i}.sequencer"]
    cmd = [
        BIN,
        "-d",
        folder,
        "--debug-flags=ProtocolTrace,LLSC,RubyQueue",
        "--debug-file=raw.trace",
        "--debug-activate=" + ",".join(sources),
        CONFIG,
        "--binary",
        GUEST,
        "--policy",
        case.policy,
        f"--cxl-latency={case.latency}",
        f"--rounds={case.rounds}",
        f"--depth={case.depth}",
        f"--credits={case.credits}",
    ]
    if case.xor:
        cmd.append("--xor")
    sha = digest()
    log = OUT / f"{case.name}.log"
    with log.open("w") as f:
        result = subprocess.run(
            cmd, stdout=f, stderr=subprocess.STDOUT, timeout=600, check=False
        )
    if result.returncode or "WRITERS PASS" not in log.read_text():
        raise RuntimeError(f"{log}: {log.read_text()[-1400:]}")
    assert digest() == sha
    (folder / "elf.sha256").write_text(sha + "\n")
    print("Traced", case.name, flush=True)


def device(case, log):
    issued, returned = {}, {}
    seq = 0
    done = True
    for kind, raw in re.findall(
        r"CXL (command|batch|issued|blocked|returned|complete) (.*)", log
    ):
        fields = {k: int(v, 0) for k, v in (w.split("=") for w in raw.split())}
        if kind == "command":
            assert done
            done = False
            seq += 1
            stop = seq == case.rounds + 1
            seed = 0 if stop else 0x66000000 + 16 * seq
            assert fields["PA"] == FIRST and fields["value"] == seed
            assert fields["op"] == (5 if stop else 8) and fields["count"] == (
                1 if stop else 4
            )
            active = set()
            lane_count = 0
            ready = 0
        assert fields["id"] == seq and not done
        if kind == "command":
            continue
        if kind == "complete":
            assert not active and lane_count == (0 if stop else 4)
            assert fields["value"] == (0 if stop else seed + 3)
            done = True
            continue
        assert not stop
        tick = fields["tick"]
        if kind == "batch":
            assert not ready and fields["lanes"] == 4
            ready = tick
            continue
        lane = fields["index"]
        key = seq, lane
        assert (
            0 <= lane < 4
            and 0 < ready <= tick
            and fields["PA"] == FIRST + lane * 64 + 4
        )
        if kind == "returned":
            active.remove(key)
            assert (
                issued[key] < tick <= issued[key] + 10000 * CLOCK
                and fields["value"] == seed + lane
            )
            returned[key] = tick
        else:
            assert lane == lane_count and len(active) < case.depth
            if kind == "blocked":
                continue
            assert (
                fields["ready"] == ready and fields["size"] == 4 and not fields["read"]
            )
            lane_count += 1
            issued[key] = tick
            active.add(key)
    assert (
        done
        and seq == case.rounds + 1
        and len(issued) == len(returned) == 4 * case.rounds
    )
    return issued, returned


@dataclass
class Edge:
    tick: int
    cpu: int
    kind: str
    state: str
    detail: str


@dataclass
class Msg:
    tick: int
    arrival: int
    addr: int
    data: bytes
    sender: int
    length: int


def trace(path):
    """Group every target event by physical line and writer generation."""
    events = defaultdict(lambda: defaultdict(list))
    generation = Counter()
    line_re = re.compile(r"line (0x80004[048c]0)\]")
    mon_re = re.compile(r"LLSC Monitor - (.+) - addr=(0x80004[048c]0) - cpu=(\d+)")
    with path.open() as stream:
        for row in stream:
            if "0x80004" not in row:
                continue
            if m := mon_re.search(row):
                lane = (int(m[2], 16) - FIRST) // 64
                assert lane == int(m[3])
                events[generation[lane], lane]["monitor"].append(
                    (int(row.split(":")[0]), m[1])
                )
                continue
            if not (m := line_re.search(row)):
                continue
            line = int(m[1], 16)
            lane = (line - FIRST) // 64
            if "Enqueue arrival_time:" in row:
                channel = row.split()[1].removeprefix("system.ruby.").rstrip(":")
                op = row.split(" Type = ")[1].split()[0]
                addr = int(row.split(" addr = [")[1].split(",")[0], 16)
                assert addr & ~63 == line
                data = bytes(
                    int(x, 16)
                    for x in row.split(" DataBlk = [")[1].split("]")[0].split()
                )
                assert len(data) == 64
                sender = re.search(r"Sender = L1Cache-(\d+)", row)
                length = re.search(r"Len = (\d+)", row)
                msg = Msg(
                    int(row.split(":")[0]),
                    int(row.split("arrival_time: ")[1].split(",")[0]),
                    addr,
                    data,
                    int(sender[1]) if sender else -1,
                    int(length[1]) if length else -1,
                )
                events[generation[lane], lane][channel, op].append(msg)
            elif row.split()[0].isdigit():
                fields = row.split()
                if fields[2] not in ("Seq", "L2Cache", "L1Cache", "L0Cache"):
                    continue
                tick, cpu, cache, kind, state = fields[:5]
                cpu = int(cpu)
                addr = int(fields[5][1:-1], 16)
                detail = row[m.end() :].strip()
                if (
                    cache == "Seq"
                    and cpu == 4
                    and addr == line
                    and kind == "Begin"
                    and detail == "ST"
                ):
                    generation[lane] += 1
                e = Edge(int(tick), cpu, kind, state, detail)
                if cache != "Seq" or (addr == line + 24 and cpu == lane):
                    events[generation[lane], lane][cache].append(e)
    return events


def check_line(case, seq, lane, ev, issue, returned, accepted):
    role = (seq + lane) % 4
    line = FIRST + 64 * lane
    home = ev["L2Cache"]
    assert all(h.cpu == 1 for h in home)
    [bi] = [h for h in home if h.kind == "BI"]
    [owner] = [
        h for h in home if h.kind == "OwnerData" and h.state.startswith("Recall")
    ]
    [snoop] = ev["home1.fromBackend", "BISnpInv"]
    [reply] = ev["home1.toBackend", "BIRspData"]
    [dirty] = ev["home1.responses", "DATA"]
    [wb, patch] = ev["backend2.fromClient", "MEMORY_WB"]
    [saved, updated] = ev["backend2.toClient", "MEMORY_WB"]
    assert (
        issue
        < snoop.tick
        < snoop.arrival
        <= bi.tick
        < dirty.tick
        < dirty.arrival
        <= owner.tick
        == reply.tick
    )
    assert (
        reply.arrival
        <= wb.tick
        < saved.arrival
        <= patch.tick
        < updated.arrival
        <= returned
    )
    assert (
        snoop.arrival - snoop.tick == reply.arrival - reply.tick == case.latency * CLOCK
    )
    assert snoop.addr == reply.addr == dirty.addr == wb.addr == line and wb.length == 0
    assert patch.addr == line + 4 and patch.length == 4
    holds = [e for e in home if e.kind == "HoldBI"]
    assert len(holds) <= 1
    hold = ""
    if holds:
        [e] = holds
        hold = e.state.split(">")[0]
        assert snoop.arrival <= e.tick < bi.tick and hold in (
            "OwnedFwd",
            "OwnedUpgrade",
            "OwnedX",
        )
        assert e.state == f"{hold}>{hold}"
    # Read the actual set of installations. O3 may speculatively fetch a
    # requester's line even when the guest takes the miss-store branch.
    [start] = [
        e
        for e in home
        if e.kind == "DirtyOwner" and e.detail == "owner=4" and e.tick < bi.tick
    ]
    readers = {
        e.cpu for e in ev["L1Cache"] if e.kind == "DataS_fromL1" and e.tick < bi.tick
    }
    assert {5, 6, 7, (lane - 1) % 4} <= readers
    shared = bi.state == "Owned>RecallOwned"
    assert shared or bi.state in ("Grant>GrantBI", "O>RecallO")
    if not shared:
        upgrade = lane in readers
        state = "OwnedUpgrade" if upgrade else "OwnedX"
        [request] = [
            e
            for e in home
            if e.state == f"Owned>{state}" and start.tick < e.tick < bi.tick
        ]
        assert request.detail == f"req={lane}"
        invalidations = [
            e
            for e in home
            if e.state.startswith(f"{state}>")
            and e.kind in ("Ack", "LocalLastUpgrade", "LastOwnedAck")
            and request.tick < e.tick <= bi.tick
        ]
        assert invalidations[-1].kind == (
            "LocalLastUpgrade" if upgrade else "LastOwnedAck"
        )
        expected = (readers | {4}) - {lane} if upgrade else readers
        assert Counter(e.detail for e in invalidations) == Counter(
            f"ack={i}" for i in expected
        )
        if hold:
            assert (
                hold == state
                and request.tick <= holds[0].tick <= invalidations[-1].tick
            )
    elif hold:
        assert hold == "OwnedFwd"
    sender = 4 if shared else lane
    assert owner.detail == f"ack={sender}" and dirty.sender == sender
    assert owner.state == ("RecallOwned>I" if shared else "RecallO>I")
    parks = [e for e in home if e.kind == "ParkData"]
    tails = [e for e in home if e.kind == "TailAck"]
    if parks:
        [park] = parks
        [tail] = tails
        assert shared and dirty.arrival <= park.tick < tail.tick <= owner.tick
    else:
        assert not tails
    acks = [
        int(e.detail.split("=")[1])
        for e in home
        if e.kind in ("Ack", "TailAck") and e.state.startswith("Recall")
    ]
    assert len(acks) == len(set(acks)) and set(acks) == (readers if shared else set())
    recalls = [
        e for e in ev["L1Cache"] if e.kind == "Inv" and bi.tick <= e.tick <= owner.tick
    ]
    assert Counter(e.cpu for e in recalls) == Counter(acks + [sender])
    im = [e for e in recalls if e.cpu == lane and e.state == "IM>IM"]
    if im:
        assert shared and any(
            e.cpu == lane and e.state == "SM>SM_IL0" and bi.tick <= e.tick <= im[0].tick
            for e in ev["L1Cache"]
        )
        assert any(
            e.cpu == lane and e.state == "SM>IM" and bi.tick <= e.tick <= im[0].tick
            for e in ev["L0Cache"]
        )

    # The ISA may reject SC immediately or Ruby can lose its reservation
    # after the upgrade starts. Only an accepted store changes the payload.
    writes = [e for e in ev["Seq"] if e.kind == "Begin" and e.detail != "LD"]
    raced_sc = 0
    if role == 0:
        [(lr, first), (clear, reason), *end] = ev["monitor"]
        assert first == "inserting load linked" and lr < issue
        assert accepted == (not shared)
        if accepted:
            assert reason == "clearing due to store conditional" and not end
        else:
            assert reason == "clearing due to store" and bi.tick <= clear <= owner.tick
            assert any(
                e.cpu == lane and e.tick == clear and e.kind == "InvElse"
                for e in ev["L0Cache"]
            )
        if writes:
            [sc] = writes
            assert sc.detail == "Store_Conditional" and lr < sc.tick
            [done] = [e for e in ev["Seq"] if e.tick >= sc.tick and e.kind != "Begin"][
                :1
            ]
            assert done.kind == ("Done" if accepted else "SC_Failed")
            if accepted:
                assert clear == done.tick < dirty.tick
            else:
                assert sc.tick <= clear < done.tick and end == [
                    (done.tick, "clearing due to store conditional")
                ]
                raced_sc = 1
        else:
            assert not accepted and not end
    else:
        assert not ev["monitor"]
        assert [e.detail for e in writes] == ([] if role == 3 else ["ST"])
        assert shared or role in (1, 2)
        if writes:
            finished = next(
                e for e in ev["Seq"] if e.tick > writes[0].tick and e.kind == "Done"
            )
            assert (finished.tick < dirty.tick) == (not shared)
    # A retiring host writer before BI supplies the new word. If BI wins
    # instead, the store must use the subsequently refilled partial update.
    words = [
        ((0xA5000000 + 16 * seq + lane) << 32)
        | (0x1F000000 + 256 * seq + lane * 16 + i)
        for i in range(8)
    ]
    if not shared:
        words[3] = 0x8877000000000000 + 16 * seq + lane
    data = struct.pack("<8Q", *words)
    assert dirty.data == reply.data == wb.data == data
    patch_bytes = struct.pack("<I", 0x66000000 + 16 * seq + lane)
    assert patch.data[4:8] == patch_bytes
    merged = data[:4] + patch_bytes + data[8:]
    [read] = [
        e for e in ev["backend2.toClient", "MEMORY_READ"] if e.tick >= updated.tick
    ]
    [refill] = [e for e in ev["home1.fromBackend", "Data"] if e.tick >= updated.tick]
    assert (
        updated.arrival <= read.tick < read.arrival <= refill.tick
        and read.data == refill.data == merged
    )
    if shared and role in (1, 2):
        assert refill.arrival < finished.tick
    return {
        "case": case.name,
        "seq": seq,
        "lane": lane,
        "pa": hex(line),
        "role": ("lrsc", "upgrade", "store", "read")[role],
        "sc": accepted if role == 0 else "",
        "sc_lost_inflight": raced_sc,
        "issue": issue,
        "hold": hold,
        "bi": bi.tick,
        "entry": bi.state,
        "owner": sender,
        "readers": len(readers),
        "early_data": len(parks),
        "im_recall": len(im),
        "data": dirty.tick,
        "reply": reply.tick,
        "patch": patch.tick,
        "returned": returned,
        "refill": refill.tick,
    }


def analyze(case):
    folder = OUT / case.name
    log = (OUT / f"{case.name}.log").read_text()
    assert (folder / "elf.sha256").read_text().strip() == digest()
    assert "exiting with last active thread context (code 0)" in log
    assert re.findall(r"WRITERS core=(\d+) passes=(\d+) errors=0", log) == [
        (str(i), str(case.rounds)) for i in range(8)
    ]
    sc = [(int(k), int(v)) for k, v in re.findall(r"WRITERS seq=(\d+) sc=([01])", log)]
    assert [k for k, v in sc] == list(range(1, case.rounds + 1))
    ok = sum(v for k, v in sc)
    assert f"WRITERS PASS threads=8 rounds={case.rounds} successes={ok} errors=0" in log
    config(case, folder, counters((folder / "stats.txt").read_text()))
    mapping(log)
    issued, returned = device(case, log)
    events = trace(folder / "raw.trace")
    assert events.keys() == issued.keys() == returned.keys()
    detail = []
    for key, issue in issued.items():
        try:
            detail.append(
                check_line(
                    case, *key, events[key], issue, returned[key], dict(sc)[key[0]]
                )
            )
        except Exception as error:
            raise AssertionError((case.name, key)) from error
    counts = Counter(row["hold"] for row in detail)
    row = {
        "case": case.name,
        "policy": case.policy,
        "xor": int(case.xor),
        "latency": case.latency,
        "depth": case.depth,
        "credits": case.credits,
        "rounds": case.rounds,
        "transactions": len(detail),
        "owned_x": counts["OwnedX"],
        "owned_upgrade": counts["OwnedUpgrade"],
        "owned_fwd": counts["OwnedFwd"],
        "early_data": sum(d["early_data"] for d in detail),
        "im_recall": sum(d["im_recall"] for d in detail),
        "sc_ok": ok,
        "sc_failed": case.rounds - ok,
        "sc_lost_inflight": sum(d["sc_lost_inflight"] for d in detail),
        "elf_sha256": digest(),
    }
    print(row)
    return row, detail


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--jobs", type=int, default=3)
    args = parser.parse_args()
    if not args.analyze_only:
        subprocess.run([ROOT / "tools/build-workload", "numa_bi_writers"], check=True)
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(simulate, CASES))
    rows = []
    lines = []
    for case in CASES:
        row, detail = analyze(case)
        rows.append(row)
        lines.extend(detail)
    for metric in (
        "owned_x",
        "owned_upgrade",
        "owned_fwd",
        "early_data",
        "im_recall",
        "sc_ok",
        "sc_failed",
        "sc_lost_inflight",
    ):
        assert any(row[metric] for row in rows), metric
    write_csv(RESULT, rows)
    write_csv(RESULT.with_name("numa-bi-writers-lines.csv"), lines)


if __name__ == "__main__":
    main()
