#!/usr/bin/env python3
"""Reject a stale array read, a swapped response and a bad DMA address."""

from unified_bench import OUT, Job, snapshots
from unified_bench_faults import reject
from unified_bench_shared import (
    CXL,
    DELAY,
    compare_values,
    observe,
    shared_reads,
    transfers,
)


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    job = Job("lu", "cxl", "shared-forward")
    folder = OUT / job.name
    start, end, stats = snapshots(folder)
    summary, _ = shared_reads(folder, job, start, end, stats)
    assert summary["changed_words"] > 0
    log = (folder / "run.log").read_text()
    offset, n = job.span

    def packets(text):
        return transfers(text, start + DELAY, CXL + offset, n)

    sent, received, values, _ = packets(log)
    observed = observe(folder / "events.trace.gz", start, sent, received)

    def check(w):
        compare_values(observed, w)

    line = next(a for a, r in observed.items() if r["expected"] != r["initial"])
    other = next(a for a, v in values.items() if v != values[line])
    reject(
        "stale read at workbegin", check, {**values, line: observed[line]["initial"]}
    )
    reject(
        "swapped responses", check, {**values, line: values[other], other: values[line]}
    )
    reject(
        "wrong physical address",
        packets,
        log.replace("PA=" + hex(line) + " size=8", "PA=" + hex(other) + " size=8", 1),
    )


if __name__ == "__main__":
    main()
