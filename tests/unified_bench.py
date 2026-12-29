#!/usr/bin/env python3
"""Run RV64 pthread workloads on two shared Home/LLC banks with a CXL backend."""

import argparse
import configparser
import csv
import hashlib
import re
import subprocess
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import dataclass

from benchmarks import BIN, CASES, ROOT, counters, roi_stats
from numa_migration import write_csv
from numa_unified import CONFIG, POLICIES
from tier_bench import LENGTH

OUT = ROOT / ".build/unified-bench"
RESULT = ROOT / "results/numa-unified-bench.csv"
SHARED = RESULT.with_name("numa-unified-shared.csv")
LINES = RESULT.with_name("numa-unified-reads.csv")
MATCHED = RESULT.with_name("numa-unified-home1.csv")
HOLDS = RESULT.with_name("numa-unified-holds.csv")
PLACEMENTS = ("dram", "split", "cxl")
MODES = ("clean", "idle", "dma", "bi", "read", "forward")


@dataclass(frozen=True)
class Job:
    case: str
    placement: str
    mode: str
    policy: str = "owned"
    xor: bool = False

    @property
    def name(self):
        return f"{self.case}-{self.placement}-{self.mode}-{self.policy}" + (
            "-xor" if self.xor else ""
        )

    @property
    def guest(self):
        prefix = "clean" if self.activity in ("clean", "shared") else "tier"
        return ROOT / ".build" / f"{prefix}-{self.case}-rv64"

    @property
    def activity(self):
        return {"forward": "read", "shared-forward": "shared"}.get(self.mode, self.mode)

    @property
    def forward(self):
        return self.mode in ("forward", "shared-forward")

    @property
    def span(self):
        if self.activity != "shared":
            return 0, 0
        # The second Radix key buffer receives the first scatter. Sample the
        # first 16 KiB of it, or the start of the arena for the other kernels.
        n = LENGTH[self.case]
        shift = 4 * CASES[self.case][0] if self.case == "radix" else 0
        return 65536 - n // 2 + shift, min(256, (n - shift) // 64)


def run(job, control=False):
    folder = (OUT / "control" if control else OUT) / job.name
    folder.mkdir(parents=True, exist_ok=True)
    size, rounds = CASES[job.case]
    sha = hashlib.sha256(job.guest.read_bytes()).hexdigest()
    cmd = [BIN, "-d", folder]
    if not control:
        cmd += [
            "--debug-flags=SyscallBase,TierRequests,NumaTransactions,NumaVersions",
            "--debug-file=events.trace.gz",
        ]
    cmd += [
        CONFIG,
        "--binary",
        job.guest,
        "--placement",
        job.placement,
        "--activity",
        job.activity,
        "--policy",
        job.policy,
        f"--rounds={rounds}",
        f"--benchmark-size={size}",
    ]
    if job.xor:
        cmd.append("--xor")
    if job.forward:
        cmd.append("--bi-read-forward")
    if job.activity == "shared":
        offset, n = job.span
        cmd.extend([f"--bench-offset={offset}", f"--bench-lines={n}"])
    if control:
        cmd.append("--no-window-trace")
    log = folder / "run.log"
    print("Starting", folder, flush=True)
    with log.open("w") as stream:
        p = subprocess.run(
            cmd, stdout=stream, stderr=subprocess.STDOUT, timeout=2400, check=False
        )
    output = log.read_text()
    if (
        p.returncode
        or "errors=0" not in output
        or "MIXED settled at tick" not in output
        or "exiting with last active thread context (code 0)" not in output
    ):
        raise RuntimeError(f"{folder}: {output[-1200:]}")
    assert sha == hashlib.sha256(job.guest.read_bytes()).hexdigest()
    (folder / "elf.sha256").write_text(sha + "\n")
    print("Finished", job.name, flush=True)


def matrix():
    for mode in ("bi", "idle", "dma", "clean", "read", "forward"):
        for p in ("cxl", "split", "dram"):
            for c in ("radix", "blackscholes", "jacobi", "lu"):
                yield Job(c, p, mode)
    # Stress policy selection on the shared LLC with device invalidations.
    for p, xor in (("cxl", False), ("split", False), ("cxl", True)):
        for policy in POLICIES:
            if not xor and policy == "owned":
                continue
            for c in ("radix", "blackscholes", "jacobi", "lu"):
                yield Job(c, p, "bi", policy, xor)


