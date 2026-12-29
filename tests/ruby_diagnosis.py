"""Measure Ruby packet occupancy and O3 queue sensitivity on the CZ120 platform."""

import argparse
import configparser
import gzip
import hashlib
import os
import subprocess
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import p1_matrix
import profile_suite as suite
from mesi_ex_ruby_diagnosis import PRESET_ENV, PRESETS
from profile_suite import ROOT, s


def matrix(profile, standalone):
    streams = {j.passes: j for j in p1_matrix.extras(profile) if j.case == "p1stream"}
    assert set(streams) == {1, 2, 3, 4}
    for op in (1, 4, 2, 3):
        for name in PRESETS if op in (1, 4) else ("base", "seq"):
            job = streams[op]
            if standalone:
                job = replace(job, group="host_diag_standalone/" + name)
            elif name != "base":
                job = replace(job, group="host_diag/" + name)
            yield name, job


def simulate(case):
    # Each process has its own environment and gem5 config path. Run the
    # reference via the unmodified P1 entry point even in standalone mode.
    name, job = case
    suite.configure()
    assert job.group.startswith(("host_diag/", "host_diag_standalone/"))
    config, previous = s.CONFIG, os.environ.get(PRESET_ENV)
    try:
        if name != "base":
            s.CONFIG = config.with_name("mesi_ex_ruby_diagnosis.py")
            os.environ[PRESET_ENV] = name
        s.run(job)
    finally:
        s.CONFIG = config
        if previous is None:
            os.environ.pop(PRESET_ENV, None)
        else:
            os.environ[PRESET_ENV] = previous


def main():
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--results", type=Path, help="Directory for ruby-diagnosis.csv")
    parser.add_argument(
        "--standalone",
        action="store_true",
        help="Keep all 16 runs separate instead of reusing four P1 STREAM traces",
    )
    parser.add_argument(
        "--analyze-only",
        action="store_true",
        help="Replay existing runs without gem5",
    )
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("Supply at least one worker")
    suite.configure()
    if not args.analyze_only and not s.BIN.is_file():
        parser.error("Build gem5.opt with VARIANT=opt ./tools/build riscv")
    profile = suite.load_profile(ROOT / "configs/devices/cz120.json")
    cases = list(matrix(profile, args.standalone))
    assert len({job.folder for _, job in cases}) == len(cases) == 16
    stream = cases[0][1]
    if args.standalone and not args.analyze_only and not stream.binary.exists():
        subprocess.run([ROOT / "tools/build-workload", "server-p1stream"], check=True)
    if not stream.binary.is_file():
        parser.error(
            f"Missing RV64 guest {stream.binary}. Use --standalone or restore the matching ELF."
        )
    # Check the saved reference guest before starting any new simulation.
    digest = hashlib.sha256(stream.binary.read_bytes()).hexdigest()
    for name, job in cases:
        if not args.analyze_only and (args.standalone or name != "base"):
            continue
        saved = job.folder / "elf.sha256"
        if not saved.is_file():
            parser.error(
                f"Missing {saved}. Run the simulations first or use --standalone."
            )
        if saved.read_text().strip() != digest:
            parser.error(f"{saved} does not match {stream.binary}")
    with ProcessPoolExecutor(args.jobs) as pool:
        if not args.analyze_only:
            jobs = [case for case in cases if args.standalone or case[0] != "base"]
            list(pool.map(simulate, jobs))
        rows = list(pool.map(analyze, cases))
    compare(cases, rows)
    folder = "host_diag_standalone" if args.standalone else "host_diag"
    output = (args.results or suite.OUT / folder / "results") / "ruby-diagnosis.csv"
    suite.write(output, rows)
    print("Verified", len(rows), "runs in", output)


def common_config(name, job):
    """Verify the five treatment settings, then compare all other parameters."""
    cfg = configparser.ConfigParser(interpolation=None)
    assert cfg.read(job.folder / "config.ini")
    preset = PRESETS[name]
    for i in range(8):
        cpu = cfg[f"system.cpu{i}"]
        l0 = cfg[f"system.ruby.l0_cntrl{i}"]
        assert l0.getint("number_of_TBEs") == 256
        seq = cfg[l0["sequencer"]]
        assert int(seq.pop("max_outstanding_requests")) == preset.per_core_ruby_limit
        for key in ("SQEntries", "LQEntries", "numIQEntries", "numROBEntries"):
            assert int(cpu.pop(key)) == getattr(preset, key)
    # gem5 makes separate /proc, /sys and /tmp mappings per run directory.
    return {
        (section, key): value.replace(str(job.folder), "<run>")
        if key == "host_paths"
        else value
        for section in cfg.sections()
        for key, value in cfg.items(section)
    }


