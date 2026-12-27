#!/usr/bin/env python3
"""Compare matched pre/post BI runs and report end-to-end and host costs."""

import csv
import math

from cxl_audit import CASES, analyze
from cxl_pressure import check_hosts
from regression import OUT, ROOT, check_topology, controller_stats

PRESSURE = ROOT / ".build/pressure"
HOT = ["fixed-1", "random-1", "fixed-20", "random-20"]


def measure(suite, variant, folder, *, case=None):
    cfg = check_topology(folder, "cxl")
    clock = cfg["system.ruby.clk_domain"].getint("clock")
    if cfg["system.clk_domain"].getint("clock") != clock:
        raise AssertionError(f"Host and Ruby clocks differ in {folder}")
    details = analyze(
        case or folder.name,
        folder,
        controller_stats(folder),
        legacy=variant == "before",
    )
    with (folder / "stats.txt").open() as f:
        ticks = int(next(line.split()[1] for line in f if line.startswith("simTicks ")))
    with (folder / "protocol.trace").open() as f:
        host = sorted(
            int(parts[-2])
            for line in f
            if (parts := line.split())[2:4] == ["Seq", "Done"]
        )
    checked = next(
        int(line.split("MESI_Ex PASS: ")[1].split()[0])
        for line in (folder / "run.log").read_text().splitlines()
        if "MESI_Ex PASS: " in line
    )
    if (
        not host
        or len(host) + details["device_reads"] + details["device_writes"] != checked
    ):
        raise AssertionError(f"Unmatched host or device completions in {folder}")
    progress = None
    if suite == "streams":
        _, _, progress = check_hosts(folder, details["device_reads"] - 1, True)
    return {
        "suite": suite,
        "version": variant,
        **details,
        "host_completed": len(host),
        "host_p99_cycles": host[math.ceil(len(host) * 0.99) - 1],
        "host_max_cycles": max(host),
        "elapsed_cycles": ticks / clock,
        "min_progress_at_first_finish": progress,
    }


def matched(suite, old, new, cases):
    for case in cases:
        # Include the exact generated operations, address map, clocks,
        # caches and link settings. Only simulator output paths may differ.
        paths = [old / case, new / case]
        left, right = [
            (path / "config.ini").read_text().replace(str(path), "<out>")
            for path in paths
        ]
        if left != right:
            raise AssertionError(
                f"Different configurations or workloads for {suite}/{case}"
            )
        yield measure(suite, "before", paths[0])
        yield measure(suite, "after", paths[1])


def main():
    data = list(matched("audit", OUT / "cxl-audit", OUT / "cxl-bi", CASES))
    data.extend(matched("pressure", PRESSURE / "baseline", PRESSURE / "current", HOT))
    data.extend(
        measure("streams", "after", PRESSURE / "streams" / case) for case in HOT
    )
    target = OUT / "cxl-bi/comparison.csv"
    with target.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=data[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(data)
    print(f"Wrote {len(data)} checked runs to {target}")


if __name__ == "__main__":
    main()
