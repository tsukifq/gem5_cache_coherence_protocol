"""MLC-style dependent latency under concurrent cold O3 background streams."""

import hashlib
import re
from statistics import median

from p1_cpu import STAMP, capture, check_order, schedule
from profile_probe import CLOCK, VA, WINDOW, _mapping
from server_probe import ring


def mode(threads, read_pct, pattern, bytes_per_line=64):
    """Background cores in order 5,6,7,0,1,2,3. Core 4 is the reader."""
    if (
        type(threads) is not int
        or not 1 <= threads < 8
        or type(read_pct) is not int
        or not 0 <= read_pct <= 100
        or pattern not in ("seq", "rand")
        or type(bytes_per_line) is not int
        or bytes_per_line not in (8, 64)
    ):
        raise ValueError(
            "Need 1..7 workers, integer read percentage, seq/rand, and 8/64 B"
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
        raise ValueError("Unknown loaded mode bits")
    return args


def _window(obs, order, chunk, stores, chain):
    """Use only complete issue-to-issue intervals in the common middle 50%."""
    lanes = [order[i : i + chunk] for i in range(0, len(order), chunk)]
    left = max(min(obs.demands[i] for i in lane) for lane in lanes)
    right = min(max(obs.last[i] for i in lane) for lane in lanes)
    left = max(left, obs.demands[chain[0]])
    right = min(right, obs.demands[chain[-1]])
    assert left < right
    trim = (right - left) // 4
    ticks = [
        obs.demands[i] for i in chain if left + trim <= obs.demands[i] <= right - trim
    ]
    assert len(ticks) >= 9, "Too few simultaneous dependent loads"
    begin, end = ticks[0], ticks[-1]
    duration = (end - begin) / CLOCK
    chase = len(ticks) - 1
    gaps = [(ticks[i + 1] - ticks[i]) / CLOCK for i in range(chase)]
    per_worker = []
    writes = 0
    max_idle = 0
    for lane in lanes:
        done = [i for i in lane if begin < obs.last[i] <= end]
        times = sorted(obs.last[i] for i in done)
        assert times, "Background worker inactive during sample"
        per_worker.append(len(done))
        writes += sum(i in stores for i in done)
        max_idle = max(
            max_idle, max(t - s for s, t in zip([begin] + times, times + [end]))
        )
    reads = sum(per_worker) - writes
    chain_lines = set(chain)
    measured = [(line, write) for tick, line, write in obs.wire if begin < tick <= end]
    chase_returns = sum(line in chain_lines for line, _ in measured)
    assert chase_returns == chase
    wr = sum(write for _, write in measured)
    rd = len(measured) - wr - chase

    def rate(lines):
        return round(lines * 64 / duration, 5)

    return {
        "overlap_ns": (right - left) / CLOCK,
        "sample_start_tick": begin,
        "sample_end_tick": end,
        "sample_ns": duration,
        "sample_chase_lines": chase,
        "min_worker_lines": min(per_worker),
        "max_worker_gap_ns": max_idle / CLOCK,
        "loaded_ns": round(duration / chase, 5),
        "loaded_p50_ns": median(gaps),
        "loaded_p95_ns": sorted(gaps)[(95 * chase - 1) // 100],
        "logical_reads": reads,
        "logical_writes": writes,
        # Conventional read-for-ownership estimate. Count logical writes
        # twice even if dirty data stays resident after this window.
        "mlc_GBs": rate(reads + 2 * writes + chase),
        "background_logical_read_pct": round(100 * reads / (reads + writes), 4),
        "background_wire_read_pct": round(100 * rd / (rd + wr), 4) if rd + wr else "",
        "loaded_wire_GBs": rate(len(measured)),
        "chase_GBs": rate(chase),
        "background_wire_GBs": rate(rd + wr),
        "background_read_GBs": rate(rd),
        "background_write_GBs": rate(wr),
        "background_wire_reads": rd,
        "background_wire_writes": wr,
    }


def probe(job, start, end, stats):
    if not __debug__:
        raise RuntimeError("Loaded latency validation requires Python assertions")
    n, bits = job.spec
    threads, pct, pattern, width = decode(bits)
    assert job.pool == "cxl" and job.mode == "clean"
    assert (
        1024 <= n <= 65536
        and n % 64 == 0
        and end > start
        and (end - start) % CLOCK == 0
    )
    chase = n // 4
    background = (n - chase) // (2 * threads) * (2 * threads)
    chunk = background // threads
    half = background // 2
    workers = [(5 + i) % 8 for i in range(threads)]
    ring_lo = VA + WINDOW // 2 - 32 * chase
    lo = ring_lo - half * 64
    log = (job.folder / "run.log").read_text()
    base = _mapping(job, log)
    assert f"SERVER ring VA={ring_lo:#x} lines={chase}" in log
    assert f"ARENA base={ring_lo:#x} bytes={64 * chase}" in log
    assert (
        f"LOADED threads={threads} read_pct={pct} pattern={pattern} chase={chase} background={background} bytes_per_line={width}"
        in log
    )

    ring_order, links = ring(chase, ring_lo)
    chain = [half + i for i in ring_order]
    checksum = 0
    for i in ring_order:
        checksum = (checksum * 31 + links[i]) % (1 << 64)

    def physical(i):
        return i + (chase if i >= half else 0)

    logical, dirty = schedule(background, threads, pct, pattern)
    order = [physical(i) for i in logical]
    stores = {physical(i) for i in dirty}
    checksum = (
        checksum + sum(STAMP | (8 * i + k) for i in stores for k in range(width // 8))
    ) % (1 << 64)
    assert re.findall(
        r"^RESULT loaded checksum=(\d+) errors=0$", log, re.MULTILINE
    ) == [str(checksum)]
    owners = [4] * (chase + background)
    widths = [1] * (chase + background)
    for i in range(background):
        owners[physical(i)] = workers[i // chunk]
        widths[physical(i)] = width // 8

    def initial(i, k):
        idx = i - half
        if not 0 <= idx < chase:
            return 0
        return links[idx] if not k else idx * 8 + k

    obs = capture(job, start, end, base, lo, owners, widths, stores, initial)
    assert all(obs.last[chain[i - 1]] <= obs.demands[chain[i]] for i in range(1, chase))
    displacement = check_order(order, chunk, obs.demands)
    c = obs.counts
    rb = stats["system.mem_ctrls2.dram.readBursts"]
    wb = stats["system.mem_ctrls2.dram.writeBursts"]
    assert rb * 64 == stats["system.mem_ctrls2.dram.dramBytesRead"]
    assert wb * 64 == stats["system.mem_ctrls2.dram.dramBytesWritten"]
    assert min(c["wire_reads"], c["issued_reads"], rb) >= background + chase
    assert c["wire_writes"] <= len(stores)
    if not stores:
        assert wb == c["wire_writes"] == c["issued_writes"] == 0
    return {
        "probe": "loaded",
        "placement": job.pool,
        "threads": threads,
        "read_pct": pct,
        "pattern": pattern,
        "bytes_per_line": width,
        "chase_core": 4,
        "core": ",".join(map(str, workers)),
        "lines": chase + background,
        "chase_lines": chase,
        "background_lines": background,
        "background_stores": len(stores),
        "cycles": (end - start) // CLOCK,
        "compact": int(job.compact),
        "port_cold_lines": chase + background,
        "issued_reads": c["issued_reads"],
        "issued_writes": c["issued_writes"],
        "wire_reads": c["wire_reads"],
        "wire_writes": c["wire_writes"],
        "dram_read_bursts": rb,
        "dram_write_bursts": wb,
        "extra_callbacks": obs.extras,
        "same_tick_merges": obs.merged,
        "max_issue_displacement": displacement,
        "checksum": str(checksum),
        "elf_sha256": hashlib.sha256(job.binary.read_bytes()).hexdigest(),
        **_window(obs, order, chunk, stores, chain),
    }
