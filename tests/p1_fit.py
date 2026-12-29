"""Fit on selected CZ120 measurements only. Never read held-out latencies in fit()."""

import csv
from collections import defaultdict
from dataclasses import replace
from statistics import mean, median

from p1_sweep import Sweep, batch
from profile_suite import OUT, ROOT, Profile, write

DEVICE = ROOT / "configs/devices/cz120.json"
DEST = OUT / "cz120"
TRAIN = (("2:1", 0), ("0:1", 1))


def measurements():
    curves = defaultdict(list)
    peaks = defaultdict(list)
    with (ROOT / "results/cz120-reference.csv").open() as f:
        for r in csv.DictReader(f):
            if r["benchmark"] != "mlc":
                continue
            k = r["read_write"], int(r["non_temporal"])
            if r["region"] == "saturation":
                peaks[k].append(float(r["gbps"]))
            else:
                curves[k].append(r)
    return curves, {k: median(v) for k, v in peaks.items()}


def training(key, i):
    return key in TRAIN and i % 2 == 0


def sweep(name, p, key, g, **kw):
    # The dependent lane contributes about 0.25 GB/s and is also measured.
    reads, writes = map(int, key[0].split(":"))
    return Sweep(name, p, reads, writes, max(1000, round(64000 / (g - 0.25))), **kw)


def raw_profile(peaks):
    # Derive service times from two training plateaus. For a shared service
    # path 3 / Bmix = 2 / Bread + 1 / Bwrite. Neither is a CPU throughput.
    mixed, wr = (peaks[k] for k in TRAIN)
    rd = round(2 / (3 / mixed - 1 / wr), 5)
    return Profile(
        media="dual_ddr4_3200",
        host_frontend_ns=25,
        socket_latency_ns=44,
        link_latency_ns=49,
        link_service_ns=2,
        read_bandwidth_gbs=rd,
        write_bandwidth_gbs=wr,
        turnaround_ns=0,
        read_queue_depth=32,
        write_queue_depth=32,
        batch_size=12,
        max_outstanding=512,
    )


def features(g, w, cap):
    u = min(0.98, g / cap)
    return g, max(0, w - cap / 3), max(0, u / (1 - u) - 1)


def solve(samples):
    # Cyclic coordinate descent on three non-negative coefficients.
    # Scale each residual by reference latency. Stop on a stable solution.
    beta = [0.0, 0.0, 0.0]
    for _ in range(1000):
        before = beta.copy()
        for k in range(3):
            a = b = 0.0
            for x, y, scale in samples:
                residual = y - sum(
                    v * c for j, (v, c) in enumerate(zip(x, beta)) if j != k
                )
                a += x[k] * residual / scale**2
                b += (x[k] / scale) ** 2
            beta[k] = max(0, a / b)
        if max(abs(x - y) for x, y in zip(before, beta)) < 1e-8:
            return [round(v * 1000) for v in beta]
    raise RuntimeError("Fit did not converge")


def fit(workers, replay):
    curves, peaks = measurements()
    p = raw_profile(peaks)
    jobs = []
    sources = []
    for k in TRAIN:
        for i, r in enumerate(curves[k]):
            if not training(k, i):
                continue
            assert r["uncertain"] == "0"
            jobs.append(sweep("training-" + r["x_px"], p, k, float(r["gbps"])))
            sources.append(r)
    raw = batch(jobs, workers, replay)
    # One measurement-boundary intercept for the external MLC monitor.
    # Never add it to the CPU, and never substitute a Multichase number.
    intercept = round(
        mean(
            float(r["ns"]) - d["monitor_ns"]
            for r, d in zip(sources, raw)
            if float(r["gbps"]) < 5
        ),
        4,
    )
    cap = peaks[TRAIN[0]]
    samples = []
    for r, d in zip(sources, raw):
        target = float(r["ns"])
        g = float(r["gbps"])
        fraction = 1 if r["read_write"] == "0:1" else 1 / 3
        d.update(target_ns=target, target_gbps=g, intercept_ns=intercept)
        samples.append(
            (
                features(g, g * fraction, cap),
                target - intercept - d["monitor_ns"],
                target,
            )
        )
    a, b, c = solve(samples)
    device = replace(
        p,
        curve_linear_ps=a,
        curve_write_ps=b,
        curve_knee_ps=c,
        curve_limit_mbps=round(1000 * cap),
    )
    write(DEST / "fit.csv", raw)
    if replay:
        assert device == load_fitted()
    else:
        device.save(DEST / "fit.json")
    return device, intercept


