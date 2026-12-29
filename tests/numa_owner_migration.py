#!/usr/bin/env python3
"""Paired Owned vs negotiated owner migration with fixed ccNUMA hardware."""

import argparse
import csv
import json
import re
import subprocess
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

from numa_compare import CASES, EX, ROOT, run
from numa_donors import timing_control
from numa_migration import write_csv
from numa_owned import RESULT as PREVIOUS
from numa_owned import measure
from numa_owner_migration_packets import check_packets

OUT = ROOT / ".build/numa-owner-migration"
RESULT = ROOT / "results/numa-owner-migration.csv"
LINEAR = ("owned", "migrate")
HASHED = ("xor-owned", "xor-migrate")


def simulate(job):
    case, mode = job
    print(case, mode, flush=True)
    for loader in (True, False):
        run(
            (EX, case),
            root=OUT / mode,
            loader=loader,
            local_c2c=True,
            index_mode="xor" if mode in HASHED else "baseline",
            owned=True,
            owner_migration=mode.endswith("migrate"),
        )


def control(job, analyze_only=False):
    timing_control(
        job,
        analyze_only,
        out=OUT,
        index_mode="baseline",
        owned=True,
        owner_migration=job[1] == "migrate",
    )


def compare(job):
    case, modes, reference = job
    rows = []
    for mode in modes:
        migration = mode.endswith("migrate")
        identity, row = measure(case, mode, out=OUT, migration_pair=True)
        folder = OUT / mode / EX / case
        log = (folder / "run.log").read_text()
        start, end = map(int, re.search(r"ROI start=(\d+) end=(\d+)", log).groups())
        row.update(check_packets(folder / "events.trace", start, end, row))
        if not rows:
            expected = identity
        assert identity == expected, (case, mode)
        if not migration:
            if reference:
                with PREVIOUS.open() as stream:
                    (prior,) = (
                        r
                        for r in csv.DictReader(stream)
                        if r["workload"] == case and r["policy"] == mode
                    )
                for key in prior:
                    if key != "speedup" and not key.endswith("_delta"):
                        assert str(row[key]) == prior[key], (
                            case,
                            key,
                            row[key],
                            prior[key],
                        )
            baseline = row
        row["speedup"] = round(baseline["cycles"] / row["cycles"], 6)
        for key in (
            "cycles",
            "remote_reads",
            "writes",
            "dram_write_bursts",
            "link_bytes",
            "cross_c2c",
            "cross_private_putx",
        ):
            row[key + "_delta"] = row[key] - baseline[key]
        rows.append(row)
    return rows


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--with-xor", action="store_true")
    parser.add_argument("--timing-control", action="store_true")
    parser.add_argument("--check-reference", action="store_true")
    args = parser.parse_args()
    modes = LINEAR + (HASHED if args.with_xor else ())
    if not args.analyze_only:
        for case in CASES:
            subprocess.run([ROOT / "tools/build-workload", f"numa-{case}"], check=True)
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(simulate, [(c, m) for m in modes for c in CASES]))
    if args.timing_control:
        with ThreadPoolExecutor(args.jobs) as pool:
            list(
                pool.map(
                    lambda j: control(j, args.analyze_only),
                    [(c, m) for m in LINEAR for c in CASES],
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
    write_csv(RESULT, rows)
    template = (ROOT / "tests/numa_owner_migration.html").read_text()
    RESULT.with_suffix(".html").write_text(
        template.replace("__ROWS__", json.dumps(rows))
    )


if __name__ == "__main__":
    main()
