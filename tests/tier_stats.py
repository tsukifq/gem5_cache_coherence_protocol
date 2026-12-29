"""Marker-bounded O3 performance and traffic for the three data placements."""

import csv
import re
from collections import Counter
from pathlib import Path

from benchmarks import CASES, counters, roi_stats
from compare import C2C, traffic
from regression import ROOT, check_topology

RANGES = ["0:67108864", "67108864:134217728"]


def _configuration(cfg, n):
    """Check the realized topology and both memory ports, not the command line."""
    kinds = Counter(s.get("type") for s in cfg.values())
    for kind, expected in {
        "BaseO3CPU": n,
        "RubySequencer": n,
        "L0Cache_Controller": n,
        "L1Cache_Controller": n,
        "L2Cache_Controller": 1,
        "Directory_Controller": 1,
        "SnoopFilter_Controller": 1,
        "DMA_Controller": 1,
        "DMASequencer": 1,
        "DRAMInterface": 2,
        "MemCtrl": 2,
    }.items():
        if kinds[kind] != expected:
            raise AssertionError(f"Expected {expected} {kind}, got {kinds[kind]}")
    home = cfg["system.ruby.home"]
    sf = cfg["system.ruby.sf"]
    net = cfg["system.ruby.network"]
    dev = cfg["system.device"]
    if (
        cfg["system"]["mem_mode"] != "timing"
        or cfg["system"].getint("cache_line_size") != 64
        or cfg["system"]["mem_ranges"].split() != RANGES
        or cfg[home["directory"]]["addr_ranges"].split() != RANGES
        or cfg["system.ruby.backend"]["addr_ranges"].split() != RANGES
        or cfg[sf["directory"]]["addr_ranges"] != RANGES[1]
        or not home.getboolean("shared_c2c")
        or home.getint("home_latency") != 2
        or home.getint("backend_latency") != 20
        or sf.getint("cxl_latency") != 20
        or any(
            cfg[home[k]].getint("max_dequeue_rate") != 1
            for k in ("toBackend", "fromBackend")
        )
        or net["topology"] != "Crossbar"
        or net["type"] != "SimpleNetwork"
        or len(net["ext_links"].split()) != 2 * n + 4
        or dev.getint("depth") != 16
        or dev["port"] != "system.ruby.dma_cntrl0.dma_sequencer.in_ports[0]"
        or cfg["system.ruby.dma_cntrl0.dma_sequencer"].getint(
            "max_outstanding_requests"
        )
        != 64
    ):
        raise AssertionError("Unexpected topology, C2C, CXL link or DMA settings")
    for port, region in enumerate(RANGES):
        mem = cfg[f"system.mem_ctrls{port}"]
        dram = cfg[mem["dram"]]
        if (
            mem["port"] != f"system.ruby.crossbars.mem_side_ports[{port}]"
            or dram["range"] != region
            or dram.getint("tCK") != 1250
            or dram.getint("device_bus_width") != 8
            or dram.getint("devices_per_rank") != 8
        ):
            raise AssertionError(f"Wrong DDR3 controller on port {port}")

    caches = [(home["L2cache"], 32768, 8)]
    for i in range(n):
        cpu = cfg[f"system.cpu{i}" if n > 1 else "system.cpu"]
        l0 = cfg[f"system.ruby.l0_cntrl{i}"]
        l1 = cfg[f"system.ruby.l1_cntrl{i}"]
        seq = l0["sequencer"]
        if (
            cfg[cpu["isa"]]["type"] != "RiscvISA"
            or cpu["workload"] != dev["process"]
            or cpu.getint("numThreads") != 1
            or not cpu.getboolean("LSQCheckLoads")
            or not l0.getboolean("send_evictions")
            or l0.getboolean("enable_prefetch")
            or cfg[seq]["dcache"] != l0["Dcache"]
            or any(
                not cpu[p].startswith(seq + ".in_ports")
                for p in ("dcache_port", "icache_port")
            )
        ):
            raise AssertionError(f"Wrong CPU, process or sequencer on core {i}")
        caches.extend(
            [(l0["Icache"], 4096, 2), (l0["Dcache"], 4096, 2), (l1["cache"], 8192, 4)]
        )
    for section, capacity, ways in caches:
        cache = cfg[section]
        if (
            cache.getint("size") != capacity
            or cache.getint("assoc") != ways
            or cfg[cache["replacement_policy"]]["type"] != "LRURP"
        ):
            raise AssertionError(f"Wrong cache parameters for {section}")
    for obj in cfg.values():
        if (
            obj.get("type")
            in {
                "BaseO3CPU",
                "RubySequencer",
                "MemCtrl",
                "DRAMInterface",
                "DMASequencer",
                "L0Cache_Controller",
                "L1Cache_Controller",
                "L2Cache_Controller",
                "Directory_Controller",
                "SnoopFilter_Controller",
                "DMA_Controller",
                "SimpleNetwork",
                "MESIExDevice",
            }
            and cfg[obj["clk_domain"]].getint("clock") != 1000
        ):
            raise AssertionError(f"Wrong clock for {obj.name}")


