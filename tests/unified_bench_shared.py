"""Reconstruct the value of each DMA read of an actual O3 working array."""

import gzip
import re
from collections import Counter
from statistics import mean

from cxl_multi import peak
from numa_bench_device import CLOCK, CXL, DEPTH, WINDOW, events, replay
from numa_compare import event as ruby_event

DELAY = 20_000 * CLOCK


def transfers(log, launch, base, n):
    assert re.findall(r"CXL bench start mode=(\w+) tick=(\d+)", log) == [
        ("shared", str(launch))
    ]
    assert re.findall(r"CXL batch id=(\d+) tick=(\d+) lanes=(\d+)", log) == [
        ("1", str(launch), str(n))
    ]
    active, sent, received, values = {}, {}, {}, {}
    last = launch
    overtakes = 0
    for op, text in re.findall(r"CXL (issued|blocked|returned) (.*)", log):
        f = {k: int(v, 0) for k, v in (item.split("=") for item in text.split())}
        i, t, pa = f["index"], f["tick"], f["PA"]
        assert 0 <= i < n and pa == base + i * 64 and f["id"] == 1
        assert last <= t and launch < t < launch + WINDOW
        if op == "issued":
            assert (i, f["ready"], f["size"], f["read"]) == (len(sent), launch, 8, 1)
            assert len(active) < DEPTH and pa not in sent
            active[pa] = sent[pa] = t
        else:
            assert op == "returned" and pa in active and t > active[pa]
            issued = active.pop(pa)
            overtakes += any(v < issued for v in active.values())
            received[pa] = t
            values[pa] = f["value"]
        last = t
    assert len(sent) == len(received) == n and not active
    assert re.findall(r"CXL bench complete mode=(\w+) tick=(\d+) count=(\d+)", log) == [
        ("shared", str(last), str(n))
    ]
    return sent, received, values, overtakes


def observe(path, start, sent, received):
    """Consume stores in Sequencer callback order. check() verifies each byte.

    Sample at SF admission to a backend read or BI forwarding. A cached line
    can be modified while the device is waiting for its recall. It cannot be
    modified during the granted read, even if the callback arrives later.
    """
    zero = bytes(8)
    max_return = max(received.values())
    value = dict.fromkeys(sent, zero)
    initial = value.copy()
    stores = Counter()
    last = {}
    observed = {}
    busy = set()
    host_access = Counter()
    with gzip.open(path, "rb") as trace:
        for row in trace:
            if row.startswith(b"VERSION "):
                _, t, core, _va, pa, _, op, _, _, _, _, after = row.split()
                addr = int(pa, 16) & ~63
                t = int(t)
                if t > max_return:
                    break
                if addr not in sent:
                    continue
                if sent[addr] <= t <= received[addr]:
                    host_access[addr] += 1
                if op != b"ST":
                    continue
                assert addr not in busy, (addr, t)
                value[addr] = bytes.fromhex(after[:16].decode())
                if t <= start:
                    initial[addr] = value[addr]
                else:
                    stores[addr] += 1
                    last[addr] = (int(core), t)
            elif b" SnoopFilter " in row and b", line " in row:
                f = row.split()
                addr = int(f[7][:-1], 16)
                if addr not in sent:
                    continue
                op = f[3]
                before, after = f[4].split(b">")
                if before == after:
                    continue
                t = int(f[0])
                if op == b"DeviceRead" and after in (
                    b"DevRdI",
                    b"DevRdS",
                    b"BI_Forward",
                ):
                    assert sent[addr] < t < received[addr] and addr not in observed
                    busy.add(addr)
                    core, tick = last.get(addr, ("", ""))
                    observed[addr] = {
                        "admit_tick": t,
                        "source": after.decode(),
                        "cpu_stores": stores[addr],
                        "last_writer": core,
                        "last_store_tick": tick,
                        "initial": int.from_bytes(initial[addr], "little"),
                        "expected": int.from_bytes(value[addr], "little"),
                    }
                elif before in (b"DevRdI", b"DevRdS", b"BI_Forward"):
                    assert op in (b"MemoryData", b"ForwardData") and addr in busy
                    admit = observed[addr]["admit_tick"]
                    assert t < received[addr] and (
                        admit < t or (admit == t and before == b"BI_Forward")
                    )
                    busy.remove(addr)
                    observed[addr]["reply_tick"] = t
    assert not busy and observed.keys() == sent.keys()
    for line, obs in observed.items():
        obs["overlap_packets"] = host_access[line]
    return observed


def compare_values(observed, values):
    assert observed.keys() == values.keys()
    for addr, r in observed.items():
        assert r["expected"] == values[addr], (hex(addr), r, hex(values[addr]))


