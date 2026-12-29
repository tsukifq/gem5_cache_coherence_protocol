#!/usr/bin/env python3
"""Audit a shared Home/LLC for socket-1 DRAM and CXL, with real O3 threads."""

import argparse
import configparser
import hashlib
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from benchmarks import counters
from cpu_regression import check_o3
from cxl_mixed import reservations
from cxl_multi import Packet, Trace, audit_port, check_sc, guest, peak
from numa import CLOCK, VA, replay
from numa import Case as Host
from numa_lru_cxl import BASE, BIN, FLAGS, MAILBOX, SIZE, pages
from numa_lru_verify import PrivateLRU
from numa_migration import write_csv
from numa_owned_audit import audit
from numa_unified_replay import messages, replay_line
from regression import ROOT, controller_stats

OUT = ROOT / ".build/numa-unified"
RESULT = ROOT / "results/numa-unified.csv"
DETAIL = RESULT.with_name("numa-unified-lines.csv")
CONFIG = ROOT / "configs/example/mesi_ex_unified.py"
OFFSET = 1024
POLICIES = ("owned", "migrate", "selective", "lru")


@dataclass(frozen=True)
class Case:
    name: str
    policy: str = "lru"
    xor: bool = False
    latency: int = 20
    depth: int = 8
    credits: int = 64
    rounds: int = 16
    legacy: bool = False
    cores: int = 8
    decision_delay: int = 2
    dma_timeout_ns: int = 10000

    @property
    def migration(self):
        return self.policy != "owned"

    @property
    def decision(self):
        return self.decision_delay if self.policy in ("selective", "lru") else 0

    @property
    def lookup(self):
        return 2 if self.policy == "lru" else 0


CASES = (
    *(Case(("xor-" if x else "") + m, m, x) for x in (False, True) for m in POLICIES),
    Case("pressure", latency=60, depth=16, credits=3, rounds=32),
    Case("fast", latency=1, depth=4),
    Case("legacy", depth=16, latency=60, credits=3, rounds=32, legacy=True),
    # Widen the transient interval for direct BI/decision races.
    Case("decision", depth=16, latency=60, credits=3, decision_delay=40),
)


def simulate(case, trace, out_root=OUT, forward=False):
    out = out_root if trace else out_root / "control"
    out.mkdir(parents=True, exist_ok=True)
    folder = out / case.name
    cmd = [BIN, "-d", folder]
    if trace:
        sources = [
            "global",
            "system.ruby.home1.toBackend",
            "system.ruby.home1.fromBackend",
            "system.ruby.backend2.fromClient",
            "system.ruby.backend2.toClient",
            "system.ruby.home1.responses",
            "system.ruby.sf.deviceResponses",
        ]
        for core in range(8):
            sources.extend(
                (f"system.cpu{core}", f"system.ruby.l0_cntrl{core}.sequencer")
            )
        cmd += [
            f"--debug-flags={FLAGS},RubyQueue",
            "--debug-file=raw.trace",
            "--debug-activate=" + ",".join(sources),
        ]
    cmd += [
        CONFIG,
        "--guest",
        "legacy" if case.legacy else "unified",
        "--policy",
        case.policy,
        f"--rounds={case.rounds}",
        f"--depth={case.depth}",
        f"--credits={case.credits}",
        f"--cxl-latency={case.latency}",
    ]
    if case.xor:
        cmd.append("--xor")
    if case.decision:
        cmd.append(f"--owner-decision-latency={case.decision}")
    if forward:
        cmd.append("--bi-read-forward")
    exe = (
        ROOT / ".build" / ("numa_lru_cxl-rv64" if case.legacy else "numa_unified-rv64")
    )
    sha = hashlib.sha256(exe.read_bytes()).hexdigest()
    path = out / (case.name + ".log")
    with path.open("w") as log:
        p = subprocess.run(
            cmd, stdout=log, stderr=subprocess.STDOUT, timeout=900, check=False
        )
    if (
        p.returncode
        or "errors=0" not in path.read_text()
        or "exiting with last active thread context (code 0)" not in path.read_text()
    ):
        raise RuntimeError(f"Failed {path}: {path.read_text()[-1350:]}")
    assert hashlib.sha256(exe.read_bytes()).hexdigest() == sha
    (folder / "elf.sha256").write_text(sha + "\n")
    print("Traced" if trace else "Control", case.name, flush=True)