def _event(stats, key):
    k = "system.ruby." + key
    return stats.get(k + "::total", stats.get(k, 0))


def _traffic(cfg, stats, n):
    """Count dequeues, including the BI request and reply on opposite link directions.

    Controller requests are counted at Directory. MemCtrl accepts can cross
    a marker, and DRAM bursts can be deferred, merged or served from the
    write queue. Keep the three observation points separate.
    """
    private = traffic(cfg, stats, C2C, n)
    home = cfg["system.ruby.home"]
    data = _event(stats, "SnoopFilter_Controller.BIRspData")
    row = {
        k: private[k]
        for k in (
            "messages",
            "inv",
            "fwd_gets",
            "fwd_getx",
            "l1_in_bytes",
            "l1_out_bytes",
        )
    }
    row.update(
        c2c=private["c2c_hits"],
        host_to_sf=stats.get(home["toBackend"] + ".m_msg_count", 0),
        sf_to_host=private["backend_replies"],
        bi=data + _event(stats, "SnoopFilter_Controller.BIRspI"),
        bi_data=data,
        bi_retry=_event(stats, "SnoopFilter_Controller.Retry"),
        dma=_event(stats, "Directory_Controller.DeviceAccess"),
        local_requests=_event(stats, "Directory_Controller.LocalRequest"),
        cxl_requests=_event(stats, "Directory_Controller.MemoryRequest"),
    )
    for port, region in enumerate(("local", "cxl")):
        for key, stat in {
            "reads": "readReqs",
            "writes": "writeReqs",
            "read_bytes": "bytesReadSys",
            "write_bytes": "bytesWrittenSys",
            "dram_read_bytes": "dram.dramBytesRead",
            "dram_write_bytes": "dram.dramBytesWritten",
            "dram_read_ticks": "dram.totMemAccLat",
            "dram_read_bursts": "dram.readBursts",
        }.items():
            row[f"{region}_{key}"] = stats.get(f"system.mem_ctrls{port}.{stat}", 0)
    if any(v < 0 for v in row.values()):
        raise AssertionError("Negative ROI counter delta")
    return row


def _drained(cfg, full, n):
    """Compare end-to-end counts only after post-exit settling."""
    row = _traffic(cfg, full, n)

    def event(key):
        return _event(full, key)

    if (
        row["host_to_sf"] != row["sf_to_host"]
        or row["bi"] + row["bi_retry"] != event("L2Cache_Controller.BI")
        or row["dma"]
        != event("DMA_Controller.ReadRequest") + event("DMA_Controller.WriteRequest")
        or event("DMA_Controller.ReadRequest") != event("DMA_Controller.Data")
        or event("DMA_Controller.WriteRequest") != event("DMA_Controller.Ack")
        or row["c2c"] != event("L2Cache_Controller.S.ForwardShared")
        or row["c2c"]
        != event("L2Cache_Controller.SharedFwd.Installed")
        + event("L2Cache_Controller.SharedFwdBI.Installed")
        or event("SnoopFilter_Controller.MemRdShared")
    ):
        raise AssertionError("Unbalanced CXL, BI, DMA or C2C traffic after settling")
    for region, reply in (("local", "LocalResponse"), ("cxl", "MemoryResponse")):
        if not (
            row[f"{region}_requests"]
            == event("Directory_Controller." + reply)
            == row[f"{region}_reads"] + row[f"{region}_writes"]
        ):
            raise AssertionError(f"Undrained {region} memory operations")
    return row


