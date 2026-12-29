"""Validate O3 execution and replay the four workloads independently of DMA."""

import configparser
import csv
import gzip
import hashlib
import re
import struct
from collections import Counter

from benchmarks import CASES, ROOT
from numa import CLOCK, REGION, VA
from numa_lru_cxl import BASE, SIZE
from numa_unified import POLICIES, Case, config
from tier_bench import LENGTH, WINDOW, device_mode, guest


def _machine(folder, case, placement, mode, policy, xor, forward, stats):
    # Reuse the directed tests' full check of the CPUs, topology, policy,
    # Home/LLC ranges, memory ports, DMA window and both cross-socket links.
    assert policy in POLICIES and placement in ("dram", "split", "cxl", "dram1")
    assert mode in ("clean", "idle", "bi", "dma", "read", "shared")
    config(Case(case, policy, xor), folder, stats)
    cfg = configparser.ConfigParser(interpolation=None)
    assert cfg.read(folder / "config.ini")
    assert cfg["system"]["mem_mode"] == "timing"
    assert cfg["system"].getboolean("exit_on_work_items")
    digest = (folder / "elf.sha256").read_text().strip()
    binary = guest(case, "clean" if mode == "shared" else mode)
    assert digest == hashlib.sha256(binary.read_bytes()).hexdigest()
    dev = cfg["system.device"]
    proc = cfg[dev["process"]]
    assert dev["bench_mode"] == device_mode(mode)
    assert proc["executable"] == str(binary)
    assert proc["cmd"].rsplit(" ", 3) == [str(binary), "8", *map(str, CASES[case])]
    driver = cfg[proc["drivers"]]
    assert driver["type"] == "MESIExPageDriver" and driver["filename"] == "cxl0"
    assert driver["placement"] == "bench-" + placement
    assert driver.getint("vaddr") == VA and driver.getint("length") == 3 * REGION
    assert driver.getint("cxl_base") == BASE and driver.getint("cxl_size") == SIZE
    assert not driver["probe_schedule"]
    assert cfg["system.ruby.sf"].getboolean("bi_read_forward") == forward
    home = cfg["system.ruby.home1"]
    assert home.getint("cxl_base") == BASE and home.getint("cxl_end") == BASE + SIZE
    for port in ("toBackend", "fromBackend"):
        q = cfg[home[port]]
        assert q.getint("max_dequeue_rate") == 1
        assert q.getboolean("ordered") and q["randomization"] == "disabled"

    kinds = Counter(section.get("type") for section in cfg.values())
    for kind in (
        "BaseO3CPU",
        "RubySequencer",
        "L0Cache_Controller",
        "L1Cache_Controller",
    ):
        assert kinds[kind] == 8
    assert kinds["RubyCache"] == 26 and kinds["DRAMInterface"] == 3
    for section in cfg.values():
        if section.get("type") == "RubyCache":
            assert section.getint("start_index_bit") == 6
            assert (
                section.getint("tagAccessLatency")
                == section.getint("dataAccessLatency")
                == 1
            )
            assert not section.getboolean("resourceStalls")
        if section.get("type") in (
            "BaseO3CPU",
            "RubySequencer",
            "MemCtrl",
            "DRAMInterface",
            "MESIExDevice",
            "SimpleNetwork",
        ) or section.get("type", "").endswith("_Controller"):
            assert cfg[section["clk_domain"]].getint("clock") == CLOCK
    for i in range(8):
        l0, l1 = (cfg[f"system.ruby.l{j}_cntrl{i}"] for j in (0, 1))
        assert not l0.getboolean("enable_prefetch")
        assert l0.getint("request_latency") == l0.getint("response_latency") == 2
        assert l1.getint("l1_request_latency") == l1.getint("l1_response_latency") == 2
        assert l1.getint("to_l2_latency") == 1
    for i in range(2):
        bank = cfg[f"system.ruby.home{i}"]
        assert bank.getint("home_latency") == 2 and bank.getint("local_latency") == 1
    return digest


