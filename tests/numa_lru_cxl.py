#!/usr/bin/env python3
"""Exercise LRU handoffs and CXL BI concurrently on two sockets with 3 PA pools."""

import argparse
import configparser
import re
import subprocess
from collections import Counter, defaultdict

from benchmarks import counters
from cpu_regression import check_o3
from cxl_c2c import check_forwards
from cxl_mixed import check_link, reservations, stable
from cxl_multi import Case, Trace, audit_port, audit_protocol, check_sc, guest
from numa import CLOCK, VA, replay
from numa import Case as Host
from numa_donors import verify_data
from numa_lru_verify import PrivateLRU
from numa_migration import write_csv
from numa_owned_audit import audit
from regression import ROOT, controller_stats

OUT = ROOT / ".build/numa-lru-cxl"
RESULT = ROOT / "results/numa-lru-cxl.csv"
DETAIL = RESULT.with_name("numa-lru-cxl-lines.csv")
BIN = ROOT / ".build/gem5/build/RISCV_MESI_Ex/gem5.debug"
CONFIG = ROOT / "configs/example/mesi_ex_numa_cxl.py"
FLAGS = (
    "ProtocolTrace,SyscallBase,LLSC,LSQUnit,NumaTransactions,NumaVersions,TierRequests"
)
SIZE = 64 << 20
BASE = SIZE * 2
MAILBOX = 0x40040000
CASES = (
    Case("standard", 8, 64, depth=8),
    Case("deep", 8, 64, latency=80, depth=16),
    Case("backpressure", 8, 32, latency=60, depth=16, credits=3),
)


def simulate(case, trace):
    out = OUT if trace else OUT / "control"
    out.mkdir(exist_ok=True, parents=True)
    cmd = [BIN, "-d", out / case.name]
    if trace:
        cmd += [f"--debug-flags={FLAGS}", "--debug-file=cpu.trace"]
    cmd += [
        CONFIG,
        f"--rounds={case.rounds}",
        f"--depth={case.depth}",
        f"--credits={case.credits}",
        f"--cxl-latency={case.latency}",
    ]
    with (out / f"{case.name}.log").open("w") as log:
        subprocess.run(
            cmd, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=900
        )