def sharing():
    for policy in POLICIES:
        for mode in ("shared", "shared-forward"):
            for case in CASES:
                yield Job(case, "cxl", mode, policy)


def matched():
    return [Job(c, "dram1", "clean") for c in CASES]


def controls():
    return [Job(c, "cxl", m) for m in ("bi", "clean", "shared-forward") for c in CASES]


def run_many(tasks, jobs):
    failures = []
    with ThreadPoolExecutor(jobs) as pool:
        todo = {pool.submit(run, j, ctl): (j, ctl) for j, ctl in tasks}
        for f in as_completed(todo):
            if f.exception() is not None:
                print("ERROR", todo[f], f.exception(), flush=True)
                failures.append(todo[f])
    if failures:
        raise RuntimeError(f"Failed benchmarks: {failures}")


def snapshots(folder):
    log = (folder / "run.log").read_text()
    assert "exiting with last active thread context (code 0)" in log
    begin, end, duration = map(
        int, re.search(r"ROI start=(\d+) end=(\d+) ticks=(\d+)", log).groups()
    )
    assert end - begin == duration and begin < end
    finish = int(re.search(r"Exit at tick (\d+)", log)[1])
    assert finish > end and f"MIXED settled at tick {finish + 2_000_000}" in log
    return begin, end, roi_stats(folder / "stats.txt", begin, end, True)


def config_text(folder):
    text = (folder / "config.ini").read_text().replace(str(folder) + "/fs/", "/fs/")
    # Older device builds have no application sampling parameters. Both
    # default to zero when using a sideband or an inactive device.
    return re.sub(r"^bench_(?:offset|lines)=0\n", "", text, flags=re.MULTILINE)


def compare_control(job, runs=OUT, controls=OUT / "control"):
    def read(folder):
        log = (folder / "run.log").read_text()
        # Strip source locations. Rebuilding the device can move a log
        # statement while leaving all identifiers, addresses and ticks intact.
        markers = re.findall(
            r"^(?:.*info: )?((?:CXL |TIER page |ROI |ARENA |PLACEMENT ONLY|SIDEBAND |RESULT |Exit at tick |MIXED settled ).*)$",
            log,
            re.MULTILINE,
        )
        sections = (
            (folder / "stats.txt").read_text().split("End Simulation Statistics")[:-1]
        )
        assert len(sections) == 3
        counts = [
            {k: v for k, v in counters(s).items() if not k.startswith("host")}
            for s in sections
        ]
        return (
            config_text(folder),
            (folder / "elf.sha256").read_text(),
            markers,
            counts,
        )

    a = read(runs / job.name)
    b = read(controls / job.name)
    for key, x, y in zip(("config", "guest", "events", "counters"), a, b):
        assert x == y, (job, key)
    print("Trace on/off identical", job.name, flush=True)


def invariant_machine(job, folder):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(config_text(folder))
    assert (
        tuple(
            cfg["system.device"].getint(k, 0) for k in ("bench_offset", "bench_lines")
        )
        == job.span
    )
    # These are all independently checked in check(), including each
    # individual controller's indexing, migration latency and queue wiring.
    variable = {
        "Process": {"cmd", "executable"},
        "MESIExPageDriver": {"placement"},
        "MESIExDevice": {"bench_mode", "bench_lines", "bench_offset"},
        "SnoopFilter_Controller": {"bi_read_forward"},
        "RubyCache": {"xor_index"},
        "L1Cache_Controller": {"owner_migration", "lru_owner_migration", "lru_latency"},
        "L2Cache_Controller": {
            "owner_migration",
            "selective_owner_migration",
            "lru_owner_migration",
            "owner_decision_latency",
        },
    }
    return {
        (s, k): v
        for s in cfg.sections()
        for k, v in cfg[s].items()
        if k not in variable.get(cfg[s].get("type"), ())
    }


def cache_metrics(stats):
    row = {}
    for level, width, key in (
        ("l0i", 8, "l0_cntrl{}.Icache"),
        ("l0d", 8, "l0_cntrl{}.sequencer.dcache"),
        ("l1", 8, "l1_cntrl{}.cache"),
        ("llc", 2, "home{}.L2cache"),
    ):
        for kind in ("hits", "misses"):
            row[f"{level}_{kind}"] = sum(
                stats[f"system.ruby.{key.format(i)}.m_demand_{kind}"]
                for i in range(width)
            )
    return row


