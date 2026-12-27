#!/usr/bin/env python3
"""A fixed O3 machine, three array placements and three sideband loads."""

import argparse
import csv
import hashlib
import json
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from benchmarks import BIN, CASES, ENTRY, ROOT

OUT = ROOT / ".build/tier"
RESULT = ROOT / "results/o3-tier.csv"
N = 4
PLACEMENTS = ("local", "cxl", "split")
MODES = ("idle", "dma", "bi")
MIB = 1 << 20
SPLIT = 64 * MIB
BASE = 0x40000000
LENGTH = {"blackscholes": 3584, "lu": 32768, "radix": 66048, "jacobi": 73728}
CLOCK = 1000
WINDOW = 8000


def path(case, placement, mode):
    return OUT / f"{case}-{placement}-{mode}"


def guest(case, mode):
    prefix = "clean" if mode == "clean" else "tier"
    return ROOT / f".build/{prefix}-{case}-rv64"


def device_mode(mode):
    return "idle" if mode == "clean" else mode


def expected_sideband(mode):
    return "PLACEMENT ONLY" if mode == "clean" else f"SIDEBAND mode={mode} errors=0"


def simulate(job):
    case, placement, mode = job
    folder = path(*job)
    folder.mkdir(exist_ok=True, parents=True)
    size, rounds = CASES[case]
    print("Starting", folder.name, flush=True)
    cmd = [
        BIN,
        "-d",
        folder,
        "--debug-flags=SyscallBase,TierRequests",
        "--debug-file=threads.trace",
        ENTRY,
        "--binary",
        guest(case, mode),
        "--benchmark-size",
        str(size),
        "--rounds",
        str(rounds),
        "-n",
        str(N),
        "--cpu-type=RiscvO3CPU",
        "--memory-mode=mixed",
        "--shared-c2c",
        "--mem-type=DDR3_1600_8x8",
        "--mem-size=64MiB",
        "--cxl-mem-size=64MiB",
        "--cxl-dma-depth=16",
        "--cxl-dma-credits=64",
        "--cxl-latency=20",
        "--l2_size=32KiB",
        "--snapshot-roi",
        f"--placement={placement}",
        f"--bench-traffic={device_mode(mode)}",
        "--abs-max-tick=20000000000",
    ]
    (folder / "elf.sha256").write_text(
        hashlib.sha256(guest(case, mode).read_bytes()).hexdigest() + "\n"
    )
    with (folder / "run.log").open("w") as log:
        result = subprocess.run(
            cmd, stdout=log, stderr=subprocess.STDOUT, timeout=2400, check=False
        )
    text = (folder / "run.log").read_text()
    if (
        result.returncode
        or expected_sideband(mode) not in text
        or not re.search(rf"RESULT {case} checksum=\d+ errors=0", text)
        or "MIXED settled at tick " not in text
    ):
        raise RuntimeError(f"Failed run in {folder}\n{text[-800:]}")
    print("Completed", folder.name, flush=True)


def placement_map(log, case, placement):
    size = LENGTH[case]
    lo = BASE + 65536 - size // 2
    if re.findall(r"^ARENA base=(\w+) bytes=(\d+)$", log, re.MULTILINE) != [
        (hex(lo), str(size))
    ]:
        raise AssertionError("Wrong contiguous working set")
    pages = [
        (int(va, 0), int(pa, 0))
        for va, pa in re.findall(r"TIER page VA=(\w+) PA=(\w+)", log)
    ]
    if len(pages) != 48 or len({p for _, p in pages}) != 48:
        raise AssertionError("Missing or aliased frame")
    for i, (va, pa) in enumerate(pages):
        remote = i >= 32 or placement == "cxl" or (placement == "split" and i >= 16)
        if (
            va != BASE + 4096 * i
            or pa % 4096
            or not 0 <= pa < 2 * SPLIT
            or (pa >= SPLIT) != remote
            or pa != (SPLIT if remote else pages[0][1]) + 4096 * i
        ):
            raise AssertionError(f"Incorrect {placement} mapping at {va:#x}")
    return dict(pages), lo, lo + size


