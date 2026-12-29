#!/usr/bin/env python3
"""Three-way comparison of dirty owner eviction on dual-socket DRAM."""

import argparse
import csv
import json
import re
import subprocess
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

from numa_compare import CASES, CLOCK, EX, ROOT, SPLIT, run
from numa_donors import timing_control
from numa_migration import write_csv
from numa_owned import measure
from numa_owned_audit import DECISION_FIELDS
from numa_owner_migration import RESULT as PREVIOUS
from numa_owner_migration_packets import check_packets

OUT = ROOT / ".build/numa-selective"
RESULT = ROOT / "results/numa-selective.csv"
LINEAR = ("owned", "migrate", "selective")
HASHED = tuple("xor-" + m for m in LINEAR)
EXTRA = ("latency1", "latency4")
METRICS = (
    "cycles",
    "remote_reads",
    "writes",
    "dram_write_bursts",
    "link_bytes",
    "cross_c2c",
    "cross_private_putx",
)


def settings(mode):
    assert mode in LINEAR + HASHED + EXTRA
    latency = int(mode[-1]) if mode in EXTRA else 2 if mode.endswith("selective") else 0
    return {
        "index_mode": "xor" if mode in HASHED else "baseline",
        "owned": True,
        "owner_migration": not mode.endswith("owned"),
        "decision_latency": latency,
    }


def simulate(job):
    case, mode = job
    for loader in (True, False):
        run(
            (EX, case), root=OUT / mode, loader=loader, local_c2c=True, **settings(mode)
        )
    print("Completed", case, mode, flush=True)


def control(job, analyze_only=False):
    timing_control(job, analyze_only, out=OUT, **settings(job[1]))


def metadata(config):
    """Logical cost of one policy bit per physical directory line."""
    line_size = int(config["system"]["cache_line_size"])
    bits = 0
    for i in range(2):
        home = config[f"system.ruby.home{i}"]
        start, end = map(int, home["addr_ranges"].split(":"))
        assert (start, end) == (i * SPLIT, (i + 1) * SPLIT)
        assert (end - start) % line_size == 0
        bits += (end - start) // line_size
    return bits


def previous(row):
    """Require the old A/B pair, including application and traffic counters."""
    with PREVIOUS.open() as stream:
        (old,) = (
            r
            for r in csv.DictReader(stream)
            if (r["workload"], r["policy"]) == (row["workload"], row["policy"])
        )
    for k in old:
        assert str(row[k]) == old[k], (
            row["workload"],
            row["policy"],
            k,
            row[k],
            old[k],
        )


def measure_one(case, mode):
    latency = settings(mode)["decision_latency"]
    identity, row = measure(
        case,
        mode,
        out=OUT,
        migration_pair=True,
        selective_run=True,
        decision_latency=latency,
    )
    row["decision_latency"] = latency
    row["history_bits"] = metadata(identity[0]) if latency else 0
    if not latency:
        row.update(dict.fromkeys(DECISION_FIELDS.split(), 0))
    folder = OUT / mode / EX / case
    log = (folder / "run.log").read_text()
    start, end = map(int, re.search(r"ROI start=(\d+) end=(\d+)", log).groups())
    row.update(check_packets(folder / "events.trace", start, end, row))
    if latency:
        assert row["decision_count"] > 0
        assert row["decision_total_cycles"] >= latency * row["decision_count"]
        assert not row["migration_again"]
    assert row["owned"] and not row["downgrade_writes"]
    assert row["link_bytes"] == 8 * row["link_control"] + 72 * row["link_data"]
    return identity, row


def compare(job):
    case, modes, reference = job
    rows = []
    for mode in modes:
        identity, row = measure_one(case, mode)
        if not rows:
            expected = identity
        # Same hardware (except verified switches), physical pages, executable
        # and results even between the two indexing methods.
        assert identity == expected, (case, mode)
        if mode.endswith("owned"):
            base = row
        if mode.endswith("migrate"):
            unconditional = row
        row["speedup"] = round(base["cycles"] / row["cycles"], 6)
        for k in METRICS:
            row[k + "_delta"] = row[k] - base[k]
        if reference and not row["decision_latency"]:
            previous(row)
        rows.append(row)
        if row["decision_latency"] and mode not in EXTRA:
            for current in rows[-3:]:
                current["speedup_vs_migrate"] = round(
                    unconditional["cycles"] / current["cycles"], 6
                )
                for k in METRICS:
                    current[k + "_vs_migrate"] = current[k] - unconditional[k]
    return rows


def sensitivity(main_rows):
    """Compare LU at 1, 2 and 4 cycles without changing its placement or kernel."""
    identity, default = measure_one("lu", "selective")
    published = next(
        r for r in main_rows if r["workload"] == "lu" and r["policy"] == "selective"
    )
    for k, v in default.items():
        assert str(v) == str(published[k]), k
    rows = [default]
    for mode in EXTRA:
        other, row = measure_one("lu", mode)
        assert other == identity
        rows.append(row)
    rows.sort(key=lambda r: r["decision_latency"])
    write_csv(RESULT.with_name("numa-selective-latency.csv"), rows)
    return rows