def integrate(lane, limit):
    """Integrate packets, distinct lines and full-slot time on one core, in ps."""
    assert lane, "No positive-duration array accesses on a worker"
    lane.sort()
    events = []
    last_end = {}
    packets = distinct = 0
    for start, end, line in lane:
        assert start < end
        events.extend(((start, 1), (end, -1)))
        packets += end - start
        # Union overlapping intervals for the same physical line.
        previous = last_end.get(line, 0)
        distinct += max(0, end - max(start, previous))
        last_end[line] = max(end, previous)

    # At equal timestamps, release before acquiring. A same-tick alias
    # occupies zero time and was excluded before making the event list.
    first = last = lane[0][0]
    busy = full = 0
    for tick, delta in sorted(events):
        if busy == limit:
            full += tick - last
        busy += delta
        assert 0 <= busy <= limit
        last = tick
    assert busy == 0 and 0 < distinct <= packets <= limit * (last - first)
    return last - first, packets, distinct, full


def occupancy(job, start, end, limit):
    """Count array packets from Sequencer acceptance to Ruby callback."""
    lanes = [[] for _ in range(8)]
    with gzip.open(job.folder / "events.trace.gz", "rb") as trace:
        for line in trace:
            if not line.startswith(b"ARENA "):
                continue
            _, stamp, issue, core, _, pa, size, _, _ = line.split()
            a, b, cpu = int(issue), int(stamp), int(core)
            assert a <= b and size == b"8" and 0 <= cpu < 8
            if start <= a < b <= end:
                lanes[cpu].append((a, b, int(pa, 16) // 64))
    spans, packets, lines, full = zip(*(integrate(lane, limit) for lane in lanes))
    total = sum(spans)
    return {
        "mean_active_packets": round(sum(packets) / total, 4),
        "mean_active_distinct_lines": round(sum(lines) / total, 4),
        "active_full_pct": round(100 * sum(full) / total, 4),
        "near_span_us": round(sum(spans[4:]) / 4e6, 3),
        "far_span_us": round(sum(spans[:4]) / 4e6, 3),
    }


def analyze(case):
    from p1_stream import probe
    from profile_queue import audit
    from server_config import stats_for

    name, job = case
    suite.configure()
    print("Verify", job.group, job.name, flush=True)
    assert suite.load_profile(job.folder / "device.json") == job.profile
    start, end, stats, final = stats_for(job)
    queue = audit(job, start, end, stats, final)
    stream = probe(job, start, end, stats)
    preset = PRESETS[name]
    return {
        "kernel": stream["kernel"],
        "experiment": name,
        **preset._asdict(),
        **{k: stream[k] for k in ("cycles", "useful_GBs", "wire_GBs")},
        **{
            k: queue[k]
            for k in ("q_mean_outstanding", "q_service_pct", "q_reject", "q_busy")
        },
        **occupancy(job, start, end, preset.per_core_ruby_limit),
        "lsq_blocked_events": sum(
            stats[f"system.cpu{i}.lsq0.blockedByCache"] for i in range(8)
        ),
        "checksum": stream["checksum"],
        "elf_sha256": stream["elf_sha256"],
    }


def compare(cases, rows):
    assert len(cases) == len(rows) == 16
    assert len({r["elf_sha256"] for r in rows}) == 1
    references = {}
    for (name, job), row in zip(cases, rows):
        assert name == row["experiment"]
        key = row["kernel"]
        cfg = common_config(name, job)
        if name == "base":
            assert key not in references
            references[key] = (row["checksum"], cfg)
        else:
            assert references[key] == (row["checksum"], cfg), (key, name)
    assert set(references) == {"Copy", "Scale", "Add", "Triad"}


if __name__ == "__main__":
    main()