def split_trace(folder):
    # Queue debug strings contain the same addr/line notation as ProtocolTrace.
    # Isolate them before feeding the stock LR/SC parser.
    with (
        (folder / "raw.trace").open() as raw,
        (folder / "cpu.trace").open("w") as clean,
        (folder / "queues.trace").open("w") as q,
    ):
        for row in raw:
            if (
                ": system.ruby." in row
                and "LLSC Monitor" not in row
                and ", line " in row
                and ": " in row
            ):
                if "Enqueue arrival_time:" in row:
                    q.write(row)
            else:
                clean.write(row)


def snapshots(case):
    def one(base):
        folder = base / case.name
        log = (base / f"{case.name}.log").read_text()
        assert "exiting with last active thread context (code 0)" in log
        events = re.findall(
            r"^(?:MULTI |MIXED |UNIFIED |Exit at tick |.*info: CXL ).*$",
            log,
            re.MULTILINE,
        )
        values = {
            k: v
            for k, v in counters((folder / "stats.txt").read_text()).items()
            if not k.startswith("host")
        }
        cfg = (folder / "config.ini").read_text()
        for path in (folder, folder.relative_to(ROOT)):
            cfg = cfg.replace(str(path) + "/fs/", "/fs/")
        return events, values, cfg, (folder / "elf.sha256").read_text().strip()

    traced = one(OUT)
    assert traced == one(OUT / "control"), case.name
    return traced[1], traced[3]


