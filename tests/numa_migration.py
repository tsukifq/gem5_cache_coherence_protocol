#!/usr/bin/env python3
"""Trace remote Exclusive LLC victim returns with linear and XOR L1 indexing."""

import argparse
import configparser
import csv
import json
import subprocess
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

from numa_compare import CASES, EX, ROOT, run
from numa_donors import RESULT as DONORS
from numa_donors import timing_control, validate
from numa_radix_conflicts import inspect_radix

OUT = ROOT / ".build/numa-migration"
RESULT = ROOT / "results/numa-migration.csv"
MODES = ("baseline", "xor")


def simulate(job):
    case, mode = job
    for loader in (True, False):
        run((EX, case), root=OUT / mode, loader=loader, local_c2c=True, index_mode=mode)


def normalized(text, mode):
    """Verify the allowed differences before normalizing them for comparison."""
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(text)
    private = {cfg[f"system.ruby.l1_cntrl{i}"]["cache"] for i in range(8)}
    assert len(private) == 8
    for i in range(2):
        assert cfg[f"system.ruby.home{i}"].getboolean("shared_c2c")
    for section in cfg.values():
        if section.get("type") == "RubyCache":
            assert section.getboolean("xor_index") == (
                mode != "baseline" and section.name in private
            )
            section["xor_index"] = "false"
        if section.get("type") == "L0Cache_Controller":
            for key in ("request_latency", "response_latency"):
                assert section.getint(key) == (3 if mode == "extra" else 2)
                section[key] = "2"
    return {s: dict(cfg[s]) for s in cfg}


def check_reference(row):
    with DONORS.open() as stream:
        (prior,) = (
            r
            for r in csv.DictReader(stream)
            if r["workload"] == row["workload"] and r["policy"] == "local"
        )
    for name in prior.keys() & row.keys() - {"policy"}:
        assert str(row[name]) == prior[name], (
            row["workload"],
            name,
            row[name],
            prior[name],
        )


def compare(job):
    case, modes, reference = job
    rows, detail = [], []
    for mode in modes:
        config, mapping, row = validate(case, "local", root=OUT / mode, index_mode=mode)
        identity = (
            normalized(config, mode),
            mapping,
            row["elf_sha256"],
            row["checksum"],
        )
        if mode == "baseline":
            if reference:
                check_reference(row)
            expected, base = identity, row
        assert identity == expected, (case, mode)
        row["policy"] = mode
        row["speedup"] = round(base["cycles"] / row["cycles"], 6)
        for name in (
            "cycles",
            "remote_reads",
            "remote_victim_hits",
            "link_bytes",
            "cross_c2c",
            "cross_putx",
            "last_owner_dirty",
            "roundtrip_complete",
        ):
            row[name + "_delta"] = row[name] - base[name]
        rows.append(row)
        if case == "radix":
            r = inspect_radix(OUT / mode / EX / case)
            assert (
                r["radix_packet_roundtrips"]
                == r["radix_roundtrips"]
                <= row["roundtrip_getx"]
            )
            detail.append(dict(policy=mode, **r))
    if detail:
        for key in ("radix_remote_stores", "radix_remote_reuses"):
            assert len({r[key] for r in detail}) == 1
    return rows, detail


def write_csv(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument(
        "--sensitivity",
        action="store_true",
        help="Repeat XOR with one extra cycle on L0 to L1 messages",
    )
    parser.add_argument(
        "--timing-control",
        action="store_true",
        help="Verify untraced snapshots for both primary modes on all benchmarks",
    )
    parser.add_argument(
        "--check-reference",
        action="store_true",
        help="Require the previous local-C2C benchmark binary and results",
    )
    args = parser.parse_args()
    modes = MODES + (("extra",) if args.sensitivity else ())
    if not args.analyze_only:
        for case in CASES:
            subprocess.run([ROOT / "tools/build-workload", f"numa-{case}"], check=True)
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(simulate, [(c, m) for c in CASES for m in modes]))
    if args.timing_control:
        with ThreadPoolExecutor(args.jobs) as pool:
            controls = [(c, m) for c in CASES for m in MODES]
            list(
                pool.map(
                    lambda j: timing_control(
                        j, args.analyze_only, out=OUT, index_mode=j[1]
                    ),
                    controls,
                )
            )
    rows, detail = [], []
    with ProcessPoolExecutor(min(args.jobs, len(CASES))) as pool:
        for measurements, scatter in pool.map(
            compare, [(c, modes, args.check_reference) for c in CASES]
        ):
            rows.extend(measurements)
            detail.extend(scatter)
    write_csv(RESULT, rows)
    write_csv(RESULT.with_name("numa-radix-conflicts.csv"), detail)
    template = (ROOT / "tests/numa_migration.html").read_text()
    RESULT.with_suffix(".html").write_text(
        template.replace("__ROWS__", json.dumps(rows)).replace(
            "__RADIX__", json.dumps(detail)
        )
    )


if __name__ == "__main__":
    main()
