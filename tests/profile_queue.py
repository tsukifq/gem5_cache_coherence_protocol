"""Reconstruct CXL media-side scheduling from its trace and DDR counters.

Each event is counted in (start, end] and separately over the full run.
Wait and latency samples follow all requests *accepted* in that interval,
including responses returned during the drain. Bandwidth is counted at
successful sends to MemCtrl, not at the upstream Ruby PORT or DDR pins.
"""

import gzip
from collections import Counter, deque
from dataclasses import dataclass

NS = 1000  # default gem5 tick is 1 ps
BASE = 128 << 20
LINE = 64
DIR = ("write", "read")
OPS = ("accept", "reject", "send", "busy", "return", "done")


def fold_media(stats):
    """Sum only additive counters. Retain the raw second-channel values."""
    if "system.cxl_channel1.readReqs" not in stats:
        return stats
    assert "cxl.folded" not in stats
    stats["cxl.folded"] = 1
    for field in (
        "readReqs",
        "writeReqs",
        "readBursts",
        "writeBursts",
        "numRdRetry",
        "numWrRetry",
        "bytesReadSys",
        "bytesWrittenSys",
        "dram.readBursts",
        "dram.writeBursts",
        "dram.dramBytesRead",
        "dram.dramBytesWritten",
        "servicedByWrQ",
        "mergedWrBursts",
    ):
        key = "system.mem_ctrls2." + field
        stats[key] = stats.get(key, 0) + stats.get("system.cxl_channel1." + field, 0)
    return stats


@dataclass
class Request:
    key: tuple
    accepted: int
    sent: int = 0
    returned: int = 0
    residual: int = 0


def _choose(p, pending, last, burst):
    """FIFO within each direction. Batch length counts successful issues."""
    if not all(pending):
        return int(bool(pending[1]))
    if p.policy == "fcfs" or last is None:
        return int(pending[1][0] < pending[0][0])
    return last if burst < p.batch_size else 1 - last


def _crosscheck(counts, stats):
    for name, key in (
        ("admitted", "accept"),
        ("denied", "reject"),
        ("dispatched", "send"),
        ("mediaRetries", "busy"),
        ("replies", "return"),
        ("completions", "done"),
        ("switches", "switches"),
        ("waitTicks", "wait_ticks"),
    ):
        measured = stats["system.cxl_ctrl." + name]
        assert measured == counts[key], (name, counts[key], measured)
    for name, kind, op in (("read", "Read", "Rd"), ("write", "Written", "Wr")):
        for field, expected in (
            (name + "Reqs", counts[name + "_send"]),
            (name + "Bursts", counts[name + "_send"]),
            ("num" + op + "Retry", counts[name + "_busy"]),
            ("bytes" + kind + "Sys", counts[name + "_bytes"]),
        ):
            measured = stats["system.mem_ctrls2." + field]
            assert expected == measured, (field, expected, measured)


