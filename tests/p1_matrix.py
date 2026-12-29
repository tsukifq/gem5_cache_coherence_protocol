"""Two-socket CPU workloads for a single calibrated CXL memory expander."""

from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

import p1_cpu
import p1_loaded
import profile_suite as t
from profile_suite import s


def matrix(p):
    # A larger ring is reserved for verification. Only the near CXL
    # measurement and DRAM references are used to tune host delays.
    for n in (2048, 8192):
        for pool in ("dram1", "cxl"):
            for mode in (3, 1):
                if pool == "cxl" and mode == 1 and n == 2048:
                    continue
                yield s.Run(
                    "probe", pool, n=n, passes=mode, group="cz120/latency", profile=p
                )
    for pattern in ("seq", "rand"):
        for nthreads in (1, 2, 4, 8):
            for pct in (100, 50, 0):
                yield s.Run(
                    "p1",
                    "cxl",
                    n=32768,
                    passes=p1_cpu.mode(nthreads, pct, pattern),
                    compact=True,
                    group="cz120/cpu",
                    profile=p,
                )
    for pattern in ("seq", "rand"):
        for nthreads in (1, 2, 3, 4, 7):
            for pct in (50, 0):
                yield s.Run(
                    "loaded",
                    "cxl",
                    n=32768,
                    passes=p1_loaded.mode(nthreads, pct, pattern),
                    compact=True,
                    group="cz120/loaded",
                    profile=p,
                )
    # Keep the usual private and LLC capacities on normal workloads.
    for case in s.CASES:
        yield s.Run(case, "cxl", "stream", group="cz120/apps", profile=p)


def simulate(p, workers):
    t.configure()
    jobs = list(matrix(p))
    s.batch([*jobs, *t.controls(jobs)], workers)


def replay(p, workers):
    t.configure()
    jobs = list(matrix(p))
    with ProcessPoolExecutor(workers) as ex:
        rows = list(ex.map(t.verify, jobs))
    for j in t.controls(jobs):
        t.compare_control(j, j.folder.parent.parent / "runs", j.folder.parent)
    refs = {}
    for j, r in zip(jobs, rows):
        key = j.case, j.spec
        assert refs.setdefault(key, (r["checksum"], r["elf_sha256"])) == (
            r["checksum"],
            r["elf_sha256"],
        )
    return rows


def extras(p):
    # The larger Radix input exercises dirty-owner replacement under BI.
    for job in t.variations(p):
        if job.group == "sweep/policies":
            yield replace(job, group="cz120/policies")
    for k in (1, 2, 3, 4):
        yield s.Run(
            "p1stream",
            "cxl",
            n=49152,
            passes=k,
            compact=True,
            profile=p,
            group="cz120/stream",
        )
    for n, k in ((2048, 3), (8192, 3), (8192, 1)):
        yield s.Run(
            "probe",
            "cxl",
            n=n,
            passes=k,
            group="cz120/near-sensitivity",
            profile=replace(p, link_latency_ns=45),
        )
    for nr in (3, 7):
        for pct in (50, 0):
            for pattern in ("seq", "rand"):
                yield s.Run(
                    "loaded",
                    "cxl",
                    n=65536,
                    passes=p1_loaded.mode(nr, pct, pattern, 8),
                    compact=True,
                    profile=p,
                    group="cz120/word",
                )
