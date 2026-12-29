"""Audit disjoint cold loads, store allocation and writeback under pressure.

The eight RV64 workers access the first word of every fourth line. CPU stores
allocate before modifying the line, so the store-only test also drives reads.
Track CPU operations, serialized data messages, accepted endpoint requests,
and media bursts at their own timestamps. They can cross ROI boundaries.
"""

import configparser
import gzip
import hashlib
import re
from collections import Counter
from pathlib import Path
from statistics import median

from server_probe import ring
from server_traffic import HOST, READ, WRITE

VA = 0x40000000
BASE = 128 << 20
WINDOW = 4 << 20
STRIDE = 4
CLOCK = 1000


def _mapping(job, log):
    cfg = configparser.ConfigParser(interpolation=None)
    assert cfg.read(job.folder / "config.ini")
    dev = cfg["system.device"]
    proc = cfg[dev["process"]]
    driver = cfg[proc["drivers"]]
    assert dev["bench_mode"] == "idle" and driver["placement"] == "server-cxl"
    assert proc["cmd"].rsplit(" ", 3) == [str(job.binary), "8", *map(str, job.spec)]
    assert driver.getint("vaddr") == VA and driver.getint("length") == WINDOW
    assert driver.getint("cxl_base") == BASE
    assert driver.getint("cxl_size") == job.profile.capacity_bytes
    offset = driver.getint("cxl_offset", 0)
    assert offset == job.profile.cxl_offset
    pa = BASE + offset
    assert offset % 4096 == 0 and 0 <= offset <= job.profile.capacity_bytes - WINDOW
    pages = [
        (int(v, 16), int(a, 16))
        for v, a in re.findall(r"TIER page VA=(\w+) PA=(\w+)", log)
    ]
    assert pages == [(VA + o, pa + o) for o in range(0, WINDOW, 4096)]
    return pa


class _Link:
    """Every cold allocation and every eviction completes on the same line."""

    def __init__(self, base, start, end):
        self.start = start
        self.end = end
        self.base = base
        self.pending = {}
        self.roi = Counter()
        self.reads = {}
        self.writes = set()
        self.dirty = set()
        self.data = {}

    def wire(self, row):
        _, stamp, arrival, addr, op, flag = row.split()
        t, at, a = int(stamp), int(arrival), int(addr, 16)
        assert self.start < t < at and a % 64 == 0
        assert self.base <= a < self.base + WINDOW
        assert int(flag) == int(op in WRITE or op == b"Data")
        if op in HOST:
            assert a not in self.pending
            if op in WRITE:
                assert a in self.dirty and a not in self.writes
                self.writes.add(a)
                if t <= self.end:
                    self.roi["wire_writes"] += 1
            self.pending[a] = (op, at, None)
            return
        assert op in (b"Data", b"Cmp") and a in self.pending
        req, ready, port = self.pending.pop(a)
        assert ready <= t and (req in READ) == (op == b"Data")
        if req in READ or req in WRITE:
            assert port is not None and port < t
        else:
            assert port is None
        if op == b"Data" and t <= self.end:
            self.roi["wire_reads"] += 1
            self.data.setdefault(a, at)

    def port(self, row):
        _, stamp, node, addr, rd, sender = row.split()
        t, a = int(stamp), int(addr, 16)
        assert 0 <= int(node) == int(sender) < 3
        if int(node) != 2:
            assert a < BASE
            return
        assert rd in (b"0", b"1") and a in self.pending
        req, ready, port = self.pending[a]
        read = rd == b"1"
        assert req in (READ if read else WRITE)
        assert ready < t and port is None
        self.pending[a] = (req, ready, t)
        if self.start < t <= self.end:
            self.roi["issued_reads" if read else "issued_writes"] += 1
            if read:
                self.reads.setdefault(a, t)