def analyze(job):
    from numa_bench_device import audit_device
    from unified_bench_check import check
    from unified_bench_traffic import traffic

    folder = OUT / job.name
    start, end, stats = snapshots(folder)
    cycles = (end - start) // 1000
    inst = sum(stats[f"system.cpu{i}.commitStats0.numInsts"] for i in range(8))
    cpu = check(
        folder,
        job.case,
        job.placement,
        job.activity,
        job.policy,
        job.xor,
        job.forward,
        start,
        end,
        stats,
    )
    if job.activity == "shared":
        from unified_bench_shared import shared_reads

        dev, details = shared_reads(folder, job, start, end, stats)
        write_csv(folder / "reads.csv", details)
    else:
        dev = audit_device(folder, job.activity, start, end, stats, job.forward)
    mem = traffic(folder, job, start, end, stats, dev)
    size, rounds = CASES[job.case]
    row = dict(
        workload=job.case,
        placement=job.placement,
        mode=job.mode,
        policy=job.policy,
        xor=int(job.xor),
        cores=8,
        size=size,
        rounds=rounds,
        cycles=cycles,
        instructions=inst,
        ipc_per_core=round(inst / (cycles * 8), 6),
        **mem,
        **dev,
        **cpu,
    )
    for scope in (
        "all",
        "local",
        "remote",
        "dram",
        "cxl",
        "early_all",
        "early_dram",
        "early_cxl",
    ):
        prefix = "array_" + scope + "_"
        reads = cpu[prefix + "loads"]
        row[prefix + "avg_load_cycles"] = (
            round(cpu[prefix + "load_cycles"] / reads, 4) if reads else ""
        )
    print("Checked", job.name, cycles, flush=True)
    return row


def publish(rows):
    from unified_bench_report import publish as dashboard
    from unified_bench_shared import contested

    baseline = None
    digests = {}
    answers = {}
    details = []
    stalls = []
    main = list(matrix())
    extra = list(sharing())
    jobs = main + extra + matched()
    assert len(main) == 112 and len(extra) == 32 and len(rows) == len(jobs) == 148
    for j, row in zip(jobs, rows):
        folder = OUT / j.name
        assert (
            row["workload"],
            row["placement"],
            row["mode"],
            row["policy"],
            row["xor"],
        ) == (j.case, j.placement, j.mode, j.policy, int(j.xor))
        cfg = invariant_machine(j, folder)
        if baseline is None:
            baseline = cfg
        assert cfg == baseline, (
            j,
            [k for k in cfg.keys() | baseline.keys() if cfg.get(k) != baseline.get(k)][
                :10
            ],
        )
        assert digests.setdefault(j.guest, row["elf_sha256"]) == row["elf_sha256"]
        assert answers.setdefault(j.case, row["checksum"]) == row["checksum"]
        start, end, stats = snapshots(folder)
        assert row["cycles"] * 1000 == end - start
        row.update(start_tick=start, end_tick=end, **cache_metrics(stats))
        if j.activity == "shared":
            with (folder / "reads.csv").open() as f:
                reads = list(csv.DictReader(f))
            assert len(reads) == j.span[1] == row["dma_count"]
            for i, r in enumerate(reads):
                assert (r["workload"], r["mode"], r["policy"], int(r["index"])) == (
                    j.case,
                    j.mode,
                    j.policy,
                    i,
                )
                assert r["expected"] == r["received"]
            details.extend(reads)
            stalls.extend(contested(folder, j, start, end, reads, row))
    assert len(digests) == len(set(digests.values())) == 8
    assert len(details) == 6592
    for j in controls():
        compare_control(j)
    if stalls:
        write_csv(HOLDS, stalls)
    else:
        HOLDS.write_text("workload,mode,policy,pa,tick,controller,event,transition\n")
    for path, data in (
        (RESULT, rows[: len(main)]),
        (SHARED, rows[len(main) : len(main) + len(extra)]),
        (MATCHED, rows[-len(matched()) :]),
        (LINES, details),
    ):
        write_csv(path, data)
        print(path.name, len(data), flush=True)
    dashboard()


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("Use at least one worker")
    jobs = [*matrix(), *sharing(), *matched()]
    if not args.analyze_only:
        for case in CASES:
            for kind in ("clean", "tier"):
                subprocess.run(
                    [ROOT / "tools/build-workload", kind + "-" + case], check=True
                )
        run_many(
            [(j, False) for j in jobs] + [(j, True) for j in controls()], args.jobs
        )
    with ProcessPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(analyze, jobs))
    publish(rows)


if __name__ == "__main__":
    main()
