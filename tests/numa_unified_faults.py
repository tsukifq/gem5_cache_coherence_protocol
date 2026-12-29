#!/usr/bin/env python3
"""Inject single faults into copies of the unified pressure trace.

Run tests/numa_unified.py first. Five mutations target the same write BI
which had to wait for a migration. The sixth changes a byte outside the
8-byte DMA read result, so only a full-line check can detect it.
"""

from collections import Counter
from copy import deepcopy

from numa_unified import (
    BASE,
    CASES,
    MAILBOX,
    OFFSET,
    OUT,
    Trace,
    config,
    correlate,
    device,
    messages,
    replay_line,
    routes,
    snapshots,
)


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    case = next(c for c in CASES if c.name == "pressure")
    folder = OUT / case.name
    stats, _ = snapshots(case)
    shift = config(case, folder, stats)
    packets, _ = device(case, (OUT / f"{case.name}.log").read_text())
    issued, _ = correlate(Trace(folder, MAILBOX, BASE, shift).protocol, packets)
    lines, _, rank, _ = routes(folder / "cpu.trace", case, stats)
    queues = messages(folder, case)

    def replay(addr, events, wire):
        details = {}
        replay_line(addr, events, wire, case, issued, rank, Counter(), [], details)
        return details

    # Require an unmodified positive control on all four lanes. Select a
    # real race from the replay, independently of any published CSV.
    details = {}
    for lane in range(4):
        addr = BASE + OFFSET + 64 * lane
        details.update(replay(addr, lines[addr], deepcopy(queues[addr])))
    assert len(details) == case.rounds * 4
    seq, lane = min(
        key
        for key, item in details.items()
        if not item["read"] and item.get("arrival_state") == "Migrating"
    )
    addr = BASE + OFFSET + 64 * lane
    d = details[seq, lane]
    assert d["old_owner"] != d["new_owner"] == d["recall_owner"]
    assert d["arrival"] <= d["adopt_tick"] <= d["bi_tick"]

    def reject(name, wire, events=None):
        try:
            replay(addr, lines[addr] if events is None else events, wire)
        except AssertionError:
            print(f"Rejected {name}")
            return
        raise AssertionError(f"Accepted {name} on {addr:#x}")

    clean = queues[addr]
    bad = deepcopy(clean)
    reply = next(m for m in bad["deviceResponses"] if m.kind == "DATA")
    assert len(reply.block) == 64
    reply.block = reply.block[:-1] + bytes([reply.block[-1] ^ 1])
    reject("corrupt DMA read tail", bad)

    bad = deepcopy(clean)
    [ack] = [
        m
        for m in bad["responses"]
        if m.kind == "WB_ACK" and d["probe_tick"] < m.arrival <= d["adopt_tick"]
    ]
    assert ack.sender == d["new_owner"]
    ack.sender = d["old_owner"]
    reject("adoption ACK from former owner", bad)

    bad = deepcopy(clean)
    [dirty] = [
        m
        for m in bad["responses"]
        if m.kind == "DATA" and d["bi_tick"] < m.arrival <= d["reply_tick"]
    ]
    bad["responses"].remove(dirty)
    reject("missing dirty owner data", bad)

    bad = deepcopy(clean)
    [wb] = [
        m
        for m in bad["toClient"]
        if m.kind == "MEMORY_WB" and d["sf_reply_tick"] < m.arrival <= d["wb_done"]
    ]
    bad["toClient"].remove(wb)
    reject("missing backing write ACK", bad)

    bad = deepcopy(clean)
    [patch] = [m for m in bad["fromClient"] if m.sent == d["grant"]]
    assert patch.offset == patch.length == 4
    patch.offset += 1
    reject("misaligned partial DMA write", bad)

    events = lines[addr].copy()
    [i] = [
        i
        for i, row in enumerate(events)
        if row[0] == d["bi_tick"] and row[2:4] == ("L2Cache", "BI")
    ]
    assert events[i][-1] == f"owner={d['new_owner']}"
    events[i] = (*events[i][:-1], f"owner={d['old_owner']}")
    reject("BI addressed to former owner", deepcopy(clean), events)
    print(f"Rejected all six mutations on {addr:#x}, migration at sequence {seq}")


if __name__ == "__main__":
    main()
