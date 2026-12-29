"""Replay cold, independent CXL requests from one to eight O3 cores."""

import gzip
import hashlib
import re
from collections import Counter
from statistics import median
from types import SimpleNamespace

from profile_probe import CLOCK, VA, WINDOW, _Link, _mapping
from server_probe import ring
from server_traffic import TO_HOST, WRITE

STAMP = 0x31C0FFEE00000000


def mode(threads, read_pct, pattern, bytes_per_line=64):
    """Encode the fields accepted by the RV64 p1 guest's third argument."""
    if (
        type(threads) is not int
        or threads not in (1, 2, 4, 8)
        or type(read_pct) is not int
        or not 0 <= read_pct <= 100
        or pattern not in ("seq", "rand")
        or type(bytes_per_line) is not int
        or bytes_per_line not in (8, 64)
    ):
        raise ValueError(
            "Need 1/2/4/8 cores, integer read percentage, seq/rand, and 8/64 B"
        )
    return (
        (threads << 8)
        | read_pct
        | (int(pattern == "rand") << 7)
        | (int(bytes_per_line == 8) << 12)
    )


def decode(bits):
    args = (
        (bits >> 8) & 15,
        bits & 127,
        "rand" if bits & 128 else "seq",
        8 if bits & 4096 else 64,
    )
    if mode(*args) != bits:
        raise ValueError("Unknown p1 mode bits")
    return args


def schedule(n, threads, read_pct, pattern):
    """Independent reconstruction of per-core chunks and prefix read counts."""
    order = list(range(n))
    chunk = n // threads
    if pattern == "rand":
        for rank in range(threads):
            base = chunk * rank
            seed = 0xC71D29AF ^ rank
            for i in range(chunk - 1, 0, -1):
                seed ^= (seed << 13) & 0xFFFFFFFF
                seed ^= seed >> 17
                seed ^= (seed << 5) & 0xFFFFFFFF
                j = seed % (i + 1)
                order[base + i], order[base + j] = order[base + j], order[base + i]
    stores = set()
    reads = 0
    for pos, line in enumerate(order, 1):
        expected = (pos * read_pct + 50) // 100
        if expected == reads:
            stores.add(line)
        reads = expected
    return order, stores


