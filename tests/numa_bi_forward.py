#!/usr/bin/env python3
"""Pair the two SF read paths and audit the recalled data at the wire boundary."""

import argparse
import re
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from statistics import mean

from benchmarks import counters
from cxl_multi import audit_port, guest
from numa import CLOCK
from numa_migration import write_csv
from numa_owner_migration_packets import data
from numa_unified import (
    BASE,
    CASES,
    ROOT,
    config,
    device,
    published,
    simulate,
)
from numa_unified import OUT as CONTROL

OUT = ROOT / ".build/numa-bi-forward"
RESULT = ROOT / "results/numa-bi-forward.csv"
MEM = "system.mem_ctrls2."


def snapshot(root, case):
    folder = root / case.name
    log = (root / (case.name + ".log")).read_text()
    assert "exiting with last active thread context (code 0)" in log
    events = re.findall(
        r"^(?:MULTI |MIXED |UNIFIED |Exit at tick |.*info: CXL ).*$", log, re.MULTILINE
    )
    cfg = (folder / "config.ini").read_text().replace(str(folder) + "/fs/", "/fs/")
    stats = {
        k: v
        for k, v in counters((folder / "stats.txt").read_text()).items()
        if not k.startswith("host")
    }
    return cfg, (folder / "elf.sha256").read_text().strip(), events, stats


def packets(path):
    # Parse enqueue only. A parked BI message will also produce Requeue,
    # Peek and Dequeue lines. None of those is a second link transfer.
    queues = defaultdict(lambda: defaultdict(deque))
    events = defaultdict(list)
    counts = Counter()
    with path.open() as trace:
        for row in trace:
            if " SnoopFilter " in row:
                f = row.split()
                if f[2] != "SnoopFilter":
                    continue
                tick, event, edge, line = int(f[0]), f[3], f[4], int(f[7][:-1], 16)
                before, after = edge.split(">")
                if before != after:
                    events[line].append((tick, event, before, after))
            elif ": Enqueue arrival_time:" in row:
                f = row.split()
                port = f[1].split(".")[-1].rstrip(":")
                if port not in {
                    "toBackend",
                    "deviceResponses",
                    "fromClient",
                    "toClient",
                }:
                    continue
                kind = f[14]
                if port == "toBackend" and kind != "BIRspData":
                    continue
                tick, arrival, line = (
                    int(f[0][:-1]),
                    int(f[4][:-1]),
                    int(f[11][:-1], 16),
                )
                assert line >= BASE
                if port != "toBackend":
                    assert arrival == tick + CLOCK
                if port == "deviceResponses":
                    assert "Sender = SnoopFilter-0" in row
                    assert ("MessageSize = Response_Data" in row) == (kind == "DATA")
                counts[port, kind] += 1
                queues[line][port].append((tick, arrival, kind, data(row)))
    assert set(queues).issubset(events)
    return queues, events, counts