def analyze_roi(folder: Path, case: str, n: int) -> dict:
    """Return workbegin-to-workend deltas. IPC is averaged per core.

    Verify results against the original MESI_Ex_C2C run with the same
    workload, input size, number of repetitions and thread count.
    """
    cfg = check_topology(folder, "mixed")
    _configuration(cfg, n)
    size, repeats = CASES[case]
    log = (folder / "run.log").read_text()
    clean = "PLACEMENT ONLY" in log.splitlines()
    prefix = "clean" if clean else "tier"
    cmd = cfg[cfg["system.device"]["process"]]["cmd"].rsplit(" ", 3)
    if Path(cmd[0]).name != f"{prefix}-{case}-rv64" or list(map(int, cmd[1:])) != [
        n,
        size,
        repeats,
    ]:
        raise AssertionError(f"Wrong workload or inputs in {folder}")
    with (ROOT / "results/o3-c2c.csv").open() as f:
        [golden] = [
            int(r["checksum"])
            for r in csv.DictReader(f)
            if r["protocol"] == C2C
            and r["workload"] == case
            and (int(r["size"]), int(r["rounds"]), int(r["cores"]))
            == (size, repeats, n)
        ]
    [roi] = re.findall(r"^ROI start=(\d+) end=(\d+) ticks=(\d+)$", log, re.MULTILINE)
    if clean:
        if "SIDEBAND" in log:
            raise AssertionError(f"Sideband guest in placement-only run {folder}")
        mode = "idle"
    else:
        [mode] = re.findall(
            r"^SIDEBAND mode=(idle|dma|bi) errors=0$", log, re.MULTILINE
        )
    if (
        re.findall(r"^RESULT .*", log, re.MULTILINE)
        != [f"RESULT {case} checksum={golden} errors=0"]
        or mode != cfg["system.device"]["bench_mode"]
        or f"MESI_Ex mixed, {n} RiscvO3CPU cores, DDR3_1600_8x8" not in log
        or "exiting with last active thread context (code 0)" not in log
        or "MIXED settled at tick " not in log
    ):
        raise AssertionError(
            f"Invalid result, incomplete exit or missing settling in {folder}"
        )
    with (folder / "threads.trace").open() as trace:
        if sum("Calling clone(" in s for s in trace) != n - 1:
            raise AssertionError(f"Wrong thread count in {folder}")
    start, end, ticks = map(int, roi)
    path = folder / "stats.txt"
    stats = roi_stats(path, start, end, True)
    if (
        stats["simFreq"] != 10**12
        or ticks <= 0
        or ticks % 1000
        or end - start != ticks
        or ticks != stats["simTicks"]
    ):
        raise AssertionError(f"Invalid work markers in {folder}")
    cycles = ticks // 1000
    insts = 0
    for i in range(n):
        cpu = f"system.cpu{i}" if n > 1 else "system.cpu"
        committed = stats[f"{cpu}.commitStats0.numInsts"]
        if not committed or not stats.get(f"{cpu}.iew.dispatchedInsts"):
            raise AssertionError(f"Inactive CPU {i} in {folder}")
        insts += committed
    full = counters(path.read_text().split("Begin Simulation Statistics")[-1])
    if (
        full["finalTick"] <= end
        or f"MIXED settled at tick {full['finalTick']}" not in log
    ):
        raise AssertionError(f"Missing final snapshot after settling in {folder}")
    total = _drained(cfg, full, n)
    row = _traffic(cfg, stats, n)
    driver = cfg[cfg[cfg["system.device"]["process"]]["drivers"]]
    if (
        clean
        and driver["placement"] == "local"
        and any(total[key] for key in ("cxl_requests", "host_to_sf", "sf_to_host"))
    ):
        raise AssertionError(f"CXL traffic in local-only guest {folder}")
    if (
        row["dma"] != (0 if mode == "idle" else 256)
        or row["dma"] != _event(stats, "DMA_Controller.Ack")
        or row["dma"] != _event(stats, "DMA_Controller.WriteRequest")
        or any(row[key] != total[key] for key in ("dma", "bi", "bi_retry"))
        or bool(row["bi"]) != (mode == "bi")
    ):
        raise AssertionError(f"Incorrect or out-of-ROI side traffic in {folder}")
    return dict(
        cycles=cycles,
        insts=insts,
        ipc=round(insts / (cycles * n), 6),
        checksum=golden,
        **row,
    )
