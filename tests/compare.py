#!/usr/bin/env python3
"""Local-memory RISC-V O3 protocol comparisons on gem5 v23.1."""

import argparse
import configparser
import csv
import hashlib
import json
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from benchmarks import CASES, ENTRY, counters, simulate, validate
from regression import GEM5, ROOT

NATIVE = "MESI_Three_Level"
EX = "MESI_Ex"
C2C = "MESI_Ex_C2C"
PROTOCOLS = (NATIVE, EX)
OUT = ROOT / ".build/comparison"
CORES = (1, 2, 4, 8)


def compiled(protocol):
    return EX if protocol == C2C else protocol


def run(protocol, case, n):
    binary = GEM5 / f"build/RISCV_{compiled(protocol)}/gem5.debug"
    guest = ROOT / f".build/{case}-rv64"
    out = OUT / protocol / f"{case}-{n}"
    digest = hashlib.sha256(guest.read_bytes()).hexdigest()
    simulate(out, case, n, 32, binary, snapshots=True, shared_c2c=protocol == C2C)
    if hashlib.sha256(guest.read_bytes()).hexdigest() != digest:
        raise RuntimeError(f"Guest changed during {out}")
    (out / "elf.sha256").write_text(digest + "\n")
    print(protocol, case, n, "finished", flush=True)


def run_all(protocols, jobs):
    with ThreadPoolExecutor(jobs) as pool:
        tasks = [
            pool.submit(run, p, case, n)
            for case in CASES
            for n in CORES
            for p in protocols
        ]
        for t in tasks:
            t.result()


def check_system(cfg, protocol, n):
    """Check the realized configuration, including the controllers' clock domains."""
    types = [s.get("type") for s in cfg.values()]
    for kind, count in {
        "BaseO3CPU": n,
        "L0Cache_Controller": n,
        "L1Cache_Controller": n,
        "L2Cache_Controller": 1,
        "Directory_Controller": 1,
        "MemCtrl": 1,
        "DRAMInterface": 1,
        "RubySequencer": n,
        "RubyCache": 3 * n + 1,
        "SnoopFilter_Controller": 0,
        "DMA_Controller": 0,
        "DMASequencer": 0,
    }.items():
        if types.count(kind) != count:
            raise AssertionError(f"{protocol}: expected {count} {kind}")
    for section in cfg.values():
        kind = section.get("type")
        if kind == "RubyCache" and (
            cfg[section["replacement_policy"]]["type"] != "LRURP"
            or section.getint("start_index_bit") != 6
            or section.getint("tagAccessLatency") != 1
            or section.getint("dataAccessLatency") != 1
            or section.getboolean("resourceStalls")
        ):
            raise AssertionError(f"Cache parameters differ: {section.name}")
        if (
            kind
            in {
                "BaseO3CPU",
                "RubySequencer",
                "MemCtrl",
                "DRAMInterface",
                "Directory_Controller",
                "SimpleNetwork",
                "L0Cache_Controller",
                "L1Cache_Controller",
                "L2Cache_Controller",
            }
            and cfg[section["clk_domain"]].getint("clock") != 1000
        ):
            raise AssertionError(f"Unexpected clock: {section.name}")
        if (
            kind in {"L0Cache_Controller", "L1Cache_Controller", "L2Cache_Controller"}
            and section.getint("transitions_per_cycle") != 32
        ):
            raise AssertionError(f"Controller bandwidth mismatch: {section.name}")
    net = cfg["system.ruby.network"]
    if (
        net["topology"] != "Crossbar"
        or net["type"] != "SimpleNetwork"
        or net.getint("control_msg_size") != 8
        or net.getint("data_msg_size") != 64
        or len(net["ext_links"].split()) != 2 * n + 2
        or cfg["system"]["mem_ranges"] != "0:67108864"
        or cfg["system.mem_ctrls.dram"]["range"] != cfg["system"]["mem_ranges"]
    ):
        raise AssertionError("Unexpected network or memory configuration")
    for i in range(n):
        l0 = cfg[f"system.ruby.l0_cntrl{i}"]
        l1 = cfg[f"system.ruby.l1_cntrl{i}"]
        if (
            l0.getboolean("enable_prefetch")
            or not l0.getboolean("send_evictions")
            or [l0.getint(k) for k in ("request_latency", "response_latency")] != [2, 2]
            or [
                l1.getint(k)
                for k in ("l1_request_latency", "l1_response_latency", "to_l2_latency")
            ]
            != [2, 2, 1]
        ):
            raise AssertionError("L0/L1 timing or snoop configuration mismatch")
    if protocol in (EX, C2C):
        if cfg["system.ruby.home"].getboolean("shared_c2c", fallback=False) != (
            protocol == C2C
        ):
            raise AssertionError("Unexpected shared C2C setting")
        if cfg["system.ruby.home"].getint("home_latency") != 2:
            raise AssertionError("Unexpected Ex LLC latency")
    else:
        llc = cfg["system.ruby.l2_cntrl0"]
        if any(
            llc.getint(k) != 2
            for k in ("l2_request_latency", "l2_response_latency", "to_l1_latency")
        ):
            raise AssertionError("Unexpected native LLC latency")