def load_fitted():
    from profile_suite import load_profile

    return load_profile(DEST / "fit.json")


def validation_jobs(p):
    curves, _ = measurements()
    for key, points in curves.items():
        prefix = key[0][0] + str(key[1])
        for r in points:
            yield sweep(
                "curve-" + prefix + "-" + r["x_px"],
                p,
                key,
                float(r["gbps"]),
                count=32768,
            )
    # Peak measurement is an independent saturated run, never the achieved
    # rate of a stream deliberately paced at the hardware target.
    for reads in (0, 1, 2):
        yield Sweep(f"peak-{reads}", p, reads, 1, 1000, count=32768)
    for shuffled in (0, 1):
        for window in (1, 4, 8, 16, 32, 64, 128, 256):
            for reads, writes in ((1, 0), (2, 1), (1, 1), (0, 1)):
                yield Sweep(
                    f"window-{shuffled}-{window}-{reads}-{writes}",
                    p,
                    reads,
                    writes,
                    1000,
                    window=window,
                    shuffled=shuffled,
                    count=8192,
                )


def interpolate(points, g, uncertainty=0):
    # Never project across a saturation plateau or outside the measured
    # range. Endpoint tolerance is limited to the marker's horizontal pixel.
    pairs = sorted((float(r["gbps"]), float(r["ns"])) for r in points)
    if g < pairs[0][0] - uncertainty or g > pairs[-1][0] + uncertainty:
        return None
    g = min(pairs[-1][0], max(pairs[0][0], g))
    for (a, x), (b, y) in zip(pairs, pairs[1:]):  # noqa: RUF007 - Python 3.9
        if a <= g <= b:
            return x + (y - x) * (g - a) / (b - a)
    raise ValueError("Non-monotonic or missing calibration abscissa")


def evaluate(rows, offset):
    curves, peaks = measurements()
    actual = {r["name"]: r for r in rows}
    curve = []
    saturation = []
    for key, points in curves.items():
        prefix = key[0][0] + str(key[1])
        for i, r in enumerate(points):
            d = actual["curve-" + prefix + "-" + r["x_px"]]
            latency = round(d["monitor_ns"] + offset, 5)
            same = interpolate(points, d["gbps"], 0.06)
            target = float(r["ns"])
            curve.append(
                dict(
                    read_write=key[0],
                    non_temporal=key[1],
                    split="train" if training(key, i) else "holdout",
                    region=r["region"],
                    uncertain=r["uncertain"],
                    target_gbps=r["gbps"],
                    target_ns=target,
                    ns=latency,
                    host_offset_ns=offset,
                    interpolated_ns=round(same, 4) if same is not None else "",
                    error_pct=round(100 * (latency / same - 1), 4)
                    if same is not None
                    else "",
                    point_error_pct=round(100 * (latency / target - 1), 4),
                    tracking_error_pct=round(
                        100 * (d["gbps"] / float(r["gbps"]) - 1), 4
                    ),
                    **d,
                )
            )
        peak = actual["peak-" + key[0][0]]
        ref = peaks[key]
        saturation.append(
            dict(
                read_write=key[0],
                non_temporal=key[1],
                split="train" if key in TRAIN else "holdout",
                target_gbps=ref,
                error_pct=round(100 * (peak["gbps"] / ref - 1), 4),
                **peak,
            )
        )
    return curve, saturation, [r for r in rows if r["name"].startswith("window-")]
