"""Replay same-line CPU/BI/DMA traffic on the full-size server cache hierarchy."""

import configparser
import gzip
import hashlib
import re
import subprocess
import sys
from collections import Counter, defaultdict, deque
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numa_unified as u
from numa_lru_cxl import BASE, CLOCK, MAILBOX, SIZE
from numa_unified_replay import Wire, data
from profile_media import check_media
from profile_queue import audit, fold_media
from server_traffic import TO_HOST, WITH_DATA

CONFIG = u.ROOT / "configs/example/mesi_ex_server.py"
GUEST = u.ROOT / ".build/numa_unified-rv64"
ROUNDS = 16


def _profile(path):
    if str(CONFIG.parent) not in sys.path:
        sys.path.insert(0, str(CONFIG.parent))
    from cxl_profile import load_profile

    return load_profile(path)


def _machine(folder, p, stats, raw):
    cfg = configparser.ConfigParser(interpolation=None)
    assert cfg.read(folder / "config.ini")
    machine = cfg["system"]
    assert machine["mem_mode"] == "timing" and not machine.getboolean(
        "exit_on_work_items"
    )
    assert machine.getint("cache_line_size") == 64
    assert cfg["system.ruby.clk_domain"].getint("clock") == CLOCK
    assert cfg["system.clk_domain"].getint("clock") == CLOCK
    dev = cfg["system.device"]
    assert dev["bench_mode"] == "none" and dev.getint("depth") == p.dma_depth
    assert dev.getint("timeout") == p.dma_timeout_ns
    assert dev.getint("cxl_base") == BASE and dev.getint("cxl_size") == p.capacity_bytes
    assert dev.getint("vaddr") == MAILBOX
    assert (
        cfg["system.ruby.dma_cntrl0.dma_sequencer"].getint("max_outstanding_requests")
        == p.dma_credits
    )
    proc = cfg[dev["process"]]
    assert proc["cmd"] == f"{GUEST} 8 {ROUNDS} {MAILBOX} 0"
    # The mailbox mapping always starts at the CXL base. Only the server
    # benchmark driver relocates its 4 MiB arena with window_offset_mib.
    driver = cfg[proc["drivers"].split()[1]]
    assert driver["placement"] == "dual-cxl" and driver.getint("cxl_offset") == 0
    assert driver.getint("cxl_size") == p.capacity_bytes
    for i in range(8):
        cpu = cfg[f"system.cpu{i}"]
        assert cpu["type"] == "BaseO3CPU" and cfg[cpu["isa"]]["type"] == "RiscvISA"
        assert cpu.getint("socket_id") == i // 4 and cpu["workload"] == dev["process"]
        assert stats[f"system.cpu{i}.commitStats0.numInsts"] > 0
        l0, l1 = (cfg[f"system.ruby.l{n}_cntrl{i}"] for n in range(2))
        assert l0.getboolean("send_evictions") and l1.getboolean("owned")
        assert not l1.getboolean("owner_migration") and not cfg[l1["cache"]].getboolean(
            "xor_index"
        )
        assert (
            cfg[l0["Icache"]].getint("size")
            == cfg[l0["Dcache"]].getint("size")
            == 32768
        )
        assert cfg[l1["cache"]].getint("size") == 512 * 1024
    for i in range(2):
        home = cfg[f"system.ruby.home{i}"]
        assert home.getboolean("owned") and not home.getboolean("owner_migration")
        assert cfg[home["L2cache"]].getint("size") == 16 << 20
    sf = cfg["system.ruby.sf"]
    assert not sf.getboolean("bi_read_forward")
    assert (
        sf.getint("cxl_latency") == home.getint("backend_latency") == p.link_latency_ns
    )
    ctrl = cfg["system.cxl_ctrl"]
    assert (
        ctrl["policy"] == p.policy
        and ctrl["upstream"] == "system.ruby.backend2.memory_out_port"
    )
    check_media(cfg, p)
    assert ctrl.getint("turnaround") == CLOCK * p.turnaround_ns
    for name in (
        "read_queue_depth",
        "write_queue_depth",
        "max_outstanding",
        "batch_size",
    ):
        assert ctrl.getint(name) == getattr(p, name)
    for d in ("read", "write"):
        assert ctrl.getint(d + "_delay") == getattr(p, d + "_delay_ns")
        assert ctrl.getint(d + "_service") == getattr(p, d + "_service_ticks")
    backend = cfg["system.ruby.backend2"]
    assert backend["addr_ranges"] == f"{BASE}:{BASE + p.capacity_bytes}"
    for name in ("fromClient", "requestToMemory"):
        assert cfg[backend[name]].getint("buffer_size") == p.ingress_depth
    mean = float(re.search(r"m_outstandReqHistSeqr::mean\s+(\S+)", raw)[1])
    u.check_o3(cfg, stats, 8, mean)
    return cfg["system.cpu0"].getint("LSQDepCheckShift")