def traffic(cfg, stats, protocol, n):
    def event(name):
        k = "system.ruby." + name
        return stats.get(k + "::total", stats.get(k, 0))

    def consumed(nodes, queue):
        total = 0
        for node in nodes:
            buffer = cfg[node][queue]
            if cfg[buffer]["type"] != "MessageBuffer":
                raise AssertionError(f"Unexpected buffer {buffer}")
            total += stats.get(f"{buffer}.m_msg_count", 0)
        return total

    private = [f"system.ruby.l1_cntrl{i}" for i in range(n)]
    probes = consumed(private, "requestFromL2")
    replies = consumed(private, "responseFromL2")

    # Count only L1 transitions which actually pop the probe. Stalls and
    # child L0 snoops can also increment the SLICC event totals.
    def popped(states, name):
        return sum(event(f"L1Cache_Controller.{s}.{name}") for s in states.split())

    inv = popped("I SS EE MM M_I IS IS_I IM SINK_WB_ACK", "Inv")
    gets = popped("EE MM M_I", "Fwd_GETS")
    getx = popped("EE MM M_I", "Fwd_GETX")
    shared = popped("S SS SM S_IL0 M_I SINK_WB_ACK", "ReadShared")
    if inv + gets + getx + shared != probes:
        raise AssertionError(
            f"Probe count mismatch: {inv}+{gets}+{getx}+{shared} vs {probes}"
        )

    if protocol in (EX, C2C):
        llc = ["system.ruby.home"]
        requests = consumed(llc, "requests")
        responses = consumed(llc, "responses")
        unblocks = consumed(llc, "unblocks")
        backend = consumed(llc, "fromBackend")
        if stats.get("system.ruby.home.L2cache.m_demand_hits", 0) != sum(
            event("L2Cache_Controller." + e)
            for e in ("V.GetS", "V.GetX", "VS.LocalHit", "Promote.Cmp")
        ):
            raise AssertionError("Victim hit and exclusive move counts disagree")
    else:
        llc = ["system.ruby.l2_cntrl0"]
        requests = consumed(llc, "L1RequestToL2Cache")
        unblocks = consumed(llc, "unblockToL2Cache")
        # Stock MESI_Two_Level-L2cache.sm multiplexes private and directory
        # responses. In this no-DMA system only Mem_Data and Mem_Ack come
        # from the latter. Both pop exactly one response per transition.
        if event("L2Cache_Controller.MEM_Inv"):
            raise AssertionError("Unexpected external invalidations")
        backend = event("L2Cache_Controller.Mem_Data") + event(
            "L2Cache_Controller.Mem_Ack"
        )
        responses = consumed(llc, "responseToL2Cache") - backend
        if responses < 0:
            raise AssertionError("Bad directory response accounting")

    # Crossbar.py creates a leaf switch at each external controller.
    # Port 0 goes to the controller, port 1 to the central switch. Map
    # by actual external node, not config.ini's zero-padded name.
    links = [cfg[s] for s in cfg["system.ruby.network"]["ext_links"].split()]
    leaves = {l["ext_node"]: cfg[l["int_node"]].getint("router_id") for l in links}

    def port(which, key):
        return sum(
            stats.get(
                f"system.ruby.network.routers{leaves[p]}.throttle{which:02}.{key}", 0
            )
            for p in private
        )

    result = {
        "messages": probes + replies + requests + responses + unblocks,
        "inv": inv,
        "inv_already_i": popped("I", "Inv"),
        "fwd_gets": gets,
        "fwd_getx": getx,
        "l1_replies": replies,
        "llc_requests": requests,
        "llc_private_responses": responses,
        "llc_unblocks": unblocks,
        "backend_replies": backend,
        # These count transactions, not multicast destinations. In Ex
        # replacing a local victim never invalidates a private copy.
        "llc_replacements_sending_inv": sum(
            event(f"L2Cache_Controller.{state}.{ev}")
            for state in ("SS", "MT")
            for ev in ("L2_Replacement", "L2_Replacement_clean")
        )
        if protocol == NATIVE
        else 0,
        "ex_shared_gets_to_memory": event("L2Cache_Controller.S.GetS")
        if protocol in (EX, C2C)
        else 0,
    }
    if protocol == C2C:
        if result["ex_shared_gets_to_memory"]:
            raise AssertionError("Shared reader was sent to memory")
        result.update(
            c2c_hits=shared,
            c2c_tbe_hits=popped("M_I SINK_WB_ACK", "ReadShared"),
            c2c_upgrade_hits=popped("SM", "ReadShared"),
            c2c_issued=event("L2Cache_Controller.S.ForwardShared"),
            c2c_installed=event("L2Cache_Controller.SharedFwd.Installed"),
        )
    for index, label in enumerate(("in", "out")):
        count = port(index, "total_msg_count")
        size = port(index, "total_msg_bytes")
        payload = port(index, "total_data_msg_bytes")
        if count <= 0 or size != count * 8 + payload or payload % 64:
            raise AssertionError("Invalid packet size accounting")
        result[f"l1_{label}_bytes"] = size
        result[f"l1_{label}_packets"] = count
        result[f"l1_{label}_data_packets"] = payload // 64
    result["l1_put_data"] = port(1, "msg_count.Writeback_Data::0")
    result["l1_put_control"] = port(1, "msg_count.Writeback_Control::0")
    return result