def config(case, folder, stats):
    cfg = configparser.ConfigParser(interpolation=None)
    assert cfg.read(folder / "config.ini")
    assert (
        cfg["system.clk_domain"].getint("clock")
        == cfg["system.ruby.clk_domain"].getint("clock")
        == CLOCK
    )
    assert cfg["system"].getint("cache_line_size") == 64
    ranges = [f"{i * SIZE}:{(i + 1) * SIZE}" for i in range(3)]
    assert cfg["system"]["mem_ranges"].split() == ranges
    dev = cfg["system.device"]
    assert dev["type"] == "MESIExDevice" and dev.getint("vaddr") == MAILBOX
    assert dev.getint("depth") == case.depth and dev.getint("timeout") == 10000
    assert dev.getint("cxl_base") == BASE and dev.getint("cxl_size") == SIZE
    assert dev["port"] == "system.ruby.dma_cntrl0.dma_sequencer.in_ports[0]"
    assert (
        cfg["system.ruby.dma_cntrl0.dma_sequencer"].getint("max_outstanding_requests")
        == case.credits
    )
    for i in range(8):
        cpu = cfg[f"system.cpu{i}"]
        l0 = cfg[f"system.ruby.l0_cntrl{i}"]
        l1 = cfg[f"system.ruby.l1_cntrl{i}"]
        assert cpu["type"] == "BaseO3CPU" and cfg[cpu["isa"]]["type"] == "RiscvISA"
        assert cpu.getint("socket_id") == i // 4 and cpu["workload"] == dev["process"]
        assert l0.getboolean("send_evictions") and l1.getboolean("owned")
        assert l1.getint("cxl_start") == BASE and l1.getboolean("read_downgrade")
        assert all(
            cpu[k].startswith(l0["sequencer"] + ".in_ports")
            for k in ("dcache_port", "icache_port")
        )
        assert stats[f"system.cpu{i}.commitStats0.numInsts"] > 0
    for i, region in enumerate(ranges):
        home = cfg[f"system.ruby.home{i}"]
        directory = cfg[f"system.ruby.backend{i}"]
        assert (
            home["addr_ranges"]
            == cfg[home["directory"]]["addr_ranges"]
            == directory["addr_ranges"]
            == region
        )
        assert home.getint("version") == directory.getint("version") == i
        assert home.getboolean("use_cxl") == (i == 2)
        assert home.getboolean("shared_c2c")
        assert all(
            home.getboolean(k) == (i != 2)
            for k in (
                "owned",
                "owner_migration",
                "selective_owner_migration",
                "lru_owner_migration",
            )
        )
        assert home.getint("owner_decision_latency") == (0 if i == 2 else 2)
        assert home.getint("backend_latency") == (case.latency if i == 2 else 1)
        assert cfg[home["L2cache"]].getint("size") == 32768
        assert directory["memory_out_port"] == f"system.mem_ctrls{i}.port"
        dram = cfg[cfg[f"system.mem_ctrls{i}"]["dram"]]
        assert dram["range"] == region and dram.getint("tCK") == 1250
    sf = cfg["system.ruby.sf"]
    assert sf.getint("cxl_latency") == case.latency
    assert cfg[sf["directory"]]["addr_ranges"] == ranges[2]
    assert sf["fromHost"] == cfg["system.ruby.home2"]["toBackend"]
    assert sf["toHost"] == cfg["system.ruby.home2"]["fromBackend"]
    net = cfg["system.ruby.network"]
    hubs = net["routers"].split()[:2]
    endpoints = [cfg[k] for k in net["ext_links"].split()]
    links = [cfg[k] for k in net["int_links"].split()]
    assert net["topology"] == "DualSocket" and len(links) == 50 and len(endpoints) == 24
    for i in range(2):
        cross = links[-2 + i]
        assert (cross["src_node"], cross["dst_node"]) == (hubs[i], hubs[1 - i])
        assert cross.getint("latency") == 20 and cross.getint("bandwidth_factor") == 16
    for i, ep in enumerate(endpoints):
        node = ep["ext_node"].removeprefix("system.ruby.")
        hub = hubs[int(i >= 10)]
        if i >= 20:
            assert node == ("home2", "backend2", "dma_cntrl0", "sf")[i - 20]
        assert (links[2 * i]["src_node"], links[2 * i]["dst_node"]) == (
            ep["int_node"],
            hub,
        )
        assert (links[2 * i + 1]["src_node"], links[2 * i + 1]["dst_node"]) == (
            hub,
            ep["int_node"],
        )
    mean = float(
        re.search(
            r"m_outstandReqHistSeqr::mean\s+(\S+)", (folder / "stats.txt").read_text()
        )[1]
    )
    check_o3(cfg, stats, 8, mean)
    return cfg["system.cpu0"].getint("LSQDepCheckShift")


def pages(log):
    # Check both DRAM pools and the additional ordinary anonymous LR/SC
    # region against the entire CXL mapping. None may alias a physical page.
    def pairs(key):
        return [
            (int(v, 16), int(p, 16))
            for v, p in re.findall(key + r" VA=(\w+) PA=(\w+)", log)
        ]

    arena, local, cxl = pairs("NUMA page"), pairs("MIXED local"), pairs("MIXED cxl")
    assert len(arena) == 32 and len(local) == len(cxl) == 16
    assert len({p for _, p in arena + local + cxl}) == 64
    for i, (va, pa) in enumerate(arena):
        assert va == VA + i * 4096 and not pa % 4096 and pa // SIZE == i // 16
    for i, (va, pa) in enumerate(local):
        assert va == local[0][0] + 4096 * i and not pa % 4096 and pa < SIZE
    assert cxl == [(MAILBOX + i * 4096, BASE + i * 4096) for i in range(16)]
    return dict(arena), local[0]


