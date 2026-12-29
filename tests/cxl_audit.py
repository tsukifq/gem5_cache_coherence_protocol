#!/usr/bin/env python3
"""Check BI handshakes and measure retries using one synthetic device port."""

import argparse
import csv
import math
from collections import Counter
from pathlib import Path

import regression
from regression import OUT, ROOT, check_topology, controller_stats, simulate

CASES = {
    "fanout": ["--access-trace", ROOT / "tests/cxl/bi_fanout.trace"],
    "partial": ["--access-trace", ROOT / "tests/partial.trace"],
}
for latency in (1, 20):
    CASES[f"contention-{latency}"] = [
        "--access-trace",
        ROOT / "tests/cxl/bi_contention.trace",
        f"--cxl-latency={latency}",
    ]
for latency in (1, 5, 20, 80):
    for randomized in (False, True):
        name = f"{'random' if randomized else 'fixed'}-{latency}"
        CASES[name] = [
            "--rounds=1000",
            "--seed=937",
            f"--cxl-latency={latency}",
            *(["--randomize"] if randomized else []),
        ]
CASES["dram-20"] = [*CASES["random-20"], "--mem-type=DDR3_1600_8x8"]


def run(name, args, suite="cxl-bi"):
    return simulate(f"{suite}/{name}", "-n", "8", *args, mode="cxl", trace=True)