def check_device(log, mode, start, rows, traces):
    """Every one-shot sideband write has a unique line and a known high word."""
    from cxl_audit import transfers
    from cxl_multi import peak

    if re.findall(r"CXL bench start mode=(\w+) tick=(\d+)", log) != [
        (device_mode(mode), str(start))
    ]:
        raise AssertionError("Device launch not aligned with workbegin")
    first = SPLIT + (0x20000 if mode == "bi" else 0x28000)
    count = 0 if device_mode(mode) == "idle" else 256
    if expected_sideband(mode) not in log or rows["dma"] != count:
        raise AssertionError("DMA count or guest readback disagrees with mode")
    active, issued, returned = {}, {}, {}
    for status, line in re.findall(r"CXL (issued|returned|blocked) (.*)", log):
        f = {k: int(v, 0) for k, v in (x.split("=") for x in line.split())}
        index = f["index"]
        at = f["tick"]
        addr = first + 64 * index
        if (
            not 0 <= index < count
            or f["id"] != 1
            or f["PA"] != addr + 4
            or not start < at < start + WINDOW * CLOCK
            or status == "blocked"
        ):
            raise AssertionError(f"Unexpected sideband packet: {line}")
        if status == "issued":
            if (
                index != len(issued)
                or len(active) >= 16
                or f["read"]
                or f["size"] != 4
                or f["ready"] != start
            ):
                raise AssertionError(f"Unordered or wrong sideband request: {line}")
            issued[addr] = active[addr] = at
        else:
            if at <= active.pop(addr) or f["value"] != 0x12340000 + index:
                raise AssertionError(f"Wrong DMA response: {line}")
            returned[addr] = at
    if active or len(returned) != count or set(traces) != set(issued):
        raise AssertionError("Incomplete sideband traffic or stray BI")
    if (
        count
        and f"CXL bench complete mode={mode} tick={max(returned.values())} count=256"
        not in log
    ):
        raise AssertionError("Missing final device ACK")
    totals = Counter()
    intervals = []
    owner = victim = 0
    for addr, lines in traces.items():
        events = [s.split() for s in lines]
        dma = [(int(f[0]), f[3]) for f in events if f[2] == "DMA"]
        if (
            len(dma) != 2
            or dma[0] != (issued[addr] + CLOCK, "WriteRequest")
            or dma[1][1] != "Ack"
            or not 0 < returned[addr] - dma[1][0] <= 16
        ):
            raise AssertionError(f"Mismatched DMA at {addr:#x}")
        completed, counts = transfers(lines, CLOCK, False)
        if len(completed) != 1:
            raise AssertionError(f"Duplicate DMA transaction on {addr:#x}")
        totals.update(counts)
        launched = home = None
        for f in events:
            tick, kind, event, edge = int(f[0]), f[2], f[3], f[4]
            if kind == "SnoopFilter" and edge in ("A>BI_A", "S>BI_S"):
                if launched is not None:
                    raise AssertionError("Overlapping BI on a single line")
                launched = tick
            elif kind == "L2Cache" and event == "BI":
                if home is not None or launched is None or tick < launched + 20 * CLOCK:
                    raise AssertionError(f"Early BI at {addr:#x}")
                home = tick
                owner += edge == "O>RecallO"
                victim += edge == "V>I"
            elif kind == "SnoopFilter" and event in ("BIRspData", "BIRspI", "Retry"):
                if home is None or tick < home + 20 * CLOCK:
                    raise AssertionError(f"Early BI response at {addr:#x}")
                intervals.append((launched, tick))
                launched = home = None
        if launched is not None:
            raise AssertionError("Missing BI response")
    if (
        totals["BIRspData"] != rows["bi_data"]
        or totals["BIRspData"] + totals["BIRspI"] != rows["bi"]
        or totals["Retry"] != rows["bi_retry"]
        or bool(rows["bi"]) != (mode == "bi")
    ):
        raise AssertionError("BI trace differs from ROI statistics")
    dma_peak = peak((issued[a], returned[a]) for a in issued)
    if count and (dma_peak != 16 or max(returned.values()) > start + 2500 * CLOCK):
        raise AssertionError(
            "DMA burst missed the intended depth or observation window"
        )
    if mode == "bi" and (
        owner + victim != 256 or rows["bi_data"] != 256 or peak(intervals) != 16
    ):
        raise AssertionError("Expected a full burst of dirty recalls")
    return {
        "dma_peak": dma_peak,
        "bi_peak": peak(intervals),
        "bi_owner": owner,
        "bi_victim": victim,
        "burst_cycles": round(
            (max(returned.values(), default=start) - start) / CLOCK, 3
        ),
    }


def distribution(hist):
    total = sum(hist.values())
    if not total:
        return 0, "", ""
    accum = 0
    for cycles in sorted(hist):
        accum += hist[cycles]
        if 100 * accum >= 95 * total:
            return total, round(sum(k * v for k, v in hist.items()) / total, 5), cycles


