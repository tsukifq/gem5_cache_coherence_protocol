#!/usr/bin/env python3
"""Compare four dirty-owner eviction policies on two DRAM sockets."""

import argparse
import csv
import json
import re
import subprocess
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

from numa_compare import CASES, EX, ROOT, run
from numa_donors import timing_control
from numa_migration import write_csv
from numa_owned import measure
from numa_owned_audit import DECISION_FIELDS, LRU_FIELDS
from numa_owner_migration_packets import check_packets
from numa_selective import METRICS, metadata
from numa_selective import OUT as OLD
from numa_selective import RESULT as REFERENCE

OUT = ROOT / ".build/numa-lru"
RESULT = ROOT / "results/numa-lru.csv"
LINEAR = ("owned", "migrate", "selective", "lru")
HASHED = tuple("xor-" + k for k in LINEAR)
EXTRA = ("no-veto", "candidate1", "candidate4")


def settings(mode):
    assert mode in LINEAR + HASHED + EXTRA
    decision = mode.endswith(("lru", "selective")) or mode in EXTRA
    lookup = mode.endswith("lru") or mode in EXTRA
    delay = 2 if lookup else 0
    if mode.startswith("candidate"):
        delay = int(mode[-1])
    return {
        "owned": True,
        "index_mode": "xor" if mode.startswith("xor") else "baseline",
        "owner_migration": not mode.endswith("owned"),
        "decision_latency": 2 if decision else 0,
        "lru_latency": delay,
    }


def simulate(job):
    case, mode = job
    for loader in (True, False):
        run(
            (EX, case),
            root=OUT / mode,
            local_c2c=True,
            loader=loader,
            ignore_veto=mode == "no-veto",
            **settings(mode),
        )


def analyze(case, mode, root=OUT):
    options = settings(mode)
    latency, lookup = options["decision_latency"], options["lru_latency"]
    control = mode == "no-veto"
    identity, row = measure(
        case,
        mode,
        out=root,
        migration_pair=True,
        selective_run=True,
        decision_latency=latency,
        lru_latency=lookup,
        ignore_veto=control,
    )
    bits = metadata(identity[0])
    row.update(
        decision_latency=latency,
        lru_latency=lookup,
        ignore_veto=int(control),
        history_bits=bits if latency else 0,
        # One valid bit and a three-bit sharer ID in each directory entry.
        skip_bits=4 * bits if lookup and not control else 0,
    )
    if not latency:
        row.update(dict.fromkeys(DECISION_FIELDS.split(), 0))
    if not lookup:
        row.update(dict.fromkeys(LRU_FIELDS.split(), 0))
    folder = root / mode / EX / case
    start, end = map(
        int,
        re.search(
            r"ROI start=(\d+) end=(\d+)", (folder / "run.log").read_text()
        ).groups(),
    )
    row.update(check_packets(folder / "events.trace", start, end, row))
    assert row["link_bytes"] == 8 * row["link_control"] + 72 * row["link_data"]
    assert row["writes"] == row["owner_writes"] + row["victim_writes"]
    assert (
        row["migration_started"]
        == row["migration_accepted"] + row["migration_kept"] + row["migration_fallback"]
    )
    if latency:
        assert (
            row["decision_count"] > 0
            and row["decision_total_cycles"] >= latency * row["decision_count"]
        )
        assert row["phase_max"] <= 1 and not row["migration_again"]
    if lookup:
        assert not row["decision_fanout"]
        assert (
            row["migration_attempts"]
            == row["migration_accepted"]
            + row["migration_rejected"]
            + row["migration_cold"]
        )
        assert row["lru_all_delayed"] == row["migration_all_attempts"]
        assert row["migration_cold"] == row["lru_rank3"] * int(not control)
    row.update(
        candidate_total_cycles=lookup * row["migration_attempts"],
        handshake_bytes=16 * row["migration_attempts"],
        handshake_cross_bytes=16 * row["migration_cross_attempts"],
        repeated=row["phase_second"] + row["phase_later"],
    )
    return identity, row


