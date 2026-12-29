"""Check generated timing, address routing and all cache and policy parameters."""

import configparser
import hashlib
import re
from collections import Counter

from benchmarks import counters, roi_stats
from numa_lru_cxl import BASE, SIZE
from numa_unified import Case
from profile_queue import fold_media


def machine(job):
    f = job.folder
    dev_path = "system.device"
    cfg = configparser.ConfigParser(interpolation=None)
    assert cfg.read(f / "config.ini")
    assert (f / "elf.sha256").read_text().strip() == hashlib.sha256(
        job.binary.read_bytes()
    ).hexdigest()
    sys = cfg["system"]
    assert sys["mem_mode"] == "timing" and sys.getboolean("exit_on_work_items")
    assert sys.getint("cache_line_size") == 64
    ranges = [f"{i * SIZE}:{(i + 1) * SIZE}" for i in range(3)]
    p = getattr(job, "profile", None)
    dual = getattr(p, "dual", False)
    capacity = getattr(p, "capacity_bytes", SIZE)
    ranges[2] = f"{BASE}:{BASE + capacity}"
    assert sys["mem_ranges"].split() == ranges
    dev = cfg[dev_path]
    assert dev["type"] == "MESIExDevice" and dev.getint("depth") == getattr(
        p, "dma_depth", 8
    )
    assert dev.getint("timeout") == getattr(p, "dma_timeout_ns", 10000)
    assert dev.getint("bench_trace_limit") == 0
    assert dev["bench_mode"] == ("idle" if job.mode == "clean" else "stream")
    assert dev.getint("bench_gap") == (1 if job.mode == "clean" else job.gap)
    assert (dev.getint("bench_offset"), dev.getint("bench_lines")) == job.span
    assert dev.getint("cxl_base") == BASE and dev.getint("cxl_size") == capacity
    assert dev["port"] == "system.ruby.dma_cntrl0.dma_sequencer.in_ports[0]"
    assert cfg["system.ruby.dma_cntrl0.dma_sequencer"].getint(
        "max_outstanding_requests"
    ) == getattr(p, "dma_credits", 64)
    proc = cfg[dev["process"]]
    assert proc["cmd"].rsplit(" ", 3) == [str(job.binary), "8", *map(str, job.spec)]
    assert proc["executable"] == str(job.binary)
    driver = cfg[proc["drivers"]]
    assert driver["placement"] == "server-" + job.pool and driver["filename"] == "cxl0"
    assert driver.getint("vaddr") == 0x40000000 and driver.getint("length") == 4 << 20
    assert driver.getint("cxl_base") == BASE and driver.getint("cxl_size") == capacity
    assert driver.getint("cxl_offset", 0) == getattr(p, "cxl_offset", 0)
    assert ("system.cxl_ctrl" in cfg) == bool(p)
    if p:
        ctrl = cfg["system.cxl_ctrl"]
        assert ctrl["type"] == "CXLController" and ctrl["policy"] == p.policy
        assert ctrl["upstream"] == "system.ruby.backend2.memory_out_port"
        assert ctrl["downstream"] == "system.mem_ctrls2.port"
        assert cfg[ctrl["clk_domain"]].getint("clock") == 1000
        for k in (
            "read_queue_depth",
            "write_queue_depth",
            "max_outstanding",
            "batch_size",
        ):
            assert ctrl.getint(k) == getattr(p, k)
        for d in ("read", "write"):
            assert ctrl.getint(d + "_service") == getattr(p, d + "_service_ticks")
            assert ctrl.getint(d + "_delay") == getattr(p, d + "_delay_ns")
        assert ctrl.getint("turnaround") == 1000 * p.turnaround_ns
        backend = cfg["system.ruby.backend2"]
        assert backend.getint("cxl_end") == BASE + capacity
        for q in ("requestToMemory", "fromClient"):
            assert cfg[backend[q]].getint("buffer_size") == p.ingress_depth
    kinds = Counter(s.get("type") for s in cfg.values())
    for name, count in (
        ("BaseO3CPU", 8),
        ("RubySequencer", 8),
        ("L0Cache_Controller", 8),
        ("L1Cache_Controller", 8),
        ("L2Cache_Controller", 2),
        ("RubyCache", 26),
        ("DRAMInterface", 3 + int(dual)),
        ("DMA_Controller", 1),
        ("SnoopFilter_Controller", 1),
        ("Directory_Controller", 3),
    ):
        assert kinds[name] == count, (job, name, kinds[name])
    front, cross, flight, service = job.tuning
    case = Case(job.case, job.policy, job.xor)
    for i in range(8):
        cpu = cfg[f"system.cpu{i}"]
        assert cpu["type"] == "BaseO3CPU" and cfg[cpu["isa"]]["type"] == "RiscvISA"
        assert cpu.getint("socket_id") == i // 4 and cpu["workload"] == dev["process"]
        assert cpu.getint("numThreads") == 1 and cpu.getboolean("LSQCheckLoads")
        l0, l1 = (cfg[f"system.ruby.l{lev}_cntrl{i}"] for lev in (0, 1))
        assert all(
            cpu[k].startswith(l0["sequencer"] + ".in_ports")
            for k in ("icache_port", "dcache_port")
        )
        assert l0.getboolean("send_evictions") and not l0.getboolean("enable_prefetch")
        assert l1.getboolean("read_downgrade") and l1.getboolean("owned")
        assert (
            l1.getint("cxl_start") == 0
            and l1.getboolean("owner_migration") == case.migration
        )
        assert (
            l1.getboolean("lru_owner_migration") == bool(case.lookup)
            and l1.getint("lru_latency") == case.lookup
        )
        assert l1.getint("l1_request_latency") == l1.getint("l1_response_latency") == 4
        for path, cap in (
            (l0["Icache"], 32),
            (l0["Dcache"], 32),
            (l1["cache"], 64 if job.compact else 512),
        ):
            cache = cfg[path]
            assert cache.getint("size") == cap * 1024 and cache.getint("assoc") == 8
            assert cache.getboolean("xor_index") == bool(
                job.xor and path == l1["cache"]
            )
    for i, region in enumerate(ranges):
        backend = cfg[f"system.ruby.backend{i}"]
        assert backend["addr_ranges"] == region and backend["memory_out_port"] == (
            "system.cxl_ctrl.upstream" if p and i == 2 else f"system.mem_ctrls{i}.port"
        )
        mc = cfg[f"system.mem_ctrls{i}"]
        if i == 2 and dual:
            for channel, key in enumerate(("system.mem_ctrls2", "system.cxl_channel1")):
                mem = cfg[key]
                dram = cfg[mem["dram"]]
                assert (
                    mem.getint("static_frontend_latency")
                    == mem.getint("static_backend_latency")
                    == 5000
                )
                assert ctrl[("downstream", "channel1")[channel]] == key + ".port"
                assert dram["range"] == f"{region}:{channel}:64"
                assert dram.getint("tCK") == 625 and dram.getint("tBURST") == 2500
                assert (
                    dram.getint("device_bus_width") * dram.getint("devices_per_rank")
                    == 64
                )
                assert (
                    dram.getint("burst_length") == 8
                    and dram.getint("banks_per_rank") == 16
                )
            continue
        assert (
            mc.getint("static_frontend_latency") == 1000 * front
            and mc.getint("static_backend_latency") == 10000
        )
        dram = cfg[mc["dram"]]
        assert (
            dram["range"] == region
            and dram.getint("tCK") == 454
            and dram.getint("tBURST") == 3632
        )
        assert dram.getint("device_bus_width") * dram.getint("devices_per_rank") == 32
        assert dram.getint("burst_length") == 16 and dram.getint("banks_per_rank") == 32
    for i, region in enumerate((ranges[0], f"{SIZE}:{BASE + capacity}")):
        bank = cfg[f"system.ruby.home{i}"]
        assert bank["addr_ranges"] == cfg[bank["directory"]]["addr_ranges"] == region
        assert all(bank.getboolean(k) for k in ("owned", "shared_c2c", "local_c2c"))
        assert bank.getboolean("owner_migration") == case.migration
        assert bank.getboolean("selective_owner_migration") == bool(case.decision)
        assert bank.getboolean("lru_owner_migration") == bool(case.lookup)
        assert bank.getint("owner_decision_latency") == case.decision
        assert bank.getint("home_latency") == 6 and bank.getboolean("use_cxl") == bool(
            i
        )
        assert bank.getint("backend_latency") == (flight if i else 1)
        llc = cfg[bank["L2cache"]]
        assert llc.getint("size") == ((256 if job.compact else 16384) * 1024)
        assert llc.getint("assoc") == 16 and not llc.getboolean("xor_index")
    sf = cfg["system.ruby.sf"]
    assert (
        sf.getint("cxl_latency") == flight
        and sf.getboolean("bi_read_forward") == job.forward
    )
    assert cfg[sf["directory"]]["addr_ranges"] == ranges[2]
    assert sf["fromHost"] == bank["toBackend"] and sf["toHost"] == bank["fromBackend"]
    assert sf["toBackend"] == cfg["system.ruby.backend2"]["fromClient"]
    assert cfg["system.ruby.backend1"]["fromLocal"] == bank["toLocal"]
    assert bank.getint("cxl_base") == BASE and bank.getint("cxl_end") == BASE + capacity
    for k in ("fromHost", "toHost"):
        q = cfg[sf[k]]
        assert (
            q.getint("cxl_data_service") == 1000 * service
            and q.getint("cxl_control_service") == 1000
        )
        assert (
            q.getboolean("ordered")
            and q["randomization"] == "disabled"
            and q.getint("max_dequeue_rate") == 1
        )
    net = cfg["system.ruby.network"]
    links = [cfg[k] for k in net["int_links"].split()]
    hubs = net["routers"].split()[:2]
    ext = [cfg[k] for k in net["ext_links"].split()]
    assert net["topology"] == "DualSocket" and (len(ext), len(links)) == (23, 48)
    for i in range(2):
        link = links[-2 + i]
        assert link.getint("latency") == cross and (
            link["src_node"],
            link["dst_node"],
        ) == (hubs[i], hubs[1 - i])
    for i, node in enumerate(ext):
        assert links[2 * i]["src_node"] == node["int_node"]
        assert links[2 * i]["dst_node"] == hubs[int(i >= 10)]
    assert all(link.getint("bandwidth_factor") == 32 for link in links + ext)
    for section in cfg.values():
        if section.get("type") == "RubyCache":
            assert (
                section.getint("start_index_bit") == 6
                and cfg[section["replacement_policy"]]["type"] == "LRURP"
            )
        if section.get("type") in (
            "RubySequencer",
            "DRAMInterface",
            "MemCtrl",
            "BaseO3CPU",
            "MESIExDevice",
            "SimpleNetwork",
        ) or section.get("type", "").endswith("_Controller"):
            assert cfg[section["clk_domain"]].getint("clock") == 1000


def stats_for(job):
    machine(job)
    log = (job.folder / "run.log").read_text()
    assert "exiting with last active thread context (code 0)" in log
    [(start, end, duration)] = re.findall(
        r"^ROI start=(\d+) end=(\d+) ticks=(\d+)$", log, re.MULTILINE
    )
    start, end = map(int, (start, end))
    assert start < end and end - start == int(duration) and not (end - start) % 1000
    finish = int(re.search(r"Exit at tick (\d+)", log)[1])
    settle = getattr(getattr(job, "profile", None), "settle_ticks", 10_000_000)
    assert end < finish and f"MIXED settled at tick {finish + settle}" in log
    path = job.folder / "stats.txt"
    stats = roi_stats(path, start, end, True)
    final = counters(path.read_text().split("End Simulation Statistics")[-2])
    assert (
        stats["simTicks"] == end - start
        and stats["simFreq"] == 10**12
        and final["finalTick"] == finish + settle
    )
    assert all(stats[f"system.cpu{i}.commitStats0.numInsts"] > 0 for i in range(8))
    return start, end, fold_media(stats), fold_media(final)
