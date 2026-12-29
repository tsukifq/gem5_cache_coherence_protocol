"""Reproduce the Micron CZ120 model and its held-out and cross-platform checks."""

import argparse
import csv
import shutil
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path
from statistics import mean

import p1_fit as fit
import p1_matrix as matrix
import p1_sweep as sweep
import profile_checks
import profile_directed
import profile_media
import profile_suite as suite
from p1_fit import DEST
from profile_suite import ROOT, s, write

REFERENCE = ROOT / "results/cz120-reference.csv"


def compare(samples, p, offset, raw):
    curves, _ = fit.measurements()
    curve, peak, window = fit.evaluate(samples, offset)
    assert len(window) == 64 and len(curve) == len(raw) == 53
    assert len(peak) == 5 and sum(r["split"] == "train" for r in curve) == 17
    baseline = {r["name"]: r for r in raw}
    for r in curve:
        b = baseline["raw-" + r["name"]]
        assert all(
            b[k] == r[k]
            for k in (
                "count",
                "reads",
                "writes",
                "spacing",
                "monitor",
                "window",
                "shuffled",
            )
        )
        assert all(
            b[k] == r[k]
            for k in b
            if k.startswith("cfg_") and not k.startswith("cfg_curve_")
        )
        points = curves[r["read_write"], r["non_temporal"]]
        ref = fit.interpolate(points, b["gbps"], 0.06)
        r["raw_gbps"] = b["gbps"]
        r["raw_ns"] = round(b["monitor_ns"] + offset, 5)
        r["raw_error_pct"] = round(100 * (r["raw_ns"] / ref - 1), 4) if ref else ""
    assert all(r["cfg_curve_limit_mbps"] == p.curve_limit_mbps for r in samples)
    return {"curve": curve, "peak": peak, "window": window}


def percent(actual, ref):
    return round(100 * (actual / ref - 1), 4) if ref else ""


def cpu_tables(rows):
    refs = list(csv.DictReader(REFERENCE.read_text().splitlines()))
    targets = {
        r["sample"]: float(r["ns"]) for r in refs if r["benchmark"] == "multichase"
    }
    bandwidth = {
        r["sample"]: float(r["gbps"]) for r in refs if r["benchmark"] == "stream"
    }
    # Table 1b, CPU 0 and DDR nodes 0 and 1.
    targets.update({"dram1-near": 111.3, "dram1-far": 206.5})
    curves, _ = fit.measurements()
    tables = {
        k: []
        for k in (
            "latency",
            "cpu",
            "loaded",
            "apps",
            "stream",
            "sensitivity",
            "policies",
        )
    }
    for r in rows:
        name = r["group"].split("/")[-1]
        if name in ("latency", "near-sensitivity"):
            side = "near" if r["core"] == "4" else "far"
            pool = r["placement"]
            ref = targets[("dram1-" if pool == "dram1" else "") + side]
            r.update(
                pool=pool,
                side=side,
                reference_ns=ref,
                error_pct=percent(r["chase_ns"], ref),
                split="train" if r["lines"] == 2048 else "holdout",
            )
            if name == "near-sensitivity":
                name = "sensitivity"
        elif name in ("loaded", "word"):
            name = "loaded"
            # A temporal cold store generates an RFO and potentially a
            # writeback. Also report the actual wire mix in this window.
            ratio = {0: "1:1", 50: "2:1"}[r["read_pct"]]
            g = r["mlc_GBs"]
            ref = fit.interpolate(curves[ratio, 0], g)
            wire = fit.interpolate(curves[ratio, 0], r["loaded_wire_GBs"])
            r.update(
                read_write=ratio,
                mlc_reference_ns=round(ref, 4) if ref else "",
                proxy_error_pct=percent(r["loaded_ns"], ref),
                wire_reference_ns=round(wire, 4) if wire else "",
                wire_proxy_error_pct=percent(r["loaded_ns"], wire),
                mix_diff_pp=round(
                    r["background_wire_read_pct"]
                    - (50 if r["read_pct"] == 0 else 200 / 3),
                    4,
                ),
            )
        elif name == "stream":
            ref = bandwidth[r["kernel"].lower()]
            r.update(
                reference_gbps=ref,
                platform_difference_pct=percent(r["useful_GBs"], ref),
            )
        elif name in ("apps", "policies"):
            assert r["device_checked"] == r["dma_count"] > 0 and r["bi_count_total"] > 0
            assert r["dma_span_pct"] > 95
        tables[name].append(r)
    assert [len(v) for v in tables.values()] == [7, 24, 28, 4, 4, 3, 5]
    policies = tables["policies"]
    assert len({(r["elf_sha256"], r["checksum"]) for r in policies}) == 1
    assert {(r["policy"], int(r["xor"])) for r in policies} == {
        ("owned", 1),
        *((name, 0) for name in s.POLICIES),
    }
    assert all(
        (r["policy"] != "owned") == bool(r["home_Adopted_total"]) for r in policies
    )
    return tables


