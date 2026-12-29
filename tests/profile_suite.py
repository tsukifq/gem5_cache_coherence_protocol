#!/usr/bin/env python3
"""Simulate and replay configurable CXL.mem controllers on two O3 sockets."""

import argparse
import csv
import gzip
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path

import profile_checks
import server as s
from profile_probe import probe as pressure_probe
from profile_queue import audit
from server_config import stats_for
from unified_bench import compare_control

sys.path.insert(0, str(s.ROOT / "configs/example"))
from cxl_profile import Profile, load_profile

ROOT = s.ROOT
OUT = ROOT / ".build/profile"
DEFAULTS = [
    ROOT / f"configs/devices/{name}.json"
    for name in ("balanced", "constrained", "fast")
]


def configure():
    s.BIN = s.BIN.with_suffix(".opt")
    s.OUT = OUT


def matrix(name, p):
    group = "devices/" + name

    def job(case, **kw):
        return s.Run(case, group=group, profile=p, **kw)

    for n, mode in ((2048, 3), (2048, 1), (16384, 5)):
        yield job("probe", pool="cxl", n=n, passes=mode)
    yield job("probe", pool="dram1", n=2048, passes=3)
    for mode in (7, 8, 9):
        yield job("profile", pool="cxl", n=32768, passes=mode, compact=True)
    for mode in ("stream", "clean"):
        for case in s.CASES:
            yield job(case, pool="cxl", mode=mode)
    yield job("blackscholes", pool="split", mode="stream")
    yield job("blackscholes", pool="cxl", mode="stream", forward=True)


def controls(jobs):
    return [
        replace(j, control=True)
        for j in jobs
        if j.case == "blackscholes"
        and j.mode == "stream"
        and j.pool == "cxl"
        and not j.forward
    ]


def variations(p):
    # Matched force-eviction workload. Only one parameter at a time changes.
    for label, changes in (
        ("fcfs", {"policy": "fcfs"}),
        ("slots", {"max_outstanding": 4}),
        ("queues", {"read_queue_depth": 1, "write_queue_depth": 1, "ingress_depth": 1}),
        ("turn", {"turnaround_ns": 14}),
        ("write", {"write_bandwidth_gbs": 2}),
        ("read", {"read_bandwidth_gbs": 3}),
        ("read_delay", {"read_delay_ns": 50}),
        ("write_delay", {"write_delay_ns": 50}),
    ):
        q = replace(p, **changes)
        for mode in (8, 9):
            yield s.Run(
                "profile",
                "cxl",
                compact=True,
                n=32768,
                passes=mode,
                group="sweep/" + label,
                profile=q,
            )
    for label, kwargs in (
        ("boundary", {"capacity_mib": 4}),
        ("tail", {"capacity_mib": 128, "window_offset_mib": 124}),
    ):
        yield s.Run(
            "probe",
            "cxl",
            n=65536,
            passes=5,
            group="sweep/" + label,
            profile=replace(p, **kwargs),
        )
    for label, kwargs in (
        (
            "throttle",
            {
                "max_outstanding": 6,
                "ingress_depth": 1,
                "read_queue_depth": 1,
                "write_queue_depth": 1,
                "dma_depth": 16,
                "dma_credits": 3,
                "issue_gap_ns": 8,
            },
        ),
        (
            "one",
            {
                "max_outstanding": 1,
                "ingress_depth": 1,
                "read_queue_depth": 1,
                "write_queue_depth": 1,
            },
        ),
    ):
        yield s.Run(
            "blackscholes",
            "cxl",
            "stream",
            group="sweep/" + label,
            profile=replace(p, **kwargs),
        )
    for kw in ({}, {"xor": True}, *({"policy": policy} for policy in s.POLICIES[1:])):
        yield s.Run(
            "radix",
            "cxl",
            "stream",
            n=131072,
            passes=1,
            group="sweep/policies",
            profile=p,
            **kw,
        )


