#!/usr/bin/env python3
"""Force crossing PUTX requests, including an LR/SC reservation on a successor."""

import argparse
import csv
from collections import Counter, defaultdict

from numa import CLOCK, REGION, ROOT, VA, Case
from numa_owned_directed import MIGRATION_OUT, inspect_run, replay_run, run_directed
from numa_p0 import (
    add_selection,
    compare,
    plan,
    selection_latency,
    selective_dir,
    trace_digest,
)

CASE = Case("race", rounds=1, link=60)
OUT = MIGRATION_OUT.parent / CASE.name
TARGET = "numa_owner_migration_race"
SIGNATURE = "MIGRATION PASS threads=8 lines=2 errors=0"


def word(lane, index):
    value = 0x5A91750391 * (lane + 1) + 0xFEFDFCFBFAF9F8F7 * (index + 1)
    return (value % (1 << 64)).to_bytes(8, "little")


def packets(path, pages):
    """Match all guest operations, including the LR, SC and conflicting fills."""
    pending = None
    peers, fills, data, operations = (
        Counter(),
        Counter(),
        defaultdict(lambda: bytearray(64)),
        defaultdict(list),
    )
    with path.open() as stream:
        for row in stream:
            if row.startswith("LINK "):
                _, _, hub, _, _, peer = row.split()
                peers[int(hub)] += int(peer)
            elif row.startswith("TIER "):
                _, t, _, c, v, p, n, wr, _ = row.split()
                assert pending is None
                pending = t, c, v, p, n, wr
            elif row.startswith("VERSION "):
                _, t, c, v, p, n, op, ok, amo, before, payload, after = row.split()
                write = op in ("ST", "Store_Conditional")
                assert pending == (t, c, v, p, n, str(int(write)))
                pending = None
                assert (n, ok, amo) == ("8", "1", "0")
                core, va, addr = int(c), int(v, 16), int(p, 16)
                assert addr == pages[va & ~4095] + va % 4096 and addr % 8 == 0
                block, off = addr & ~63, addr % 64
                line = data[block]
                assert before == line.hex()
                if write:
                    line[off : off + 8] = bytes.fromhex(payload)
                else:
                    assert payload == line[off : off + 8].hex()
                assert after == line.hex()
                node, idx = divmod(va - VA, REGION)
                page, offset = divmod(idx, 4096)
                lane = core % 2
                assert offset == 0x440 + 128 * lane + off
                if page:
                    assert core in (0, 1, 4, 5) and node == core // 4
                    assert op == "LD" and off == 0 and not any(line)
                    fills[core, page] += 1
                else:
                    assert node == 0
                    operations[lane].append(
                        (int(t), core, op, off, bytes.fromhex(payload))
                    )
    assert pending is None
    assert fills == Counter((c, p) for c in (0, 1, 4, 5) for p in range(1, 4))
    return operations, peers


