"""Audit cold O3 probes independently of the benchmark/cache-warm phase."""

import gzip
import re
from statistics import median

from server_versions import CXL, LENGTH, POOL, VA, cxl_window


def ring(n, base):
    order = list(range(n))
    seed = 0x12345678
    for i in range(n - 1, 1, -1):
        seed ^= (seed << 13) & 0xFFFFFFFF
        seed ^= seed >> 17
        seed ^= (seed << 5) & 0xFFFFFFFF
        j = 1 + seed % i
        order[i], order[j] = order[j], order[i]
    links = {
        line: base + 64 * next_line for line, next_line in zip(order, order[1:] + [0])
    }
    return order, links


def probe(job, start, end, stats):
    n, mode = job.spec
    name, reader = {
        1: ("chase", "0"),
        2: ("stream", "all"),
        3: ("chase", "4"),
        4: ("stream", "4-7"),
        5: ("lines", "all"),
        6: ("lines", "4-7"),
    }[mode]
    first = 4 if mode in (3, 4, 6) else 0
    workers = 1 if name == "chase" else 8 - first
    assert job.pool in ("dram1", "cxl") and 0 < n <= LENGTH // 64
    va0 = VA
    lo = va0 + LENGTH // 2 - 32 * n
    home = 1 if job.pool == "dram1" else 2
    base, limit = cxl_window(job)
    pa0 = POOL if home == 1 else base
    lower = pa0 + lo - va0
    access = 8 * n if name == "stream" else n
    log = (job.folder / "run.log").read_text()
    assert f"SERVER ring VA={lo:#x} lines={n}" in log
    assert f"ARENA base={lo:#x} bytes={64 * n}" in log
    assert (
        f"PROBE kind={name} core={reader} lines={n} accesses={access} bytes={8 * access}"
        in log
    )
    assert [
        (int(v, 16), int(p, 16))
        for v, p in re.findall(r"TIER page VA=(\w+) PA=(\w+)", log)
    ] == [(va0 + o, pa0 + o) for o in range(0, LENGTH, 4096)]
    order, links = ring(n, lo)
    if name == "chase":
        checksum = 0
        for line in order:
            checksum = (checksum * 31 + links[line]) & ((1 << 64) - 1)
    else:
        checksum = sum(links.values())
        if name == "stream":
            checksum += sum(v for v in range(8 * n) if v % 8)
    assert f"RESULT probe checksum={checksum} errors=0" in log
    observed = set()
    ports = {}
    issued = [end] * n
    completed = [end] * n
    latencies = []
    chase = []
    outside = duplicates = clones = 0
    earliest = end
    latest = 0
    with gzip.open(job.folder / "events.trace.gz", "rb") as stream:
        for row in stream:
            if row.startswith(b"ARENA "):
                _, t, issue, c, va, pa, size, op, value = row.split()
                t, issue = int(t), int(issue)
                v = int(va, 16)
                assert va0 <= v < va0 + LENGTH and int(pa, 16) == pa0 + v - va0
                assert start <= issue < t and 0 <= int(c) < 8, (issue, t, start)
                if t > end:
                    continue
                assert op == b"0" and size == b"8" and v % 8 == 0
                if not lo <= v < lo + 64 * n:
                    # A squashed load past the final loop iteration can
                    # reach the cache. It must not count as useful bytes.
                    assert int(value, 16) == 0
                    outside += 1
                    continue
                line = (v - lo) // 64
                issued[line] = min(issued[line], issue)
                completed[line] = min(completed[line], t)
                word = (v - lo) // 8
                assert int(value, 16) == (links[line] if word % 8 == 0 else word)
                if int(c) != first + line // (n // workers) or (
                    name != "stream" and word % 8
                ):
                    outside += 1
                    continue
                if v in observed:
                    duplicates += 1
                    continue
                observed.add(v)
                earliest = min(earliest, issue)
                latest = max(latest, t)
                latencies.append((t - issue) / 1000)
                if name == "chase":
                    assert not chase or issue >= chase[-1][1]
                    chase.append((line, t))
            elif row.startswith(b"PORT "):
                _, t, node, addr, read, sender = row.split()
                a = int(addr, 16)
                assert 0 <= a < limit and a % 64 == 0
                assert int(node) == int(sender) == (2 if a >= CXL else a // POOL)
                if lower <= a < lower + n * 64 and int(t) <= end:
                    assert (
                        start < int(t)
                        and int(node) == int(sender) == home
                        and read == b"1"
                    )
                    assert a not in ports
                    ports[a] = int(t)
            elif b"Calling clone(" in row:
                clones += 1
    assert clones == 7 and len(observed) == access and len(ports) == n
    for line in range(n):
        assert issued[line] < ports[lower + 64 * line] < completed[line]
    assert not chase or [c for c, _ in chase] == order
    mem = f"system.mem_ctrls{home}."
    assert stats[mem + "readReqs"] >= n and stats[mem + "dram.readBursts"] >= n
    assert stats[mem + "writeReqs"] == 0
    cycles = (end - start) // 1000
    span = (latest - earliest) // 1000
    ref = (
        None
        if getattr(job, "profile", None)
        else {(1, 3): 130, (1, 1): 200, (2, 3): 284}.get((home, mode))
    )
    return {
        "set": job.group,
        "placement": job.pool,
        "probe": name,
        "core": reader,
        "lines": n,
        "cycles": cycles,
        "array_span_cycles": span,
        "issued_reads": stats[mem + "readReqs"],
        "port_cold_lines": len(ports),
        "payload_bytes": 8 * access,
        "line_bytes": n * 64,
        "extra_callbacks": outside + duplicates,
        "mean_packet_ns": round(sum(latencies) / len(latencies), 4),
        "median_packet_ns": median(latencies),
        "p95_packet_ns": sorted(latencies)[(95 * access - 1) // 100],
        "chase_ns": round(cycles / n, 4) if chase else "",
        "reference_ns": ref or "",
        "error_pct": round((cycles / n / ref - 1) * 100, 3) if ref else "",
        "useful_GBs": round(access * 8 / cycles, 5),
        "cacheline_GBs": round(n * 64 / cycles, 5),
        "checksum": str(checksum),
        "elf_sha256": (job.folder / "elf.sha256").read_text().strip(),
    }