def _split(folder, tmp, case, p):
    """Keep CPU and message records distinct. Cross-check both serialized
    link directions against RubyQueue before replaying each CXL line.
    """
    links = defaultdict(lambda: defaultdict(deque))
    free = Counter()
    pending = None
    writes = Counter()
    stalls = Counter()
    with (
        gzip.open(folder / "events.trace.gz", "rt") as stream,
        (tmp / "cpu.trace").open("w") as cpu,
        (tmp / "queues.trace").open("w") as queues,
    ):
        for row in stream:
            if row.startswith("CTRL "):
                _, _, op, _, addr, size, rd, *_ = row.split()
                if op == "accept" and rd == "0":
                    writes[int(addr, 16) - BASE, int(size)] += 1
            elif row.startswith("WIRE "):
                _, start, end, pa, kind, payload = row.split()
                tick, addr = int(start), int(pa, 16)
                assert pending is None and BASE <= addr < BASE + 65536 and not addr % 64
                name = "fromBackend" if kind.encode() in TO_HOST else "toBackend"
                assert int(payload) == (kind.encode() in WITH_DATA)
                service = p.link_service_ns if int(payload) else 1
                at = max(free[name], tick + CLOCK * p.link_latency_ns) + CLOCK * service
                assert int(end) == at
                free[name] = at
                pending = tick, at, addr, name, kind
            elif ", line " in row and row.rstrip().endswith(" Resource Stall"):
                # SLICC traces the proposed transition even when the
                # output buffer check fails. No state change was committed.
                _, node, obj, event, _, _, _, pa, *_ = row.split()
                assert BASE <= int(pa[:-1], 16) < BASE + 65536
                if obj == "Directory":
                    assert node == "2" and event == "MemoryRequest"
                    stalls["requestToMemory"] += 1
                else:
                    assert obj == "SnoopFilter" and node == "0"
                    stalls["fromClient"] += 1
            elif ": system.ruby." in row and ", line " in row:
                if "Enqueue arrival_time:" not in row:
                    continue
                f = row.split()
                name = f[1].split(".")[-1][:-1]
                if name not in ("toBackend", "fromBackend"):
                    queues.write(row)
                    continue
                start, end, addr = int(f[0][:-1]), int(f[4][:-1]), int(f[9][1:-1], 16)
                assert addr == int(f[11][:-1], 16)
                assert pending == (start, end, addr, name, f[14])
                pending = None
                links[addr][name].append(
                    Wire(start, end, f[14], 0, 0, 0, bytes.fromhex(data(row)))
                )
            elif (
                row.startswith(("LINK ", "VERSION ", "TIER ", "PORT "))
                or ", line " in row
                or "LLSC Monitor" in row
                or "syscall Calling clone(" in row
                or ".isa: " in row
                or "Got snoop for address" in row
            ):
                cpu.write(row)
    assert pending is None and len(free) == 2
    # Each scatter changes only bytes 4..7. The acknowledgment occupies
    # 16 bytes. All other media writes are complete dirty cache lines.
    assert writes.pop((64, 16)) == case.rounds + 1
    for lane in range(4):
        assert writes.pop((u.OFFSET + 64 * lane + 4, 4)) == case.rounds // 2
    assert all(size == 64 and not off % 64 for off, size in writes)
    messages = u.messages(tmp, case)
    for addr, directions in links.items():
        messages[addr].update(directions)
    return messages, sum(writes.values()), stalls