def errors(tables):
    """Keep interpolated, unseen-family, peak and CPU metrics separate."""

    def group(name, rows, key="error_pct", paired=False):
        cols = [key] + (["raw_error_pct"] if paired else [])
        valid = [r for r in rows if all(r[k] != "" for k in cols)]
        assert valid, name
        diffs = [float(r[key]) for r in valid]
        return {
            "metric": name,
            "total": len(rows),
            "comparable": len(valid),
            "bias_pct": round(mean(diffs), 4),
            "mape_pct": round(mean(map(abs, diffs)), 4),
            "worst_abs_pct": round(max(map(abs, diffs)), 4),
            "uncorrected_mape_pct": round(
                mean(abs(float(r[cols[1]])) for r in valid), 4
            )
            if paired
            else "",
        }

    curves = tables["curve"]
    test = [r for r in curves if r["split"] == "holdout"]

    def family(r):
        return r["read_write"], int(r["non_temporal"])

    for kind, selected in (
        ("train", [r for r in curves if r["split"] == "train"]),
        ("holdout", test),
        ("holdout_clear", [r for r in test if not int(r["uncertain"])]),
        ("holdout_seen_family", [r for r in test if family(r) in fit.TRAIN]),
        ("holdout_new_family", [r for r in test if family(r) not in fit.TRAIN]),
        ("holdout_knee", [r for r in test if r["region"] == "knee"]),
    ):
        yield group("loaded_ns_" + kind, selected, paired=True)
    for k in sorted({family(r) for r in test}):
        yield group(
            f"loaded_ns_holdout_{k[0]}_nt{k[1]}",
            [r for r in test if family(r) == k],
            paired=True,
        )
    yield group(
        "plateau_GBs_holdout", [r for r in tables["peak"] if r["split"] == "holdout"]
    )
    yield group("o3_loaded_proxy_ns", tables["loaded"], "proxy_error_pct")
    yield group("o3_loaded_wire_proxy_ns", tables["loaded"], "wire_proxy_error_pct")
    yield group(
        "o3_loaded_proxy_mix_within_5pp_ns",
        [r for r in tables["loaded"] if abs(float(r["mix_diff_pp"])) <= 5],
        "proxy_error_pct",
    )
    yield group("stream_platform_GBs", tables["stream"], "platform_difference_pct")


def report(tables, dest, p):
    dest.mkdir(parents=True, exist_ok=True)
    tables["errors"] = list(errors(tables))
    for k, rows in tables.items():
        write(dest / f"cz120-{k}.csv", rows)
    for src in (REFERENCE, DEST / "fit.csv"):
        name = "cz120-reference.csv" if src == REFERENCE else "cz120-fit.csv"
        if src.resolve() != (dest / name).resolve():
            shutil.copyfile(src, dest / name)
    if dest.resolve() != REFERENCE.parent:
        shutil.copyfile(
            REFERENCE.with_name("cz120-source.md"), dest / "cz120-source.md"
        )
    p.save(dest / "cz120.json")
    subprocess.run(
        [sys.executable, ROOT / "tests/p1_report.py", "--results", dest], check=True
    )
    for split in ("train", "holdout"):
        selected = [r for r in tables["curve"] if r["split"] == split]
        pairs = [
            r for r in selected if r["error_pct"] != "" and r["raw_error_pct"] != ""
        ]
        assert pairs
        print(
            f"{split} coverage {len(pairs)}/{len(selected)}, MAPE",
            *(
                round(mean(abs(r[k]) for r in pairs), 3)
                for k in ("raw_error_pct", "error_pct")
            ),
        )
    print("Verified results in", dest)


def endpoint(p, replay):
    path = DEST / "cz120.json"
    if not replay:
        p.save(path)
    assert suite.load_profile(path) == p
    if replay:
        d = profile_directed.analyze(path, DEST / "directed")
        m = profile_media.analyze(path, DEST / "media", 50)
    else:
        d = profile_directed.run(s.BIN, path, DEST / "directed")
        m = profile_media.run(s.BIN, path, DEST / "media", 50)
    return {"directed": [d], "media": [m]}


def main():
    if not __debug__:
        raise SystemExit("Python assertions required")
    ap = argparse.ArgumentParser(prog="tools/cxl-device cz120", description=__doc__)
    ap.add_argument(
        "--analyze-only",
        action="store_true",
        help="Repeat fit and validation from traces and matching binaries",
    )
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--results", type=Path, default=DEST / "results")
    a = ap.parse_args()
    if a.jobs < 1:
        ap.error("Supply at least one worker")
    suite.configure()
    profile_checks.self_test()
    p, h = fit.fit(a.jobs, a.analyze_only)
    jobs = list(fit.validation_jobs(p))
    raw_p = fit.raw_profile(fit.measurements()[1])
    raw = [
        replace(j, name="raw-" + j.name, profile=raw_p)
        for j in jobs
        if j.name.startswith("curve-")
    ]
    tables = compare(
        sweep.batch(jobs, a.jobs, a.analyze_only),
        p,
        h,
        sweep.batch(raw, a.jobs, a.analyze_only),
    )
    extra = list(matrix.extras(p))
    if not a.analyze_only:
        for case in (
            "numa_unified",
            "server-probe",
            "server-p1",
            "server-loaded",
            "server-p1stream",
            *("server-" + x for x in s.CASES),
        ):
            subprocess.run([ROOT / "tools/build-workload", case], check=True)
        matrix.simulate(p, a.jobs)
        s.batch(extra, a.jobs)
    tables.update(endpoint(p, a.analyze_only))
    rows = matrix.replay(p, a.jobs)
    with ProcessPoolExecutor(a.jobs) as pool:
        rows.extend(pool.map(suite.verify, extra))
    tables.update(cpu_tables(rows))
    report(tables, a.results, p)


if __name__ == "__main__":
    main()