def coherence(protocol, n, *, analyze_only=False, trace=False):
    """Additional contention test. Keep its counters out of benchmark results."""
    out = OUT / f"trace-native-{n}" if trace else OUT / protocol / f"coherence-{n}"
    flags = "SyscallBase,ProtocolTrace" if trace else "SyscallBase"
    calls = out / ("cpu.trace" if trace else "threads.trace")
    log = out / "run.log"
    if not analyze_only:
        out.mkdir(exist_ok=True, parents=True)
        with log.open("w") as f:
            subprocess.run(
                [
                    GEM5 / f"build/RISCV_{compiled(protocol)}/gem5.debug",
                    "-d",
                    out,
                    f"--debug-flags={flags}",
                    f"--debug-file={calls.name}",
                    ENTRY,
                    "--binary",
                    ROOT / ".build/coherence-rv64",
                    "-n",
                    str(n),
                    "--rounds",
                    "64",
                    "--cpu-type",
                    "RiscvO3CPU",
                    "--mem-type",
                    "DDR3_1600_8x8",
                    *(["--shared-c2c"] if protocol == C2C else []),
                ],
                stdout=f,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=600,
            )
    text = log.read_text()
    total = 64 * n
    expected = (
        f"PTHREAD PASS threads={n} rounds=64 tickets={total} "
        f"cas={total} transfers={total} errors=0"
    )
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(out / "config.ini")
    check_system(cfg, protocol, n)
    if (
        expected not in text
        or f"{compiled(protocol)} local, {n} RiscvO3CPU cores, DDR3_1600_8x8"
        not in text
        or "exiting with last active thread context (code 0)" not in text
        or calls.read_text().count("Calling clone(") != n - 1
    ):
        raise AssertionError(f"Failed atomic/ownership test, see {log}")
    if not trace:
        print(protocol, expected, flush=True)
        return
    # An early failed SC must be completed as failed on the same core,
    # line and tick. Other SCs may fail later, after requesting ownership.
    early, failed = Counter(), Counter()
    with calls.open() as f:
        for line in f:
            fields = line.split()
            if len(fields) < 8:
                continue
            tick, core, machine, event = fields[:4]
            key = tick, core, fields[7].rstrip("]")
            if (machine, event) == ("L0Cache", "Failed_SC"):
                early[key] += 1
            elif (machine, event) == ("Seq", "SC_Failed"):
                failed[key] += 1
    base = counters((OUT / protocol / f"coherence-{n}/stats.txt").read_text())
    replay = counters((out / "stats.txt").read_text())
    if (
        base["finalTick"] != replay["finalTick"]
        or sum(early.values())
        != base.get("system.ruby.L0Cache_Controller.Failed_SC::total", 0)
        or any(count != 1 or failed[k] != 1 for k, count in early.items())
    ):
        raise AssertionError(f"SC failure replay mismatch: {calls}")
    print(f"{protocol} replay matched {len(early)} early SC failures")