def _sample(row, prefix, values):
    values.sort()
    n = len(values)
    row[prefix + "mean_ns"] = round(sum(values) / (NS * n), 5) if n else ""
    for q in (50, 95, 99):
        row[prefix + f"p{q}_ns"] = values[(q * n - 1) // 100] / NS if n else ""
    row[prefix + "max_ns"] = values[-1] / NS if n else ""


class _Replay:
    def __init__(self, p, start, end, *, require_port=True):
        assert p.policy in ("fcfs", "batch") and p.batch_size > 0
        assert 0 <= start < end
        self.p = p
        self.require_port = require_port
        self.start, self.end = start, end
        self.depth = (p.write_queue_depth, p.read_queue_depth)
        self.service = (p.write_service_ticks, p.read_service_ticks)
        self.delay = (p.write_delay_ns * NS, p.read_delay_ns * NS)
        assert min(self.depth + self.service) > 0 and min(self.delay) >= 0
        self.pending = (deque(), deque())
        self.history = deque()
        self.writes = 0
        self.active = {}
        self.lines = set()
        self.retry = self.blocked = self.port = None
        self.last = None
        self.burst = self.free = self.now = 0
        self.roi, self.total = Counter(), Counter()
        self.sends = Counter()
        self.wait = ([], [])
        self.latency = ([], [])
        self.middle = (start + (end - start) // 4, end - (end - start) // 4)
        self.turn_ticks = self.service_ticks = self.occupied = 0

    def overlap(self, a, b):
        return max(0, min(b, self.end) - max(a, self.start))

    def select(self, t, op, i, d, req):
        selected = _choose(self.p, self.pending, self.last, self.burst)
        expected = (
            self.blocked if self.blocked is not None else self.pending[selected][0]
        )
        assert i == expected and i == self.pending[d][0], (t, i, expected)
        switch = self.last is not None and d != self.last
        change = self.p.turnaround_ns * NS if switch else 0
        assert t >= max(req.accepted + NS, self.free + change), (
            t,
            i,
            req,
            self.free,
            change,
        )
        for c in self.windows(t):
            c[op, d, (req.key[0] >> 6) & 1] += 1
        if op == "busy":
            self.blocked = i
            return
        self.blocked = None
        self.pending[d].popleft()
        req.sent = t
        if getattr(self.p, "curve_limit_mbps", 0):
            while self.history and self.history[0][0] <= t - 4096 * NS:
                self.writes -= self.history.popleft()[1]
            if d:
                x = len(self.history) / 64
                cap = self.p.curve_limit_mbps / 1000
                rho = min(0.98, x / cap)
                extra = x * self.p.curve_linear_ps
                extra += max(0, self.writes / 64 - cap / 3) * self.p.curve_write_ps
                extra += max(0, rho / (1 - rho) - 1) * self.p.curve_knee_ps
                req.residual = int(min(1500000, extra) + 0.5)
            self.writes += 1 - d
            self.history.append((t, 1 - d))
        self.turn_ticks += self.overlap(self.free, self.free + change)
        self.free = t + self.service[d]
        self.service_ticks += self.overlap(t, self.free)
        self.burst = 1 if self.last != d else self.burst + 1
        self.last = d
        if self.middle[0] < t <= self.middle[1]:
            self.sends[d] += 1
        for c in self.windows(t):
            c["switches"] += switch
            c["wait_ticks"] += t - req.accepted
            c[DIR[d] + "_bytes"] += req.key[1]

    def windows(self, t):
        return (self.total, self.roi) if self.start < t <= self.end else (self.total,)

    def event(self, row):
        _, tick, kind, seq, pa, size, rd, nr, nw, n = row.split()
        t, i, addr, d = int(tick), int(seq), int(pa, 16), int(rd)
        key = addr, int(size), d
        line = addr // LINE
        op = kind.decode()
        assert op in OPS and d in (0, 1) and self.now <= t
        assert (
            BASE <= addr < BASE + self.p.capacity_bytes
            and 0 < key[1] <= LINE - addr % LINE
        )
        assert not d or key[1] == LINE
        assert self.port is None, ("missing PORT", self.port)
        delta = self.overlap(self.now, t)
        if delta:
            self.occupied += delta * len(self.active)
            self.peak(self.roi)
        self.now = t
        if op in ("reject", "accept"):
            assert line not in self.lines
            assert self.retry is None or self.retry == key
            full = (
                len(self.active) == self.p.max_outstanding
                or len(self.pending[d]) == self.depth[d]
            )
            if op == "reject":
                assert self.retry is None and i == 0 and full
                self.retry = key
            else:
                assert not full and i == self.total["accept"] + 1
                self.retry = None
                self.lines.add(line)
                self.active[i] = Request(key, t)
                self.pending[d].append(i)
                if self.require_port:
                    self.port = (t, addr, d)
        else:
            assert i in self.active, (i, op)
            req = self.active[i]
            assert req.key == key
            if op in ("send", "busy"):
                assert not req.sent and self.pending[d]
                self.select(t, op, i, d, req)
            elif op == "return":
                assert req.sent and t > req.sent and not req.returned
                req.returned = t
            else:
                # Do not expose a completed read or release an outstanding
                # slot while that very transfer still occupies the datapath.
                finish = max(req.sent + self.service[d], req.returned + self.delay[d])
                assert req.returned and t % NS == 0 and t >= finish, (t, i, finish)
                if getattr(self.p, "curve_limit_mbps", 0):
                    ready = (
                        (req.returned + NS - 1) // NS * NS
                        + self.delay[d]
                        + req.residual
                    )
                    # These benches never backpressure responses on this port.
                    assert (
                        t
                        == (max(req.sent + self.service[d], ready) + NS - 1) // NS * NS
                    )
                if self.start < req.accepted <= self.end:
                    self.wait[d].append(req.sent - req.accepted)
                    self.latency[d].append(t - req.accepted)
                del self.active[i]
                self.lines.remove(line)
        assert (int(nr), int(nw), int(n)) == (
            len(self.pending[1]),
            len(self.pending[0]),
            len(self.active),
        ), row
        for c in self.windows(t):
            c[op] += 1
            c[DIR[d] + "_" + op] += 1
            self.peak(c)

    def peak(self, c):
        c["peak"] = max(c["peak"], len(self.active))
        for d, name in enumerate(DIR):
            c[name + "_peak"] = max(c[name + "_peak"], len(self.pending[d]))

    def check(self, stream, stats, final):
        for row in stream:
            if row.startswith(b"CTRL "):
                self.event(row)
            elif row.startswith(b"PORT "):
                _, t, ctrl, pa, rd, sender = row.split()
                addr = int(pa, 16)
                if addr >= BASE or ctrl == b"2":
                    assert ctrl == sender == b"2" and self.port == (
                        int(t),
                        addr,
                        int(rd),
                    ), row
                    self.port = None
        assert not self.active and not any(self.pending) and not self.lines
        assert self.port is self.retry is self.blocked is None
        assert self.total["done"] == self.total["accept"] == self.total["send"]
        assert self.now <= final["finalTick"] and stats["simFreq"] == NS * 10**9
        _crosscheck(self.roi, stats)
        _crosscheck(self.total, final)
        if getattr(self.p, "dual", False):
            for c, snapshot in ((self.roi, stats), (self.total, final)):
                assert snapshot["cxl.folded"]
                for d, name, op in ((1, "read", "Rd"), (0, "write", "Wr")):
                    for key, field in (
                        ("send", name + "Reqs"),
                        ("busy", "num" + op + "Retry"),
                    ):
                        assert c[key, d, 1] == snapshot.get(
                            "system.cxl_channel1." + field, 0
                        )
                        assert (
                            c[key, d, 0] + c[key, d, 1]
                            == snapshot["system.mem_ctrls2." + field]
                        )
        result = {}
        for suffix, c in (("", self.roi), ("_total", self.total)):
            for prefix in ("", "read_", "write_"):
                for op in (*OPS, "peak"):
                    result["q_" + prefix + op + suffix] = c[prefix + op]
            for field in ("switches", "read_bytes", "write_bytes", "wait_ticks"):
                result["q_" + field + suffix] = c[field]
        duration = self.end - self.start
        assert self.turn_ticks + self.service_ticks <= duration
        result["q_service_pct"] = round(100 * self.service_ticks / duration, 5)
        result["q_turnaround_pct"] = round(100 * self.turn_ticks / duration, 5)
        result["q_mean_outstanding"] = round(self.occupied / duration, 5)
        for d, name in enumerate(DIR):
            prefix = "q_" + name + "_"
            assert len(self.latency[d]) == self.roi[name + "_accept"]
            _sample(result, prefix, self.latency[d])
            _sample(result, prefix + "wait_", self.wait[d])
            result[prefix + "GBs"] = round(
                self.roi[name + "_send"] * LINE * NS / duration, 5
            )
            result[prefix + "mid_GBs"] = round(
                self.sends[d] * LINE * NS / (self.middle[1] - self.middle[0]), 5
            )
        return result


def audit(job, start, end, stats, final, *, require_port=True):
    """Only a traffic generator wired directly to the controller lacks PORT."""
    if not __debug__:
        raise RuntimeError("Queue checks require assertions")
    if getattr(job.profile, "curve_limit_mbps", 0):
        import configparser

        cfg = configparser.ConfigParser(interpolation=None)
        assert cfg.read(job.folder / "config.ini")
        for k in (
            "curve_limit_mbps",
            "curve_linear_ps",
            "curve_write_ps",
            "curve_knee_ps",
        ):
            assert cfg["system.cxl_ctrl"].getint(k) == getattr(job.profile, k)
    with gzip.open(job.folder / "events.trace.gz", "rb") as stream:
        return _Replay(job.profile, start, end, require_port=require_port).check(
            stream, stats, final
        )


def _self_test():
    """Witness a refused write, a locked DDR retry, and two forced switches."""
    from types import SimpleNamespace

    p = SimpleNamespace(
        capacity_bytes=1 << 20,
        policy="batch",
        batch_size=2,
        max_outstanding=4,
        read_queue_depth=2,
        write_queue_depth=1,
        read_service_ticks=2000,
        write_service_ticks=3000,
        turnaround_ns=1,
        read_delay_ns=2,
        write_delay_ns=3,
    )
    data = b"""CTRL 1000 accept 1 0x8000000 64 1 1 0 1
PORT 1000 2 0x8000000 1 2
CTRL 1100 accept 2 0x8000044 4 0 1 1 2
PORT 1100 2 0x8000044 0 2
CTRL 1200 accept 3 0x8000080 64 1 2 1 3
PORT 1200 2 0x8000080 1 2
CTRL 2000 send 1 0x8000000 64 1 1 1 3
CTRL 2500 accept 4 0x80000c0 64 1 2 1 4
PORT 2500 2 0x80000c0 1 2
CTRL 2600 reject 0 0x8000100 64 0 2 1 4
CTRL 4000 busy 3 0x8000080 64 1 2 1 4
CTRL 5000 send 3 0x8000080 64 1 1 1 4
CTRL 5600 return 1 0x8000000 64 1 1 1 4
CTRL 8000 done 1 0x8000000 64 1 1 1 3
CTRL 8000 send 2 0x8000044 4 0 1 0 3
CTRL 9000 accept 5 0x8000100 64 0 1 1 4
PORT 9000 2 0x8000100 0 2
CTRL 9500 return 2 0x8000044 4 0 1 1 4
CTRL 9700 return 3 0x8000080 64 1 1 1 4
CTRL 11000 send 5 0x8000100 64 0 1 0 4
CTRL 12000 done 3 0x8000080 64 1 1 0 3
CTRL 13000 done 2 0x8000044 4 0 1 0 2
CTRL 15000 send 4 0x80000c0 64 1 0 0 2
CTRL 16500 return 5 0x8000100 64 0 0 0 2
CTRL 17200 return 4 0x80000c0 64 1 0 0 2
CTRL 20000 done 4 0x80000c0 64 1 0 0 1
CTRL 20000 done 5 0x8000100 64 0 0 0 0
"""

    def snapshot(n):
        ctrl = {
            "admitted": 2 if n == 2 else 5,
            "denied": 1,
            "dispatched": n + 2,
            "mediaRetries": 1,
            "replies": 3 if n == 2 else 5,
            "completions": 1 if n == 2 else 5,
            "switches": n - 1,
            "waitTicks": 13700 if n == 2 else 26200,
        }
        row = {
            "readReqs": n,
            "readBursts": n,
            "numRdRetry": 1,
            "bytesReadSys": 64 * n,
            "writeReqs": 2,
            "writeBursts": 2,
            "numWrRetry": 0,
            "bytesWrittenSys": 68,
        }
        return {
            "finalTick": 20000,
            "simFreq": 10**12,
            **{"system.mem_ctrls2." + k: v for k, v in row.items()},
            **{"system.cxl_ctrl." + k: v for k, v in ctrl.items()},
        }

    def verify(events, **changes):
        config = SimpleNamespace(**{**vars(p), **changes})
        return _Replay(config, 1500, 11000).check(
            events.splitlines(), snapshot(2), snapshot(3)
        )

    row = verify(data)
    direct = (r for r in data.splitlines() if not r.startswith(b"PORT "))
    assert row == _Replay(p, 1500, 11000, require_port=False).check(
        direct, snapshot(2), snapshot(3)
    )
    assert row["q_send"] == 4 and row["q_accept"] == 2 and row["q_done"] == 1
    assert row["q_done_total"] == 5 and row["q_switches"] == 1
    assert row["q_switches_total"] == 2 and row["q_peak"] == 4
    assert row["q_read_p99_ns"] == 17.5 and row["q_write_wait_mean_ns"] == 2
    assert row["q_reject"] == row["q_busy"] == 1 and row["q_write_bytes"] == 68
    assert row["q_read_mid_GBs"] == round(64000 / 4750, 5)

    edits = [
        (b"1100 2 0x8000044", b"1100 2 0x8000040"),
        (b"PORT 9000 2 0x8000100 0 2\n", b""),
        (b"8000044 4 0", b"8000044 2 0"),
        (b"64 0 2 1 4", b"64 0 1 1 4"),
        (b"2600 reject 0 0x8000100", b"2600 reject 0 0x8000140"),
        (b"4000 busy", b"3999 busy"),
        (b"8000 done", b"7000 done"),
        (b"8000 done", b"7999 done"),
        (b"9500 return 2", b"9500 return 3"),
        (b"8000 send", b"7999 send"),
        (b"1000 accept 1", b"1000 accept 2"),
        (b"11000 send", b"11001 send"),
        (b"20000 done 5", b"21000 done 5"),
        (b"CTRL 20000 done 5 0x8000100 64 0 0 0 0\n", b""),
        (b"CTRL 9700 return 3 0x8000080 64 1 1 1 4\n", b""),
    ]
    faults = []
    for old, new in edits:
        assert old in data
        faults.append((data.replace(old, new), {}))
    faults.extend(
        (data, patch)
        for patch in (
            {"policy": "fcfs"},
            {"batch_size": 1},
            {"batch_size": 3},
            {"read_queue_depth": 1},
            {"max_outstanding": 3},
            {"max_outstanding": 5, "write_queue_depth": 2},
        )
    )
    for events, patch in faults:
        try:
            verify(events, **patch)
        except AssertionError:
            continue
        raise AssertionError(("Missed corruption", patch, events))
    # A single slow FCFS read can receive its DDR data before a 64 B
    # transfer is serialized. Its final tick must be rounded up to 9 ns.
    slow = SimpleNamespace(**{**vars(p), "read_service_ticks": 6001, "policy": "fcfs"})
    events = b"""CTRL 1000 accept 1 0x8000000 64 1 1 0 1
CTRL 2000 send 1 0x8000000 64 1 0 0 1
CTRL 3000 return 1 0x8000000 64 1 0 0 1
CTRL 9000 done 1 0x8000000 64 1 0 0 0
"""

    def serial(trace):
        check = _Replay(slow, 0, 10000, require_port=False)
        for line in trace.splitlines():
            check.event(line)

    serial(events)
    try:
        serial(events.replace(b"9000", b"8000"))
    except AssertionError:
        pass
    else:
        raise AssertionError("Accepted premature service completion")
    print("Controller replay passed and rejected", len(faults) + 1, "faults")


if __name__ == "__main__":
    _self_test()