def check(lane, address, rows, operations, schedule, delay=0):
    # Require each synchronized phase. Word order within a phase can vary on O3.
    def phase(core, op, words=range(8), changed=False):
        expected = [
            (core, op, i * 8, word(lane + (2 if i == 3 and changed else 0), i))
            for i in words
        ]
        current = operations[: len(expected)]
        del operations[: len(expected)]
        assert sorted(o[1:] for o in current) == expected
        return current[-1][0]

    phase(lane, "ST")
    ready = phase(4 + lane, "LD")
    if lane:
        phase(7, "LD")
        ready = phase(7, "Load_Linked", [3])
        update = phase(7, "Store_Conditional", [3], changed=True)
    else:
        update = phase(0, "ST", [3], changed=True)
    end = phase(lane + 2, "LD", changed=True)
    assert not operations
    ports = "".join(e[0] for t, _, m, e, _, _ in rows if t <= end and m == "Port")
    assert ports == "R"
    trace = [
        (t, c, e, tag)
        for t, c, m, e, _, tag in rows
        if ready < t < update
        and (m == "L2Cache" and tag or m == "L1Cache" and e in ("RejectAdopt", "Adopt"))
    ]
    expected = [
        (0, "Migrate", f"move={lane}:{lane + 4}"),
        (lane + 4, "RejectAdopt", ""),
    ]
    if lane:
        expected += [
            (0, "RetryAdopt", "retry=5:7"),
            (7, "Adopt", ""),
            (0, "Adopted", "new=7"),
            (0, "PutStale", "stale=1"),
            (0, "PutStale", "stale=5"),
            (0, "LocalGetXAlone", "req=7"),
        ]
    else:
        expected += [
            (0, "KeepOwner", "nack=4"),
            (0, "PutLast", "put=0"),
            (0, "PutStale", "stale=4"),
            (0, "GetX", "req=0"),
        ]
    if delay:
        begin, home, decision, flags = trace.pop(0)
        assert (home, decision, flags) == (0, "Decide", f"check={lane}:0:{lane + 1}")
        assert trace[0][0] - begin >= delay * CLOCK
    assert [item[1:] for item in trace] == expected, trace
    finish = trace[4 if lane else 2][0]
    start = trace[0][0]
    assert finish - start >= 2 * (lane + 1) * (8 + CASE.link + 1) * CLOCK
    # Sample just after the affected cycles with no timing packets added.
    # Coalesce multiple transitions committed at an identical tick.
    n = len(schedule)
    for t, _, m, event, _, _ in rows:
        if ready < t <= end and m in ("L1Cache", "L2Cache"):
            line = b"".join(
                word(lane + (2 if t >= update and i == 3 else 0), i) for i in range(8)
            )
            for off, size in ((0, 64), (13, 17)):
                schedule[t + 1, address + off, size] = (
                    0x440 + 128 * lane + off,
                    line[off : off + size].hex(),
                    event,
                )
    result = {
        "pa": hex(address),
        "owner": lane,
        "rejected": lane + 4,
        "result": "RetryAdopt" if lane else "KeepOwner",
        "adopted_by": 7 if lane else "",
        "cycles": (finish - start) // CLOCK,
        "ports": ports,
        "lr_tick": ready if lane else "",
        "sc_success_tick": update if lane else "",
        "final_read_tick": end,
        "probes": len(schedule) - n,
    }
    if delay:
        result.update(decision_latency=delay, decision_cycles=(start - begin) // CLOCK)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    add_selection(parser)
    if not __debug__:
        parser.error("Assertions must be enabled")
    args = parser.parse_args()
    delay = selection_latency(parser, args)
    out = selective_dir(delay) / CASE.name if delay else OUT
    if not args.analyze_only:
        run_directed(out, TARGET, CASE.link, True, delay=delay)
    path, pages, tick, full, traffic = inspect_run(out, CASE, SIGNATURE, True, delay)
    ops, peers = packets(path, pages)
    records, _, _ = replay_run(CASE, path, tick, full, traffic, peers, True, delay)
    schedule, results = {}, []
    for lane in range(2):
        address = pages[VA] + 0x440 + 128 * lane
        results.append(
            check(lane, address, records[address], ops[lane], schedule, delay)
        )
    plan(out / "plan", schedule)
    repeat = out.with_name("race-read")
    if not args.analyze_only:
        run_directed(
            repeat, TARGET, CASE.link, True, schedule=out / "plan", delay=delay
        )
    assert inspect_run(repeat, CASE, SIGNATURE, True, delay)[2] == tick
    assert trace_digest(out) == trace_digest(repeat)
    bad = compare(repeat, schedule)
    assert not bad, bad
    result = ROOT / "results" if delay in (0, 2) else out
    prefix = "numa-selective" if delay else "numa-owner-migration"
    with (result / f"{prefix}-race.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, results[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(results)
    print("PASS", tick // CLOCK, "cycles", len(schedule), "functional reads", results)


if __name__ == "__main__":
    main()