def lu_handoffs(rows):
    """Measure reuse between consecutive successful adoptions in linear LU.

    Reconstruct from the beginning, even for phases spanning the ROI. A
    ReadShared is a private cache supplying a peer, not a local CPU load.
    """
    folder = OUT / "migrate" / EX / "lu"
    log = (folder / "run.log").read_text()
    start, end = map(int, re.search(r"ROI start=(\d+) end=(\d+)", log).groups())
    phase, transactions, report = {}, {}, []
    with (folder / "events.trace").open() as trace:
        for line in trace:
            if " L2Cache " not in line and " ReadShared " not in line:
                continue
            if ", line " not in line:
                continue
            tick, node, machine, event, edge, _, _, addr, *tag = line.split()
            addr = addr[:-1]
            if machine == "L1Cache" and event == "ReadShared" and addr in phase:
                record = phase[addr]
                record["forwards"] += 1
                record["from_owner"] += int(node) == record["new_owner"]
            if machine != "L2Cache":
                continue
            if event == "DirtyOwner":
                assert addr not in phase
            elif event == "Migrate":
                transactions[addr] = int(tick), int(tag[0].split(":")[0].split("=")[1])
            elif event == "KeepOwner":
                del transactions[addr]
            elif event == "Adopted":
                sent, old = transactions.pop(addr)
                previous = phase.get(addr)
                if previous:
                    assert old == previous["new_owner"]
                elapsed = sent // CLOCK - previous["adopted"] if previous else ""
                record = {
                    "pa": addr,
                    "ordinal": previous["ordinal"] + 1 if previous else 1,
                    "old_owner": old,
                    "new_owner": int(tag[0].split("=")[1]),
                    "migrate": sent // CLOCK,
                    "adopted": int(tick) // CLOCK,
                    "cycles_since_previous_to_migrate": elapsed,
                    "previous_peer_forwards": previous["forwards"] if previous else "",
                    "previous_owner_forwards": previous["from_owner"]
                    if previous
                    else "",
                }
                if start < int(tick) <= end:
                    report.append(record)
                phase[addr] = {
                    "new_owner": record["new_owner"],
                    "ordinal": record["ordinal"],
                    "adopted": record["adopted"],
                    "forwards": 0,
                    "from_owner": 0,
                }
            elif edge in (
                "Owned>Grant",
                "Owned>OwnedX",
                "Owned>OwnedUpgrade",
                "Owned>V",
            ):
                phase.pop(addr, None)
    assert not transactions
    ref = next(r for r in rows if r["workload"] == "lu" and r["policy"] == "migrate")
    for i, field in enumerate(("phase_first", "phase_second", "phase_later"), 1):
        assert sum(min(3, r["ordinal"]) == i for r in report) == int(ref[field])
    if report:
        write_csv(RESULT.with_name("numa-selective-lu.csv"), report)


def publish(rows, delays=()):
    lu_handoffs(rows)
    write_csv(RESULT, rows)
    template = (ROOT / "tests/numa_selective.html").read_text()
    RESULT.with_suffix(".html").write_text(
        template.replace("__ROWS__", json.dumps(rows)).replace(
            "__DELAYS__", json.dumps(delays)
        )
    )


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--with-xor", action="store_true")
    parser.add_argument(
        "--timing-control",
        action="store_true",
        help="Repeat all linear runs without tracing",
    )
    parser.add_argument(
        "--check-reference",
        action="store_true",
        help="Check both old modes against the last report",
    )
    parser.add_argument(
        "--sensitivity",
        action="store_true",
        help="Also vary decision latency on linear LU",
    )
    args = parser.parse_args()
    modes = LINEAR + (HASHED if args.with_xor else ())
    jobs = [(c, m) for m in modes for c in CASES]
    if args.sensitivity:
        jobs.extend(("lu", m) for m in EXTRA)
    if not args.analyze_only:
        for case in CASES:
            subprocess.run([ROOT / "tools/build-workload", f"numa-{case}"], check=True)
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(simulate, jobs))
    if args.timing_control:
        with ThreadPoolExecutor(args.jobs) as pool:
            list(
                pool.map(
                    lambda j: control(j, args.analyze_only),
                    [(c, m) for c, m in jobs if m in LINEAR],
                )
            )
    with ProcessPoolExecutor(min(args.jobs, len(CASES))) as pool:
        rows = [
            r
            for group in pool.map(
                compare, [(c, modes, args.check_reference) for c in CASES]
            )
            for r in group
        ]
    publish(rows, sensitivity(rows) if args.sensitivity else ())


if __name__ == "__main__":
    main()