def _latencies(row, label, values):
    values.sort()
    n = len(values)
    row["mean_" + label + "_ns"] = round(sum(values) / n, 4) if n else ""
    row["median_" + label + "_ns"] = median(values) if n else ""
    row["p95_" + label + "_ns"] = values[(n * 95 - 1) // 100] if n else ""


def check_order(order, chunk, demands):
    # Compare first demand issue order to the precomputed plan, allowing
    # a conservative O3 ROB window. This also checks all-read permutations.
    displacement = 0
    for off in range(0, len(order), chunk):
        expected = order[off : off + chunk]
        ranks = {line: pos for pos, line in enumerate(expected)}
        observed = sorted(expected, key=demands.__getitem__)
        displacement = max(
            displacement, max(abs(ranks[line] - i) for i, line in enumerate(observed))
        )
    assert displacement <= 192, displacement
    return displacement


def _stamp(line, word):
    return STAMP | (8 * line + word)


def capture(
    job, start, end, base, lo, owners, widths, stores, initial, store_value=_stamp
):
    """Causal scalar, wire and data replay shared by both probes."""
    n = len(owners)
    lower = base + lo - VA
    link = _Link(base, start, end)
    measured = [0] * n
    verified = [0] * n
    wire = []
    _, _, flight, service = job.tuning
    free = [0, 0]
    starts = [end] * n
    first = [end] * n
    last = [0] * n
    demands = [end] * n
    previous = None
    merged = 0
    middle = [start + (end - start) // 4, end - (end - start) // 4]
    mid = Counter()
    lat = []
    clones = extras = 0
    with gzip.open(job.folder / "events.trace.gz", "rb") as trace:
        for row in trace:
            if row.startswith(b"WIRE "):
                link.wire(row)
                _, send, when, addr, kind, data = row.split()
                # The serialized directions have separate availability times.
                direction = int(kind in TO_HOST)
                at = max(free[direction], int(send) + CLOCK * flight)
                free[direction] = at + CLOCK * (service if int(data) else 1)
                assert int(when) == free[direction]
                if kind == b"Data" or kind in WRITE:
                    wire.append(
                        (int(when), (int(addr, 16) - lower) // 64, kind in WRITE)
                    )
                if middle[0] < int(when) <= middle[1]:
                    if kind == b"Data":
                        mid["reads"] += 1
                    elif kind in WRITE:
                        mid["writes"] += 1
            elif row.startswith(b"PORT "):
                link.port(row)
            elif b"Calling clone(" in row:
                clones += 1
            elif row.startswith(b"ARENA "):
                _, stamp, issued, c, v, a, length, op, payload = row.split()
                t, issue, core = int(stamp), int(issued), int(c)
                va, pa, got = int(v, 16), int(a, 16), int(payload, 16)
                assert start <= issue <= t and 0 <= core < 8
                # Ruby can append a scalar to an existing same-line miss on
                # its callback tick. A cold access itself must remain causal.
                key = (core, pa // 64, t)
                if issue == t:
                    assert previous == key
                    merged += 1
                previous = key
                assert VA <= va < VA + WINDOW and pa == base + va - VA
                assert not va % 8 and length == b"8" and op in (b"0", b"1")
                i, off = divmod(va - lo, 64)
                k = off // 8
                bit = 1 << k
                write = op == b"1"
                if not 0 <= i < n:
                    # A speculative load may leave the last chunk.
                    assert not write and got == 0
                    continue
                if write:
                    assert t <= end and i in stores and k < widths[i]
                    assert owners[i] == core and not measured[i] & bit
                    assert got == store_value(i, k)
                    link.dirty.add(pa - off)
                else:
                    updated = i in stores and measured[i] & bit
                    assert got == (store_value(i, k) if updated else initial(i, k)), (
                        i,
                        k,
                        t,
                        got,
                    )
                if t > end:
                    if issue > end and core == 0 and i in stores:
                        verified[i] |= bit
                    continue
                # Include speculative requests in first-touch checks only.
                starts[i] = min(starts[i], issue)
                first[i] = min(first[i], t)
                if (
                    core == owners[i]
                    and write == (i in stores)
                    and k < widths[i]
                    and not measured[i] & bit
                ):
                    measured[i] |= bit
                    demands[i] = min(demands[i], issue)
                    lat.append((t - issue) / CLOCK)
                    last[i] = max(last[i], t)
                    if middle[0] < t <= middle[1]:
                        mid["payload"] += 8
                else:
                    assert not write
                    extras += 1

    assert (
        clones == 7
        and not link.pending
        and all(m == (1 << w) - 1 for m, w in zip(measured, widths))
    )
    assert all(verified[i] == 255 for i in stores)
    assert link.dirty == {lower + i * 64 for i in stores}
    assert len(lat) == sum(widths)
    for i in range(n):
        addr = lower + i * 64
        assert starts[i] < link.reads[addr] < link.data[addr] <= first[i] <= last[i]

    return SimpleNamespace(
        starts=starts,
        first=first,
        last=last,
        demands=demands,
        wire=wire,
        counts=link.roi,
        extras=extras,
        merged=merged,
        lat=lat,
        middle=middle,
        mid=mid,
    )


def probe(job, start, end, stats):
    if not __debug__:
        raise RuntimeError("P1 validation requires Python assertions")
    n, bits = job.spec
    threads, pct, pattern, width = decode(bits)
    assert job.pool == "cxl" and job.mode == "clean"
    assert (
        64 <= n <= 65536 and n % 64 == 0 and end > start and (end - start) % CLOCK == 0
    )
    workers = [(rank + 4) % 8 for rank in range(threads)]
    chunk = n // threads
    words = width // 8
    lo = VA + WINDOW // 2 - 32 * n
    log = (job.folder / "run.log").read_text()
    base = _mapping(job, log)
    assert f"SERVER ring VA={lo:#x} lines={n}" in log
    assert f"ARENA base={lo:#x} bytes={64 * n}" in log
    assert (
        f"P1 threads={threads} read_pct={pct} pattern={pattern} lines={n} bytes_per_line={width}"
        in log
    )
    _, links = ring(n, lo)
    order, stores = schedule(n, threads, pct, pattern)

    def initial(i, k):
        return links[i] if not k else i * 8 + k

    checksum = sum(
        (STAMP | (8 * i + k)) if i in stores else initial(i, k)
        for i in range(n)
        for k in range(words)
    ) % (1 << 64)
    assert re.findall(r"^RESULT p1 checksum=(\d+) errors=0$", log, re.MULTILINE) == [
        str(checksum)
    ]

    obs = capture(
        job,
        start,
        end,
        base,
        lo,
        [workers[i // chunk] for i in range(n)],
        [words] * n,
        stores,
        initial,
    )
    displacement = check_order(order, chunk, obs.demands)
    c = obs.counts
    first, last, starts = obs.first, obs.last, obs.starts
    middle, mid = obs.middle, obs.mid
    media = "system.mem_ctrls2.dram."
    rb = stats[media + "readBursts"]
    wb = stats[media + "writeBursts"]
    assert rb * 64 == stats[media + "dramBytesRead"]
    assert wb * 64 == stats[media + "dramBytesWritten"]
    assert min(c["wire_reads"], c["issued_reads"], rb) >= n
    if not stores:
        assert not (wb or c["wire_writes"] or c["issued_writes"])
    assert c["wire_writes"] <= len(stores)
    elapsed = (end - start) // CLOCK
    duration = (middle[1] - middle[0]) / CLOCK

    def rate(count):
        return round(64 * count / elapsed, 5)

    def midrate(count):
        return round(64 * count / duration, 5)

    row = {
        "probe": "p1",
        "placement": job.pool,
        "threads": threads,
        "read_pct": pct,
        "pattern": pattern,
        "bytes_per_line": width,
        "core": ",".join(map(str, workers)),
        "lines": n,
        "cycles": elapsed,
        "compact": int(job.compact),
        "issued_reads": c["issued_reads"],
        "issued_writes": c["issued_writes"],
        "port_cold_lines": n,
        "payload_bytes": n * width,
        "line_bytes": n * 64,
        "extra_callbacks": obs.extras,
        "same_tick_merges": obs.merged,
        "max_issue_displacement": displacement,
        "mlc_GBs": rate(n + len(stores)),
        "useful_GBs": round(n * width / elapsed, 5),
        "cacheline_GBs": rate(n),
        "logical_reads": n - len(stores),
        "logical_writes": len(stores),
        "wire_reads": c["wire_reads"],
        "wire_writes": c["wire_writes"],
        "wire_read_GBs": rate(c["wire_reads"]),
        "wire_write_GBs": rate(c["wire_writes"]),
        "wire_GBs": rate(c["wire_reads"] + c["wire_writes"]),
        "mid_wire_reads": mid["reads"],
        "mid_wire_writes": mid["writes"],
        "mid_wire_read_GBs": midrate(mid["reads"]),
        "mid_wire_write_GBs": midrate(mid["writes"]),
        "mid_wire_GBs": midrate(mid["reads"] + mid["writes"]),
        "mid_useful_GBs": round(mid["payload"] / duration, 5),
        "port_read_GBs": rate(c["issued_reads"]),
        "port_write_GBs": rate(c["issued_writes"]),
        "dram_read_bursts": rb,
        "dram_write_bursts": wb,
        "dram_read_GBs": rate(rb),
        "dram_write_GBs": rate(wb),
        "checksum": str(checksum),
        "elf_sha256": hashlib.sha256(job.binary.read_bytes()).hexdigest(),
    }
    _latencies(row, "packet", obs.lat)
    _latencies(row, "first_word", [(first[i] - starts[i]) / CLOCK for i in order])
    _latencies(
        row,
        "read_first_word",
        [(first[i] - starts[i]) / CLOCK for i in order if i not in stores],
    )
    _latencies(row, "line", [(last[i] - starts[i]) / CLOCK for i in order])
    return row
