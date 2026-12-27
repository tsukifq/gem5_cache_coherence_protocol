#!/usr/bin/env python3
"""Run strong scaling experiments with the MESI_Ex RISC-V O3 local system."""

import argparse
import configparser
import csv
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from regression import GEM5, ROOT, check_topology

BIN = GEM5 / "build/RISCV_MESI_Ex/gem5.debug"
ENTRY = GEM5 / "configs/example/mesi_ex_cpu.py"
# Size and batches (time steps for Jacobi). Black-Scholes does 100 passes
# inside PARSEC's bs_thread. All core counts see the same input.
CASES = {
    "blackscholes": (128, 1),
    "lu": (64, 1),
    "radix": (8192, 1),
    "jacobi": (96, 6),
}


def counters(section):
    values = {}
    for line in section.splitlines():
        f = line.split()
        if len(f) >= 2 and f[1].isdigit():
            values[f[0]] = int(f[1])
    return values


def roi_stats(path, start, end, snapshots):
    # The exit dump includes verification. Only use the preceding dump(s).
    sections = path.read_text().split("End Simulation Statistics")[:-1]
    if len(sections) != (3 if snapshots else 2) or any(
        "Begin Simulation Statistics" not in s for s in sections
    ):
        raise ValueError(f"Missing work marker or exit statistics in {path}")
    after = counters(sections[-2])
    if after["finalTick"] != end:
        raise ValueError(f"Wrong end marker in {path}")
    if not snapshots:
        return after
    before = counters(sections[0])
    if before["finalTick"] != start or before["simFreq"] != after["simFreq"]:
        raise ValueError(f"Wrong start marker or clock change in {path}")
    # Missing zero counters (nozero flag) are common in SLICC stats.
    delta = {k: v - before.get(k, 0) for k, v in after.items()}
    delta["simFreq"] = after["simFreq"]
    return delta


