"""Replay MESIExDevice's full stream log at the server's 1 GHz device clock."""

import re
from collections import defaultdict

CLOCK = 1000
CXL = 0x8000000
TIMEOUT = 10_000 * CLOCK  # MESIExDevice default used by mesi_ex_server.py
ISSUE = re.compile(
    r"issued id=1 index=(\d+) tick=(\d+) PA=(0x[\da-f]+) size=8 read=1 ready=(\d+)"
)
RETURN = re.compile(r"returned id=1 index=(\d+) tick=(\d+) PA=(0x[\da-f]+) value=(\d+)")
BLOCK = re.compile(r"blocked id=1 index=(\d+) tick=(\d+) PA=(0x[\da-f]+)")


def _messages(log):
    for line in log:
        if "CXL " in line:
            prefix, _, text = line.partition("CXL ")
            if not prefix or prefix.endswith("info: ") or "MESIExDevice.cc:" in prefix:
                yield text.rstrip()


def _edge(tick, cycles):
    # ClockedObject::clockEdge rounds a callback up before adding cycles.
    return ((tick + CLOCK - 1) // CLOCK + cycles) * CLOCK


def audit(folder, start, end, offset, lines, gap, depth, timeout=TIMEOUT):
    """Return stream metrics and ordered (index, issue, return, word) by PA.

    offset is in bytes from the CXL physical base. Latencies include drain
    callbacks. Occupancy and issue quartiles use only the workbegin/workend ROI.
    The checker requires every packet, i.e. bench_trace_limit=0.
    """
    with (folder / "run.log").open() as log:
        return _replay(_messages(log), start, end, offset, lines, gap, depth, timeout)


def _replay(messages, start, end, offset, lines, gap, depth, timeout=TIMEOUT):
    if not __debug__:
        raise RuntimeError("Run device verification without -O")
    assert start < end and gap >= 1 and 1 <= depth <= 16
    assert lines > 0 and offset >= 0 and offset % 64 == 0
    assert next(messages, None) == f"bench start mode=stream tick={start}"
    assert next(messages, None) == f"batch id=1 tick={start} lanes={lines}"
    base = CXL + offset
    duration = end - start
    by_address = defaultdict(list)
    active = {}
    latencies = []
    quarters = [0] * 4
    issued = blocked = peak = overtakes = checksum = 0
    busy_ticks = inflight_ticks = max_gap = 0
    last = ready = start
    first = last_issue = last_return = 0
    scheduled = _edge(start, 1)
    pending_since = None
    stopped = cancelled = False
    returned_roi = None
    for text in messages:
        if text.startswith("bench complete "):
            assert stopped and not active and issued == len(latencies) > 0
            assert text == f"bench complete mode=stream tick={last} count={issued}"
            break
        if text.startswith("stream cancel "):
            # A rejected offer never entered Ruby and must not get a reply.
            assert pending_since is not None and not stopped and not cancelled
            assert end - pending_since <= timeout
            pa = base + 64 * (issued % lines)
            assert text == f"stream cancel id=1 index={issued} tick={end} PA={pa:#x}"
            cancelled = True
            pending_since = None
            continue
        stop = text.startswith("stream stop ")
        if stop:
            assert not stopped and pending_since is None and last <= end
            assert scheduled is None or scheduled >= end
            returned_roi = len(latencies)
            assert text == (
                f"stream stop tick={end} issued={issued} returned={returned_roi} "
                f"active={len(active)}"
            )
            stopped = True
            tick = end
        else:
            assert not cancelled or stopped
            match = (
                ISSUE.fullmatch(text) or RETURN.fullmatch(text) or BLOCK.fullmatch(text)
            )
            assert match, text
            index, tick = int(match[1]), int(match[2])
            pa = int(match[3], 16)
            assert pa == base + 64 * (index % lines), text
            assert last <= tick and (tick <= end or stopped), text
            assert scheduled is None or tick <= scheduled, text
        if last < end:
            delta = min(tick, end) - last
            busy_ticks += delta * bool(active)
            inflight_ticks += delta * len(active)
        last = tick
        if stop:
            scheduled = None
            continue

        if match.re is RETURN:
            assert pa in active and active[pa][0] == index, text
            # A single timing port serializes simultaneous callbacks.
            assert tick > last_return and 0 < tick - active[pa][1] <= timeout, text
            last_return = tick
            overtakes += index != next(iter(active.values()))[0]
            _, sent = active.pop(pa)
            word = int(match[4])
            assert 0 <= word < 1 << 64
            checksum ^= word
            latencies.append(tick - sent)
            by_address[pa].append((index, sent, tick, word))
        else:
            assert not stopped and index == issued and tick >= ready, text
            assert len(active) < depth and pa not in active, text
            if pending_since is None:
                assert tick == scheduled, text
            else:
                assert tick - pending_since <= timeout, text
            scheduled = None
            if match.re is BLOCK:
                if pending_since is None:
                    pending_since = tick
                blocked += 1
                continue
            assert int(match[4]) == ready, text
            pending_since = None
            active[pa] = index, tick
            peak = max(peak, len(active))
            if issued:
                max_gap = max(max_gap, tick - last_issue)
            else:
                first = tick
            last_issue = tick
            quarters[min(3, (tick - start) * 4 // duration)] += 1
            issued += 1
            ready = _edge(tick, gap)

        # Only the next cyclic address may issue. An intervening response
        # cannot move an already scheduled offer or bypass a blocked packet.
        head = base + 64 * (issued % lines)
        if (
            not stopped
            and pending_since is None
            and scheduled is None
            and len(active) < depth
            and head not in active
        ):
            scheduled = max(_edge(tick, 1), ready)
    else:
        raise AssertionError("No stream completion")

    total = sum(latencies)
    latencies.sort()
    assert next(messages, None) == (
        f"stream summary issued={issued} returned={issued} peak={peak} "
        f"blocked={blocked} checksum={checksum} latency_sum={total} "
        f"latency_max={latencies[-1]}"
    )
    assert next(messages, None) is None
    row = {
        "dma_count": issued,
        "dma_returned_roi": returned_roi,
        "dma_active_at_stop": issued - returned_roi,
        "dma_drain_cycles": (last - end) / CLOCK,
        "dma_peak": peak,
        "dma_blocked": blocked,
        "dma_cancelled": int(cancelled),
        "dma_overtakes": overtakes,
        "dma_unique_lines": len(by_address),
        "dma_passes": issued // lines,
        "dma_mean_cycles": round(total / (CLOCK * issued), 3),
        "dma_max_cycles": latencies[-1] / CLOCK,
        "dma_first_tick": first,
        "dma_last_issue_tick": last_issue,
        "dma_last_return_tick": last_return,
        "dma_coverage_pct": round(100 * busy_ticks / duration, 4),
        "dma_span_pct": round(100 * (last_issue - first) / duration, 4),
        "dma_mean_inflight": round(inflight_ticks / duration, 5),
        "dma_max_issue_gap_cycles": max_gap / CLOCK,
        "dma_checksum": checksum,
    }
    for p in (25, 50, 75, 90, 95, 99):
        row[f"dma_p{p}_cycles"] = latencies[(issued * p - 1) // 100] / CLOCK
    for q, n in enumerate(quarters, 1):
        row[f"dma_q{q}"] = n
    return row, dict(by_address)


def _self_test():
    """Two cyclic lines, an overtaking read, a retry and a cancelled offer."""
    sample = """CXL bench start mode=stream tick=10000
CXL batch id=1 tick=10000 lanes=2
CXL issued id=1 index=0 tick=11000 PA=0x8000fc0 size=8 read=1 ready=10000
CXL issued id=1 index=1 tick=15000 PA=0x8001000 size=8 read=1 ready=15000
CXL returned id=1 index=1 tick=16001 PA=0x8001000 value=2
CXL returned id=1 index=0 tick=19001 PA=0x8000fc0 value=1
CXL issued id=1 index=2 tick=21000 PA=0x8000fc0 size=8 read=1 ready=19000
CXL blocked id=1 index=3 tick=25000 PA=0x8001000
CXL issued id=1 index=3 tick=26000 PA=0x8001000 size=8 read=1 ready=25000
CXL returned id=1 index=2 tick=27001 PA=0x8000fc0 value=4
CXL blocked id=1 index=4 tick=30000 PA=0x8000fc0
CXL stream cancel id=1 index=4 tick=30000 PA=0x8000fc0
CXL stream stop tick=30000 issued=4 returned=3 active=1
CXL returned id=1 index=3 tick=32001 PA=0x8001000 value=8
CXL bench complete mode=stream tick=32001 count=4
CXL stream summary issued=4 returned=4 peak=2 blocked=2 checksum=15 latency_sum=21004 latency_max=8001
"""

    def check(log):
        return _replay(_messages(log.splitlines()), 10000, 30000, 0xFC0, 2, 4, 2)

    row, lines = check(sample)
    assert lines[0x8000FC0] == [(0, 11000, 19001, 1), (2, 21000, 27001, 4)]
    assert [row[f"dma_q{i}"] for i in range(1, 5)] == [1] * 4
    assert row["dma_coverage_pct"] == 85.005 and row["dma_mean_inflight"] == 0.95015
    assert row["dma_drain_cycles"] == 2.001 and row["dma_overtakes"] == 1
    assert row["dma_p50_cycles"] == 6.001 and row["dma_p99_cycles"] == 8.001
    faults = {
        "wrong line": ("PA=0x8000fc0", "PA=0x8001000"),
        "stale index": ("returned id=1 index=2", "returned id=1 index=0"),
        "early issue": ("tick=21000", "tick=20000"),
        "wrong rate": ("ready=15000", "ready=14000"),
        "lost retry": ("CXL blocked id=1 index=3 tick=25000 PA=0x8001000\n", ""),
        "unmatched cancel": (
            "stream cancel id=1 index=4",
            "stream cancel id=1 index=5",
        ),
        "false drain": ("active=1", "active=0"),
        "lost callback": (
            "CXL returned id=1 index=3 tick=32001 PA=0x8001000 value=8\n",
            "",
        ),
        "bad word": ("value=8", "value=9"),
        "bad total": ("latency_sum=21004", "latency_sum=21005"),
    }
    for name, (old, new) in faults.items():
        assert old in sample
        try:
            check(sample.replace(old, new, 1))
        except AssertionError:
            continue
        raise AssertionError(f"Undetected stream corruption: {name}")
    print(f"Stream replay passed and rejected {len(faults)} faults")


if __name__ == "__main__":
    _self_test()