def config(case, folder, stats):
    cfg = configparser.ConfigParser(interpolation=None)
    assert cfg.read(folder / "config.ini")
    assert (
        cfg["system.clk_domain"].getint("clock")
        == cfg["system.ruby.clk_domain"].getint("clock")
        == CLOCK
    )
    assert cfg["system"].getint("cache_line_size") == 64
    assert sum(s.get("type") == "L2Cache_Controller" for s in cfg.values()) == 2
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
        assert l1.getint("cxl_start") == 0 and l1.getboolean("read_downgrade")
        assert l1.getboolean("owner_migration") == case.migration
        assert l1.getint("lru_latency") == case.lookup and l1.getboolean(
            "lru_owner_migration"
        ) == bool(case.lookup)
        assert all(
            cpu[k].startswith(l0["sequencer"] + ".in_ports")
            for k in ("dcache_port", "icache_port")
        )
        for mem, cap, assoc in [
            (l0["Icache"], 4096, 2),
            (l0["Dcache"], 4096, 2),
            (l1["cache"], 8192, 4),
        ]:
            cache = cfg[mem]
            assert cache.getint("size") == cap and cache.getint("assoc") == assoc
            assert cache.getboolean("xor_index") == bool(case.xor and assoc == 4)
            assert cfg[cache["replacement_policy"]]["type"] == "LRURP"
        assert stats[f"system.cpu{i}.commitStats0.numInsts"] > 0
    for i, region in enumerate(ranges):
        dr = cfg[f"system.ruby.backend{i}"]
        assert dr.getint("version") == i and dr["addr_ranges"] == region
        assert dr["memory_out_port"] == f"system.mem_ctrls{i}.port"
        dram = cfg[cfg[f"system.mem_ctrls{i}"]["dram"]]
        assert dram["range"] == region and dram.getint("tCK") == 1250
    for i, region in enumerate((ranges[0], f"{SIZE}:{3 * SIZE}")):
        h = cfg[f"system.ruby.home{i}"]
        assert h["addr_ranges"] == cfg[h["directory"]]["addr_ranges"] == region
        assert h.getint("version") == i and h.getboolean("use_cxl") == bool(i)
        assert (
            h.getboolean("shared_c2c")
            and h.getboolean("local_c2c")
            and h.getboolean("owned")
        )
        assert h.getboolean("owner_migration") == case.migration
        assert h.getboolean("selective_owner_migration") == bool(case.decision)
        assert h.getboolean("lru_owner_migration") == bool(case.lookup)
        assert h.getint("owner_decision_latency") == case.decision
        assert h.getint("backend_latency") == (case.latency if i else 1)
        assert (
            cfg[h["L2cache"]].getint("size") == 32768
            and cfg[h["L2cache"]].getint("assoc") == 8
        )
    sf = cfg["system.ruby.sf"]
    assert (
        sf.getint("cxl_latency") == case.latency
        and cfg[sf["directory"]]["addr_ranges"] == ranges[2]
    )
    assert sf["fromHost"] == h["toBackend"] and sf["toHost"] == h["fromBackend"]
    assert cfg["system.ruby.backend1"]["fromLocal"] == h["toLocal"]
    assert cfg["system.ruby.backend1"]["toLocal"] == h["fromLocal"]
    assert sf["toBackend"] == cfg["system.ruby.backend2"]["fromClient"]
    assert sf["fromHost"] == cfg["system.ruby.backend2"]["cxlHostWrites"]
    assert sf["fromBackend"] == cfg["system.ruby.backend2"]["toClient"]
    net = cfg["system.ruby.network"]
    hubs = net["routers"].split()[:2]
    endpoints = [cfg[k] for k in net["ext_links"].split()]
    links = [cfg[k] for k in net["int_links"].split()]
    assert net["topology"] == "DualSocket" and len(links) == 48 and len(endpoints) == 23
    for i in range(2):
        cross = links[-2 + i]
        assert (cross["src_node"], cross["dst_node"]) == (hubs[i], hubs[1 - i])
        assert cross.getint("latency") == 20 and cross.getint("bandwidth_factor") == 16
    for i, ep in enumerate(endpoints):
        node = ep["ext_node"].removeprefix("system.ruby.")
        hub = hubs[int(i >= 10)]
        if i >= 20:
            assert node == ("backend2", "dma_cntrl0", "sf")[i - 20]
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


def published(seq, lane):
    return b"".join(
        (
            (0xA5000000 + seq * 16 + lane) << 32
            | (0x1F000000 + seq * 256 + lane * 16 + i)
        ).to_bytes(8, "little")
        for i in range(8)
    )