def validate(out, case, n, llc_kib, protocol, snapshots):
    size, rounds = CASES[case]
    log = (out / "run.log").read_text()
    result = re.search(rf"^RESULT {case} checksum=(\d+) errors=0$", log, re.MULTILINE)
    roi = re.findall(r"^ROI start=(\d+) end=(\d+) ticks=(\d+)$", log, re.MULTILINE)
    if (
        not result
        or len(roi) != 1
        or "exiting with last active thread context (code 0)" not in log
        or f"{protocol} local, {n} RiscvO3CPU cores, DDR3_1600_8x8" not in log
    ):
        raise RuntimeError(f"Failed or incomplete run, see {out / 'run.log'}")
    start, end, ticks = map(int, roi[0])
    stats = roi_stats(out / "stats.txt", start, end, snapshots)
    if ticks <= 0 or end - start != ticks or stats["simTicks"] != ticks:
        raise ValueError(f"Invalid work markers in {out}")
    if protocol == "MESI_Ex":
        cfg = check_topology(out, "local")
        home = cfg["system.ruby.home"]
        directory = cfg[home["directory"]]
    else:
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(out / "config.ini")
        home = cfg["system.ruby.l2_cntrl0"]
        directory = cfg[cfg["system.ruby.dir_cntrl0"]["directory"]]
    clock = cfg["system.clk_domain"].getint("clock")
    if (
        directory["type"] != "RubyDirectoryMemory"
        or directory["addr_ranges"] != cfg["system"]["mem_ranges"]
        or cfg["system"].getint("cache_line_size") != 64
        or cfg[home["L2cache"]].getint("size") != llc_kib * 1024
        or cfg[home["L2cache"]].getint("assoc") != 8
        or cfg["system.mem_ctrls.dram"].getint("tCK") != 1250
        or stats["simFreq"] != clock * 10**9
        or stats.get("system.ruby.L2Cache_Controller.BI", 0)
        or stats.get("system.ruby.Directory_Controller.DeviceAccess", 0)
    ):
        raise AssertionError(f"Unexpected clock, directory or memory path in {out}")
    if (out / "threads.trace").read_text().count("Calling clone(") != n - 1:
        raise AssertionError(f"Wrong thread count in {out}")

    first_cpu = "system.cpu" if n == 1 else "system.cpu0"
    workload = cfg[first_cpu]["workload"]
    argv = cfg[workload]["cmd"].rsplit(" ", 3)
    if Path(argv[0]).name != f"{case}-rv64" or list(map(int, argv[1:])) != [
        n,
        size,
        rounds,
    ]:
        raise AssertionError(f"Wrong workload or input size in {out}")
    insts, l0d, l1 = [], [], []
    for i in range(n):
        name = f"system.cpu{i}" if n > 1 else first_cpu
        cpu = cfg[name]
        l0 = cfg[f"system.ruby.l0_cntrl{i}"]
        seq = l0["sequencer"]
        if (
            cpu["type"] != "BaseO3CPU"
            or cpu["workload"] != workload
            or cfg[cpu["isa"]]["type"] != "RiscvISA"
            or cpu.getint("numThreads") != 1
            or not cpu.getboolean("LSQCheckLoads")
            or not l0.getboolean("send_evictions")
            or any(
                not cpu[p].startswith(seq + ".in_ports")
                for p in ("icache_port", "dcache_port")
            )
            or not stats.get(f"{name}.iew.dispatchedInsts", 0)
        ):
            raise AssertionError(
                f"Wrong O3/Ruby connection or inactive core {i} in {out}"
            )
        insts.append(stats[f"{name}.commitStats0.numInsts"])
        if cfg[seq]["dcache"] != l0["Dcache"]:
            raise AssertionError(f"Sequencer is not attached to L0D in {out}")
        l0d.append(l0["Dcache"])
        l1.append(f"system.ruby.l1_cntrl{i}.cache")
        for cache, capacity, ways in (
            (l0["Icache"], 4096, 2),
            (l0d[-1], 4096, 2),
            (l1[-1], 8192, 4),
        ):
            if (cfg[cache].getint("size"), cfg[cache].getint("assoc")) != (
                capacity,
                ways,
            ):
                raise AssertionError(f"Unexpected private cache geometry in {out}")
    if not all(insts):
        raise AssertionError(f"Inactive worker in {out}")
    return cfg, stats, result[1], insts, l0d, l1


def analyze(out, case, n, llc_kib):
    size, rounds = CASES[case]
    cfg, stats, checksum, insts, l0d, l1 = validate(
        out, case, n, llc_kib, "MESI_Ex", False
    )
    ticks = stats["simTicks"]
    clock = cfg["system.clk_domain"].getint("clock")

    def hit_pct(caches):
        hits = sum(stats[c + ".m_demand_hits"] for c in caches)
        accesses = sum(stats[c + ".m_demand_accesses"] for c in caches)
        return round(100 * hits / accesses, 3) if accesses else None

    def event(name):
        key = "system.ruby." + name
        return stats.get(key + "::total", stats.get(key, 0))

    # A local victim hit must supply data and remove the LLC copy in
    # that transition. Include clean victims from the last sharer.
    llc_hits = stats.get("system.ruby.home.L2cache.m_demand_hits", 0)
    if llc_hits != sum(
        event("L2Cache_Controller." + e) for e in ("V.GetS", "V.GetX", "VS.LocalHit")
    ):
        raise AssertionError(f"LLC hit and victim move counts disagree in {out}")
    # A work marker does not drain Ruby. Report both counts so replies
    # that cross a marker can be distinguished from a completed interval.
    acks = sum(
        event("L2Cache_Controller.Upgrade." + e)
        for e in ("Ack", "LastAck", "LocalLastUpgrade")
    )
    cycles = ticks / clock
    return {
        "workload": case,
        "size": size,
        "rounds": rounds,
        "cores": n,
        "llc_kib": llc_kib,
        "checksum": checksum,
        "ticks": ticks,
        "us": round(1e6 * ticks / stats["simFreq"], 4),
        "instructions": sum(insts),
        "mean_ipc": round(sum(insts) / (n * cycles), 4),
        "l0d_hit_pct": hit_pct(l0d),
        "l1_hit_pct": hit_pct(l1),
        "llc_hits": llc_hits,
        "dirty_evictions": event("L2Cache_Controller.V.Evict"),
        "writeback_completions": event("L2Cache_Controller.Retire.Cmp"),
        "invalidations": event("L1Cache_Controller.Inv"),
        "inv_acks": acks,
        "owner_reads": event("L2Cache_Controller.O.GetS"),
        "owner_writes": event("L2Cache_Controller.O.GetX"),
        "dram_read_bytes": stats["system.mem_ctrls.dram.dramBytesRead"],
        "dram_write_bytes": stats["system.mem_ctrls.dram.dramBytesWritten"],
    }


