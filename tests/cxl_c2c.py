#!/usr/bin/env python3
"""Paired CXL runs with shared forwarding off/on and BI ordering checks."""

import argparse
import csv
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from benchmarks import counters
from cxl_audit import CASES
from cxl_compare import measure
from cxl_pressure import check_hosts, write_streams, write_trace
from regression import ROOT, check_topology, controller_stats, simulate

OUT = ROOT / ".build/cxl-c2c"
SETTLE = 2_000_000
MODES = ("off", "on")


def cases():
    for workload in ("bi_forward", "bi_forward_races"):
        for latency in (20, 1):
            yield (
                "directed",
                f"{workload}-{latency}",
                [
                    "--access-trace",
                    ROOT / "tests/cxl" / f"{workload}.trace",
                    f"--cxl-latency={latency}",
                ],
            )
    for name, args in CASES.items():
        yield "audit", name, args
    for suite in ("pressure", "streams"):
        for latency in (1, 20):
            for randomized in (False, True):
                name = f"{'random' if randomized else 'fixed'}-{latency}"
                yield (
                    suite,
                    name,
                    [
                        "--stream-trace" if suite == "streams" else "--access-trace",
                        OUT / f"{suite}.trace",
                        f"--cxl-latency={latency}",
                        *(["--randomize"] if randomized else []),
                    ],
                )


def run(case):
    suite, name, flags = case
    for mode in MODES:
        simulate(
            OUT / suite / name / mode,
            "-n",
            "8",
            *flags,
            f"--settle-ticks={SETTLE}",
            *(["--shared-c2c"] if mode == "on" else []),
            mode="cxl",
            trace=True,
        )


def simulate_all(jobs):
    OUT.mkdir(exist_ok=True, parents=True)
    write_trace(OUT / "pressure.trace", 128)
    write_streams(OUT / "streams.trace", 128)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        list(pool.map(run, cases()))


@dataclass
class Forward:
    donor: str = ""
    reader: str = ""
    crossed: bool = False
    recalling: bool = False
    invalidated: set = field(default_factory=set)
    acks: int = 0
    last_ack: bool = False


def check_forwards(trace, minimal=False):
    """Track each shared transfer, including the BI before/during/after data."""
    active = {}
    holders = Counter()
    counts = Counter()
    for line in trace:
        f = line.split()
        if len(f) < 8:
            continue
        _, cpu, machine, event, edge = f[:5]
        addr = f[7]
        tx = active.get(addr)
        if machine == "L2Cache":
            # A downgrade creates two holders. Subsequent readers add
            # one, while each accepted non-last PUT removes one.
            if edge == "O>Downgrade":
                holders[addr] = 2
            elif event == "PutShared" and edge == "S>S":
                holders[addr] -= 1
            if event == "ForwardShared":
                if tx or edge != "S>SharedFwd" or holders[addr] < 1:
                    raise AssertionError(f"Invalid start of forwarding: {line}")
                active[addr] = Forward()
                counts["forwards"] += 1
                continue
        if tx is None:
            if machine == "L1Cache" and event == "ReadShared":
                raise AssertionError(f"Unsolicited donor: {line}")
            continue
        if machine == "L1Cache" and event == "ReadShared":
            src, dst = edge.split(">")
            if (
                tx.donor
                or src != dst
                or src not in ("S", "SS", "SM", "S_IL0", "M_I", "SINK_WB_ACK")
            ):
                raise AssertionError(f"Invalid donor: {line}")
            tx.donor = cpu
            counts["donor_" + src] += 1
        elif machine == "L1Cache" and event == "DataS_fromL1":
            if not tx.donor or cpu == tx.donor or tx.reader or edge != "IS>S":
                raise AssertionError(f"Invalid shared delivery: {line}")
            tx.reader = cpu
        elif machine == "L2Cache" and event == "BI":
            if tx.crossed or edge != "SharedFwd>SharedFwdBI":
                raise AssertionError(f"Unexpected BI during forwarding: {line}")
            tx.crossed = True
            counts["bi_overlap"] += 1
            phase = (
                "after_data"
                if tx.reader
                else "in_flight"
                if tx.donor
                else "before_data"
            )
            counts[phase] += 1
        elif machine == "L2Cache" and event == "Installed":
            want = "SharedFwdBI>RecallS" if tx.crossed else "SharedFwd>S"
            if not tx.reader or tx.recalling or edge != want:
                raise AssertionError(f"Missing delivery or lost BI: {line}")
            holders[addr] += 1
            if tx.crossed:
                tx.recalling = True
            else:
                del active[addr]
        elif (
            machine == "L1Cache"
            and event == "Inv"
            and edge.split(">")[0]
            in ("I", "SS", "EE", "MM", "M_I", "IS", "IS_I", "IM", "SINK_WB_ACK")
        ):
            if not tx.recalling or cpu in tx.invalidated:
                raise AssertionError(f"Early or duplicate invalidation: {line}")
            tx.invalidated.add(cpu)
        elif machine == "L2Cache" and event in ("Ack", "LastAck"):
            tx.acks += 1
            last = tx.acks == holders[addr]
            if (
                not tx.recalling
                or tx.last_ack
                or tx.acks > len(tx.invalidated)
                or last != (event == "LastAck")
                or edge != ("RecallS>I" if last else "RecallS>RecallS")
            ):
                raise AssertionError(f"Invalid BI acknowledgement: {line}")
            tx.last_ack = last
        elif machine == "SnoopFilter" and event in ("Retry", "BIRspI", "BIRspData"):
            if (
                not tx.last_ack
                or edge != "BI_S>BI_Ready"
                or event != "BIRspI"
                or len(tx.invalidated) != tx.acks
                or not {tx.reader, tx.donor} <= tx.invalidated
            ):
                raise AssertionError(f"Incomplete BI after forwarding: {line}")
            if minimal and (tx.reader != "2" or tx.invalidated != {"0", "1", "2"}):
                raise AssertionError(f"Missing original holder or new reader: {line}")
            counts["overlap_invalidations"] += tx.acks
            del active[addr]
    if active:
        raise AssertionError(f"Forward or recall did not finish: {active}")
    if minimal and counts["bi_overlap"] != 1:
        raise AssertionError("The directed BI did not race the new sharer")
    return counts