def _pages(log, case, placement):
    size = LENGTH[case]
    lo = VA + REGION - size // 2
    assert re.findall(r"^ARENA base=(\w+) bytes=(\d+)$", log, re.MULTILINE) == [
        (hex(lo), str(size))
    ]
    pairs = [
        (int(v, 16), int(p, 16))
        for v, p in re.findall(r"TIER page VA=(\w+) PA=(\w+)", log)
    ]
    assert len(pairs) == len({p for _, p in pairs}) == 48
    first = pairs[0][1]
    for i, (va, pa) in enumerate(pairs):
        delta = 4096 * i
        assert va == VA + delta and pa % 4096 == 0
        if i >= 32 or placement == "cxl" or placement == "split" and i >= 16:
            assert pa == BASE + delta
        elif placement == "dram1":
            assert pa == SIZE + delta
        elif i >= 16:
            assert pa == SIZE + delta - REGION
        else:
            assert pa == first + delta and pa < SIZE
    return dict(pairs), lo, lo + size


def _answer(case, image):
    # Reconstruct the answer from the line versions, independent of the
    # guest's checksum. In particular a failed store must not leak into it.
    size, rounds = CASES[case]
    checksum = 0
    mask = (1 << 64) - 1
    if case == "blackscholes":
        # The adapter lays out five inputs, prices, then option types.
        result = image[5 * size * 4 : 6 * size * 4]
        for (bits,) in struct.iter_unpack("<I", result):
            checksum = (checksum * 31 + bits) & mask
    elif case == "lu":
        for (bits,) in struct.iter_unpack("<Q", image):
            checksum = (checksum * 31 + (bits ^ (bits >> 32))) & mask
    elif case == "radix":
        for batch in range(rounds):
            keys = struct.unpack_from(f"<{size}I", image, batch * size * 4)
            assert list(keys) == sorted(
                ((i * 0x9E3779B1) & 0xFFFFFFFF) ^ batch for i in range(size)
            )
            checksum += sum(i * value for i, value in enumerate(keys, 1))
    else:
        assert case == "jacobi" and size % 16 == 0
        cells = size * size
        values = struct.unpack_from(f"<{cells}I", image, (rounds & 1) * cells * 4)
        checksum = sum(i * value for i, value in enumerate(values, 1))
    with (ROOT / "results/o3-c2c.csv").open() as stream:
        expected = {
            r["checksum"]
            for r in csv.DictReader(stream)
            if r["workload"] == case
            and (int(r["size"]), int(r["rounds"]), int(r["cores"])) == (size, rounds, 8)
        }
    assert expected == {str(checksum)}, (case, checksum, expected)
    return str(checksum)