def build():
    subprocess.run([ROOT / "tools/build-workload", "numa_unified"], check=True)
    for case in [*s.CASES, "probe", "profile"]:
        subprocess.run([ROOT / "tools/build-workload", "server-" + case], check=True)


def ack_stats(j):
    """Unloaded lower envelope of write acknowledgements across the link.

    Start at the Home's enqueue and end at the first possible arrival of
    Cmp, including serialization. This is not DRAM persistence or store IPC.
    """
    waiting = {}
    lat = []
    with gzip.open(j.folder / "events.trace.gz", "rb") as trace:
        for line in trace:
            if line.startswith(b"WIRE "):
                _, start, end, pa, op, _ = line.split()
                if op in (b"MemWr", b"MemWrShared"):
                    assert pa not in waiting
                    waiting[pa] = int(start)
                elif op == b"Cmp" and pa in waiting:
                    lat.append((int(end) - waiting.pop(pa)) / 1000)
    assert not waiting and lat and min(lat) > 0
    lat.sort()
    return {
        "acks": len(lat),
        "ack_min_ns": lat[0],
        "ack_p50_ns": lat[(len(lat) - 1) // 2],
        "ack_p95_ns": lat[(95 * len(lat) - 1) // 100],
    }


def verify(j):
    configure()
    print("Verify", j.group, j.name, flush=True)
    assert load_profile(j.folder / "device.json") == j.profile
    a, b, stats, final = stats_for(j)
    q = audit(j, a, b, stats, final)
    if j.case == "p1stream":
        from p1_stream import probe

        data = probe(j, a, b, stats)
    elif j.case == "loaded":
        from p1_loaded import probe

        data = probe(j, a, b, stats)
    elif j.case == "p1":
        from p1_cpu import probe

        data = probe(j, a, b, stats)
    elif j.case == "profile":
        data = pressure_probe(j, a, b, stats)
        if j.passes != 7:
            data.update(ack_stats(j))
    else:
        data = s.analyze(j)
    if j.mode == "stream":
        assert data["device_forwarded"] == data["forwarded_total"]
        assert data["device_checked"] == data["dma_count"] > 0
        # Deliberately sparse DMA streams can issue once in a short ROI.
        # The independent device replay checks the ready time of each offer.
        if j.gap <= 64 and j.group.startswith(("devices/", "sweep/")):
            assert data["dma_span_pct"] > 95
        if not j.forward:
            assert not data["forwarded_total"]
    if j.case in s.CASES and j.policy == "owned":
        assert data["home_Adopted_total"] == 0
    if j.pool == "dram1":
        assert q["q_accept_total"] == 0
    data.pop("set", None)
    return dict(
        group=j.group,
        run=j.name,
        **{"cfg_" + k: v for k, v in asdict(j.profile).items()},
        **data,
        **q,
    )


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as stream:
        fields = list(dict.fromkeys(k for r in rows for k in r))
        w = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def publish(jobs, rows, media, directed, results):
    assert len(rows) == len(jobs) and len({j.folder for j in jobs}) == len(jobs)
    for j in controls(jobs):
        compare_control(j, j.folder.parent.parent / "runs", j.folder.parent)
    refs = {}
    for j, row in zip(jobs, rows):
        assert (row["group"], row["run"]) == (j.group, j.name)
        key = (j.case, j.spec)
        val = (row["elf_sha256"], row["checksum"])
        assert refs.setdefault(key, val) == val, (key, val)
    write(results / "numa-device-directed.csv", directed)
    write(results / "numa-device-media.csv", media)
    for name, selected in (("probes", True), ("apps", False)):
        write(
            results / ("numa-device-" + name + ".csv"),
            [
                r
                for j, r in zip(jobs, rows)
                if (j.case in ("probe", "profile")) == selected
            ],
        )


def sweep_profile(kind, name, profile, replay):
    spec = OUT / kind / name / (name + ".json")
    if replay:
        assert load_profile(spec) == profile
    else:
        spec.parent.mkdir(parents=True, exist_ok=True)
        profile.save(spec)
    return spec


def directed_tests(paths, replay, sweep=False):
    import profile_directed

    rows = []
    if sweep:
        single = Profile(
            max_outstanding=1,
            read_queue_depth=1,
            write_queue_depth=1,
            ingress_depth=1,
            dma_depth=16,
            dma_credits=3,
        )
        paths = [*paths, sweep_profile("directed", "throttle", single, replay)]
    for path in paths:
        dest = OUT / "directed" / path.stem
        data = (
            profile_directed.analyze(path, dest)
            if replay
            else profile_directed.run(s.BIN, path, dest)
        )
        rows.append(
            dict(
                **data, **{"cfg_" + k: v for k, v in asdict(load_profile(path)).items()}
            )
        )
    if sweep:
        single = rows[-1]
        assert single["q_peak"] == 1 and single["dma_peak"] == 3
        assert min(single[k] for k in ("directory_stalls", "sf_stalls", "q_reject")) > 0
    return rows


def media_tests(paths, replay, sweep=False):
    import profile_media

    rows = []
    if sweep:
        more_slots = replace(load_profile(DEFAULTS[1]), max_outstanding=64)
        paths = [*paths, sweep_profile("media", "constrained64", more_slots, replay)]
    for path in paths:
        for mix in (100, 0, 50):
            dest = OUT / "media" / path.stem / str(mix)
            if replay:
                data = profile_media.analyze(path, dest, mix)
            else:
                data = profile_media.run(s.BIN, path, dest, mix)
            rows.append(
                dict(
                    **data,
                    **{"cfg_" + k: v for k, v in asdict(load_profile(path)).items()},
                )
            )
    return rows


def main():
    if not __debug__:
        raise SystemExit("Run validation without -O")
    configure()
    parser = argparse.ArgumentParser(
        prog="tools/cxl-device validate", description=__doc__
    )
    parser.add_argument(
        "--device-profile",
        type=Path,
        action="append",
        help="One or more CXL JSON files (repeat this flag)",
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help="Additional sensitivity and capacity tests on the reference profile",
    )
    parser.add_argument(
        "--analyze-only",
        action="store_true",
        help="Recheck the existing logs, traces and guest hashes without launching gem5",
    )
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--results", type=Path, default=OUT / "results")
    a = parser.parse_args()
    profiles = [path.resolve() for path in (a.device_profile or DEFAULTS)]
    if (
        a.jobs < 1
        or len({p.stem for p in profiles}) != len(profiles)
        or any(p.stem in (".", "..", "") for p in profiles)
    ):
        parser.error("Use positive --jobs and distinct profile file stems")
    if a.sweep and any(p.stem in ("constrained64", "throttle") for p in profiles):
        parser.error("Names constrained64 and throttle are reserved for the sweep")
    try:
        jobs = [j for path in profiles for j in matrix(path.stem, load_profile(path))]
    except (ValueError, OSError) as error:
        parser.error(str(error))
    profile_checks.self_test()
    if a.sweep:
        jobs.extend(variations(Profile()))
    if not a.analyze_only:
        build()
        s.batch([*jobs, *controls(jobs)], a.jobs)
    media = media_tests(profiles, a.analyze_only, a.sweep)
    directed = directed_tests(profiles, a.analyze_only, a.sweep)
    with ProcessPoolExecutor(a.jobs) as ex:
        rows = list(ex.map(verify, jobs))
    profile_checks.crosscheck(rows, media, directed, a.sweep)
    publish(jobs, rows, media, directed, a.results)
    print(
        f"Verified {len(jobs)} O3 runs, {len(controls(jobs))} trace controls, {len(directed)} LR/SC tests and {len(media)} endpoint tests"
    )


if __name__ == "__main__":
    main()
