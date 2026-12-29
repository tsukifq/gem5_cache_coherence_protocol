"""Run, independently replay and sample the device-side loaded latency probe."""

import configparser
import gzip
import re
import subprocess
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from statistics import mean
from types import SimpleNamespace

from benchmarks import counters
from profile_media import check_media
from profile_queue import BASE, NS, audit, fold_media
from profile_suite import OUT, ROOT, load_profile, s

CONFIG = ROOT / "configs/example/mesi_ex_sweep.py"


@dataclass(frozen=True)
class Sweep:
    name: str
    profile: object
    reads: int
    writes: int
    spacing: int
    window: int = 256
    shuffled: int = 0
    count: int = 16384
    monitor: int = 200000

    @property
    def folder(self):
        return OUT / "cz120" / "sweep" / self.name

    def parameters(self):
        return {
            key: getattr(self, key)
            for key in (
                "reads",
                "writes",
                "spacing",
                "window",
                "shuffled",
                "count",
                "monitor",
            )
        }


def run(j):
    folder = j.folder
    folder.mkdir(exist_ok=True, parents=True)
    j.profile.save(folder / "device.json")
    cmd = [
        s.BIN.with_suffix(".opt"),
        "-d",
        folder,
        "--debug-flags=NumaTransactions",
        "--debug-file=events.trace.gz",
        CONFIG,
        "--profile",
        folder / "device.json",
        *(f"--{k}={v}" for k, v in j.parameters().items()),
    ]
    with (folder / "run.log").open("w") as out:
        ret = subprocess.run(
            cmd, stdout=out, stderr=subprocess.STDOUT, check=False, timeout=300
        )
    if ret.returncode:
        raise RuntimeError((folder / "run.log").read_text()[-1200:])


def permute(i, mask):
    x = (i * 16717 + 2137) & mask
    x = ((x ^ (x >> 7)) * 15349) & mask
    return x ^ (x >> 5)


def measure(j, finish):
    # Exclude startup and tail in time, then require each latency interval
    # to lie completely inside the same sampling window as the bandwidth.
    left, right = NS + (finish - NS) // 4, finish - (finish - NS) // 4
    n = reads = peak = previous = active = 0
    samples = []
    serial = []
    completed = [0, 0]
    monitor = None
    next_monitor = NS
    last = None
    with gzip.open(j.folder / "events.trace.gz", "rb") as f:
        for line in f:
            if line.startswith(b"SAMPLE "):
                _, ready, end, addr = line.split()
                assert (
                    monitor == (int(addr, 16), int(ready))
                    and int(ready) == next_monitor
                )
                assert int(end) > next_monitor
                next_monitor = int(end) + j.monitor
                last = int(end)
                if left < int(ready) and int(end) <= right:
                    samples.append((int(end) - int(ready)) / NS)
                continue
            if not line.startswith(b"CTRL "):
                continue
            _, ts, op, _, pa, size, rd, *_ = line.split()
            if op not in (b"accept", b"done"):
                continue
            tick, addr, d = int(ts), int(pa, 16), int(rd)
            k = (addr - BASE - j.profile.cxl_offset) // 64
            assert 0 <= k < 65536 and int(size) == 64
            if op == b"done":
                if left < tick <= right:
                    completed[d] += 1
                if k >= 32768:
                    assert d and last == tick and monitor[0] == addr
                    serial.append(tick)
                    last = monitor = None
                else:
                    active -= 1
                    assert active >= 0
            elif k >= 32768:
                assert monitor is None and tick >= next_monitor and d
                assert k == 32768 + permute(len(serial), 32767)
                monitor = addr, next_monitor
            else:
                assert d == int(n % (j.reads + j.writes) < j.reads)
                expected = reads if d else j.count - 1 - (n - reads)
                assert k == (permute(expected, j.count - 1) if j.shuffled else expected)
                assert not n or tick >= previous + j.spacing
                previous = tick
                n += 1
                active += 1
                reads += d
                peak = max(peak, active)
                assert peak <= j.window
    assert n == j.count and not active and monitor is None and last is None and samples
    return {
        "background_reads": reads,
        "background_writes": n - reads,
        "peak": peak,
        "samples": len(samples),
        "monitors": len(serial),
        "start": left,
        "end": right,
        "read_done": completed[1],
        "write_done": completed[0],
        "gbps": round(sum(completed) * 64000 / (right - left), 6),
        "monitor_ns": round(mean(samples), 5),
        "p95_ns": sorted(samples)[(95 * len(samples) - 1) // 100],
    }


def analyze(j):
    folder = j.folder
    p = j.profile
    assert load_profile(folder / "device.json") == p
    cfg = configparser.ConfigParser(interpolation=None)
    assert cfg.read(folder / "config.ini")
    check_media(cfg, p)
    src = cfg["system.source"]
    assert src["type"] == "CXLSweep" and src.getint("base") == BASE + p.cxl_offset
    for k, v in j.parameters().items():
        if k == "shuffled":
            assert src.getboolean(k) == bool(v)
        else:
            assert src.getint("monitor_gap" if k == "monitor" else k) == v
    q = cfg["system.cxl_ctrl"]
    assert q["upstream"] == "system.source.port" and q["policy"] == p.policy
    for key in (
        "read_queue_depth",
        "write_queue_depth",
        "max_outstanding",
        "batch_size",
    ):
        assert q.getint(key) == getattr(p, key)
    assert q.getint("turnaround") == p.turnaround_ns * NS
    for side in ("read", "write"):
        assert q.getint(side + "_service") == getattr(p, side + "_service_ticks")
        assert q.getint(side + "_delay") == getattr(p, side + "_delay_ns")
    [(finish, end)] = re.findall(
        r"^SWEEP replies=(\d+) drained=(\d+)$",
        (folder / "run.log").read_text(),
        re.MULTILINE,
    )
    stats = fold_media(counters((folder / "stats.txt").read_text()))
    assert int(finish) <= int(end) == stats["simTicks"] == stats["finalTick"]
    counts = audit(
        SimpleNamespace(folder=folder, profile=p),
        0,
        int(end),
        stats,
        stats,
        require_port=False,
    )
    data = measure(j, int(finish))
    assert counts["q_done"] == j.count + data["monitors"]
    for side in ("read", "write"):
        assert (
            counts["q_" + side + "_done"]
            == stats["system.mem_ctrls2.dram." + side + "Bursts"]
        )
    return dict(
        name=j.name,
        **j.parameters(),
        **data,
        **{
            k: counts[k]
            for k in (
                "q_peak",
                "q_reject",
                "q_busy",
                "q_switches",
                "q_mean_outstanding",
            )
        },
        **{"cfg_" + k: v for k, v in asdict(p).items()},
    )


def execute(j, replay):
    if not replay:
        run(j)
    row = analyze(j)
    print(j.name, row["gbps"], row["monitor_ns"], row["samples"], flush=True)
    return row


def batch(jobs, workers, replay):
    assert len(jobs) == len({j.folder for j in jobs})
    with ProcessPoolExecutor(workers) as pool:
        return list(pool.map(execute, jobs, [replay] * len(jobs)))