def _traffic(stream, pages, lo, hi, start, end):
    # The VA mapping has no aliases. All mapped frames are fresh. TIER covers
    # both allocations, VERSION covers just the first two 64 KiB segments.
    # Join them at the Sequencer in callback order, including outside the ROI.
    image = bytearray(2 * REGION)
    cores = [f"core{i}" for i in range(8)]
    scopes = [
        "all",
        "local",
        "remote",
        "dram",
        "cxl",
        "dram_local",
        "dram_remote",
        *cores,
    ]
    counts = {name: [0, 0, 0, 0] for name in scopes}
    early = {name: [0, 0] for name in ("all", "dram", "cxl")}
    clones = versions = merged = last = 0
    pending = None
    touched = set()
    for row in stream:
        if row.startswith("TIER "):
            _, t, issue, c, v, p, n, write, merge = row.split()
            va, pa, core, length = int(v, 16), int(p, 16), int(c), int(n)
            done, issued = int(t), int(issue)
            assert pending is None and 0 <= core < 8
            assert pa == pages[va & ~4095] + va % 4096
            assert 0 < length <= 64 - pa % 64
            assert write in ("0", "1") and merge in ("0", "1")
            assert last <= done and issued <= done and (done - issued) % CLOCK == 0
            last = done
            if va >= VA + 2 * REGION:
                continue
            pending = (t, c, v, p, n, "ST" if write == "1" else "LD")
            if issued < start or done > end or not lo <= va < hi:
                continue
            assert va + length <= hi
            touched.add(va & ~63)
            merged += int(merge)
            # This is an address-home classification. These packets include
            # merged requests, speculative loads and hits in private caches.
            access = "remote" if core // 4 != min(pa // SIZE, 1) else "local"
            pool = "cxl" if pa >= BASE else "dram"
            latency = (done - issued) // CLOCK
            index = 2 * int(write)
            for name in ("all", access, pool, cores[core]):
                counts[name][index] += 1
                counts[name][index + 1] += latency
            if pool == "dram":
                counts["dram_" + access][index] += 1
                counts["dram_" + access][index + 1] += latency
            if not index and done <= start + WINDOW * CLOCK:
                for name in ("all", pool):
                    early[name][0] += 1
                    early[name][1] += latency
        elif row.startswith("VERSION "):
            _, t, c, v, p, n, op, ok, amo, before, payload, after = row.split()
            assert pending == (t, c, v, p, n, op) and ok == "1" and amo == "0"
            pending = None
            offset = int(v, 16) - VA
            line = offset & ~63
            data = bytes.fromhex(payload)
            assert len(data) == int(n) and before == image[line : line + 64].hex(), (
                t,
                c,
                p,
                op,
            )
            if op == "LD":
                assert data == image[offset : offset + len(data)], (t, c, p, op)
            else:
                image[offset : offset + len(data)] = data
            assert after == image[line : line + 64].hex(), (t, c, p, op)
            versions += 1
        elif "Calling clone(" in row:
            clones += 1
    assert not pending and clones == 7 and touched == set(range(lo, hi, 64))
    assert all(counts[k][0] and counts[k][2] for k in cores)
    row = {
        "array_lines": len(touched),
        "array_bytes": hi - lo,
        "array_packets": counts["all"][0] + counts["all"][2],
        "array_remote_packets": counts["remote"][0] + counts["remote"][2],
        "array_merged": merged,
        "array_versions": versions,
    }
    keys = ("loads", "load_cycles", "stores", "store_cycles")
    for name, values in counts.items():
        row.update({f"array_{name}_{k}": v for k, v in zip(keys, values)})
    for name, values in early.items():
        row.update({f"array_early_{name}_{k}": v for k, v in zip(keys, values)})
    return row, image[lo - VA : hi - VA]


def check(folder, case, placement, mode, policy, xor, forward, start, end, stats):
    """Return integer counts and latency sums, in 1 GHz cycles."""
    if not __debug__:
        raise RuntimeError("Run verification without -O")
    digest = _machine(folder, case, placement, mode, policy, xor, forward, stats)
    log = (folder / "run.log").read_text()
    if mode in ("clean", "shared"):
        assert log.splitlines().count("PLACEMENT ONLY") == 1 and "SIDEBAND" not in log
    assert (
        stats["simFreq"] == 10**12 and stats["simTicks"] == end - start > WINDOW * CLOCK
    )
    assert (
        end - start
    ) % CLOCK == 0 and "exiting with last active thread context (code 0)" in log
    assert re.findall(r"^ROI .*$", log, re.MULTILINE) == [
        f"ROI start={start} end={end} ticks={end - start}"
    ]
    pages, lo, hi = _pages(log, case, placement)
    with gzip.open(folder / "events.trace.gz", "rt") as stream:
        row, image = _traffic(stream, pages, lo, hi, start, end)
    checksum = _answer(case, image)
    assert re.findall(r"^RESULT .*$", log, re.MULTILINE) == [
        f"RESULT {case} checksum={checksum} errors=0"
    ]
    assert bool(row["array_cxl_loads"]) == (placement in ("cxl", "split"))
    assert bool(row["array_dram_loads"]) == (placement != "cxl")
    row.update(
        checksum=checksum,
        elf_sha256=digest,
        min_core_insts=min(
            stats[f"system.cpu{i}.commitStats0.numInsts"] for i in range(8)
        ),
    )
    return row
