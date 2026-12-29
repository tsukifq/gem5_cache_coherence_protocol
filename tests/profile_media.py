"""Isolate the CXL endpoint and DDR scheduler using a finite timing source."""

import configparser
import gzip
import hashlib
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from benchmarks import ROOT, counters
from profile_queue import BASE, LINE, NS, audit, fold_media

CONFIG = ROOT / "configs/example/mesi_ex_media.py"
COUNT = 8192


def check_media(cfg, p):
    """Validate both ends of each physical port before interpreting counters."""
    q = cfg["system.cxl_ctrl"]
    assert q["type"] == "CXLController"
    assert bool(q.get("channel1", "")) == p.dual
    assert ("system.cxl_channel1" in cfg) == p.dual
    controllers = [("downstream", "system.mem_ctrls2")]
    if p.dual:
        controllers.append(("channel1", "system.cxl_channel1"))
    region = f"{BASE}:{BASE + p.capacity_bytes}"
    for channel, (port, key) in enumerate(controllers):
        mem = cfg[key]
        assert mem["type"] == "MemCtrl" and mem["dram"] == key + ".dram"
        assert q[port] == key + ".port" and mem["port"] == "system.cxl_ctrl." + port
        assert mem.getint("static_frontend_latency") == (5 if p.dual else 43) * NS
        assert mem.getint("static_backend_latency") == (5 if p.dual else 10) * NS
        dram = cfg[mem["dram"]]
        for obj in (mem, dram):
            assert cfg[obj["clk_domain"]].getint("clock") == NS
        assert dram["type"] == "DRAMInterface" and dram["addr_mapping"] == (
            "RoCoRaBaCh" if p.dual else "RoRaBaCoCh"
        )
        assert dram["range"] == (f"{region}:{channel}:{LINE}" if p.dual else region)
        width = dram.getint("device_bus_width") * dram.getint("devices_per_rank")
        assert width == (64 if p.dual else 32)
        assert dram.getint("burst_length") * width == LINE * 8
        assert dram.getint("banks_per_rank") == (16 if p.dual else 32)
        assert dram.getint("tCK") == (625 if p.dual else 454)
        assert dram.getint("tBURST") == (2500 if p.dual else 3632)
        if p.dual:
            assert all(dram.getint(k) == 13750 for k in ("tCL", "tRCD", "tRP"))
            assert dram.getint("tRAS") == 32000 and dram.getint("tCCD_L") == 5000


def _machine(folder, p):
    cfg = configparser.ConfigParser(interpolation=None)
    assert cfg.read(folder / "config.ini")
    expected = f"{BASE}:{BASE + p.capacity_bytes}"
    assert cfg["system"]["mem_ranges"] == expected
    check_media(cfg, p)
    gen = cfg["system.tgen"]
    assert gen["type"] == "PyTrafficGen" and gen.getboolean("elastic_req")
    assert gen.getint("max_outstanding_reqs") == 0
    q = cfg["system.cxl_ctrl"]
    assert q["policy"] == p.policy and q["upstream"] == "system.tgen.port"
    for obj in (q, gen):
        assert cfg[obj["clk_domain"]].getint("clock") == NS
    for name in (
        "read_queue_depth",
        "write_queue_depth",
        "max_outstanding",
        "batch_size",
    ):
        assert q.getint(name) == getattr(p, name)
    assert q.getint("turnaround") == p.turnaround_ns * NS
    assert q.getint("read_service") == p.read_service_ticks
    assert q.getint("write_service") == p.write_service_ticks
    assert q.getint("read_delay") == p.read_delay_ns
    assert q.getint("write_delay") == p.write_delay_ns


def _timeline(folder, p, stats, accepted, count):
    # Elastic generation waits a nanosecond after the previous transfer
    # was accepted. End-to-end latency therefore includes upstream stalls.
    completed = []
    latency = [0, 0]
    seq = bytearray()
    previous = 0
    launched = {}
    with gzip.open(folder / "events.trace.gz", "rb") as stream:
        for row in stream:
            if not row.startswith(b"CTRL "):
                continue
            _, tick, op, tag, pa, width, rd, *_ = row.split()
            t, i, d = int(tick), int(tag), int(rd)
            if op == b"accept":
                assert i == len(seq) + 1 and t >= previous + NS
                assert int(pa, 16) == BASE + p.cxl_offset + (i - 1) * LINE
                assert int(width) == LINE
                launched[i] = previous + NS
                previous = t
                seq.append(d)
            elif op == b"done":
                completed.append((t, d))
                latency[d] += t - launched.pop(i)
    assert len(seq) == len(completed) == count and not launched
    assert accepted == previous == count * NS + stats["system.tgen.retryTicks"]
    assert latency[0] == stats["system.tgen.totalWriteLatency"]
    assert latency[1] == stats["system.tgen.totalReadLatency"]
    return completed, hashlib.sha256(seq).hexdigest()


