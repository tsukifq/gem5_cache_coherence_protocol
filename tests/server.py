#!/usr/bin/env python3
"""Scaled RV64 O3 workloads and independent calibration on unified CXL homes."""

import argparse
import hashlib
import re
import subprocess
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import dataclass

from benchmarks import BIN, ROOT
from numa_migration import write_csv
from numa_unified import POLICIES

OUT = ROOT / ".build/server"
RESULT = ROOT / "results"
CONFIG = ROOT / "configs/example/mesi_ex_server.py"
CASES = {
    "blackscholes": (8192, 1),
    "lu": (112, 1),
    "radix": (32768, 1),
    "jacobi": (192, 6),
}
LARGE = {
    "blackscholes": (32768, 1),
    "lu": (112, 6),
    "radix": (131072, 1),
    "jacobi": (384, 6),
}
HALF = 2 << 20
CLOCK = 1000
DEFAULT = (43, 34, 73, 4)


def length(case, n, passes):
    return {
        "blackscholes": 28 * n,
        "lu": 8 * n * n * passes,
        "radix": 4 * n * (passes + 1) + 512,
        "jacobi": 8 * n * n,
        "probe": n * 64,
    }[case]


@dataclass(frozen=True)
class Run:
    case: str
    pool: str
    mode: str = "clean"
    policy: str = "owned"
    xor: bool = False
    compact: bool = False
    forward: bool = False
    gap: int = 64
    n: int = 0
    passes: int = 0
    tuning: tuple = DEFAULT
    group: str = "main"
    control: bool = False
    profile: object = None

    def __post_init__(self):
        if self.profile:
            object.__setattr__(self, "gap", self.profile.issue_gap_ns)
            object.__setattr__(
                self,
                "tuning",
                (
                    self.profile.host_frontend_ns,
                    self.profile.socket_latency_ns,
                    self.profile.link_latency_ns,
                    self.profile.link_service_ns,
                ),
            )

    @property
    def spec(self):
        return (self.n, self.passes) if self.n else CASES[self.case]

    @property
    def binary(self):
        return ROOT / ".build" / f"server-{self.case}-rv64"

    @property
    def span(self):
        if self.mode == "clean":
            return (0, 0)
        size = length(self.case, *self.spec)
        assert size % 128 == 0 and size <= 2 * HALF and self.pool in ("cxl", "split")
        if self.mode == "disjoint":
            assert self.pool == "cxl" and size <= HALF - size // 2
            return (0, size // 64)
        assert self.mode == "stream"
        return (
            (HALF - size // 2, size // 64)
            if self.pool == "cxl"
            else (HALF, size // 128)
        )

    @property
    def name(self):
        core = f"{self.case}-{self.pool}-{self.mode}-{self.policy}"
        if self.xor:
            core += "-xor"
        if self.forward:
            core += "-fwd"
        if self.compact:
            core += "-compact"
        if self.gap != 64:
            core += f"-gap{self.gap}"
        if self.n:
            core += f"-{self.n}-{self.passes}"
        return core

    @property
    def folder(self):
        return OUT / self.group / ("control" if self.control else "runs") / self.name


def run(j):
    n, r = j.spec
    off, lines = j.span
    d = j.folder
    d.mkdir(exist_ok=True, parents=True)
    (d / "elf.sha256").unlink(missing_ok=True)
    sha = hashlib.sha256(j.binary.read_bytes()).hexdigest()
    args = [BIN, "-d", d]
    if not j.control:
        args += [
            "--debug-flags=ServerArena,NumaTransactions,SyscallBase",
            "--debug-file=events.trace.gz",
        ]
    front, cross, cxl, service = j.tuning
    args += [
        CONFIG,
        "--binary",
        j.binary,
        "--placement",
        j.pool,
        "--activity",
        "clean" if j.mode == "clean" else "stream",
        "--policy",
        j.policy,
        f"--benchmark-size={n}",
        f"--rounds={r}",
        f"--bench-offset={off}",
        f"--bench-lines={lines}",
    ]
    if j.profile:
        j.profile.save(d / "device.json")
        args += ["--device-profile", d / "device.json"]
    else:
        args += [
            f"--frontend={front}",
            f"--socket-latency={cross}",
            f"--gap={j.gap}",
            f"--cxl-latency={cxl}",
            f"--service={service}",
        ]
    for option, on in (
        ("--xor", j.xor),
        ("--compact", j.compact),
        ("--bi-read-forward", j.forward),
    ):
        if on:
            args.append(option)
    print(f"Starting {j.group}/{j.name} {j.control=}", flush=True)
    with (d / "run.log").open("w") as log:
        p = subprocess.run(
            args, stdout=log, stderr=subprocess.STDOUT, timeout=7500, check=False
        )
    log = (d / "run.log").read_text()
    if (
        p.returncode
        or "MIXED settled at tick" not in log
        or not re.search(rf"^RESULT {j.case} checksum=\d+ errors=0$", log, re.MULTILINE)
    ):
        raise RuntimeError(f"{j.name}: {log[-1300:]}")
    assert sha == hashlib.sha256(j.binary.read_bytes()).hexdigest()
    (d / "elf.sha256").write_text(sha + "\n")
    print(f"Finished {j.name} {j.control=}", flush=True)


def batch(jobs, workers):
    failed = []
    with ThreadPoolExecutor(workers) as pool:
        tasks = {pool.submit(run, j): j for j in jobs}
        for f in as_completed(tasks):
            if f.exception():
                failed.append(tasks[f])
                print("FAILED", f.exception(), flush=True)
    if failed:
        raise RuntimeError(failed)


def matrix():
    for pool, mode in (
        ("cxl", "stream"),
        ("cxl", "clean"),
        ("dram", "clean"),
        ("dram1", "clean"),
        ("split", "clean"),
        ("split", "stream"),
    ):
        for case in CASES:
            yield Run(case, pool, mode)
    for flags in (
        {"forward": True},
        {"xor": True},
        *({"policy": p} for p in POLICIES[1:]),
    ):
        for case in CASES:
            yield Run(case, "cxl", "stream", **flags)


def calibration(group="fit"):
    validation = group == "validation"
    for mode in (3, 1, 5, 2) if validation else (3, 1, 5, 6, 2, 4):
        n = (
            (2048 if validation else 1024)
            if mode in (1, 3)
            else (16384 if validation else 8192)
        )
        for pool in ("dram1", "cxl"):
            yield Run("probe", pool, n=n, passes=mode, group=group)


def pressure():
    # Keep the exact same ELF, DRAM, link and timings, vary only capacities.
    for flags in ({}, {"xor": True}, {"policy": "migrate"}):
        for case in CASES:
            yield Run(case, "cxl", "stream", compact=True, **flags)


def controls():
    for case in CASES:
        yield Run(case, "cxl", "stream", control=True)


def interference():
    for case in CASES:
        yield Run(case, "cxl", "disjoint")
        yield Run(case, "cxl", "stream", gap=256)


def enlarged():
    for pool, mode in (("cxl", "stream"), ("cxl", "clean"), ("dram1", "clean")):
        for case, (n, r) in LARGE.items():
            yield Run(case, pool, mode, n=n, passes=r, group="large")
    for flags in ({"xor": True}, *({"policy": p} for p in POLICIES[1:])):
        for case, (n, r) in LARGE.items():
            yield Run(case, "cxl", "stream", n=n, passes=r, group="large", **flags)


def analyze(j):
    from server_config import stats_for
    from server_device import audit
    from server_probe import probe
    from server_traffic import traffic
    from server_versions import check
    from unified_bench import cache_metrics

    assert not j.control
    start, end, stats, final = stats_for(j)
    if j.case == "probe":
        return probe(j, start, end, stats)
    dma, addresses = (
        ({"dma_count": 0}, {})
        if j.mode == "clean"
        else audit(
            j.folder,
            start,
            end,
            j.span[0] + getattr(j.profile, "cxl_offset", 0),
            j.span[1],
            j.gap,
            getattr(j.profile, "dma_depth", 8),
            getattr(j.profile, "dma_timeout_ns", 10000) * CLOCK,
        )
    )
    cpu = check(
        j.folder,
        j.case,
        *j.spec,
        j.pool,
        start,
        end,
        addresses,
        cxl_offset=getattr(j.profile, "cxl_offset", 0),
    )
    assert cpu["device_checked"] == dma["dma_count"]
    assert (
        cpu["array_touched_lines"]
        == cpu["array_lines"]
        == length(j.case, *j.spec) // 64
    )
    mem = traffic(j.folder, j, start, end, stats, final, dma)
    inst = sum(stats[f"system.cpu{i}.commitStats0.numInsts"] for i in range(8))
    cycles = (end - start) // CLOCK
    row = dict(
        workload=j.case,
        scale=j.group,
        placement=j.pool,
        mode=j.mode,
        policy=j.policy,
        xor=int(j.xor),
        forward=int(j.forward),
        compact=int(j.compact),
        cores=8,
        size=j.spec[0],
        rounds=j.spec[1],
        cycles=cycles,
        instructions=inst,
        ipc_per_core=round(inst / (8 * cycles), 6),
        gap=j.gap if j.mode != "clean" else "",
        elf_sha256=(j.folder / "elf.sha256").read_text().strip(),
        **cache_metrics(stats),
        **mem,
        **dma,
        **cpu,
    )
    for k in ("all", "local", "remote", "dram", "cxl"):
        prefix = "array_" + k + "_"
        n = cpu[prefix + "loads"]
        row[prefix + "avg_load_cycles"] = (
            round(cpu[prefix + "load_cycles"] / n, 4) if n else ""
        )
    print("Checked", j.name, cycles, flush=True)
    return row


def publish(jobs, rows):
    from server_report import publish as publish_report
    from unified_bench import compare_control

    assert len(rows) == len(jobs) and len({j.folder for j in jobs}) == len(jobs)
    answers = {}
    bench = []
    measurements = []
    for j, row in zip(jobs, rows):
        pair = (row["checksum"], row["elf_sha256"])
        assert answers.setdefault((j.case, j.spec), pair) == pair
        if j.case == "probe":
            measurements.append(row)
        else:
            bench.append(row)
    for j in controls():
        compare_control(j, (OUT / "main/runs"), j.folder.parent)
    assert len(measurements) == 20 and len(bench) == 92
    keys = dict.fromkeys(k for r in bench for k in r)
    for r in bench:
        for k in keys.keys() - r.keys():
            assert k.startswith("dma_") and r["mode"] == "clean"
            r[k] = ""
    write_csv(RESULT / "numa-server-probes.csv", measurements)
    write_csv(RESULT / "numa-server.csv", bench)
    publish_report(RESULT)


def main():
    global BIN
    if not __debug__:
        raise SystemExit("Run verification without -O")
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument(
        "--opt",
        action="store_true",
        help="Use gem5.opt (VARIANT=opt ./tools/build riscv)",
    )
    p.add_argument("--analyze-only", action="store_true")
    a = p.parse_args()
    if a.jobs < 1:
        p.error("Provide at least one worker")
    jobs = [
        *calibration(),
        *calibration("validation"),
        *matrix(),
        *pressure(),
        *enlarged(),
        *interference(),
    ]
    if not a.analyze_only:
        if a.opt:
            BIN = BIN.with_suffix(".opt")
        for case in [*CASES, "probe"]:
            subprocess.run(
                [ROOT / "tools/build-workload", "server-" + case], check=True
            )
        batch([*jobs, *controls()], a.jobs)
    with ProcessPoolExecutor(a.jobs) as pool:
        rows = list(pool.map(analyze, jobs))
    publish(jobs, rows)


if __name__ == "__main__":
    main()