def common_config(cfg):
    # Include CPU subobjects (e.g. branch predictor, ISA, TLB), DDR device
    # timings, scheduling policy, crossbar link latency and bandwidth.
    selected = {}
    for section in cfg.sections():
        if section.startswith(
            ("system.cpu", "system.mem_ctrls", "system.ruby.network.")
        ):
            params = dict(cfg[section])
            if section == "system.mem_ctrls":
                del params["port"]
            if params.get("type") == "SimpleExtLink":
                del params["ext_node"]
            selected[section] = params
    net = dict(cfg["system.ruby.network"])
    # Children/port references point to protocol-specific buffer names.
    selected["network"] = {
        k: net[k]
        for k in (
            "topology",
            "buffer_size",
            "number_of_virtual_networks",
            "endpoint_bandwidth",
            "control_msg_size",
            "data_msg_size",
        )
    }
    return selected


def measure(protocol, case, n):
    out = OUT / protocol / f"{case}-{n}"
    cfg, stats, checksum, insts, _, _ = validate(
        out, case, n, 32, compiled(protocol), True
    )
    check_system(cfg, protocol, n)
    ticks = stats["simTicks"]
    if stats["simFreq"] != 10**12 or cfg["system"]["mem_mode"] != "timing":
        raise AssertionError("Expected timing simulation with picosecond ticks")
    # Scan the entire run, including guest setup and verification, for the
    # stock L0's no-entry SC failure path.
    full = counters(
        (out / "stats.txt").read_text().split("Begin Simulation Statistics")[-1]
    )

    def sc_count(values):
        k = "system.ruby.L0Cache_Controller.I.Failed_SC"
        return values.get(k + "::total", values.get(k, 0))

    row = {
        "protocol": protocol,
        "workload": case,
        "size": CASES[case][0],
        "rounds": CASES[case][1],
        "cores": n,
        "llc_kib": 32,
        "checksum": checksum,
        "elf_sha256": (out / "elf.sha256").read_text().strip(),
        "ticks": ticks,
        "us": ticks / 1e6,
        "instructions": sum(insts),
        "mean_ipc": round(sum(insts) * 1000 / (n * ticks), 5),
        **traffic(cfg, stats, protocol, n),
        "dram_read_bytes": stats["system.mem_ctrls.dram.dramBytesRead"],
        "dram_write_bytes": stats["system.mem_ctrls.dram.dramBytesWritten"],
        "roi_l0_i_failed_sc": sc_count(stats),
        "full_run_l0_i_failed_sc": sc_count(full),
    }
    row["dram_bytes"] = row["dram_read_bytes"] + row["dram_write_bytes"]
    if protocol == C2C:
        # Markers need not drain Ruby. Check completion using the exit dump,
        # keeping each ROI counter at its own observation point.
        issued = full.get("system.ruby.L2Cache_Controller.S.ForwardShared", 0)
        supplied = full.get("system.ruby.L1Cache_Controller.ReadShared::total", 0)
        installed = full.get("system.ruby.L2Cache_Controller.SharedFwd.Installed", 0)
        if (
            not issued == supplied == installed
            or full.get("system.ruby.L2Cache_Controller.S.GetS", 0)
            or (n == 1 and issued)
        ):
            raise AssertionError(
                f"Unexpected forwarding at exit in {out}: {issued}/{supplied}/{installed}"
            )
        row["c2c_full_run_installed"] = installed
    return row, common_config(cfg)