def compare(job):
    case, modes, reuse, reference, extra = job
    expected = None
    group, details = [], []
    prior = {}
    if reference:
        with REFERENCE.open() as fp:
            prior = {
                r["policy"]: r for r in csv.DictReader(fp) if r["workload"] == case
            }
    for mode in modes:
        root = OLD if reuse and mode in HASHED[:-1] else OUT
        identity, row = analyze(case, mode, root)
        if expected is None:
            expected = identity
        assert identity == expected, (case, mode)
        if mode.endswith("owned"):
            base = row
        elif mode.endswith("migrate"):
            uncond = row
        if mode.endswith(("selective", "lru")):
            for r in [base, uncond, row] if mode.endswith("selective") else [row]:
                r["speedup_vs_migrate"] = round(uncond["cycles"] / r["cycles"], 6)
                for k in METRICS:
                    r[k + "_vs_migrate"] = r[k] - uncond[k]
        row["speedup"] = round(base["cycles"] / row["cycles"], 6)
        for k in METRICS:
            row[k + "_delta"] = row[k] - base[k]
        group.append(row)
        if case == "lu" and mode == "lru" and extra:
            details.append(row)
    for r in group:
        if reference and not r["lru_latency"]:
            for k, v in prior[r["policy"]].items():
                assert str(r[k]) == v, (case, r["policy"], k, r[k], v)
    if details:
        for m in EXTRA:
            identity, row = analyze(case, m)
            assert identity == expected
            details.append(row)
        details = [{k: r[k] for k in details[-1]} for r in details]
    return group, details


def publish(all_rows):
    rows = [r for group, _ in all_rows for r in group]
    details = [r for _, d in all_rows for r in d]
    assert all(row.keys() == rows[0].keys() for row in rows)
    write_csv(RESULT, rows)
    if details:
        write_csv(RESULT.with_name("numa-lru-latency.csv"), details)
    template = (ROOT / "tests/numa_lru.html").read_text()
    RESULT.with_suffix(".html").write_text(
        template.replace("__ROWS__", json.dumps(rows)).replace(
            "__DETAILS__", json.dumps(details)
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--with-xor", action="store_true")
    parser.add_argument(
        "--reuse-xor", action="store_true", help="Reaudit the three earlier XOR traces"
    )
    parser.add_argument("--sensitivity", action="store_true")
    parser.add_argument("--check-reference", action="store_true")
    parser.add_argument(
        "--timing-control",
        action="store_true",
        help="Repeat the new linear policy without tracing",
    )
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if not __debug__ or args.jobs < 1 or (args.reuse_xor and not args.with_xor):
        parser.error("Enable assertions, positive jobs and --with-xor for trace reuse")
    modes = LINEAR + (HASHED if args.with_xor else ())
    if not args.analyze_only:
        for c in CASES:
            subprocess.run([ROOT / "tools/build-workload", f"numa-{c}"], check=True)
        jobs = [
            (c, m)
            for m in modes
            if not (args.reuse_xor and m in HASHED[:-1])
            for c in CASES
        ]
        if args.sensitivity:
            jobs.extend(("lu", m) for m in EXTRA)
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(simulate, jobs))
    if args.timing_control:
        with ThreadPoolExecutor(args.jobs) as pool:
            list(
                pool.map(
                    lambda c: timing_control(
                        (c, "lru"), args.analyze_only, out=OUT, **settings("lru")
                    ),
                    CASES,
                )
            )
    with ProcessPoolExecutor(min(len(CASES), args.jobs)) as pool:
        all_rows = list(
            pool.map(
                compare,
                [
                    (c, modes, args.reuse_xor, args.check_reference, args.sensitivity)
                    for c in CASES
                ],
            )
        )
    publish(all_rows)


if __name__ == "__main__":
    main()