def verify(path, forward, stats, case):
    queues, events, counts = packets(path)
    timings = []
    forwarded = payload = bi = 0
    versions = Counter()
    for line, steps in events.items():
        q = queues[line]
        state = "I"
        start = saved = acked = reading = None
        for tick, event, before, after in steps:
            assert before == state
            state = after
            if after in ("BI_A", "BI_S", "BI_Read"):
                bi += 1
                assert start is saved is None
                reading = event in ("ReadRecall", "DeviceRead")
                assert reading or event == "DeviceWrite"
                assert (after == "BI_Read") == bool(reading and forward)
                start = tick
            if event in ("Retry", "BIRspI"):
                assert start is not None and saved is None
                start = None
            if event == "BIRspData":
                assert start is not None and saved is None
                sent, at, kind, saved = q["toBackend"].popleft()
                assert (
                    sent >= start
                    and sent + case.latency * CLOCK == at <= tick
                    and kind == event
                )
                assert after == ("BI_ReadWB" if reading and forward else "BI_WB")
            if after in (
                "RdA",
                "RdS",
                "DevRdI",
                "DevRdS",
                "WrS",
                "WrI",
                "BI_WB",
                "BI_ReadWB",
                "DevWr",
            ):
                sent, _, kind, block = q["fromClient"].popleft()
                assert tick == sent
                if after in ("BI_WB", "BI_ReadWB"):
                    assert block == saved
                if after in ("RdA", "RdS", "DevRdI", "DevRdS"):
                    assert kind == "MEMORY_READ"
                    if saved is not None:
                        assert (
                            reading
                            and not forward
                            and acked is not None
                            and after == "DevRdI"
                        )
                else:
                    assert kind == "MEMORY_WB"
            if event in ("MemoryAck", "MemoryData"):
                _, at, kind, block = q["toClient"].popleft()
                assert at <= tick and kind == (
                    "MEMORY_WB" if event == "MemoryAck" else "MEMORY_READ"
                )
                if before in ("BI_WB", "BI_ReadWB"):
                    assert saved is not None and acked is None
                    acked = tick
            if before in ("DevRdI", "DevRdS", "DevWr", "BI_Forward"):
                sent, arrival, kind, block = q["deviceResponses"].popleft()
                assert sent == tick and kind == ("ACK" if before == "DevWr" else "DATA")
                if not case.legacy and line >= BASE + 1024 and kind == "DATA":
                    lane = (line - BASE - 1024) // 64
                    assert 0 <= lane < 4
                    assert block == published(2 * versions[lane] + 1, lane).hex()
                    versions[lane] += 1
                if event == "ForwardData":
                    assert (
                        reading
                        and forward
                        and saved is not None
                        and before == "BI_Forward"
                    )
                    forwarded += 1
                if saved is not None:
                    assert start < acked <= tick
                    assert reading == (kind == "DATA")
                    if reading:
                        assert block == saved and (event == "ForwardData") == forward
                        timings.append((arrival - start) / CLOCK)
                        payload += line >= BASE + 1024
                    start = saved = acked = None
        assert state in ("I", "S", "A") and saved is start is acked is None
        assert all(not messages for messages in q.values())
    assert timings and forwarded == (len(timings) if forward else 0)
    if not case.legacy:
        assert versions == {i: (case.rounds + 1) // 2 for i in range(4)}
    assert counts["fromClient", "MEMORY_READ"] == stats[MEM + "readReqs"]
    assert counts["fromClient", "MEMORY_WB"] == stats[MEM + "writeReqs"]
    return {
        "bi_attempts": bi,
        "bi_with_data": counts["toBackend", "BIRspData"],
        "recalled_reads": len(timings),
        "recalled_payload_reads": payload,
        "forwarded": forwarded,
        "read_bi_cycles": round(mean(timings), 3),
    }


def analyze(root, case, forward):
    folder = root / case.name
    cfg, sha, events, stats = snapshot(root, case)
    assert (cfg, sha, events, stats) == snapshot(root / "control", case), (
        case.name,
        forward,
    )
    key = f"bi_read_forward={str(forward).lower()}"
    assert cfg.count(key) == 1
    config(case, folder, stats)
    log = (root / (case.name + ".log")).read_text()
    if case.legacy:
        _, _, pa = guest(case, root)
        batch, _ = audit_port(case, log, pa, CLOCK)
    else:
        batch, _ = device(case, log)
    reads = [(p.returned - p.issued) / CLOCK for p in batch if p.read]
    cycles = int(re.search(r"Exit at tick (\d+)", log)[1]) // CLOCK
    row = dict(
        case=case.name,
        policy=case.policy,
        xor=int(case.xor),
        forward=int(forward),
        cycles=cycles,
        dma_read_cycles=round(mean(reads), 3),
        **verify(folder / "raw.trace", forward, stats, case),
    )
    for k in (
        "readReqs",
        "writeReqs",
        "servicedByWrQ",
        "mergedWrBursts",
        "dram.readBursts",
        "dram.writeBursts",
    ):
        row[k] = stats[MEM + k]
    row["sha256"] = sha
    return (cfg.replace(key, "bi_read_forward=*"), sha), row


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--jobs", type=int, default=3)
    args = parser.parse_args()
    # The matching baseline and its untraced replica are generated by numa_unified.py.
    if not args.analyze_only:

        def run(case):
            for trace in (True, False):
                simulate(case, trace, OUT, True)

        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(run, CASES))
    rows = []
    for case in CASES:
        base, a = analyze(CONTROL, case, False)
        enabled, b = analyze(OUT, case, True)
        assert base == enabled, case.name
        rows.extend((a, b))
        print(case.name, a["cycles"], b["cycles"], b["forwarded"])
    write_csv(RESULT, rows)


if __name__ == "__main__":
    main()