def host_traffic(cfg, raw):
    """Count deliveries once at destination leaves, including each multicast copy."""
    net = "system.ruby.network"
    if cfg[net]["topology"] != "Crossbar":
        raise AssertionError("Expected the Ruby crossbar")
    count = size = data = 0
    nodes = {f"system.ruby.l1_cntrl{i}" for i in range(8)} | {"system.ruby.home"}
    for link in cfg[net]["ext_links"].split():
        node = cfg[link]["ext_node"]
        if node not in nodes:
            continue
        nodes.remove(node)
        router = cfg[cfg[link]["int_node"]].getint("router_id")
        port = f"{net}.routers{router}.throttle00."
        queues = (
            ("requests", "responses", "unblocks")
            if node == "system.ruby.home"
            else ("requestFromL2", "responseFromL2")
        )
        received = sum(raw.get(f"{node}.{q}.m_msg_count", 0) for q in queues)
        if received != raw[port + "total_msg_count"]:
            raise AssertionError(f"Host network did not drain at {node}")
        count += received
        size += raw[port + "total_msg_bytes"]
        data += raw[port + "total_data_msg_bytes"]
    if nodes or size != 8 * count + data or data % 64:
        raise AssertionError("Unexpected network endpoints or message sizes")
    return {"host_messages": count, "host_bytes": size, "host_data_bytes": data}


def link_traffic(stats, raw):
    # Successful SF transitions only. A parked request may be replayed,
    # and BI writebacks carry data even when the host copy was clean.
    s = Counter(stats)
    shared = s["SnoopFilter.S.MemRdShared"]
    reads = shared + s["SnoopFilter.I.MemRd"] + s["SnoopFilter.S.MemRd"]
    writes = s["SnoopFilter.A.MemWr"] + s["SnoopFilter.A.MemWrShared"]
    returns = s["SnoopFilter.BIRspData"]
    ctl = (
        s["SnoopFilter.S.MemInv"]
        + s["SnoopFilter.S.MemClnEvct"]
        + s["SnoopFilter.A.MemClnEvct"]
    )
    tx = raw["system.ruby.home.toBackend.m_msg_count"]
    rx = raw["system.ruby.home.fromBackend.m_msg_count"]
    if not (
        shared == s["L2Cache.S.GetS"]
        and tx == rx == reads + writes + ctl + s["L2Cache.BI"]
        and s["L2Cache.Data"] == reads
        and s["L2Cache.Cmp"] == writes + ctl
        and s["SnoopFilter.MemoryData"] == reads + s["DMA.ReadRequest"]
        and s["SnoopFilter.MemoryAck"] == writes + returns + s["DMA.WriteRequest"]
        and s["Directory.MemoryRequest"]
        == s["Directory.MemoryResponse"]
        == s["SnoopFilter.MemoryData"] + s["SnoopFilter.MemoryAck"]
    ):
        raise AssertionError("CXL or backend message accounting mismatch")
    return {
        "mem_rd_shared": shared,
        "host_line_reads": reads,
        "host_writebacks": writes,
        "backend_accesses": s["Directory.MemoryRequest"],
        "cxl_messages": tx + rx,
        "cxl_payload_bytes": 64 * (reads + writes + returns),
        "private_invalidations": sum(
            s[f"L1Cache.{st}.Inv::total"]
            for st in ("I", "SS", "EE", "MM", "M_I", "IS", "IS_I", "IM", "SINK_WB_ACK")
        ),
    }