def probe(job, start, end, stats):
    if not __debug__:
        raise RuntimeError("Use Python without -O for profile validation")
    n, mode = job.spec
    assert job.pool == "cxl" and 0 < n <= WINDOW // 64 and n % 256 == 0
    assert end > start and (end - start) % CLOCK == 0
    name = {7: "read", 8: "store", 9: "mixed"}[mode]
    lo = VA + WINDOW // 2 - 32 * n
    size = n // STRIDE
    log = (job.folder / "run.log").read_text()
    base = _mapping(job, log)
    assert f"SERVER ring VA={lo:#x} lines={n}" in log
    assert f"ARENA base={lo:#x} bytes={64 * n}" in log
    assert (
        f"PROFILE kind={name} core=all window={n} stride={STRIDE} lines={size}" in log
    )
    _, links = ring(n, lo)
    lower = base + lo - VA
    targets = set(range(0, n, STRIDE))
    stores = {line for line in targets if mode == 8 or (mode == 9 and line % 8 == 0)}
    values = {line: 0xCA11BEEF00000000 | line for line in stores}
    checksum = sum(values.get(i, links[i]) for i in targets) % (1 << 64)
    assert re.findall(
        r"^RESULT profile checksum=(\d+) errors=0$", log, re.MULTILINE
    ) == [str(checksum)]

    link = _Link(base, start, end)
    starts = {}
    first = {}
    measured = {}
    verified = Counter()
    extras = clones = 0
    with gzip.open(job.folder / "events.trace.gz", "rb") as stream:
        for row in stream:
            if row.startswith(b"WIRE "):
                link.wire(row)
            elif row.startswith(b"PORT "):
                link.port(row)
            elif b"Calling clone(" in row:
                clones += 1
            elif row.startswith(b"ARENA "):
                _, stamp, issue, core, va, pa, length, op, payload = row.split()
                t, issue, core = int(stamp), int(issue), int(core)
                v, a, got = int(va, 16), int(pa, 16), int(payload, 16)
                assert start <= issue < t and 0 <= core < 8
                assert VA <= v < VA + WINDOW and a == base + v - VA
                assert v % 8 == 0 and length == b"8" and op in (b"0", b"1")
                line, byte = divmod(v - lo, 64)
                addr = a - byte
                write = op == b"1"
                if write:
                    assert t <= end and line in stores and not byte
                    assert core == line // (n // 8) and addr not in link.dirty
                    assert got == values[line]
                    link.dirty.add(addr)
                else:
                    if not 0 <= line < n:
                        # A speculative load may leave its worker's chunk.
                        assert got == 0
                    elif byte:
                        assert got == 8 * line + byte // 8
                    elif addr in link.dirty:
                        assert got == values[line]
                    else:
                        assert got == links[line]
                if t > end:
                    if issue > end and core == 0 and line in targets:
                        verified[line] |= 1 << (byte // 8)
                    continue
                starts[line] = min(starts.get(line, end), issue)
                first[line] = min(first.get(line, end), t)
                if (
                    line in targets
                    and not byte
                    and core == line // (n // 8)
                    and write == (line in stores)
                    and line not in measured
                ):
                    measured[line] = (issue, t)
                else:
                    assert not write
                    extras += 1

    assert clones == 7 and not link.pending
    assert measured.keys() == targets and all(verified[line] == 255 for line in targets)
    assert link.dirty == {lower + 64 * line for line in stores}
    for i in targets:
        addr = lower + i * 64
        assert starts[i] < link.reads[addr] < link.data[addr] <= first[i]
    c = link.roi
    media = "system.mem_ctrls2.dram."
    rb = stats[media + "readBursts"]
    wb = stats[media + "writeBursts"]
    assert rb * 64 == stats[media + "dramBytesRead"]
    assert wb * 64 == stats[media + "dramBytesWritten"]
    assert min(rb, c["issued_reads"], c["wire_reads"]) >= size
    # A configured write test that never gets out of cache is not a
    # measurement of the device. Do not infer writes from a CPU store count.
    if stores:
        assert 0 < min(wb, c["wire_writes"], c["issued_writes"])
    else:
        assert not (wb or c["wire_writes"] or c["issued_writes"])
    elapsed = (end - start) // CLOCK
    lat = sorted((t - issue) / CLOCK for issue, t in measured.values())

    def bandwidth(count):
        return round(64 * count / elapsed, 5)

    return {
        "set": Path(job.group).name if Path(job.group).is_absolute() else job.group,
        "placement": job.pool,
        "probe": name,
        "core": "all",
        "lines": size,
        "window_lines": n,
        "stride": STRIDE,
        "cycles": elapsed,
        "issued_reads": c["issued_reads"],
        "issued_writes": c["issued_writes"],
        "port_cold_lines": size,
        "payload_bytes": size * 8,
        "line_bytes": size * 64,
        "extra_callbacks": extras,
        "mean_packet_ns": round(sum(lat) / size, 4),
        "median_packet_ns": median(lat),
        "p95_packet_ns": lat[(95 * size - 1) // 100],
        "useful_GBs": round(8 * size / elapsed, 5),
        "cacheline_GBs": bandwidth(size),
        "logical_reads": size - len(stores),
        "logical_writes": len(stores),
        "wire_reads": c["wire_reads"],
        "wire_writes": c["wire_writes"],
        "wire_read_GBs": bandwidth(c["wire_reads"]),
        "wire_write_GBs": bandwidth(c["wire_writes"]),
        "port_read_GBs": bandwidth(c["issued_reads"]),
        "port_write_GBs": bandwidth(c["issued_writes"]),
        "dram_read_bursts": rb,
        "dram_write_bursts": wb,
        "dram_read_GBs": bandwidth(rb),
        "dram_write_GBs": bandwidth(wb),
        "checksum": str(checksum),
        "elf_sha256": hashlib.sha256(job.binary.read_bytes()).hexdigest(),
    }
