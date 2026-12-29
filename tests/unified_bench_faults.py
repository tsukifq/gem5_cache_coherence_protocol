#!/usr/bin/env python3
"""Check that the device replay rejects isolated faults in the LU burst."""

import re
from collections import Counter
from unittest.mock import patch

from benchmarks import roi_stats
from numa_bench_device import LINES, audit_device, events, packets, replay
from unified_bench import OUT, Job


def reject(name, check, mutated):
    try:
        check(mutated)
    except AssertionError:
        print(f"Rejected {name}")
        return
    raise AssertionError(f"Undetected corruption: {name}")


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    job = Job("lu", "split", "forward")
    folder = OUT / job.name
    log = (folder / "run.log").read_text()
    [(start, end)] = re.findall(r"^ROI start=(\d+) end=(\d+)", log, re.MULTILINE)
    start, end = int(start), int(end)
    stats = roi_stats(folder / "stats.txt", start, end, True)
    good = audit_device(folder, job.activity, start, end, stats, True)
    assert good["forwarded"] == LINES and good["bi_owner"]

    def check_log(text):
        return packets(text, job.activity, start, end)

    issued, returned, _ = check_log(log)
    lines = events(folder / "events.trace.gz", start, end, issued)
    addr = next(
        a for a, rows in lines.items() if any(row[2] == "OwnerData" for row in rows)
    )
    original = lines[addr]

    def check_line(rows):
        return replay(rows, issued[addr], returned[addr], True, True, Counter(), [])

    check_line(original)
    for event in ("BI", "OwnerData", "MemoryAck", "ForwardData"):
        bad = [row for row in original if row[2] != event]
        assert len(bad) == len(original) - 1
        reject(f"missing {event}", check_line, bad)

    # Retain the correct line but move its full writeback by four bytes.
    [(index, (tick, port, write, offset))] = [
        (i, row) for i, row in enumerate(original) if row[1] == "PORT"
    ]
    assert (write, offset) == (0, 0)
    bad = original.copy()
    bad[index] = tick, port, write, 4
    reject("misdirected backend write", check_line, bad)

    # Inject the original false-positive pattern at the input to the full
    # device checker. Preserve all SF, DMA, memory and log events.
    victim = next(
        a
        for a, rows in lines.items()
        if any(row[1:] == ("L2Cache", "BI", "V>I") for row in rows)
    )

    def check_burst(trace, counters=stats):
        with patch("numa_bench_device.events", return_value=trace):
            return audit_device(folder, job.activity, start, end, counters, True)

    assert check_burst(lines) == good
    for edge in ("I>I", "Owned>RecallOwned", "S>RecallS", "Fill>Fill"):
        changed = [
            (t, m, e, edge if (m, e, s) == ("L2Cache", "BI", "V>I") else s)
            for t, m, e, s in lines[victim]
        ]
        assert sum(a != b for a, b in zip(changed, lines[victim])) == 1
        reject(
            f"invalid BI data source {edge}", check_burst, {**lines, victim: changed}
        )

    # Keep total BI volume constant but swap one victim into the owner count.
    shifted = stats.copy()
    shifted["system.ruby.L2Cache_Controller.V.BI::total"] -= 1
    shifted["system.ruby.L2Cache_Controller.O.BI::total"] += 1
    reject(
        "incorrect ROI BI source counts", lambda rows: check_burst(rows, shifted), lines
    )

    # Only edit in-memory copies of the text. Each mutation starts from
    # the validated log and affects one field or one callback.
    [(name, word)] = re.findall(
        r"^(.*CXL returned id=1 index=0 .*value=)(\d+)$", log, re.MULTILINE
    )
    bad = log.replace(name + word, name + str(int(word) ^ 1), 1)
    reject("wrong DMA word", check_log, bad)
    first = min(issued)
    header = f"PA={first:#x} size=8 read=1"
    assert log.count(header) == 1
    bad = log.replace(header, f"PA={first + 4:#x} size=8 read=1")
    reject("misaligned DMA read", check_log, bad)
    bad, count = re.subn(
        r"^.*CXL returned id=1 index=7 .*\n", "", log, flags=re.MULTILINE
    )
    assert count == 1
    reject("missing DMA callback", check_log, bad)
    print(f"Validated {LINES} transfers and rejected all 13 faults in {job.name}")


if __name__ == "__main__":
    main()
