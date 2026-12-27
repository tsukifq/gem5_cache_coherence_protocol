#!/usr/bin/env python3
"""Follow accepted LU transfers to their next responsibility change.

Admission time is the first Migrate in (workbegin, workend]. Attribute
retries to that admission. Rank 0 is most recent at the private probe,
rank 3 the next victim of a full 4-way set. Observe outcomes through the
entire trace including validation and settling. For history writebacks,
measure from Home's Adopted to its next Decide, excluding both handshakes
and the new decision latency. Verify that OwnerPut actually follows.
"""

import re
from collections import Counter
from statistics import median

from numa_compare import CLOCK, EX
from numa_lru import OUT, RESULT, analyze
from numa_lru_verify import PrivateLRU
from numa_migration import write_csv


def lifetimes(mode, reference):
    folder = OUT / mode / EX / "lu"
    path = folder / "events.trace"
    start, end = map(
        int,
        re.search(
            r"ROI start=(\d+) end=(\d+)", (folder / "run.log").read_text()
        ).groups(),
    )
    private = PrivateLRU(path, ignore_veto=mode == "no-veto")
    attempts, accept, active, writing = {}, {}, {}, {}
    bins = [Counter() for _ in range(4)]
    times = [[] for _ in bins]
    with path.open() as stream:
        for text in stream:
            if " L1Cache " in text and ", line " in text:
                answer = private.visit(text)
                if answer:
                    _, core, line, kind, rank = answer
                    if not attempts[line] or rank is None:
                        continue
                    bins[rank]["probes"] += 1
                    if kind == "Adopt":
                        assert line not in accept
                        accept[line] = core, rank
                    else:
                        assert kind == "ColdAdopt"
                        bins[rank]["vetoes"] += 1
                continue
            if " L2Cache " not in text or ", line " not in text:
                continue
            t, _, _, event, edge, _, _, addr, *tag = text.split()
            tick, line = int(t), int(addr[:-1], 16)
            if event == "Migrate":
                assert line not in attempts and line not in active
                attempts[line] = start < tick <= end
            elif event in ("KeepOwner", "FallCold", "FallGone"):
                del attempts[line]
            elif event == "Adopted":
                if attempts.pop(line):
                    owner, rank = accept.pop(line)
                    assert tag == [f"new={owner}"]
                    active[line] = owner, rank, tick
                    bins[rank]["adopted"] += 1
                    bins[rank]["adopted_after_roi"] += tick > end
            elif line in active and event == "Decide":
                owner, rank, since = active.pop(line)
                assert tag[0].startswith(f"check={owner}:1:")
                elapsed, remainder = divmod(tick - since, CLOCK)
                assert elapsed >= 0 and not remainder
                times[rank].append(elapsed)
                bins[rank]["decide_after_roi"] += tick > end
                writing[line] = owner, rank
            elif line in writing and event == "OwnerPut":
                owner, rank = writing.pop(line)
                assert edge == "Deciding>OwnerWB" and tag == [f"put={owner}"]
                bins[rank]["history_writeback"] += 1
            elif line in active and edge == "Owned>V":
                owner, rank, _ = active.pop(line)
                assert event == "PutLast" and tag == [f"put={owner}"]
                bins[rank]["to_llc"] += 1
            elif line in active and edge in (
                "Owned>Grant",
                "Owned>OwnedUpgrade",
                "Owned>OwnedX",
            ):
                _, rank, _ = active.pop(line)
                bins[rank]["to_writer"] += 1

    assert not attempts and not accept and not writing
    for _, rank, _ in active.values():
        bins[rank]["resident"] += 1
    for metric, field in (
        ("adopted", "migration_accepted"),
        ("vetoes", "migration_cold"),
        ("history_writeback", "migration_to_writeback"),
        ("to_llc", "migration_to_victim"),
        ("to_writer", "migration_to_writer"),
        ("resident", "migration_resident"),
    ):
        assert sum(b[metric] for b in bins) == reference[field]
    rows = []
    for rank, (b, samples) in enumerate(zip(bins, times)):
        assert b["probes"] == reference[f"lru_rank{rank}"] == b["adopted"] + b["vetoes"]
        assert b["history_writeback"] == len(samples)
        assert b["adopted"] == (
            b["history_writeback"] + b["to_llc"] + b["to_writer"] + b["resident"]
        )
        rows.append(
            {
                "workload": "lu",
                "policy": mode,
                "rank": rank,
                "resident_probes": b["probes"],
                "cold_vetoes": b["vetoes"],
                "adopted": b["adopted"],
                "adopted_after_roi": b["adopted_after_roi"],
                "to_writer": b["to_writer"],
                "to_llc": b["to_llc"],
                "resident": b["resident"],
                "history_writeback": b["history_writeback"],
                "decide_after_roi": b["decide_after_roi"],
                "adopted_to_decide_le60": sum(n <= 60 for n in samples),
                "adopted_to_decide_min": min(samples, default=""),
                "adopted_to_decide_median": median(samples) if samples else "",
                "adopted_to_decide_max": max(samples, default=""),
            }
        )
    return rows


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run verification without -O")
    baseline, original = analyze("lu", "no-veto")
    actual, modified = analyze("lu", "lru")
    assert actual == baseline
    write_csv(
        RESULT.with_name("numa-lru-lifetime.csv"),
        lifetimes("no-veto", original) + lifetimes("lru", modified),
    )
