"""One cold, scalar O3 pass over two or three CXL binary64 arrays."""

import hashlib
import re

from p1_cpu import capture
from profile_probe import CLOCK, VA, WINDOW, _mapping
from server_probe import ring


def _committed(stats, op, count):
    totals = {}
    for core in range(8):

        def count_fp(name, core=core):
            return stats.get(
                f"system.cpu{core}.commitStats0.committedInstType::Float{name}", 0
            )

        adds, mults, fused = [count_fp(name) for name in ("Add", "Mult", "MultAcc")]
        # Triad can be contracted to FMADD or emitted as FMUL and FADD.
        assert adds + fused == count // 8 * int(op in (3, 4))
        assert mults + fused == count // 8 * int(op in (2, 4))
        for name, value in (("fp_add", adds), ("fp_mul", mults), ("fp_fma", fused)):
            totals[name] = totals.get(name, 0) + value
    return totals


def probe(job, start, end, stats):
    if not __debug__:
        raise RuntimeError("Stream replay requires assertions")
    n, op = job.spec
    assert op in (1, 2, 3, 4)
    arrays = 2 if op < 3 else 3
    assert job.pool == "cxl" and job.mode == "clean"
    assert 0 < n <= 65536 and n % (arrays * 8) == 0
    assert end > start and (end - start) % CLOCK == 0
    lines = n // arrays
    count = lines * 8
    log = (job.folder / "run.log").read_text()
    base = _mapping(job, log)
    lo = VA + WINDOW // 2 - 32 * n
    assert f"SERVER ring VA={lo:#x} lines={n}" in log
    assert f"ARENA base={lo:#x} bytes={64 * n}" in log
    assert f"P1STREAM op={op} arrays={arrays} count={count} threads=8" in log
    _, links = ring(n, lo)

    def initial(i, k):
        return links[i] if not k else i * 8 + k

    def value(line, k):
        # Initial values are small integer multiples of the smallest
        # subnormal. No rounding or conversion is needed for these kernels.
        i = line - (n - lines)
        v = initial(i, k) * (3 if op == 2 else 1)
        if op >= 3:
            v += initial(lines + i, k) * (3 if op == 4 else 1)
        assert 0 < v < 1 << 52
        return v

    checksum = 0
    stores = range(n - lines, n)
    for i in stores:
        for k in range(8):
            checksum = (checksum * 31 + value(i, k)) % (1 << 64)
    assert re.findall(
        r"^RESULT p1stream checksum=(\d+) errors=0$", log, re.MULTILINE
    ) == [str(checksum)]
    owners = [(line % lines) // (lines // 8) for line in range(n)]
    obs = capture(job, start, end, base, lo, owners, [8] * n, stores, initial, value)
    c = obs.counts
    media = "system.mem_ctrls2.dram."
    rb = stats[media + "readBursts"]
    wb = stats[media + "writeBursts"]
    assert (
        rb * 64 == stats[media + "dramBytesRead"]
        and wb * 64 == stats[media + "dramBytesWritten"]
    )
    assert min(c["wire_reads"], c["issued_reads"], rb) >= n
    assert c["wire_writes"] <= lines
    elapsed = (end - start) // CLOCK

    def rate(count):
        return round(64 * count / elapsed, 5)

    return {
        "probe": "p1stream",
        "kernel": ("Copy", "Scale", "Add", "Triad")[op - 1],
        "placement": job.pool,
        "compact": int(job.compact),
        "threads": 8,
        "arrays": arrays,
        "elements_per_array": count,
        "cycles": elapsed,
        "lines": n,
        "logical_reads": n - lines,
        "logical_writes": lines,
        "port_cold_lines": n,
        "issued_reads": c["issued_reads"],
        "issued_writes": c["issued_writes"],
        "payload_bytes": n * 64,
        "useful_GBs": rate(n),
        "wire_reads": c["wire_reads"],
        "wire_writes": c["wire_writes"],
        "wire_read_GBs": rate(c["wire_reads"]),
        "wire_write_GBs": rate(c["wire_writes"]),
        "wire_GBs": rate(c["wire_reads"] + c["wire_writes"]),
        "dram_read_bursts": rb,
        "dram_write_bursts": wb,
        "extra_callbacks": obs.extras,
        "same_tick_merges": obs.merged,
        "checksum": str(checksum),
        "elf_sha256": hashlib.sha256(job.binary.read_bytes()).hexdigest(),
        **_committed(stats, op, count),
    }