def result(suite, name, mode):
    folder = OUT / suite / name / mode
    cfg = check_topology(folder, "cxl")
    on = mode == "on"
    if cfg["system.ruby.home"].getboolean("shared_c2c") != on:
        raise AssertionError(f"Unexpected C2C setting in {folder}")
    row = measure(suite, mode, folder, case=name)
    raw = counters((folder / "stats.txt").read_text())
    stats = Counter(controller_stats(folder))
    log = (folder / "run.log").read_text()
    end = int(re.search(r"Exit at tick (\d+) - MESI_Ex test completed", log)[1])
    if raw["simTicks"] != end + SETTLE or f"Settled at tick {end + SETTLE}" not in log:
        raise AssertionError(f"Incomplete settling interval in {folder}")
    row["elapsed_cycles"] = end / cfg["system.ruby.clk_domain"].getint("clock")
    if suite == "pressure":
        check_hosts(folder, 128, False)
    row.update(host_traffic(cfg, raw))
    row.update(link_traffic(stats, raw))
    with (folder / "protocol.trace").open() as trace:
        counts = check_forwards(trace, on and name.startswith("bi_forward-"))
    if not (
        counts["forwards"]
        == stats["L2Cache.S.ForwardShared"]
        == stats["L1Cache.ReadShared::total"]
        == stats["L2Cache.SharedFwd.Installed"] + stats["L2Cache.SharedFwdBI.Installed"]
        and counts["bi_overlap"] == stats["L2Cache.SharedFwd.BI"]
        and counts["bi_overlap"]
        == counts["before_data"] + counts["in_flight"] + counts["after_data"]
        and counts["forwards"] + stats["L2Cache.O.GetS"]
        == stats["L1Cache.DataS_fromL1::total"]
        and (not on or stats["SnoopFilter.MemRdShared"] == 0)
        and (on or not counts["forwards"])
    ):
        raise AssertionError(f"Unmatched C2C requests or memory fallback in {folder}")
    for key in (
        "forwards",
        "bi_overlap",
        "before_data",
        "in_flight",
        "after_data",
        "overlap_invalidations",
        "donor_SM",
        "donor_M_I",
    ):
        row[key] = counts[key]
    return row


def compare(case):
    suite, name, _ = case
    configs = []
    for mode in MODES:
        path = OUT / suite / name / mode
        ini = (path / "config.ini").read_text().replace(str(path), "<out>")
        configs.append(re.sub(r"(?m)^shared_c2c=(true|false)$", "", ini))
    if configs[0] != configs[1]:
        raise AssertionError(f"Different configuration or input in {suite}/{name}")
    rows = [result(suite, name, m) for m in MODES]
    for key in ("host_completed", "device_reads", "device_writes"):
        if rows[0][key] != rows[1][key]:
            raise AssertionError(f"Different {key} for {suite}/{name}")
    return rows


def write_results(rows):
    template = (ROOT / "tests/cxl_c2c.html").read_text()
    (OUT / "comparison.html").write_text(
        template.replace("__MEASUREMENTS__", json.dumps(rows, ensure_ascii=False))
    )
    with (OUT / "comparison.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    if not args.analyze_only:
        simulate_all(args.jobs)
    rows = [row for case in cases() for row in compare(case)]
    for key in ("before_data", "in_flight", "after_data", "donor_M_I", "donor_SM"):
        if not any(row[key] for row in rows):
            raise AssertionError(f"Missing coverage: {key}")
    write_results(rows)
    print(
        f"Verified {len(rows) // 2} paired CXL cases, "
        f"{sum(r['forwards'] for r in rows)} transfers, "
        f"{sum(r['bi_overlap'] for r in rows)} overlapping BI requests."
    )


if __name__ == "__main__":
    main()