def transfers(trace, clock, fanout, legacy=False):
    """Pair each DMA request with its own completion, including all BI retries."""
    # MESIExTester permits one device operation at a time. A future
    # multi-initiator test must key this check by transaction and source.
    active = None
    completions = []
    replies = Counter()
    invalidated = set()
    acks = 0
    deferred = None
    host_ops = {"MemRd", "MemRdShared", "MemInv", "MemWr", "MemWrShared", "MemClnEvct"}
    for line in trace:
        fields = line.split()
        if len(fields) < 8:
            continue
        tick, cpu, machine, event, edge = fields[:5]
        addr = fields[7]
        if machine == "DMA" and event in ("ReadRequest", "WriteRequest"):
            if active is not None:
                raise AssertionError(f"Overlapping DMA requests: {line}")
            active = addr
            start = int(tick)
            read = event == "ReadRequest"
            pending = False
            committing = False
            granted = False
            completed = False
            retries = 0
            recalls = 0
            host_refill = False
            wait_host = False
            reserved = False
        elif machine == "DMA" and event in ("Ack", "Data"):
            if active != addr or not completed or read != (event == "Data"):
                raise AssertionError(f"Unexpected DMA completion: {line}")
            completions.append(((int(tick) - start) // clock, retries, recalls))
            active = None
        elif not legacy and machine == "L2Cache" and event == "BI":
            if addr != active or not pending or deferred:
                raise AssertionError(f"Unexpected BI at Home: {line}")
            if edge.startswith(("Grant", "SharedFwd")):
                deferred = {
                    "Grant>GrantBI": "GrantBI>RecallO",
                    "GrantS>GrantSBI": "GrantSBI>RecallS",
                    "SharedFwd>SharedFwdBI": "SharedFwdBI>RecallS",
                }.get(edge)
                if deferred is None:
                    raise AssertionError(f"BI should wait for installation: {line}")
        elif deferred and machine == "L2Cache" and addr == active:
            before, after = edge.split(">")
            if event == "Installed":
                if edge != deferred:
                    raise AssertionError(f"Recall lost priority at install: {line}")
                deferred = None
            elif before != after:
                raise AssertionError(f"Home changed ownership before install: {line}")
        elif fanout and machine == "L1Cache" and event == "Inv" and edge == "SS>I":
            if active != addr or read or not pending or cpu in invalidated:
                raise AssertionError(f"Unexpected private invalidation: {line}")
            invalidated.add(cpu)
        elif fanout and machine == "L2Cache" and edge.startswith("RecallS>"):
            acks += 1
            expected = "LastAck" if acks == 8 else "Ack"
            if (
                active != addr
                or not pending
                or acks > len(invalidated)
                or event != expected
            ):
                raise AssertionError(f"Unexpected invalidation acknowledgement: {line}")
        elif machine == "SnoopFilter":
            if (
                addr == active
                and event in host_ops
                and edge.split(">")[0] in ("I", "S", "A")
            ):
                if reserved:
                    raise AssertionError(f"Host bypassed a reserved access: {line}")
                wait_host = False
            if addr == active and edge == "I>RdA" and recalls and not granted:
                host_refill = True
            if edge in ("A>BI_A", "S>BI_S"):
                if (
                    active != addr
                    or pending
                    or committing
                    or granted
                    or reserved
                    or wait_host
                ):
                    raise AssertionError(f"Duplicate or unrelated BI: {line}")
                if recalls and not host_refill:
                    raise AssertionError(
                        f"Repeated recall without a host refill: {line}"
                    )
                pending = True
            elif event in ("Retry", "BIRspI", "BIRspData"):
                if active != addr or not pending or deferred:
                    raise AssertionError(f"Unmatched response: {line}")
                pending = False
                retries += int(event == "Retry")
                if event != "Retry":
                    recalls += 1
                    host_refill = False
                committing = event == "BIRspData"
                if not legacy:
                    wait_host = event == "Retry"
                    reserved = event == "BIRspI"
                    if reserved and not edge.endswith(">BI_Ready"):
                        raise AssertionError(f"Missing reservation: {line}")
                replies[event] += 1
                if fanout and event == "BIRspI" and acks != 8:
                    raise AssertionError(f"Early shared BI completion: {line}")
            elif edge == ("BI_WB>I" if legacy else "BI_WB>BI_Ready"):
                if active != addr or not committing or event != "MemoryAck":
                    raise AssertionError(f"Unexpected BI writeback: {line}")
                committing = False
                reserved = not legacy
            elif edge in (
                "I>DevRdI",
                "S>DevRdS",
                "I>DevWr",
                "BI_Ready>DevRdI",
                "BI_Ready>DevWr",
            ):
                if (
                    active != addr
                    or pending
                    or committing
                    or granted
                    or wait_host
                    or reserved != edge.startswith("BI_Ready>")
                    or read == edge.endswith(">DevWr")
                ):
                    raise AssertionError(f"Device access allowed too early: {line}")
                granted = True
                reserved = False
            elif edge in ("DevRdI>I", "DevRdS>S", "DevWr>I"):
                if (
                    active != addr
                    or not granted
                    or completed
                    or read != (event == "MemoryData")
                ):
                    raise AssertionError(f"Unexpected device memory response: {line}")
                completed = True
    if active is not None or not completions:
        raise AssertionError(f"Missing completion: {trace.name}")
    return completions, replies


def analyze(name, folder, stats, legacy=False):
    cfg = check_topology(folder, "cxl")
    if "MESI_Ex test completed" not in (folder / "run.log").read_text():
        raise AssertionError(f"Unsuccessful run in {folder}")
    clock = cfg["system.ruby.clk_domain"].getint("clock")
    with (folder / "protocol.trace").open() as trace:
        samples, replies = transfers(trace, clock, name == "fanout", legacy)
    reads = stats.get("DMA.ReadRequest", 0)
    writes = stats.get("DMA.WriteRequest", 0)
    if not (
        len(samples) == reads + writes == stats["Directory.DeviceAccess"]
        and reads == stats.get("DMA.Data", 0)
        and writes == stats.get("DMA.Ack", 0)
        and sum(replies.values()) == stats.get("L2Cache.BI", 0)
        and all(
            replies[k] == stats.get(f"SnoopFilter.{k}", 0)
            for k in ("BIRspI", "BIRspData", "Retry")
        )
        and replies["BIRspData"] == stats.get("SnoopFilter.BI_WB.MemoryAck", 0)
    ):
        raise AssertionError(f"Inconsistent event accounting in {folder}")
    if name == "fanout" and (
        stats.get("SnoopFilter.S.DeviceRead") != 1
        or stats.get("L2Cache.RecallS.Ack") != 7
        or stats.get("L2Cache.RecallS.LastAck") != 1
        or replies != Counter(BIRspI=1)
    ):
        raise AssertionError(
            "Expected clean read followed by one eight-way invalidation"
        )
    if name == "partial" and not replies["BIRspData"]:
        raise AssertionError("No recall of dirty data")
    delays, retries, recalls = zip(*samples)
    if not legacy and (
        max(recalls) > 1
        or stats.get("L2Cache.Grant.BI", 0) != stats.get("L2Cache.GrantBI.Installed", 0)
        or stats.get("L2Cache.GrantS.BI", 0)
        != stats.get("L2Cache.GrantSBI.Installed", 0)
        or stats.get("L2Cache.SharedFwd.BI", 0)
        != stats.get("L2Cache.SharedFwdBI.Installed", 0)
        or sum(recalls)
        != stats.get("SnoopFilter.BI_Ready.DeviceRead", 0)
        + stats.get("SnoopFilter.BI_Ready.DeviceWrite", 0)
    ):
        raise AssertionError(f"Unmatched or repeated reserved access in {folder}")
    attempts = sum(replies.values())
    return {
        "case": name,
        "one_way_cycles": cfg["system.ruby.sf"].getint("cxl_latency"),
        "randomized": cfg["system.ruby"].getboolean("randomization"),
        "memory": cfg["system.mem_ctrls"]["type"],
        "device_reads": reads,
        "device_writes": writes,
        "bi_attempts": attempts,
        "data_replies": replies["BIRspData"],
        "clean_replies": replies["BIRspI"],
        "retry": replies["Retry"],
        "retry_pct": round(100 * replies["Retry"] / attempts, 2) if attempts else 0,
        "bi_during_grant": stats.get("L2Cache.Grant.BI", 0)
        + stats.get("L2Cache.GrantS.BI", 0),
        "requests_retried": sum(v > 0 for v in retries),
        "max_retries": max(retries),
        "requests_recalled": sum(v > 0 for v in recalls),
        "requests_recalled_twice_or_more": sum(v >= 2 for v in recalls),
        "max_recalls": max(recalls),
        "dma_p99_cycles": sorted(delays)[math.ceil(len(delays) * 0.99) - 1],
        "dma_max_cycles": max(delays),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument(
        "--baseline",
        type=Path,
        metavar="OLD_GEM5_DEBUG",
        help="Run or check the old Retry-only protocol",
    )
    args = parser.parse_args()
    suite = "cxl-audit" if args.baseline else "cxl-bi"
    if args.baseline:
        regression.EXE = args.baseline.resolve()
    rows = []
    for name, flags in CASES.items():
        if args.analyze_only:
            folder = OUT / suite / name
            stats = controller_stats(folder)
        else:
            folder, stats = run(name, flags, suite)
        rows.append(analyze(name, folder, stats, legacy=bool(args.baseline)))
    with (OUT / suite / "summary.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