def simulate(out, case, n, llc_kib, binary=BIN, snapshots=False, *, shared_c2c=False):
    size, rounds = CASES[case]
    out.mkdir(parents=True, exist_ok=True)
    cmd = [
        binary,
        "-d",
        out,
        "--debug-flags=SyscallBase",
        "--debug-file=threads.trace",
        ENTRY,
        "--binary",
        ROOT / f".build/{case}-rv64",
        "--benchmark-size",
        str(size),
        "--rounds",
        str(rounds),
        "-n",
        str(n),
        "--cpu-type",
        "RiscvO3CPU",
        "--mem-type",
        "DDR3_1600_8x8",
        "--l2_size",
        f"{llc_kib}KiB",
        "-m",
        "20000000000",
    ]
    if snapshots:
        cmd.append("--snapshot-roi")
    if shared_c2c:
        cmd.append("--shared-c2c")
    with (out / "run.log").open("w") as stream:
        subprocess.run(
            cmd,
            stdout=stream,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=1800,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument(
        "--cores", type=int, nargs="+", choices=[1, 2, 4, 8], default=[1, 2, 4, 8]
    )
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--llc-kib", type=int, choices=[32, 128], default=32)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if 1 not in args.cores or args.jobs < 1:
        parser.error("Include the 1-core baseline and use positive --jobs")
    default_dir = "benchmarks" if args.llc_kib == 32 else f"benchmarks-{args.llc_kib}"
    args.out = (args.out or ROOT / ".build" / default_dir).resolve()
    if not args.analyze_only:
        if not BIN.exists():
            parser.error("First run ./tools/build riscv")
        for case in args.cases:
            subprocess.run([ROOT / "tools/build-workload", case], check=True)

    def run(job):
        case, n = job
        out = args.out / f"{case}-{n}"
        if not args.analyze_only:
            simulate(out, case, n, args.llc_kib)
        row = analyze(out, case, n, args.llc_kib)
        print(
            f"{case:14} {n} cores   {row['us']:11.3f} us   checksum {row['checksum']}",
            flush=True,
        )
        return row

    jobs = [(c, n) for c in dict.fromkeys(args.cases) for n in sorted(set(args.cores))]
    with ThreadPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(run, jobs))
    base = {r["workload"]: r for r in rows if r["cores"] == 1}
    for r in rows:
        ref = base[r["workload"]]
        if r["checksum"] != ref["checksum"]:
            raise AssertionError(f"Cross-core checksum mismatch: {r}")
        speedup = ref["ticks"] / r["ticks"]
        r.update(
            speedup=round(speedup, 4),
            efficiency_pct=round(100 * speedup / r["cores"], 2),
        )
    csv_path = args.out / "summary.csv"
    with csv_path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"Validated {len(rows)} runs. Results saved to {csv_path}")


if __name__ == "__main__":
    main()