def contested(folder, job, start, end, details, metrics):
    """Preserve the short Home/SF traces for actual BI stalls and retries."""
    if not (metrics["home_HoldBI"] or metrics["bi_retry"]):
        return []
    lines = {int(r["pa"], 16): int(r["issued_tick"]) for r in details}
    traces = events(folder / "events.trace.gz", start + DELAY, end, lines)
    exported = []
    for addr, rows in traces.items():
        if not any(e in ("HoldBI", "Retry") for _, _, e, _ in rows):
            continue
        for tick, node, event, edge in rows:
            if node == "PORT":
                event, edge = ("read" if event else "write"), f"offset {edge}"
            exported.append(
                {
                    "workload": job.case,
                    "mode": job.mode,
                    "policy": job.policy,
                    "pa": hex(addr),
                    "tick": tick,
                    "controller": node,
                    "event": event,
                    "transition": edge,
                }
            )
    for key, name in (("home_HoldBI", "HoldBI"), ("bi_retry", "Retry")):
        assert sum(r["event"] == name for r in exported) == metrics[key]
    return exported


def shared_reads(folder, job, start, end, stats):
    launch = start + DELAY
    assert launch + WINDOW < end
    offset, n = job.span
    log = (folder / "run.log").read_text()
    sent, received, values, overtakes = transfers(log, launch, CXL + offset, n)
    path = folder / "events.trace.gz"
    rows = events(path, launch, end, sent)
    observed = observe(path, start, sent, received)
    compare_values(observed, values)
    intervals = []
    counts = Counter()
    previous = 0
    details = []
    for addr, at in received.items():
        one = Counter()
        try:
            tick = replay(rows[addr], sent[addr], at, True, job.forward, one, intervals)
        except (AssertionError, ValueError, TypeError) as exc:
            raise AssertionError(f"{folder} {addr:#x} {rows[addr]}") from exc
        previous = max(previous, tick) + 1
        assert previous == at
        counts.update(one)
        r = observed[addr]
        assert int(r["source"] == "BI_Forward") == one["forwarded"]
        sources = "|".join(
            s.split(">")[0] for _, m, e, s in rows[addr] if m == "L2Cache" and e == "BI"
        )
        details.append(
            dict(
                workload=job.case,
                mode=job.mode,
                policy=job.policy,
                index=(addr - CXL - offset) // 64,
                pa=hex(addr),
                issued_tick=sent[addr],
                returned_tick=at,
                bi_sources=sources,
                retries=one["Retry"],
                **r,
                received=values[addr],
            )
        )
    details.sort(key=lambda r: r["index"])
    for ctrl, checks in {
        "DMA": {"ReadRequest": n, "Data": n, "WriteRequest": 0, "Ack": 0},
        "Directory": {"DeviceAccess": n},
        "L2Cache": {
            "BI": len(intervals),
            "Owned.BI": counts["bi_owned"],
            "V.BI": counts["bi_victim"],
            "O.BI": counts["bi_owner"] - counts["bi_grant"],
            "Grant.BI": counts["bi_grant"],
        },
        "SnoopFilter": {
            "BIRspData": counts["BIRspData"],
            "BIRspI": counts["BIRspI"],
            "Retry": counts["Retry"],
            "ForwardData": counts["forwarded"],
            "BI_WB.MemoryAck": 0 if job.forward else counts["BIRspData"],
            "BI_ReadWB.MemoryAck": counts["forwarded"],
            "DevWr.MemoryAck": 0,
        },
    }.items():
        for key, num in checks.items():
            assert ruby_event(stats, ctrl + "_Controller." + key) == num, (
                folder,
                ctrl,
                key,
                num,
            )
    assert counts["forwarded"] == (counts["BIRspData"] if job.forward else 0)
    assert counts["forwarded"] + counts["dma_backend_reads"] == n
    assert (
        counts["bi_owner"] + counts["bi_owned"] + counts["bi_victim"]
        == counts["BIRspData"]
    )
    bi = counts["BIRspData"] + counts["BIRspI"]
    assert len(intervals) == bi + counts["Retry"]
    lat = sorted((received[a] - t) / CLOCK for a, t in sent.items())
    summary = {
        "dma_count": n,
        "dma_peak": peak((t, received[a]) for a, t in sent.items()),
        "burst_cycles": round((max(received.values()) - launch) / CLOCK, 3),
        "dma_mean_cycles": round(mean(lat), 3),
        "dma_p95_cycles": lat[(95 * n - 1) // 100],
        "dma_max_cycles": lat[-1],
        "dma_overtakes": overtakes,
        "bi_count": bi,
        "bi_peak": peak(intervals),
        "bi_owner": counts["bi_owner"],
        "bi_victim": counts["bi_victim"],
        "bi_owned": counts["bi_owned"],
        "bi_data": counts["BIRspData"],
        "bi_clean": counts["BIRspI"],
        "bi_retry": counts["Retry"],
        "forwarded": counts["forwarded"],
        "dma_backend_reads": counts["dma_backend_reads"],
        "updated_lines": sum(r["cpu_stores"] > 0 for r in details),
        "changed_words": sum(r["expected"] != r["initial"] for r in details),
        "overlap_lines": sum(r["overlap_packets"] > 0 for r in details),
    }
    return summary, details
