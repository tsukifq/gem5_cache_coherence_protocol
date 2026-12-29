#!/usr/bin/env python3
"""Check the two independent reasons for writing back, and the history reset."""

import argparse
import csv
from collections import defaultdict

from numa import CLOCK, REGION, ROOT, VA, Case
from numa_donors import verify_data
from numa_owned_directed import inspect_run, replay_run, run_directed
from numa_p0 import compare, plan, selective_dir, trace_digest

CASE = Case("policy", rounds=1)
TARGET = "numa_selective"
SIGNATURE = "SELECTIVE PASS threads=8 lines=2 errors=0"


def word(node, i):
    raw = 0x1A5B65F22EA6BCF9 * (node + 1) ^ 0x030507090B0D0F11 * (i + 1)
    return (raw % (1 << 64)).to_bytes(8, "little")


def accesses(path, lines):
    packets = defaultdict(list)
    fills = set()
    with path.open() as stream:
        for text in stream:
            if not text.startswith("VERSION "):
                continue
            _, t, c, v, p, size, op, _, _, _, data, _ = text.split()
            page, pos = divmod(int(v, 16) - VA, REGION)
            spill, off = divmod(pos, 4096)
            core = int(c)
            pa = int(p, 16)
            assert size == "8" and not pa % 8
            if spill:
                assert off == 0x940 + 128 * (core % 2)
                assert op == "LD" and not int(data, 16) and page == core // 4
                fills.add((core, spill))
            else:
                assert pa & ~63 == lines[page]
                packets[page].append((int(t), core, op, pa % 64, bytes.fromhex(data)))
    assert fills == {
        (core, j + (7 if core == 2 else 1)) for core in (0, 1, 2, 4) for j in range(6)
    }
    return packets


def check(node, address, rows, packets, schedule, delay):
    # Core 2 overwrites one word after the old shared pair has separated.
    # Require a verified refill and a successful new migration in that era.
    def phase(core, op, words=range(8), changed=False):
        expected = [
            (core, op, 8 * i, word(node, i + (8 if changed and i == 3 else 0)))
            for i in words
        ]
        actual = packets[: len(expected)]
        del packets[: len(expected)]
        assert sorted(p[1:] for p in actual) == expected
        return actual[-1][0]

    phase(node, "ST")
    for reader in (3, 5, 7) if node else (4, 6):
        ready = phase(reader, "LD")
    update = phase(1 if node else 2, "ST", [3], True)
    if not node:
        phase(6, "LD", changed=True)
    end = phase(3 if node else 0, "LD", changed=True)
    assert not packets
    # The initial miss, one writeback to the backend after bypassing
    # migration, then a writer refill. No hidden extra fill or early read.
    ports = [(t, e[0]) for t, _, m, e, _, _ in rows if t <= end and m == "Port"]
    assert "".join(p[1] for p in ports) == "RWR", ports
    # Ignore the order of the final reader install and clean/dirty ACK in
    # lane 1. Its data and absence of another memory fill are checked above.
    last_decision = update if node else end
    transitions = [
        (t, e, tag)
        for t, _, m, e, edge, tag in rows
        if t <= last_decision
        and m == "L2Cache"
        and (
            e in ("DirtyOwner", "Decide", "Migrate", "Adopted", "OwnerPut")
            or edge == "OwnerWB>S"
        )
    ]
    expected = (
        [
            ("DirtyOwner", "owner=1"),
            ("Decide", "check=1:0:3"),
            ("OwnerPut", "put=1"),
            ("Cmp", ""),
        ]
        if node
        else [
            ("DirtyOwner", "owner=0"),
            ("Decide", "check=0:0:2"),
            ("Migrate", "move=0:4"),
            ("Adopted", "new=4"),
            ("Decide", "check=4:1:1"),
            ("OwnerPut", "put=4"),
            ("Cmp", ""),
            ("DirtyOwner", "owner=2"),
            ("Decide", "check=2:0:1"),
            ("Migrate", "move=2:6"),
            ("Adopted", "new=6"),
        ]
    )
    assert [row[1:] for row in transitions] == expected, transitions
    t = [row[0] for row in transitions]
    bypass = 2 if node else 5
    assert ready < t[1] < t[bypass] < ports[1][0] < t[bypass + 1] < ports[2][0] < update
    if not node:
        assert update < t[7] < t[8] < t[9] < t[10] < end
    delays = [
        (t[i + 1] - t[i]) // CLOCK for i, op in enumerate(expected) if op[0] == "Decide"
    ]
    assert all(d >= delay for d in delays)
    # Both full-line and unaligned functional samples must see the dirty
    # version even between the decision and the backend's confirmation.
    before = len(schedule)
    for tick, _, machine, event, _, _ in rows:
        if ready <= tick <= end and machine in (
            "L1Cache",
            "L2Cache",
            "Port",
            "Directory",
        ):
            block = b"".join(
                word(node, i + (8 if tick >= update and i == 3 else 0))
                for i in range(8)
            )
            for off, size in ((0, 64), (13, 17)):
                schedule[tick + 1, address + off, size] = (
                    node * REGION + 0x940 + node * 128 + off,
                    block[off : off + size].hex(),
                    event,
                )
    return {
        "home": node,
        "pa": hex(address),
        "reason": "fanout" if node else "history",
        "decisions": len(delays),
        "decision_latency": delay,
        "decision_cycles": " ".join(map(str, delays)),
        "acks": sum(e == "Adopted" for _, e, _ in transitions),
        "ports": "RWR",
        "write_tick": ports[1][0],
        "cmp_tick": t[bypass + 1],
        "refill_tick": ports[2][0],
        "last_read_tick": end,
        "probes": len(schedule) - before,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-decision-latency", type=int, default=2)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    delay = args.owner_decision_latency
    if not __debug__ or delay < 1:
        parser.error("Assertions must be enabled and decision latency must be positive")
    out = selective_dir(delay) / CASE.name
    if not args.analyze_only:
        run_directed(out, TARGET, CASE.link, True, delay=delay)
    path, pages, tick, full, traffic = inspect_run(out, CASE, SIGNATURE, True, delay)
    count, peers = verify_data(path, pages)
    records, _, _ = replay_run(CASE, path, tick, full, traffic, peers, True, delay)
    lines = [pages[VA + node * REGION] + 0x940 + node * 128 for node in range(2)]
    packets = accesses(path, lines)
    schedule = {}
    results = [
        check(n, addr, records[addr], packets[n], schedule, delay)
        for n, addr in enumerate(lines)
    ]
    plan(out / "plan", schedule)
    repeat = out.with_name("policy-read")
    if not args.analyze_only:
        run_directed(
            repeat, TARGET, CASE.link, True, delay=delay, schedule=out / "plan"
        )
    assert inspect_run(repeat, CASE, SIGNATURE, True, delay)[2] == tick
    assert trace_digest(out) == trace_digest(repeat)
    bad = compare(repeat, schedule)
    assert not bad, bad
    result = ROOT / "results" if delay == 2 else out
    with (result / "numa-selective-policy.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, results[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(results)
    print(
        "PASS",
        tick // CLOCK,
        "cycles",
        count,
        "accesses",
        len(schedule),
        "functional reads",
        results,
    )


if __name__ == "__main__":
    main()