def ex_settings(variant, case, n):
    # The SE guest filesystem is rooted at each simulation's output directory.
    out = OUT / variant / f"{case}-{n}"
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string((out / "config.ini").read_text().replace(str(out), "<outdir>"))
    cfg.remove_option("system.ruby.home", "shared_c2c")
    return cfg


def report(with_c2c=False):
    protocols = (*PROTOCOLS, C2C) if with_c2c else PROTOCOLS
    rows = []
    for case in CASES:
        refs = {}
        for n in CORES:
            results = [measure(p, case, n) for p in protocols]
            baseline = results[0][1]
            for r, cfg in results:
                if cfg != baseline:
                    diff = [
                        k
                        for k in baseline.keys() | cfg.keys()
                        if baseline.get(k) != cfg.get(k)
                    ]
                    raise AssertionError(f"Different CPU/DDR/network settings: {diff}")
                ref = refs.setdefault(r["protocol"], r["ticks"])
                r["speedup"] = round(ref / r["ticks"], 4)
                if with_c2c:
                    for key in results[-1][0]:
                        if key.startswith("c2c_"):
                            r.setdefault(key, 0)
                rows.append(r)
            if with_c2c:
                if ex_settings(EX, case, n) != ex_settings(C2C, case, n):
                    raise AssertionError(
                        f"Additional changes to Ex settings: {case}-{n}"
                    )
                ex, c2c = results[1][0], results[2][0]
                if n == 1 and any(ex[k] != c2c[k] for k in ex if k != "protocol"):
                    raise AssertionError(f"Unexpected single-core change: {case}")
                # A multicore ROI may never request a third copy. For example,
                # radix-2 first uses this path after workend, during teardown.
                if ex["ex_shared_gets_to_memory"] and not c2c["c2c_full_run_installed"]:
                    raise AssertionError(f"No shared forwards for {case}, {n} cores")
            times = " -> ".join(f"{r['us']:.3f}" for r, _ in results)
            counts = " -> ".join(str(r["messages"]) for r, _ in results)
            print(f"{case:14} {n} cores {times} us, {counts} messages")
        if (
            len(
                {
                    (r["checksum"], r["elf_sha256"])
                    for r in rows
                    if r["workload"] == case
                }
            )
            != 1
        ):
            raise AssertionError(f"Nonidentical guests or wrong results for {case}")
    OUT.mkdir(exist_ok=True, parents=True)
    stem = "summary-c2c" if with_c2c else "summary"
    with (OUT / f"{stem}.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    template = (
        Path(__file__)
        .with_name("compare_c2c.html" if with_c2c else "compare.html")
        .read_text()
    )
    (OUT / f"{stem}.html").write_text(template.replace("__ROWS__", json.dumps(rows)))
    print(f"Validated {len(rows)} benchmark runs. Reports in {OUT}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument(
        "--with-c2c",
        action="store_true",
        help="Include a third arm with shared C2C enabled",
    )
    parser.add_argument(
        "--reuse-baselines",
        action="store_true",
        help="Run only C2C and validate against prior raw baseline runs",
    )
    args = parser.parse_args()
    if args.reuse_baselines and not args.with_c2c:
        parser.error("--reuse-baselines requires --with-c2c")
    protocols = (*PROTOCOLS, C2C) if args.with_c2c else PROTOCOLS
    selected = (C2C,) if args.reuse_baselines else protocols
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    if not args.analyze_only:
        for p in selected:
            if not (GEM5 / f"build/RISCV_{compiled(p)}/gem5.debug").is_file():
                parser.error("Run ./tools/build riscv and ./tools/build native first")
        for case in ("coherence", *CASES):
            subprocess.run([ROOT / "tools/build-workload", case], check=True)
        run_all(selected, args.jobs)
    report(args.with_c2c)
    for p in protocols:
        for n in CORES[1:]:
            coherence(p, n, analyze_only=args.analyze_only or p not in selected)
    coherence(
        NATIVE, 8, analyze_only=args.analyze_only or NATIVE not in selected, trace=True
    )
    if args.with_c2c:
        from c2c_regression import directed

        directed(args.analyze_only)


if __name__ == "__main__":
    main()