def observe(folder, case, placement, mode, log, start, end, stats):
    """Requests at the physical Ruby boundary, including merged packets.

    Count speculative packets too. For short windows select by issue cycle
    and follow the packet to completion. Only use packets within the ROI.
    """
    maps, lo, hi = placement_map(log, case, placement)
    traces = defaultdict(list)
    hist = defaultdict(Counter)
    counts = Counter()
    workers = set()
    touched = set()
    prime = set()
    directory = {}
    first_loads = defaultdict(list)
    for s in (folder / "threads.trace").open():
        if s.startswith("TIER "):
            _, done, issue, core, va, pa, size, write, merged = s.split()
            va, pa = int(va, 16), int(pa, 16)
            issue, done = int(issue), int(done)
            if (
                pa != maps[va & ~4095] + va % 4096
                or done < issue
                or (done - issue) % CLOCK
            ):
                raise AssertionError(f"Invalid physical translation or latency: {s}")
            if issue < start and write == "1" and va >= BASE + 0x20000:
                if done > start or int(size) != 8 or va in prime:
                    raise AssertionError(f"Bad pre-ROI priming: {s}")
                prime.add(va)
            if va >= BASE + 0x20000 and (mode == "clean" or start <= issue < end):
                raise AssertionError(f"Unexpected CPU access to the sideband: {s}")
            if issue < start or done > end or not lo <= va < hi:
                continue
            if va + int(size) > hi or not 0 <= int(core) < N:
                raise AssertionError(
                    f"Array access crosses arena or processor bounds: {s}"
                )
            region = "local" if pa < SPLIT else "cxl"
            kind = "store" if write == "1" else "load"
            workers.add(int(core))
            touched.add((va - lo) // 64)
            counts[region] += 1
            counts["merged"] += int(merged)
            latency = (done - issue) // CLOCK
            if kind == "load" and len(first_loads[core]) < 32:
                first_loads[core].append((done - start) // CLOCK)
            hist[f"{region}_{kind}"][latency] += 1
            if issue < start + 2500 * CLOCK:
                hist[f"{region}_burst_{kind}"][latency] += 1
            if issue < start + WINDOW * CLOCK:
                hist[f"{region}_early_{kind}"][latency] += 1
            continue
        if ", line 0x" not in s:
            continue
        f = s.split()
        tick, addr = int(f[0]), int(f[7][:-1], 16)
        machine, event, edge = f[2:5]
        if not start <= tick <= start + WINDOW * CLOCK or not 0 <= addr < 2 * SPLIT:
            raise AssertionError(f"Unexpected protocol trace: {s}")
        if addr < SPLIT and (
            machine in ("DMA", "SnoopFilter")
            or event in ("BI", "DeviceAccess", "MemoryRequest", "MemoryResponse")
            or "BI" in edge
            or "Recall" in edge
        ):
            raise AssertionError(f"CXL transaction reached DRAM: {s}")
        if addr >= SPLIT and event in ("LocalRequest", "LocalResponse"):
            raise AssertionError(f"CXL bypassed device filter: {s}")
        if machine == "Directory" and event == "LocalRequest":
            if addr in directory:
                raise AssertionError(f"Overlapping local requests: {s}")
            directory[addr] = tick
        elif machine == "Directory" and event == "LocalResponse" and addr in directory:
            launch = directory.pop(addr)
            if launch < start + 2500 * CLOCK:
                hist["local_backend_burst"][(tick - launch) // CLOCK] += 1
        if (
            machine == "DMA"
            or event in ("DeviceAccess", "BI", "BIRspData", "BIRspI", "Retry")
            or (
                machine == "SnoopFilter"
                and (event in ("DeviceRead", "DeviceWrite") or "BI" in edge)
            )
        ) and not SPLIT + 0x20000 <= addr < SPLIT + 0x30000:
            raise AssertionError(f"Device action outside sideband pages: {s}")
        if addr >= SPLIT + 0x20000 and machine in ("DMA", "L2Cache", "SnoopFilter"):
            traces[addr].append(s)
    expected = 0 if mode == "clean" else 256
    if prime != {BASE + 0x20000 + 64 * i for i in range(expected)} or workers != set(
        range(N)
    ):
        raise AssertionError(
            f"Missing primed lines or active workers {len(prime)}, {workers}"
        )
    if bool(counts["local"]) != (placement != "cxl") or bool(counts["cxl"]) != (
        placement != "local"
    ):
        raise AssertionError(f"Missing or misplaced array traffic: {counts}")
    if any(t < start + 2500 * CLOCK for t in directory.values()):
        raise AssertionError("Local DRAM request unresolved by end of trace")
    # Host replacements can release primed lines without DMA. Only include
    # the actual target lines in the per-packet state machine replay.
    targets = {
        a: lines
        for a, lines in traces.items()
        if any(
            s.split()[2] == "DMA"
            or s.split()[3]
            in ("BI", "BIRspData", "BIRspI", "Retry", "DeviceWrite", "DeviceRead")
            for s in lines
        )
    }
    row = check_device(log, mode, start, stats, targets)
    # Equal packet count complements the variable number of loads in the
    # fixed interval. Includes speculative and coalesced O3 requests.
    if len(first_loads) != N or any(
        len(sample) != 32 for sample in first_loads.values()
    ):
        raise AssertionError("Missing array loads on an active core")
    row["all_cores_32_loads_cycles"] = max(
        sample[-1] for sample in first_loads.values()
    )
    row.update(
        array_lines=len(touched),
        # Four of Radix's eight reserved histogram lines have no worker.
        # O3 may still speculatively fetch one of those unused lines.
        missing_lines=len(
            set(range(LENGTH[case] // 64 - (8 - N if case == "radix" else 0))) - touched
        ),
        local_packets=counts["local"],
        cxl_packets=counts["cxl"],
        merged=counts["merged"],
    )
    for label in ["local_backend_burst"] + [
        f"{region}_{prefix}{op}"
        for region in ("local", "cxl")
        for prefix in ("", "burst_", "early_")
        for op in ("load", "store")
    ]:
        row[label + "_n"], row[label + "_avg"], row[label + "_p95"] = distribution(
            hist[label]
        )
    return row


def analyze(job):
    from regression import check_topology
    from tier_stats import analyze_roi

    case, placement, mode = job
    folder = path(*job)
    log = (folder / "run.log").read_text()
    start, end = map(int, re.search(r"ROI start=(\d+) end=(\d+)", log).groups())
    cfg = check_topology(folder, "mixed")
    device = cfg["system.device"]
    driver = cfg[cfg[device["process"]]["drivers"]]
    if (
        device["bench_mode"] != device_mode(mode)
        or driver["placement"] != placement
        or driver.getint("length") != 3 * 65536
        or driver.getint("vaddr") != BASE
        or any(
            c.getint("cxl_base") != SPLIT
            for c in (
                driver,
                device,
                cfg["system.ruby.home"],
                cfg["system.ruby.backend"],
            )
        )
    ):
        raise AssertionError(f"Wrong device, driver or placement in {folder}")
    stats = analyze_roi(folder, case, N)
    metrics = observe(folder, case, placement, mode, log, start, end, stats)
    if metrics["missing_lines"]:
        raise AssertionError(f"Missing required array lines in {folder}")
    digest = (folder / "elf.sha256").read_text().strip()
    if len(digest) != 64:
        raise AssertionError(f"Missing guest hash in {folder}")
    print(
        "Verified",
        folder.name,
        stats["cycles"],
        "cycles",
        stats["bi"],
        "BI",
        flush=True,
    )
    return dict(
        workload=case,
        placement=placement,
        traffic=mode,
        cores=N,
        size=CASES[case][0],
        rounds=CASES[case][1],
        array_bytes=LENGTH[case],
        elf_sha256=digest,
        start_tick=start,
        **stats,
        **metrics,
    )


def matrix():
    for case in CASES:
        for placement in PLACEMENTS:
            yield case, placement, "clean"
        for placement in PLACEMENTS:
            for mode in MODES if placement == "local" else ("idle",):
                yield case, placement, mode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if not args.analyze_only:
        for case in CASES:
            for prefix in ("clean", "tier"):
                subprocess.run(
                    [ROOT / "tools/build-workload", f"{prefix}-{case}"], check=True
                )
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(simulate, matrix()))
    rows = [analyze(j) for j in matrix()]
    # All realized SimObjects must be identical except the intended placement,
    # device activity, guest command and output paths.
    configs = {
        re.sub(
            r"^(cmd|executable|placement|bench_mode|host_paths)=.*$",
            "",
            (path(*job) / "config.ini").read_text(),
            flags=re.MULTILINE,
        )
        for job in matrix()
    }
    if len(configs) != 1:
        raise AssertionError("Hardware configuration drift")
    for case in CASES:
        for clean in (True, False):
            group = [
                r
                for r in rows
                if r["workload"] == case and (r["traffic"] == "clean") == clean
            ]
            if (
                len({r["elf_sha256"] for r in group}) != 1
                or len({r["start_tick"] for r in group if r["placement"] == "local"})
                != 1
            ):
                raise AssertionError(f"Different ELFs or initial timing in {case}")
            [idle] = [
                r["cycles"]
                for r in group
                if r["placement"] == "local" and r["traffic"] in ("clean", "idle")
            ]
            for r in group:
                r["delta_vs_local_pct"] = round(100 * (r["cycles"] / idle - 1), 5)
    with RESULT.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    template = (ROOT / "tests/tier_report.html").read_text()
    # Keep 64-bit checksums exact when the report is opened in JavaScript.
    records = [r | {"checksum": str(r["checksum"])} for r in rows]
    RESULT.with_suffix(".html").write_text(
        template.replace("__TIER_ROWS__", json.dumps(records, separators=(",", ":")))
    )
    print("PASS", len(rows), "cases", RESULT)


if __name__ == "__main__":
    main()