def analyze(profile_path, outdir, read_pct, count=COUNT):
    """Check all traffic and report completion rates excluding fill and drain."""
    if not __debug__:
        raise RuntimeError("Run media verification without -O")
    if str(CONFIG.parent) not in sys.path:
        sys.path.insert(0, str(CONFIG.parent))
    from cxl_profile import load_profile

    folder = Path(outdir)
    p = load_profile(profile_path)
    _machine(folder, p)
    log = (folder / "run.log").read_text()
    [(observed, target, accepted, drained)] = re.findall(
        r"^MEDIA requests=(\d+) reads_pct=(\d+) accepted=(\d+) drained=(\d+)$",
        log,
        re.MULTILINE,
    )
    assert count in (4096, 8192, 16384)
    assert int(observed) == count and int(target) == read_pct
    stats = counters((folder / "stats.txt").read_text())
    fold_media(stats)
    end = stats["finalTick"]
    assert end == int(drained) and stats["simTicks"] == end
    q = audit(
        SimpleNamespace(folder=folder, profile=p),
        0,
        end,
        stats,
        stats,
        require_port=False,
    )
    done, sha = _timeline(folder, p, stats, int(accepted), count)
    assert stats["system.tgen.numPackets"] == q["q_done"] == count
    assert stats["system.tgen.numSuppressed"] == 0
    assert stats["system.tgen.numRetries"] == q["q_reject"]
    reads = q["q_read_done"]
    if read_pct == 50:
        # PyTrafficGen's percentage is a per-transfer probability.
        assert 45 <= 100 * reads / count <= 55
    else:
        assert read_pct in (0, 100) and 100 * reads == read_pct * count
    for name, kind in (("read", "Read"), ("write", "Written")):
        n = q[f"q_{name}_done"]
        assert n == stats["system.tgen.total" + name.title() + "s"]
        assert n * LINE == stats["system.tgen.bytes" + kind]
        assert n == stats["system.mem_ctrls2.dram." + name + "Bursts"]
        assert n * LINE == stats["system.mem_ctrls2.dram.dramBytes" + kind]

    last = done[-1][0]
    duration = last - NS
    mid_start = NS + duration // 4
    mid_end = last - duration // 4
    middle = [d for t, d in done if mid_start < t <= mid_end]

    def rate(n, ticks=mid_end - mid_start):
        return round(n * LINE * NS / ticks, 5)

    return {
        "profile": Path(profile_path).stem,
        "read_pct": read_pct,
        "requests": count,
        "reads": reads,
        "writes": count - reads,
        "sequence_sha256": sha,
        "steady_read_GBs": rate(sum(middle)),
        "steady_write_GBs": rate(len(middle) - sum(middle)),
        "steady_GBs": rate(len(middle)),
        "completion_GBs": rate(count, duration),
        "drained_GBs": rate(count, end - NS),
        "first_issue_tick": NS,
        "last_accept_tick": int(accepted),
        "last_completion_tick": last,
        "drained_tick": end,
        "steady_start_tick": mid_start,
        "steady_end_tick": mid_end,
        "steady_reads": sum(middle),
        "steady_writes": len(middle) - sum(middle),
        "upstream_blocked_ns": stats["system.tgen.retryTicks"] / NS,
        **{
            k: q[k]
            for k in (
                "q_peak",
                "q_read_peak",
                "q_write_peak",
                "q_reject",
                "q_busy",
                "q_switches",
                "q_read_p95_ns",
                "q_write_p95_ns",
            )
        },
    }


def run(binary, profile_path, outdir, read_pct, count=COUNT):
    folder = Path(outdir)
    folder.mkdir(parents=True, exist_ok=True)
    cmd = [
        binary,
        "-d",
        folder,
        "--debug-flags=NumaTransactions",
        "--debug-file=events.trace.gz",
        CONFIG,
        "--device-profile",
        profile_path,
        "--read-pct",
        str(read_pct),
        "--count",
        str(count),
    ]
    log = folder / "run.log"
    with log.open("w") as stream:
        try:
            ret = subprocess.run(
                cmd, stdout=stream, stderr=subprocess.STDOUT, timeout=300, check=False
            )
        except subprocess.TimeoutExpired as err:
            raise RuntimeError(
                f"Media test of {count} requests exceeded 300 wall seconds in {folder}"
            ) from err
    if ret.returncode:
        raise RuntimeError(f"Media test failed in {folder}: {log.read_text()[-1000:]}")
    return analyze(profile_path, folder, read_pct, count)