def routes(path, stats):
    """Check actual accepted port addresses against Home/SF and directory activity."""
    records, state = defaultdict(list), defaultdict(dict)
    bi, live, rank, traffic = set(), {}, {}, Counter()
    reads = {"RdA", "RdS", "DevRdI", "DevRdS"}
    writes = {"WrI", "WrS", "BI_WB", "DevWr"}
    lru = PrivateLRU(path)
    assert not lru.xor and lru.num_sets == 32
    active = {}
    with path.open() as stream:
        for row in stream:
            if row.startswith("PORT "):
                _, t, port, a, rd, sender = row.split()
                addr = int(a, 16) & ~63
                assert int(port) == int(sender) == addr // SIZE < 3
                tick, node, kind = int(t), int(port), "read" if int(rd) else "write"
                traffic[node, kind] += 1
                if node == 2:
                    at, expected, stage = active[addr]
                    assert stage == 1 and expected == kind and tick > at
                    active[addr] = tick, kind, 2
                else:
                    records[addr].append(
                        (tick, node, "Port", kind.title() + "Req", "", "")
                    )
                continue
            if ", line " not in row or " Seq " in row:
                continue
            t, n, m, e, edge, _, _, a, *tags = row.split()
            tick, node, addr = int(t), int(n), int(a[:-1], 16)
            before, after = edge.split(">")
            assert not addr % 64 and 0 <= addr < 3 * SIZE
            if m in ("L2Cache", "Directory"):
                assert node == addr // SIZE
            if m == "L1Cache":
                sample = lru.visit(row)
                if sample:
                    ways = lru.arrays[node][(addr >> 6) & 31]
                    rank[tick, addr] = sample[-1], sorted(a for a in ways if a >= BASE)
            if addr < BASE:
                assert m not in ("DMA", "SnoopFilter") and e not in (
                    "BI",
                    "DeviceAccess",
                )
                assert "BI" not in edge and "Recall" not in edge
                if m == "L0Cache" and before == after and e != "Fwd_GETS":
                    continue
                if m == "L2Cache" and e in ("Migrate", "Adopted", "FallCold"):
                    live[tick, addr, e] = tuple(sorted(bi))
                records[addr].append((tick, node, m, e, edge, tags[0] if tags else ""))
                continue
            # CXL does not admit Owned. Every CXL backing access starts
            # at the device SF and passes through directory and port 2.
            assert "Owned" not in edge and e not in (
                "Decide",
                "Migrate",
                "Adopt",
                "ColdAdopt",
                "RejectAdopt",
            )
            if m == "Directory":
                if e == "DeviceAccess":
                    continue
                at, kind, stage = active[addr]
                assert tick > at and (stage, e) in (
                    (0, "MemoryRequest"),
                    (2, "MemoryResponse"),
                )
                active[addr] = tick, kind, stage + 1
                continue
            if m in ("DMA", "SnoopFilter"):
                assert node == 0
            # stable() examines one Home partition, after the route check.
            key = m, 0 if m == "L2Cache" else node
            assert state[addr].get(key, "READY" if m == "DMA" else "I") == before
            state[addr][key] = after
            if m == "SnoopFilter":
                if before != after and after in reads | writes:
                    assert addr not in active
                    active[addr] = tick, "read" if after in reads else "write", 0
                if e in ("MemoryData", "MemoryAck"):
                    at, kind, stage = active.pop(addr)
                    assert (
                        tick > at
                        and stage == 3
                        and (kind == "read") == (e == "MemoryData")
                    )
                if edge in ("S>BI_S", "A>BI_A"):
                    assert addr not in bi
                    bi.add(addr)
                if e in ("Retry", "BIRspI", "BIRspData"):
                    bi.remove(addr)
    assert not bi and not active
    stable(state, BASE, 8)
    for i in range(3):
        for kind in ("read", "write"):
            assert traffic[i, kind] == stats[f"system.mem_ctrls{i}.{kind}Reqs"]
    totals = Counter()
    for addr, events in records.items():
        try:
            replay(
                Host("cxl"),
                addr // SIZE,
                events,
                totals,
                owned=True,
                owner_migration=True,
                local_c2c=True,
                decision_latency=2,
                lru_latency=2,
            )
        except AssertionError as exc:
            raise AssertionError(f"DRAM replay failed at {addr:#x}") from exc
    owned = audit(
        records,
        0,
        2_000_000_000,
        owner_migration=True,
        decision_latency=2,
        lru_latency=2,
        phases=True,
        release_delays=True,
    )
    assert owned["phase_max"] <= 1
    return records, live, rank, traffic, owned


