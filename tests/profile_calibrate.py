"""Fit a CXL device to measured latency and rate targets, then change probe size."""

import argparse
import math
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path

import profile_media
import profile_suite as t
from profile_suite import load_profile, s

METRICS = ("read_ns", "write_ns", "read_gbs", "write_gbs")


def measurements(p, group, holdout, replay):
    folder = t.OUT / group
    folder.mkdir(exist_ok=True, parents=True)
    spec = folder / "device.json"
    if replay:
        assert load_profile(spec) == p
    else:
        p.save(spec)
    n = 2 if holdout else 1
    jobs = [
        s.Run(
            case,
            "cxl",
            n=size * n,
            passes=mode,
            compact=(case == "profile"),
            profile=p,
            group=group,
        )
        for case, size, mode in (("probe", 1024, 3), ("profile", 16384, 8))
    ]

    def media(read):
        dest = folder / str(read)
        if replay:
            return profile_media.analyze(spec, dest, read, count=n * 4096)
        return profile_media.run(s.BIN, spec, dest, read, count=n * 4096)

    if not replay:
        s.batch(jobs, 2)
    with ThreadPoolExecutor(2) as pool:
        read, write = list(pool.map(media, (100, 0)))
    cpu, store = map(t.verify, jobs)
    assert store["acks"] and store["q_write_send"] > 0
    return {
        "read_ns": cpu["chase_ns"],
        "write_ns": store["ack_min_ns"],
        "read_gbs": read["steady_GBs"],
        "write_gbs": write["steady_GBs"],
        "chase_lines": cpu["lines"],
        "write_acks": store["acks"],
        "write_ack_p50_ns": store["ack_p50_ns"],
        "media_requests": n * 4096,
        "media_read_peak": read["q_peak"],
        "media_write_peak": write["q_peak"],
    }


def error(row, targets):
    return max(abs(row[k] / v - 1) for k, v in targets.items())


def adjust(p, limits, actual, targets):
    # A longer completion delay can itself lower bandwidth via occupancy.
    # Fit jointly and remeasure. Never increase a hard device ceiling.
    changes = {}
    for side in ("read", "write"):
        delay = side + "_delay_ns"
        rate = side + "_bandwidth_gbs"
        k = side + "_ns"
        if k in targets:
            changes[delay] = min(
                10000, max(0, round(getattr(p, delay) + targets[k] - actual[k]))
            )
        k = side + "_gbs"
        if k in targets:
            if actual[k] <= 0:
                raise ValueError(
                    f"No completions in the middle sampling window for {k}"
                )
            fitted = round(getattr(p, rate) * targets[k] / actual[k], 6)
            changes[rate] = min(getattr(limits, rate), max(0.01, fitted))
    return replace(p, **changes)


def calibrate(p, targets, tolerance, rounds, group, replay):
    # Start at minimum extra latency so targets below the physical floor
    # are visible. Treat a requested rate as an initial guess only.
    candidate = replace(
        p,
        **{k + "_delay_ns": 0 for k in ("read", "write") if k + "_ns" in targets},
        **{
            k + "_bandwidth_gbs": min(
                getattr(p, k + "_bandwidth_gbs"), targets[k + "_gbs"]
            )
            for k in ("read", "write")
            if k + "_gbs" in targets
        },
    )
    rows = []
    seen = set()
    best = None
    for i in range(rounds):
        if candidate in seen:
            break
        seen.add(candidate)
        result = measurements(candidate, group + f"/fit-{i}", False, replay)
        cost = error(result, targets)
        rows.append(record("fit", i, candidate, result, targets, tolerance))
        if not best or cost < best[0]:
            best = cost, i, candidate
        if cost <= tolerance / 2:
            break
        candidate = adjust(candidate, p, result, targets)
    _, i, candidate = best
    validation = measurements(candidate, group + "/holdout", True, replay)
    rows.append(record("holdout", i, candidate, validation, targets, tolerance))
    return candidate, rows


def record(phase, index, p, result, targets, tolerance):
    row = dict(phase=phase, iteration=index, **result)
    for k in METRICS:
        row["target_" + k] = targets.get(k, "")
        row["error_pct_" + k] = (
            round(100 * (result[k] / targets[k] - 1), 4) if k in targets else ""
        )
    row.update({"cfg_" + k: v for k, v in asdict(p).items()})
    row["tolerance_pct"] = 100 * tolerance
    row["passed"] = int(error(result, targets) <= tolerance)
    print(phase, index, {k: row[k] for k in METRICS}, "pass", row["passed"], flush=True)
    return row


def main():
    if not __debug__:
        raise SystemExit("Run calibration without -O")
    t.configure()
    parser = argparse.ArgumentParser(
        prog="tools/cxl-device calibrate", description=__doc__
    )
    parser.add_argument("--device-profile", required=True, type=Path)
    parser.add_argument(
        "--read-ns", type=float, help="Socket-local O3 cold dependent load, ns"
    )
    parser.add_argument(
        "--write-ns", type=float, help="Minimum MemWr to Cmp wire acknowledgement, ns"
    )
    for side in ("read", "write"):
        parser.add_argument(
            "--" + side + "-gbs", type=float, help="Isolated endpoint completion GB/s"
        )
    parser.add_argument("--tolerance-pct", type=float, default=5)
    parser.add_argument("--iterations", type=int, default=4)
    parser.add_argument(
        "--analyze-only",
        action="store_true",
        help="Recheck the existing logs, traces and guest hashes without launching gem5",
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="New calibrated JSON path"
    )
    a = parser.parse_args()
    targets = {k: getattr(a, k) for k in METRICS if getattr(a, k) is not None}
    if not targets or not all(
        math.isfinite(v) and 0 < v <= 100000 and (not k.endswith("gbs") or v >= 0.01)
        for k, v in targets.items()
    ):
        parser.error("Supply one or more positive, finite targets (at least 0.01 GB/s)")
    if not 0 < a.tolerance_pct < 100 or not 1 <= a.iterations <= 10:
        parser.error("Check tolerance and iteration count")
    if (
        a.output.resolve() == a.device_profile.resolve()
        or a.output.suffix != ".json"
        or a.output.stem in ("", ".", "..")
    ):
        parser.error("Use a separate .json output file")
    try:
        p = load_profile(a.device_profile)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    if not a.analyze_only:
        for case in ("probe", "profile"):
            subprocess.run(
                [s.ROOT / "tools/build-workload", "server-" + case], check=True
            )
    group = "calibration/" + a.output.stem
    selected, rows = calibrate(
        p, targets, a.tolerance_pct / 100, a.iterations, group, a.analyze_only
    )
    a.output.parent.mkdir(parents=True, exist_ok=True)
    report = a.output.with_suffix(".csv")
    t.write(report, rows)
    if not rows[-1]["passed"]:
        raise SystemExit(
            f"Target missed on holdout. No profile written. Check {report} for queue, DDR, timing floors and bandwidth ceilings."
        )
    selected.save(a.output)
    print(f"Validated {a.output} and {report}")


if __name__ == "__main__":
    main()