def _replay(folder, tmp, case, profile, stats, log, shift):
    messages, full_writes, stalls = _split(folder, tmp, case, profile)
    for name in ("requestToMemory", "fromClient"):
        assert stalls[name] == stats.get(
            f"system.ruby.backend2.{name}.m_not_avail_count", 0
        )
    path = tmp / "cpu.trace"
    host = u.host_data(path, u.mapping(log), case)
    t = u.Trace(tmp, MAILBOX, BASE, shift)
    local = u.Trace(tmp, u.VA + 65536, SIZE, shift)
    assert t.clones == 7
    burst = min(4, case.depth)
    packets, port = u.device(case, log)
    issued, dma_peak = u.correlate(t.protocol, packets)
    assert dma_peak == min(burst, case.credits)
    lines, ports, rank, _ = u.routes(path, case, stats)
    assert (
        set(messages)
        == set(lines)
        == {BASE, BASE + 64, *(BASE + u.OFFSET + 64 * i for i in range(4))}
    )
    counts, intervals, detail = Counter(), [], {}
    for addr, events in lines.items():
        u.replay_line(
            addr, events, messages[addr], case, issued, rank, counts, intervals, detail
        )
    rows = u.directed(case, packets, lines, detail, t, local)
    # The server caches retain every dirty shared payload. Unlike the
    # smaller eviction test, each payload needs a BI data response.
    assert len(rows) == counts["DirtyOwner"] == 4 * case.rounds
    assert all(r["bi_state"] == "Owned" and r["reply"] == "BIRspData" for r in rows)
    totals = u.controller_stats(folder)
    assert counts["dma"] == len(issued) == totals["Directory.DeviceAccess::total"]
    assert totals["DMA.ReadRequest"] == totals["DMA.Data"]
    assert (
        totals["DMA.WriteRequest"]
        == totals["DMA.Ack"]
        == len(rows) // 2 + case.rounds + 1
    )
    assert totals["DMA.ReadRequest"] + totals["DMA.WriteRequest"] == len(issued)
    assert totals["SnoopFilter.MemoryData"] == ports[2, "read"]
    assert totals["SnoopFilter.MemoryAck"] == ports[2, "write"]
    assert totals["L2Cache.BI::total"] == len(intervals) == counts["BI"]
    assert counts["BI"] == sum(counts[k] for k in ("BIRspData", "BIRspI", "Retry"))
    for reply in ("BIRspData", "BIRspI", "Retry"):
        assert totals.get("SnoopFilter." + reply, 0) == counts[reply]
    assert full_writes == counts["BIRspData"]
    return {
        "rounds": case.rounds,
        "threads": 8,
        "payloads": len(rows),
        "reads": sum(p.read for p in packets),
        "writes": sum(not p.read for p in packets),
        "dma": len(issued),
        "dma_peak": dma_peak,
        "blocked": port["blocked"],
        "directory_stalls": stalls["requestToMemory"],
        "sf_stalls": stalls["fromClient"],
        "overtakes": port["overtakes"],
        "bi": counts["BI"] - counts["Retry"],
        "bi_peak": u.peak(intervals),
        "bi_retry": counts["Retry"],
        "bi_with_data": counts["BIRspData"],
        "payload_owned_bi": len(rows),
        "dram_sc_ok": len(local.sc),
        "cxl_sc_fail": sum(map(len, t.lrsc.values())),
        "dram_versions": host["versions"],
        "cross_bytes": host["cross_bytes"],
    }


def analyze(profile_path, outdir):
    if not __debug__:
        raise RuntimeError("Run directed verification without -O")
    folder = Path(outdir)
    p = _profile(profile_path)
    assert _profile(folder / "device.json") == p
    sha = (folder / "elf.sha256").read_text().strip()
    assert hashlib.sha256(GUEST.read_bytes()).hexdigest() == sha
    log = (folder / "run.log").read_text()
    [exit_tick] = re.findall(
        r"Exit at tick (\d+) - exiting with last active thread context \(code 0\)", log
    )
    assert log.count("UNIFIED core=") == 8 and log.count("UNIFIED PASS") == 1
    assert "UNIFIED FAIL" not in log
    raw = (folder / "stats.txt").read_text()
    stats = u.counters(raw)
    fold_media(stats)
    end = stats["finalTick"]
    assert end == stats["simTicks"] == int(exit_tick) + p.settle_ticks
    assert f"MIXED settled at tick {end}" in log
    shift = _machine(folder, p, stats, raw)
    q = audit(SimpleNamespace(folder=folder, profile=p), 0, end, stats, stats)
    case = u.Case(
        Path(profile_path).stem,
        "owned",
        latency=p.link_latency_ns,
        depth=p.dma_depth,
        credits=p.dma_credits,
        dma_timeout_ns=p.dma_timeout_ns,
        rounds=ROUNDS,
    )
    with TemporaryDirectory() as tmp:
        result = _replay(folder, Path(tmp), case, p, stats, log, shift)
    return dict(
        profile=case.name, elf_sha256=sha, cycles=int(exit_tick) // CLOCK, **result, **q
    )


def run(binary, profile_path, outdir):
    folder = Path(outdir)
    folder.mkdir(parents=True, exist_ok=True)
    profile = folder / "device.json"
    _profile(profile_path).save(profile)
    sources = [
        "global",
        "system.ruby.home1.toBackend",
        "system.ruby.home1.fromBackend",
        "system.ruby.backend2.fromClient",
        "system.ruby.backend2.toClient",
        "system.ruby.home1.responses",
        "system.ruby.sf.deviceResponses",
    ]
    for i in range(8):
        sources.extend((f"system.cpu{i}", f"system.ruby.l0_cntrl{i}.sequencer"))
    cmd = [
        binary,
        "-d",
        folder,
        f"--debug-flags={u.FLAGS},RubyQueue",
        "--debug-file=events.trace.gz",
        "--debug-activate=" + ",".join(sources),
        CONFIG,
        "--directed",
        "--device-profile",
        profile,
        "--binary",
        GUEST,
        "--rounds",
        str(ROUNDS),
        "--policy",
        "owned",
    ]
    sha = hashlib.sha256(GUEST.read_bytes()).hexdigest()
    path = folder / "run.log"
    with path.open("w") as stream:
        result = subprocess.run(
            cmd, stdout=stream, stderr=subprocess.STDOUT, timeout=600, check=False
        )
    if result.returncode:
        raise RuntimeError(
            f"Directed test failed in {folder}\n{path.read_text()[-1400:]}"
        )
    (folder / "elf.sha256").write_text(sha + "\n")
    return analyze(profile_path, folder)