def directed(case, pages, records, live, rank, packets):
    stream = [p for p in packets if p.seq == 3]
    first, last = min(p.issued for p in stream), max(p.returned for p in stream)
    results = []
    for slot, offset in enumerate((0xC00, 0xC80, 0xB40, 0xAC0)):
        home = slot % 2
        old = slot + 4 * home
        target = old ^ 4
        addr = pages[VA + 65536 * home] + offset
        cold = slot >= 2
        verdict = "ColdAdopt" if cold else "Adopt"
        outcome = "FallCold" if cold else "Adopted"
        # Only the first handoff, before the reader partially overwrites
        # the line. The reader can itself evict the new version much later.
        events = records[addr]

        def first_event(machine, kind, events=events):
            return next(e for e in events if e[2:4] == (machine, kind))

        decision = first_event("L2Cache", "Decide")[0]
        sent, *_, tag = first_event("L2Cache", "Migrate")
        assert sent - decision >= 2 * CLOCK and tag == f"move={old}:{target}"
        lookup, core, *_ = first_event("L1Cache", verdict)
        done = first_event("L2Cache", outcome)[0]
        grant, _, _, _, edge, tag = first_event("L2Cache", "LocalGetXAlone")
        assert edge == ("S>Grant" if cold else "Owned>Grant") and tag == f"req={target}"
        assert first < decision < sent < lookup < done < grant and done < last
        position, device_lines = rank[lookup, addr]
        assert core == target and position == (3 if cold else 0)
        if cold:
            # The only three other ways are the intentionally loaded CXL
            # lines, not accidental conflicts with the stack or instructions.
            assert device_lines == [BASE + i * 4096 + offset for i in (1, 2, 3)]
        writes = [
            t
            for t, _, m, e, *_ in events
            if m == "Port" and e == "WriteReq" and t < grant
        ]
        assert len(writes) == int(cold)
        if cold:
            cmp = first_event("L2Cache", "Cmp")[0]
            assert done < writes[0] < cmp < grant
        before = live[sent, addr, "Migrate"]
        after = live[done, addr, outcome]
        same_set = any((a & 2047) == (addr & 2047) for a in before)
        if case.credits == 3:
            assert after
            if not cold:
                assert len(before) == len(after) == 3
                if slot == 1:
                    assert same_set
        results.append(
            {
                "case": case.name,
                "pa": hex(addr),
                "home": home,
                "old_owner": old,
                "candidate": target,
                "rank": position,
                "cxl_in_candidate_set": " ".join(map(hex, device_lines)),
                "outcome": outcome,
                "decide": decision // CLOCK,
                "probe": sent // CLOCK,
                "lookup": lookup // CLOCK,
                "reply": done // CLOCK,
                "dram_write": writes[0] // CLOCK if writes else "",
                "grant": grant // CLOCK,
                "active_bi_at_probe": " ".join(map(hex, before)),
                "active_bi_at_reply": " ".join(map(hex, after)),
                "same_set_at_probe": int(same_set),
            }
        )
    return results


def control(case):
    def snapshot(base):
        folder = base / case.name
        log = guest(case, base)[0]
        events = re.findall(
            r"^(?:MULTI |MIXED |Exit at tick |.*info: CXL ).*$", log, re.MULTILINE
        )
        stats = {
            k: v
            for k, v in counters((folder / "stats.txt").read_text()).items()
            if not k.startswith("host")
        }
        cfg = (folder / "config.ini").read_text()
        for prefix in (folder, folder.relative_to(ROOT)):
            cfg = cfg.replace(str(prefix) + "/fs/", "/fs/")
        return events, stats, cfg

    assert snapshot(OUT) == snapshot(OUT / "control")