def device(case, log):
    # Validate each word, independently of the XOR reduction (which can
    # cancel equal errors in two lanes). Retry must keep the same index.
    r = case.rounds
    assert (
        f"UNIFIED PASS threads=8 rounds={r} local_sc={4 * r} cxl_fail={4 * (r // 2)} errors=0"
        in log
    )
    for i in range(8):
        assert (
            log.count(
                f"UNIFIED core={i} passes={r} local_sc={r if i >= 4 else 0} cxl_fail={r // 2 if i < 4 else 0} errors=0"
            )
            == 1
        )
    seq = prev = 0
    done = True
    stats = Counter()
    packets = []
    for kind, raw in re.findall(
        r"CXL (command|batch|issued|blocked|returned|complete) (.*)", log
    ):
        f = {k: int(v, 0) for k, v in (w.split("=") for w in raw.split())}
        if kind == "command":
            assert done
            seq += 1
            done = False
            stop = seq == r + 1
            read = bool(seq % 2)
            seed = 0 if read or stop else 0x66000000 + 16 * seq
            assert f["PA"] == BASE + OFFSET and f["value"] == seed
            assert f["op"] == (5 if stop else 6 if read else 8) and f["count"] == (
                1 if stop else 4
            )
            active = {}
            ready = idx = checksum = 0
        assert seq == f["id"] and not done
        if kind == "command":
            continue
        if kind == "complete":
            assert not active and idx == (0 if stop else 4)
            assert f["value"] == (checksum if read or stop else seed + 3)
            done = True
            continue
        tick = f["tick"]
        assert not stop and tick >= prev
        prev = tick
        if kind == "batch":
            assert not ready and f["lanes"] == 4
            ready = tick
            continue
        lane = f["index"]
        off = OFFSET + 64 * lane
        assert 0 <= lane < 4 and ready and f["PA"] == BASE + off + (0 if read else 4)
        if kind == "returned":
            p = active.pop(lane)
            assert p.issued < tick <= p.issued + case.dma_timeout_ns * CLOCK
            p.returned = tick
            value = (
                int.from_bytes(published(seq, lane)[:8], "little")
                if read
                else seed + lane
            )
            assert f["value"] == value
            checksum ^= value
            stats["overtakes"] += any(
                other.issued < p.issued for other in active.values()
            )
            continue
        assert idx == lane and len(active) < case.depth
        if kind == "blocked":
            stats["blocked"] += 1
            continue
        assert (
            f["ready"] == ready
            and f["size"] == (8 if read else 4)
            and bool(f["read"]) == read
        )
        idx += 1
        active[lane] = Packet(seq, lane, off, read, tick)
        packets.append(active[lane])
    assert done and seq == r + 1 and len(packets) == r * 4
    assert bool(stats["blocked"]) == (case.credits < min(4, case.depth))
    return packets, stats


def mapping(log):
    def pairs(key):
        return [
            (int(v, 16), int(p, 16))
            for v, p in re.findall(key + r" VA=(\w+) PA=(\w+)", log)
        ]

    arena = pairs("NUMA page")
    assert len(arena) == len({p for _, p in arena}) == 32
    for i, (v, p) in enumerate(arena):
        assert v == VA + 4096 * i and not p % 4096 and p // SIZE == i // 16
        if i >= 16:
            assert p == SIZE + 4096 * (i - 16)
    assert pairs("MIXED cxl") == [
        (MAILBOX + 4096 * i, BASE + 4096 * i) for i in range(16)
    ]
    return dict(arena)


def host_data(path, arena, case):
    blocks = {}
    count = Counter()
    pending = None
    with path.open() as stream:
        for row in stream:
            if row.startswith("LINK "):
                _, _, _hub, _, size, peer = row.split()
                count["cross_bytes"] += int(size)
                count["cross_c2c"] += int(peer)
            elif row.startswith("TIER "):
                _, done, _, c, v, p, n, write, _ = row.split()
                assert pending is None
                pending = (done, c, v, p, n, write)
            elif row.startswith("VERSION "):
                _, t, c, v, p, n, op, ok, amo, before, payload, after = row.split()
                assert (
                    ok == "1"
                    and amo == "0"
                    and op in ("LD", "ST", "Load_Linked", "Store_Conditional")
                )
                wr = op in ("ST", "Store_Conditional")
                assert pending == (t, c, v, p, n, str(int(wr)))
                pending = None
                va, pa = int(v, 16), int(p, 16)
                assert pa == arena[va & ~4095] + va % 4096
                off = pa % 64
                block = blocks.setdefault(pa & ~63, bytearray(64))
                data = bytes.fromhex(payload)
                assert 0 < len(data) == int(n) <= 64 - off and before == block.hex()
                if wr:
                    block[off : off + len(data)] = data
                else:
                    assert block[off : off + len(data)] == data
                assert after == block.hex()
                count["versions"] += 1
                if op in ("Load_Linked", "Store_Conditional"):
                    lane = int(c) - 4
                    count[op, lane] += 1
                    assert 0 <= lane < 4 and pa == SIZE + 0x300 + 64 * lane
                    assert (
                        int.from_bytes(data, "little")
                        == (0x91000000 if wr else 0x90000000)
                        + 16 * count[op, lane]
                        + lane
                    )
    assert pending is None and count["cross_bytes"]
    if not case.legacy:
        for lane in range(4):
            assert (
                count["Load_Linked", lane]
                == count["Store_Conditional", lane]
                == case.rounds
            )
    return count


