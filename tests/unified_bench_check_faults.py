#!/usr/bin/env python3
"""Inject single faults into the split-placement LU trace without editing it."""

import gzip
import re

from benchmarks import ROOT, roi_stats
from numa import CLOCK, REGION, VA
from unified_bench_check import _pages, _traffic, check


def first_device_store(path, start, end):
    # Pick a real CXL array write inside the ROI. Ignore the control lines
    # and select a partial-line store so we can corrupt an untouched byte.
    tier = None
    with gzip.open(path, "rt") as stream:
        for index, row in enumerate(stream):
            if row.startswith("TIER "):
                f = row.split()
                if (
                    start <= int(f[2]) <= int(f[1]) <= end
                    and VA + REGION <= int(f[4], 16) < VA + 2 * REGION
                    and f[7] == "1"
                    and int(f[6]) < 64
                ):
                    tier = index, f
            elif tier and row.startswith("VERSION "):
                version = row.split()
                assert version[6] == "ST" and tier[1][4:7] == version[3:6]
                return tier, (index, version)
    raise AssertionError("No CXL store in split LU")


def flip(word, index):
    data = bytearray.fromhex(word)
    data[index] ^= 1
    return data.hex()


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    folder = ROOT / ".build/unified-bench/lu-split-bi-owned"
    log = (folder / "run.log").read_text()
    start, end = map(int, re.search(r"ROI start=(\d+) end=(\d+)", log).groups())
    stats = roi_stats(folder / "stats.txt", start, end, True)
    control = check(
        folder, "lu", "split", "bi", "owned", False, False, start, end, stats
    )
    path = folder / "events.trace.gz"
    pages, lo, hi = _pages(log, "lu", "split")
    (req, tier), (rsp, version) = first_device_store(path, start, end)
    pa = int(tier[5], 16)
    untouched = (pa + int(tier[6])) % 64
    changes = [
        ("wrong physical line", req, 5, hex(pa ^ 64)),
        ("reversed timestamps", req, 2, str(int(tier[1]) + CLOCK)),
        ("wrong core", rsp, 2, str(int(version[2]) ^ 4)),
        ("stale version", rsp, 9, flip(version[9], untouched)),
        ("wrong payload", rsp, 10, flip(version[10], 0)),
        ("adjacent byte clobbered", rsp, 11, flip(version[11], untouched)),
    ]

    def inject(stream, target, field, value):
        for index, raw in enumerate(stream):
            if index == target:
                fields = raw.split()
                if fields[field] == value:
                    raise RuntimeError("Mutation would leave this event unchanged")
                fields[field] = value
                yield " ".join(fields) + "\n"
                # These faults must be detected while processing this row.
                raise RuntimeError("Corrupt event escaped validation")
            yield raw
        raise RuntimeError("Target event missing from trace")

    for fault, target, field, value in changes:
        with gzip.open(path, "rt") as stream:
            try:
                _traffic(
                    inject(stream, target, field, value), pages, lo, hi, start, end
                )
            except AssertionError:
                print("Rejected", fault)
            else:
                raise AssertionError(f"Accepted {fault} on {pa:#x}")
    print(
        f"Verified {control['array_versions']} versions, rejected {len(changes)} mutations on {pa:#x}"
    )


if __name__ == "__main__":
    main()