def analyze(case):
    folder = OUT / case.name
    path = folder / "cpu.trace"
    log, va, pa = guest(case, OUT)
    assert (
        "MIXED local_sc=8 pages=16 errors=0" in log and "MIXED settled at tick" in log
    )
    assert (va, pa) == (MAILBOX, BASE)
    stats = counters((folder / "stats.txt").read_text())
    shift = config(case, folder, stats)
    arena, (local_va, local_pa) = pages(log)
    checked, peers = verify_data(path, arena)
    assert checked >= 156 and peers[0] and peers[1]
    packets, port = audit_port(case, log, pa, CLOCK)
    t = Trace(folder, va, pa, shift)
    assert t.clones == 7
    check_sc(t, case, packets)
    ruby = audit_protocol(case, t, packets, CLOCK)
    reservations(case, Trace(folder, local_va, local_pa, shift), t, packets)
    check_link(t.protocol, BASE, CLOCK * case.latency)
    fwd = check_forwards(
        line for line in t.protocol if int(line.split()[7][:-1], 16) >= BASE
    )
    records, live, rank, traffic, owned = routes(path, stats)
    detail = directed(case, arena, records, live, rank, packets)
    totals = controller_stats(folder)
    assert totals["DMA.ReadRequest"] == totals["DMA.Data"]
    assert totals["DMA.WriteRequest"] == totals["DMA.Ack"]
    assert (
        totals["Directory.DeviceAccess::total"]
        == ruby["dma"]
        == totals["DMA.ReadRequest"] + totals["DMA.WriteRequest"]
    )
    assert totals["L2Cache.BI::total"] == ruby["bi"] + ruby["bi_retry"]
    assert totals["L2Cache.Migrate::total"] == owned["migration_started"]
    assert totals["L1Cache.ColdAdopt::total"] == owned["migration_cold"]
    assert (
        totals["L2Cache.FallCold::total"] + totals.get("L2Cache.FallGone::total", 0)
        == owned["migration_fallback"]
    )
    assert totals["Directory.MemoryRequest::total"] == sum(traffic.values())
    control(case)
    results = {
        "case": case.name,
        "rounds": case.rounds,
        "link_cycles": case.latency,
        "depth": case.depth,
        "credits": case.credits,
        "cycles": int(re.search(r"Exit at tick (\d+)", log)[1]) // CLOCK,
        "payloads": len(packets),
        "dma": ruby["dma"],
        "dma_peak": ruby["dma_peak"],
        "bi": ruby["bi"],
        "bi_peak": ruby["bi_peak"],
        "bi_retry": ruby["bi_retry"],
        "blocked": port["blocked"],
        "out_of_order": port["overtakes"],
        "cxl_c2c": fwd["forwards"],
        "cxl_bi_during_c2c": fwd["bi_overlap"],
        "dram_sc_success": 8,
        "cxl_sc_failure": 8,
        "cxl_sc_bi_peak": ruby["sc_peak"],
        "dram_arena_checks": checked,
        "dram_adoptions": owned["migration_accepted"],
        "dram_cold": owned["migration_cold"],
        "dram_fallback": owned["migration_fallback"],
        "dram_repeat": owned["phase_second"] + owned["phase_later"],
        "dram0_reads": traffic[0, "read"],
        "dram0_writes": traffic[0, "write"],
        "dram1_reads": traffic[1, "read"],
        "dram1_writes": traffic[1, "write"],
        "device_reads": traffic[2, "read"],
        "device_writes": traffic[2, "write"],
        "min_stream_stores": ruby["min_host"],
    }
    print("PASS", results, flush=True)
    return results, detail


def main():
    if not __debug__:
        raise SystemExit("Run the audit without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if not args.analyze_only:
        subprocess.run([ROOT / "tools/build-workload", "numa_lru_cxl"], check=True)
    rows, details = [], []
    for case in CASES:
        if not args.analyze_only:
            for trace in (True, False):
                simulate(case, trace)
        result, lines = analyze(case)
        rows.append(result)
        details.extend(lines)
    write_csv(RESULT, rows)
    write_csv(DETAIL, details)


if __name__ == "__main__":
    main()