def routes(path, case, stats):
    dram = defaultdict(list)
    cxl = defaultdict(list)
    ports = Counter()
    rank = {}
    lru = PrivateLRU(path) if case.lookup else None
    with path.open() as stream:
        for row in stream:
            if row.startswith("PORT "):
                _, t, port, a, rd, sender = row.split()
                addr = int(a, 16) & ~63
                assert int(port) == int(sender) == addr // SIZE < 3
                kind = "read" if int(rd) else "write"
                ports[int(port), kind] += 1
                (cxl if addr >= BASE else dram)[addr].append(
                    (int(t), int(port), "Port", kind.title() + "Req", "", "")
                )
                continue
            if ", line " not in row or " Seq " in row:
                continue
            t, n, m, e, edge, _, _, a, *tags = row.split()
            tick, node, addr = int(t), int(n), int(a[:-1], 16)
            assert 0 <= addr < 3 * SIZE and not addr % 64
            before, after = edge.split(">")
            if m == "L2Cache":
                assert node == min(1, addr // SIZE)
            if m == "Directory":
                assert node == addr // SIZE
                if node == 1:
                    assert e in ("LocalRequest", "LocalResponse")
                    e = e.replace("Local", "Memory")
                else:
                    assert not e.startswith("Local")
            if m == "L1Cache" and lru:
                probe = lru.visit(row)
                if probe:
                    rank[addr, tick] = probe[-1]
            if addr < BASE:
                assert m not in ("DMA", "SnoopFilter") and e not in (
                    "BI",
                    "HoldBI",
                    "DeviceAccess",
                )
                assert "BI" not in edge and "Recall" not in edge
            if m == "L0Cache" and before == after and e != "Fwd_GETS":
                continue
            (cxl if addr >= BASE else dram)[addr].append(
                (tick, node, m, e, edge, tags[0] if tags else "")
            )
    for i in range(3):
        for kind in ("read", "write"):
            assert ports[i, kind] == stats[f"system.mem_ctrls{i}.{kind}Reqs"]
    totals = Counter()
    options = {
        "owner_migration": case.migration,
        "decision_latency": case.decision,
        "lru_latency": case.lookup,
    }
    for addr, events in dram.items():
        try:
            replay(
                Host("cxl"),
                addr // SIZE,
                events,
                totals,
                owned=True,
                local_c2c=True,
                **options,
            )
        except AssertionError as exc:
            raise AssertionError(f"DRAM replay failed at {addr:#x}") from exc
    owned = audit(
        dram, 0, 2_000_000_000, phases=True, release_delays=case.migration, **options
    )
    return cxl, ports, rank, owned


def correlate(lines, packets):
    # Ruby's sequencer permits a single in-flight transaction per line.
    # Its response PacketQueue serializes callback ties at one per tick.
    active = {}
    intervals = []
    issued = {}
    cursor = complete = prev = 0
    for row in lines:
        f = row.split()
        if f[2] != "DMA":
            continue
        t, addr, e = int(f[0]), int(f[7][:-1], 16), f[3]
        assert int(f[1]) == 0 and addr >= BASE
        if e in ("ReadRequest", "WriteRequest"):
            assert addr not in active
            packet = None
            if addr - BASE in (0, 64):
                assert not active and e == (
                    "ReadRequest" if addr == BASE else "WriteRequest"
                )
                if addr != BASE:
                    complete += 1
                    assert all(p.returned < t for p in packets if p.seq == complete)
            else:
                packet = packets[cursor]
                cursor += 1
                assert (
                    packet.seq == complete + 1
                    and packet.off == addr - BASE
                    and packet.read == (e == "ReadRequest")
                )
                assert packet.issued + CLOCK == t
            active[addr] = t, packet
            issued[addr, t] = packet
        else:
            assert e in ("Data", "Ack")
            start, packet = active.pop(addr)
            prev = max(t, prev) + 1
            if packet:
                assert packet.returned == prev and packet.read == (e == "Data")
                intervals.append((start, t))
    assert not active and cursor == len(packets) and complete == packets[-1].seq + 1
    return issued, peak(intervals)


def directed(case, packets, lines, detail, t, local):
    assert len(local.sc) == 4 * case.rounds and not t.sc
    assert len(t.lrsc) == len(local.lrsc) == 4
    assert len(detail) == len(packets)
    rows = []
    for p in packets:
        lane = p.index
        addr = BASE + p.off
        d = detail[p.seq, lane]
        assert d["old_owner"] == lane + 4
        assert d["full_line"] == published(p.seq, lane)
        expected = bytearray(d["full_line"])
        if not p.read:
            expected[4:8] = (0x66000000 + 16 * p.seq + lane).to_bytes(4, "little")
        assert d["backing"] == expected
        migrated = "adopt_tick" in d
        if migrated:
            assert d["new_owner"] == lane and d["adopt_tick"] <= d["bi_tick"]
        if d["writeback"] == "BIRspData":
            assert d["reply"] == "BIRspData" and d["bi_state"] == "Owned"
            assert d["recall_owner"] == (lane if migrated else lane + 4)
            assert d["sf_reply_tick"] < d["wb_done"] <= d["grant"]
        else:
            assert d["writeback"] == "MemWrShared" and d["owner_put_tick"] < d["grant"]
            if not p.read:
                assert d["reply"] == "BIRspI"
        if d.get("arrival_state") == "Migrating":
            assert d["migrate_tick"] <= d["arrival"] <= d["adopt_tick"] <= d["bi_tick"]
        # Local control must span this DMA. BI must not disturb it.
        key = 4 + lane, 0x300 + 64 * lane
        assert len(local.lrsc[key]) == len(local.monitor[key]) == case.rounds
        lr, sc, empty = local.lrsc[key][p.seq - 1]
        assert (
            not empty
            and lr <= local.monitor[key][p.seq - 1] < p.issued < p.returned < sc
        )
        done, result = local.sc[(sc, *key)]
        assert sc < done and result == "Done" and (done, *key) in local.accepted
        assert not any(
            (cpu, off) == key and lr <= tick <= done
            for tick, cpu, off in local.cleared | local.snoops | local.locked
        )
        cxl_lr = inv = cxl_sc = None
        if not p.read:
            key = lane, p.off
            assert len(t.lrsc[key]) == len(t.monitor[key]) == case.rounds // 2
            cxl_lr, cxl_sc, empty = t.lrsc[key][p.seq // 2 - 1]
            assert (
                empty
                and cxl_lr
                <= t.monitor[key][p.seq // 2 - 1]
                < p.issued
                < p.returned
                < cxl_sc
            )
            [inv] = [
                tick
                for tick, core, m, e, edge, _ in lines[addr]
                if d["bi_tick"] <= tick <= d["reply_tick"]
                and core == lane
                and m == "L0Cache"
                and e == "InvElse"
                and edge == "S>I"
            ]
            assert (inv, *key) in t.cleared & t.snoops & t.locked
            assert not any(
                cpu == lane and off == p.off and cxl_lr < tick < inv
                for tick, cpu, off in t.cleared
            )
        row = {
            "case": case.name,
            "seq": p.seq,
            "lane": lane,
            "pa": hex(addr),
            "op": "read" if p.read else "write",
            "issued": p.issued,
            "returned": p.returned,
            "local_lr": lr,
            "local_sc": sc,
            "cxl_lr": cxl_lr,
            "cxl_inv": inv,
            "cxl_sc": cxl_sc,
        }
        for k in (
            "dirty_tick",
            "old_owner",
            "decide_tick",
            "migrate_tick",
            "probe_tick",
            "lru_rank",
            "adopt_tick",
            "new_owner",
            "owner_put_tick",
            "bi_sent",
            "arrival",
            "arrival_state",
            "retries",
            "bi_tick",
            "bi_state",
            "recall_owner",
            "reply_tick",
            "sf_reply_tick",
            "reply",
            "wb_done",
            "writeback",
            "grant",
            "done",
        ):
            row[k] = d.get(k)
        row.update(host_line=d["full_line"].hex(), memory_line=d["backing"].hex())
        rows.append(row)
    return rows


def analyze(case):
    folder = OUT / case.name
    stats, sha = snapshots(case)
    log = (OUT / f"{case.name}.log").read_text()
    assert "MIXED settled at tick" in log
    shift = config(case, folder, stats)
    path = folder / "cpu.trace"
    arena = mapping(log)
    h = host_data(path, arena, case)
    t = Trace(folder, MAILBOX, BASE, shift)
    assert t.clones == 7
    lines, ports, rank, dram = routes(path, case, stats)
    if case.legacy:
        # The earlier Trace helper only knows RecallS and RecallO.
        # Count additional invalidations exclusively within a dirty recall.
        for addr, events in lines.items():
            recalling = False
            for tick, core, machine, event, edge, _ in events:
                if machine == "L2Cache":
                    recalling = edge.split(">")[1] in ("RecallOwned", "RecallPark")
                if recalling and machine == "L0Cache" and event == "InvElse":
                    t.invalidations[core, addr - BASE].append((tick, edge))
        _, va, pa = guest(case, OUT)
        assert (va, pa) == (
            MAILBOX,
            BASE,
        ) and "MIXED local_sc=8 pages=16 errors=0" in log
        _, (local_va, local_pa) = pages(log)
        local = Trace(folder, local_va, local_pa, shift)
        packets, port = audit_port(case, log, BASE, CLOCK)
        check_sc(t, case, packets)
        reservations(case, local, t, packets)
    else:
        local = Trace(folder, VA + 65536, SIZE, shift)
        packets, port = device(case, log)
    issued, dma_peak = correlate(t.protocol, packets)
    wires = messages(folder, case)
    c = Counter()
    intervals = []
    detail = {}
    assert set(wires) == set(lines)
    for addr, events in lines.items():
        try:
            replay_line(
                addr, events, wires[addr], case, issued, rank, c, intervals, detail
            )
        except Exception as exc:
            raise AssertionError(f"{case.name} CXL replay failed at {addr:#x}") from exc
    rows = [] if case.legacy else directed(case, packets, lines, detail, t, local)
    total = controller_stats(folder)
    assert total["DMA.ReadRequest"] == total["DMA.Data"]
    assert total["DMA.WriteRequest"] == total["DMA.Ack"]
    assert total["Directory.DeviceAccess::total"] == c["dma"] == len(issued)
    assert total["DMA.ReadRequest"] + total["DMA.WriteRequest"] == len(issued)
    assert total["Directory.MemoryRequest::total"] + total[
        "Directory.LocalRequest::total"
    ] == sum(ports.values())
    assert (
        total["SnoopFilter.MemoryData"] == ports[2, "read"]
        and total["SnoopFilter.MemoryAck"] == ports[2, "write"]
    )
    assert (
        total["L2Cache.BI::total"]
        == c["BI"]
        == len(intervals)
        == c["BIRspData"] + c["BIRspI"] + c["Retry"]
    )
    assert total.get("L2Cache.HoldBI::total", 0) == c["HoldBI"]
    for k in ("BIRspData", "BIRspI", "Retry"):
        assert total.get("SnoopFilter." + k, 0) == c[k]
    assert total.get("SnoopFilter.MemWrShared", 0) == c["MemWrShared"]
    assert total.get("SnoopFilter.MemClnShared", 0) == c["MemClnShared"]
    assert (
        total.get("L2Cache.Migrate::total", 0)
        == dram.get("migration_started", 0) + c["Migrate"]
    )
    assert (
        total.get("L2Cache.Adopted::total", 0)
        == dram.get("migration_accepted", 0) + c["Adopted"]
    )
    bi_peak = peak(intervals)
    assert bi_peak > 1 and dma_peak > 1
    if not case.legacy:
        assert c["DirtyOwner"] == len(packets)
        assert bool(c["Adopted"]) == case.migration
    held_writes = sum(
        r["op"] == "write" and r["arrival_state"] == "Migrating" for r in rows
    )
    if case.name == "pressure":
        assert held_writes and port["blocked"]
    if case.name == "decision":
        assert c["held_Deciding"] and held_writes and port["blocked"]
    result = {
        "case": case.name,
        "policy": case.policy,
        "xor": int(case.xor),
        "rounds": case.rounds,
        "latency": case.latency,
        "depth": case.depth,
        "credits": case.credits,
        "decision_cycles": case.decision,
        "lookup_cycles": case.lookup,
        "cycles": int(re.search(r"Exit at tick (\d+)", log)[1]) // CLOCK,
        "cpu0_cycles": stats["system.cpu0.numCycles"],
        "payloads": len(packets),
        "dma": c["dma"],
        "dma_peak": dma_peak,
        "blocked": port["blocked"],
        "overtakes": port["overtakes"],
        "bi": c["BIRspI"] + c["BIRspData"],
        "bi_peak": bi_peak,
        "bi_retry": c["Retry"],
        "bi_max_cycles": max(b - a for a, b in intervals) // CLOCK,
        "bi_with_data": c["BIRspData"],
        "bi_held": c["HoldBI"],
        "held_migrating": c["held_Migrating"],
        "held_deciding": c["held_Deciding"],
        "held_migrating_sc": held_writes,
        "cxl_dirty_shared": c["DirtyOwner"],
        "cxl_clean_release": c["CleanRelease"],
        "cxl_shared_wb": c["OwnerPut"],
        "cxl_migrate": c["Migrate"],
        "cxl_adopt": c["Adopted"],
        "cxl_park_data": c["ParkData"],
        "dram_migrate": dram.get("migration_started", 0),
        "dram_adopt": dram.get("migration_accepted", 0),
        "dram0_reads": ports[0, "read"],
        "dram0_writes": ports[0, "write"],
        "dram1_reads": ports[1, "read"],
        "dram1_writes": ports[1, "write"],
        "cxl_reads": ports[2, "read"],
        "cxl_writes": ports[2, "write"],
        "cross_bytes": h["cross_bytes"],
        "cross_c2c": h["cross_c2c"],
        "dram_versions": h["versions"],
        "dram_sc_ok": len(local.sc),
        "cxl_sc_fail": sum(map(len, t.lrsc.values())),
        "elf_sha256": sha,
    }
    print(
        case.name,
        "PASS",
        result["cycles"],
        "cycles",
        result["bi"],
        "BI",
        result["held_migrating_sc"],
        "held during SC window",
        flush=True,
    )
    return result, rows


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    if not args.analyze_only:
        for workload in ("numa_unified", "numa_lru_cxl"):
            subprocess.run([ROOT / "tools/build-workload", workload], check=True)

        def run(c):
            simulate(c, True)
            split_trace(OUT / c.name)
            simulate(c, False)

        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(run, CASES))
    results = []
    rows = []
    for c in CASES:
        result, detail = analyze(c)
        results.append(result)
        rows.extend(detail)
    assert len({r["elf_sha256"] for r in results if r["case"] != "legacy"}) == 1
    write_csv(RESULT, results)
    write_csv(DETAIL, rows)


if __name__ == "__main__":
    main()
