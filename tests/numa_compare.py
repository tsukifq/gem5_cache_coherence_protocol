#!/usr/bin/env python3
"""Compare two native MESI clusters and address-homed MESI_Ex on dual DRAM."""

import argparse
import configparser
import csv
import hashlib
import json
import re
import struct
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from benchmarks import CASES, ENTRY, counters, roi_stats
from regression import GEM5, ROOT
from tier_bench import LENGTH

OUT = ROOT / ".build/dualbench"
RESULT = ROOT / "results/o3-numa.csv"
NATIVE, EX = "MESI_Three_Level", "MESI_Ex"
PROTOCOLS = (NATIVE, EX)
CLOCK, SPLIT, BASE = 1000, 64 << 20, 0x40000000


def guest(case):
    return ROOT / f".build/numa-{case}-rv64"


def run(
    job,
    *,
    loader=False,
    root=OUT,
    local_c2c=None,
    trace_enabled=True,
    index_mode=None,
    owned=False,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
    ignore_veto=False,
):
    protocol, case = job
    out = (root / "loader" if loader else root) / protocol / case
    out.mkdir(exist_ok=True, parents=True)
    size, rounds = CASES[case]
    digest = hashlib.sha256(guest(case).read_bytes()).hexdigest()
    binary = GEM5 / f"build/RISCV_{protocol}/gem5.debug"
    cmd = [
        binary,
        "-d",
        out,
        "--debug-flags=SyscallBase,TierRequests,NumaTransactions",
        "--debug-file=events.trace",
        ENTRY,
        "--binary",
        guest(case),
        "--num-sockets=2",
        "-n",
        "8",
        "--memory-mode=local",
        "--cpu-type=RiscvO3CPU",
        "--mem-type=DDR3_1600_8x8",
        "--mem-size=64MiB",
        "--socket-link-latency=20",
        "--l2_size=32KiB",
        "--snapshot-roi",
        f"--benchmark-size={size}",
        f"--rounds={rounds}",
        "--abs-max-tick=20000000000",
        "--num-clusters=2" if protocol == NATIVE else "--shared-c2c",
    ]
    if local_c2c is not None:
        assert protocol == EX
        cmd[3] += ",ProtocolTrace,NumaVersions"
        cmd.extend(
            ["--read-downgrade", "--local-c2c" if local_c2c else "--no-local-c2c"]
        )
    elif protocol == EX:
        # Preserve the published comparison with the native protocol.
        cmd.extend(["--no-read-downgrade", "--no-local-c2c"])
    if owned:
        assert local_c2c is True and protocol == EX
        cmd.append("--owned")
    if owner_migration:
        assert owned
        cmd.append("--owner-migration")
    if decision_latency:
        assert owner_migration and decision_latency > 0
        cmd.extend(
            [
                "--lru-owner-migration"
                if lru_latency
                else "--selective-owner-migration",
                f"--owner-decision-latency={decision_latency}",
            ]
        )
    if lru_latency:
        assert decision_latency and lru_latency > 0
        cmd.append(f"--lru-latency={lru_latency}")
    if ignore_veto:
        assert lru_latency
        cmd.append("--lru-ignore-veto")
    if index_mode is not None:
        assert local_c2c is True and index_mode in ("baseline", "xor", "extra")
        if index_mode != "baseline":
            cmd.append("--l1-xor-index")
        if index_mode == "extra":
            cmd.append("--l1-index-extra-cycle")
        if not loader and trace_enabled:
            cmd[3] += ",RubyQueue"
            cmd.insert(
                5,
                "--debug-activate=global,system.ruby.home0,system.ruby.home1,system.cpu0,"
                "system.ruby.network.int_links40.buffers0,system.ruby.network.int_links41.buffers0",
            )
            if lru_latency:
                cmd[5] += "".join(
                    f",system.ruby.l1_cntrl{i}.responseToL2" for i in range(8)
                )
    if loader:
        cmd[3:5] = ["--debug-flags=MMU,RubySystem", "--debug-file=images.trace"]
        cmd.append("--initialize-only")
    elif not trace_enabled:
        del cmd[3:5]
    print("Mapping" if loader else "Running", protocol, case, flush=True)
    with (out / "run.log").open("w") as log:
        p = subprocess.run(
            cmd, stdout=log, stderr=subprocess.STDOUT, timeout=4200, check=False
        )
    log = (out / "run.log").read_text()
    if p.returncode or (
        not loader and ("NUMA settled" not in log or "errors=0" not in log)
    ):
        raise RuntimeError(f"{out} failed\n{log[-1400:]}")
    if hashlib.sha256(guest(case).read_bytes()).hexdigest() != digest:
        raise RuntimeError(f"Guest changed while running {out}")
    (out / "elf.sha256").write_text(digest + "\n")
    print("Finished", protocol, case, flush=True)


def config(out, protocol, case, final, *, l0_latency=2):
    from numa import Case, topology

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(out / "config.ini")
    native = protocol == NATIVE
    topology(Case(case), out, final, native=native)
    kinds = Counter(section.get("type") for section in cfg.values())
    assert all(
        kinds[k] == 8
        for k in (
            "L0Cache_Controller",
            "L1Cache_Controller",
            "BaseO3CPU",
            "RubySequencer",
        )
    )
    assert kinds["RubyCache"] == 26 and kinds["DRAMInterface"] == 2
    assert (
        cfg["system"]["mem_mode"] == "timing"
        and cfg["system"].getint("cache_line_size") == 64
    )
    assert cfg["system.ruby.network"].getint("control_msg_size") == 8
    proc = cfg[cfg["system.cpu0"]["workload"]]
    assert proc["cmd"].rsplit(" ", 3) == [str(guest(case)), "8", *map(str, CASES[case])]
    driver = cfg[proc["drivers"]]
    assert driver["filename"] == "numa" and driver["placement"] == "numa"
    for section in cfg.values():
        kind = section.get("type")
        if kind in ("L0Cache_Controller", "L1Cache_Controller", "L2Cache_Controller"):
            assert section.getint("transitions_per_cycle") == 32
        if kind == "RubyCache":
            assert cfg[section["replacement_policy"]]["type"] == "LRURP"
            assert section.getint("start_index_bit") == 6
            assert (
                section.getint("tagAccessLatency")
                == section.getint("dataAccessLatency")
                == 1
            )
            assert not section.getboolean("resourceStalls")
        if kind in (
            "BaseO3CPU",
            "RubySequencer",
            "MemCtrl",
            "DRAMInterface",
            "Directory_Controller",
            "L0Cache_Controller",
            "L1Cache_Controller",
            "L2Cache_Controller",
            "SimpleNetwork",
        ):
            assert cfg[section["clk_domain"]].getint("clock") == CLOCK, section.name
    for i in range(8):
        l0, l1 = (cfg[f"system.ruby.l{j}_cntrl{i}"] for j in (0, 1))
        assert not l0.getboolean("enable_prefetch")
        assert cfg[l0["sequencer"]]["dcache"] == l0["Dcache"]
        assert (
            l0.getint("request_latency") == l0.getint("response_latency") == l0_latency
        )
        assert l1.getint("l1_request_latency") == l1.getint("l1_response_latency") == 2
        assert l1.getint("to_l2_latency") == 1
        for c, size, ways in (
            (l0["Icache"], 4096, 2),
            (l0["Dcache"], 4096, 2),
            (l1["cache"], 8192, 4),
        ):
            assert cfg[c].getint("size") == size and cfg[c].getint("assoc") == ways
    for i in range(2):
        llc = cfg[f"system.ruby.l2_cntrl{i}" if native else f"system.ruby.home{i}"]
        assert cfg[llc["L2cache"]].getint("assoc") == 8
        if native:
            assert all(
                llc.getint(k) == 2
                for k in ("l2_request_latency", "l2_response_latency", "to_l1_latency")
            )
        else:
            assert llc.getint("home_latency") == 2
    return cfg


def same_machine(ref, cfg):
    # Compare the realized CPU pipeline, DRAM timings, routers, bandwidths
    # and routing edges. Leaf controller names differ across protocols.
    for key in ref:
        if key.startswith("system.mem_ctrls") or re.match(
            r"system\.cpu\d+($|\.(?!workload))", key
        ):
            expected = dict(ref[key])
            if re.fullmatch(r"system.mem_ctrls[01]", key):
                expected["port"] = expected["port"].replace(".dir_cntrl", ".backend")
            assert expected == dict(cfg[key]), key
        if key.startswith("system.ruby.network"):

            def fields(section):
                return {
                    k: v
                    for k, v in section.items()
                    if k not in ("ext_node", "in_port", "out_port")
                }

            assert fields(ref[key]) == fields(cfg[key]), key


def placement(log, case):
    size = LENGTH[case]
    begin = BASE + 65536 - size // 2
    assert re.findall(r"^ARENA base=(\w+) bytes=(\d+)$", log, re.MULTILINE) == [
        (hex(begin), str(size))
    ]
    pairs = re.findall(r"NUMA page VA=(\w+) PA=(\w+)", log)
    pages = {int(v, 16): int(p, 16) for v, p in pairs}
    assert len(pairs) == len(set(pages.values())) == 32
    assert set(pages) == set(range(BASE, BASE + 131072, 4096))
    for va, pa in pages.items():
        assert pa % 4096 == 0 and pa // SPLIT == (va - BASE) // 65536
    lines = {pages[va & ~4095] + va % 4096 for va in range(begin, begin + size, 64)}
    assert len(lines) == size // 64 and sum(p < SPLIT for p in lines) == size // 128
    return pages, lines


def trace(out, protocol, start, end, pages, lines, code):
    """Index remote reads at acceptance, independently of cache hits or retries."""
    roi, full = Counter(), Counter()
    origin, active, touched = {}, set(), set()
    clones = 0
    for line in (out / "events.trace").open():
        if "NUMA_ORIGIN " in line:
            marker, tick, addr, core = line.split()[-4:]
            addr, core = int(addr, 16), int(core)
            assert (
                protocol == EX
                and marker == "NUMA_ORIGIN"
                and 0 <= core < 8
                and addr not in origin
            )
            origin[addr] = int(tick), core // 4
        elif line.startswith("PORT "):
            _, tick, port, addr, read, sender = line.split()
            addr, tick, port = int(addr, 16), int(tick), int(port)
            assert 0 <= port < 2 and addr // SPLIT == port and addr % 64 == 0
            op = "reads" if int(read) else "writes"
            r = f"{op}{port}"
            full[r] += 1
            if op == "reads":
                if protocol == NATIVE:
                    # In native qf_queueMemoryFetchRequest, Sender is the
                    # requesting cluster-local LLC. Other cores can merge.
                    src = int(sender)
                    assert src in (0, 1)
                else:
                    issued, src = origin.pop(addr)
                    assert issued < tick and int(sender) == port
                remote = src != port
                full[f"remote_from{src}"] += remote
            if start < tick <= end:
                roi[r] += 1
                if op == "reads":
                    roi[f"remote_from{src}"] += remote
                    if addr in lines:
                        roi["array_dram_reads"] += 1
                        roi["array_remote_dram_reads"] += remote
                    elif addr in code:
                        roi["code_dram_reads"] += 1
                        roi["code_remote_dram_reads"] += remote
        elif line.startswith("LINK "):
            _, tick, hub, vnet, size, peer = line.split()
            tick, hub, vnet, size, peer = map(int, (tick, hub, vnet, size, peer))
            assert size in (8, 72) and hub in (0, 1) and vnet in (0, 1, 2)
            assert not peer or (size == 72 and protocol == EX and vnet == 1)
            for c in (full, roi) if start < tick <= end else (full,):
                c[f"packets{hub}"] += 1
                c[f"bytes{hub}"] += size
                c[f"payload{hub}"] += size - 8
                c[f"vnet{vnet}_{hub}"] += 1
                c[f"c2c{hub}"] += peer
        elif line.startswith("TIER "):
            _, done, issued, core, va, pa, size, write, merged = line.split()
            done, issued, core, va, pa, size = (
                int(done),
                int(issued),
                int(core),
                int(va, 16),
                int(pa, 16),
                int(size),
            )
            assert (
                0 <= core < 8 and pa == pages[va & ~4095] + va % 4096 and issued <= done
            )
            if issued < start or done > end or (pa & ~63) not in lines:
                continue
            assert ((pa + size - 1) & ~63) in lines
            active.add(core)
            touched.add(pa & ~63)
            remote = core // 4 != pa // SPLIT
            roi["array_packets"] += 1
            roi["array_remote_packets"] += remote
            roi["array_merged"] += int(merged)
            if not int(write):
                kind = "remote" if remote else "local"
                roi[f"{kind}_loads"] += 1
                roi[f"{kind}_load_ticks"] += done - issued
        elif "Calling clone(" in line:
            clones += 1
    assert not origin and clones == 7 and len(active) == 8 and touched == lines, (
        len(origin),
        clones,
        active,
        len(touched),
        len(lines),
    )
    return roi, full


def event(s, key):
    name = "system.ruby." + key
    return s.get(name + "::total", s.get(name, 0))


def memory_activity(s):
    # Read requests and DRAM commands are different observation points.
    # A pending write may satisfy a read. Commands can also cross ROI markers.
    totals = Counter()
    for i in range(2):
        prefix = f"system.mem_ctrls{i}."
        accepted = s[prefix + "readReqs"]
        assert accepted == s[prefix + "readBursts"]
        forwarded = s.get(prefix + "servicedByWrQ", 0)
        assert 0 <= forwarded <= accepted
        totals["wrq_forwarded"] += forwarded
        for op, direction in (("read", "Read"), ("write", "Written")):
            bursts = s[prefix + f"dram.{op}Bursts"]
            assert 64 * bursts == s[prefix + "dram.dramBytes" + direction]
            totals[f"dram_{op}_bursts"] += bursts
    return totals


def invalidations(s):
    # Count removed probes as in compare.py. A stalled L1 can revisit Inv.
    def popped(states, name):
        return sum(
            event(s, f"L1Cache_Controller.{state}.{name}") for state in states.split()
        )

    inv = popped("I SS EE MM M_I IS IS_I IM SINK_WB_ACK", "Inv")
    forward = sum(popped("EE MM M_I", key) for key in ("Fwd_GETS", "Fwd_GETX"))
    forward += popped("SS IM SINK_WB_ACK", "Fwd_GETX")
    # Read downgrade consumes the GETS at admission and saves the reader.
    forward += popped("E M", "Fwd_GETS")
    shared = popped("S SS SM S_IL0 M_I SINK_WB_ACK", "ReadShared")
    # Adoption probes do not revoke any access, including LR reservations.
    adopt = popped("S SS SM S_IL0", "Adopt")
    adopt += popped("S SS SM S_IL0", "ColdAdopt")
    adopt += popped("M_I SINK_WB_ACK", "RejectAdopt")
    assert inv + forward + shared + adopt == sum(
        s.get(f"system.ruby.l1_cntrl{i}.requestFromL2.m_msg_count", 0) for i in range(8)
    )
    return inv


def audit(s, counts, protocol, settled):
    reads, writes = 0, 0
    for i in range(2):
        for op in ("read", "write"):
            want = s[f"system.mem_ctrls{i}.{op}Reqs"]
            assert counts[f"{op}s{i}"] == want, (op, i, counts[f"{op}s{i}"], want)
        reads += counts[f"reads{i}"]
        writes += counts[f"writes{i}"]
        prefix = f"system.ruby.network.int_links{20 * i}.dst_node.throttle00."
        for tag, key in (
            ("packets", "msg_count"),
            ("bytes", "msg_bytes"),
            ("payload", "data_msg_bytes"),
        ):
            want = s[prefix + "total_" + key]
            assert counts[f"{tag}{i}"] == want, (tag, i, counts[f"{tag}{i}"], want)
        assert counts[f"bytes{i}"] == 8 * counts[f"packets{i}"] + counts[f"payload{i}"]
        for vnet in range(3):
            assert counts[f"vnet{vnet}_{i}"] == sum(
                val
                for key, val in s.items()
                if key.startswith(prefix + "msg_count.") and key.endswith(f"::{vnet}")
            )
        if protocol == NATIVE and settled:
            # Only remote LLC fetches use vnet 0 on this link.
            assert counts[f"remote_from{i}"] == counts[f"vnet0_{i}"]
    assert reads >= counts["remote_from0"] + counts["remote_from1"]
    if not settled:
        return

    def total(machine, ev):
        return event(s, f"{machine}_Controller.{ev}")

    if protocol == NATIVE:
        assert (
            total("Directory", "I.Fetch")
            == reads
            == total("Directory", "IM.Memory_Data")
            == total("L2Cache", "Mem_Data")
        )
        assert (
            total("Directory", "M.Data")
            == writes
            == total("Directory", "MI.Memory_Ack")
        )
        assert not counts["c2c0"] and not counts["c2c1"]
    else:
        assert (
            total("Directory", "MemoryRequest")
            == reads + writes
            == total("Directory", "MemoryResponse")
        )
        shared = total("L2Cache", "S.ForwardShared")
        dirty = total("L2Cache", "Owned.ForwardShared")
        assert shared == total("L2Cache", "SharedFwd.Installed")
        assert dirty == total("L2Cache", "OwnedFwd.Installed")
        assert shared + dirty == total("L1Cache", "ReadShared")
        fallback = total("L2Cache", "Fallback.OwnerPut")
        assert fallback == total("L2Cache", "Migrating.FallCold") + total(
            "L2Cache", "Migrating.FallGone"
        )
        assert fallback + total("L2Cache", "Owned.OwnerPut") + total(
            "L2Cache", "Deciding.OwnerPut"
        ) == total("L2Cache", "OwnerWB.Cmp")
        assert total("L2Cache", "Owned.Decide") == total(
            "L2Cache", "Deciding.OwnerPut"
        ) + total("L2Cache", "Deciding.Migrate")
        assert total("L2Cache", "Owned.GetX") == total("L2Cache", "OwnedX.LastOwnedAck")
        assert total("L2Cache", "Owned.OwnedHasCopy") == total(
            "L2Cache", "OwnedUpgrade.LocalLastUpgrade"
        )
        assert not total("L2Cache", "S.GetS")
        assert total("L2Cache", "S.GetX") == total(
            "L2Cache", "Upgrade.LastAck"
        ) + total("L2Cache", "Upgrade.LocalLastUpgrade")
        assert invalidations(s) == sum(
            total("L2Cache", k)
            for k in (
                "S.GetX",
                "Upgrade.Ack",
                "Owned.GetX",
                "OwnedX.Ack",
                "Owned.OwnedHasCopy",
                "OwnedUpgrade.Ack",
            )
        )
        assert counts["c2c0"] + counts["c2c1"] > 0


def executable_lines(protocol, case, digest, *, root=OUT):
    """Match executable PT_LOAD pages with the SE loader's physical writes."""
    folder = root / "loader" / protocol / case
    assert (folder / "elf.sha256").read_text().strip() == digest
    raw = guest(case).read_bytes()
    hdr = struct.unpack_from("<16sHHIQQQIHHHHHH", raw)
    assert hdr[0][:6] == b"\x7fELF\x02\x01" and hdr[1:3] == (2, 243)
    virtual = None
    pages = {}
    for line in (folder / "images.trace").read_text().splitlines():
        if "Allocating Page:" in line:
            virtual = int(line.split()[-1].split("-")[0], 16)
        elif "Functional Write request for" in line and virtual is not None:
            pages[virtual] = int(line.split()[-1], 16) & ~4095
            virtual = None
    assert len(set(pages.values())) == len(pages)
    code = set()
    for i in range(hdr[10]):
        seg = struct.unpack_from("<IIQQQQQQ", raw, hdr[5] + i * hdr[9])
        if seg[0] == 1 and seg[1] & 1:
            for v in range(seg[3] & ~63, seg[3] + seg[6], 64):
                code.add(pages[v & ~4095] + v % 4096)
    # The first physical fetch must contain the ELF entry point.
    with (root / protocol / case / "events.trace").open() as stream:
        first = int(next(x for x in stream if x.startswith("PORT ")).split()[3], 16)
    assert first == pages[hdr[4] & ~4095] + (hdr[4] & 4095 & ~63) and first in code
    return code


def analyze(protocol, case, *, root=OUT, l0_latency=2):
    out = root / protocol / case
    log = (out / "run.log").read_text()
    size, rounds = CASES[case]
    with (ROOT / "results/o3-c2c.csv").open() as f:
        checks = {
            r["checksum"]
            for r in csv.DictReader(f)
            if r["workload"] == case
            and (int(r["size"]), int(r["rounds"]), int(r["cores"])) == (size, rounds, 8)
        }
    (checksum,) = checks
    assert re.findall(r"^RESULT .*", log, re.MULTILINE) == [
        f"RESULT {case} checksum={checksum} errors=0"
    ]
    assert "exiting with last active thread context (code 0)" in log
    assert "PLACEMENT ONLY" in log and "SIDEBAND" not in log
    assert f"{protocol} local, 8 RiscvO3CPU cores, DDR3_1600_8x8" in log
    digest = (out / "elf.sha256").read_text().strip()
    assert digest == hashlib.sha256(guest(case).read_bytes()).hexdigest()
    (roi,) = re.findall(r"^ROI start=(\d+) end=(\d+) ticks=(\d+)$", log, re.MULTILINE)
    start, end, ticks = map(int, roi)
    path = out / "stats.txt"
    s = roi_stats(path, start, end, True)
    assert (
        s["simFreq"] == 10**12
        and ticks == s["simTicks"] == end - start
        and ticks % CLOCK == 0
    )
    last = path.read_text().split("Begin Simulation Statistics")[-1]
    full = counters(last)
    full["system.ruby.m_outstandReqHistSeqr::mean"] = float(
        re.search(r"system.ruby.m_outstandReqHistSeqr::mean\s+([\d.]+)", last)[1]
    )
    assert (
        f"NUMA settled at tick {full['finalTick']}" in log and full["finalTick"] > end
    )
    cfg = config(out, protocol, case, full, l0_latency=l0_latency)
    pages, lines = placement(log, case)
    code = executable_lines(protocol, case, digest, root=root)
    assert not lines & code
    r, total = trace(out, protocol, start, end, pages, lines, code)
    audit(s, r, protocol, False)
    audit(full, total, protocol, True)
    insts = [s[f"system.cpu{i}.commitStats0.numInsts"] for i in range(8)]
    assert min(insts) > 0 and all(
        s[f"system.cpu{i}.iew.dispatchedInsts"] > 0 for i in range(8)
    )
    cycles = ticks // CLOCK
    reads = r["reads0"] + r["reads1"]
    remote = r["remote_from0"] + r["remote_from1"]
    packets = r["packets0"] + r["packets1"]
    data = (r["payload0"] + r["payload1"]) // 64

    def crossing(message):
        return sum(
            s.get(
                f"system.ruby.network.int_links{20 * i}.dst_node.throttle00.msg_count.{message}",
                0,
            )
            for i in range(2)
        )

    # Only Ex sends private PUTX packets over the socket link. Stock LLC
    # returns to a remote directory use Response_Data, including writebacks.
    putx = crossing("Writeback_Data::0")
    other_wb = crossing("Writeback_Data::1")
    peer = r["c2c0"] + r["c2c1"]
    assert putx + other_wb + crossing("Response_Data::1") == data
    assert peer <= crossing("Response_Data::1")
    assert protocol == EX or putx == other_wb == peer == 0
    row = dict(
        workload=case,
        protocol=protocol,
        size=size,
        rounds=rounds,
        cores=8,
        cycles=cycles,
        us=cycles / 1000,
        instructions=sum(insts),
        ipc_per_core=round(sum(insts) / cycles / 8, 5),
        reads=reads,
        writes=r["writes0"] + r["writes1"],
        remote_reads=remote,
        local_reads=reads - remote,
        remote_pct=round(100 * remote / reads, 3) if reads else "",
        link_bytes=r["bytes0"] + r["bytes1"],
        link_messages=packets,
        link_control=packets - data,
        link_data=data,
        cross_c2c=peer,
        cross_private_putx=putx,
        cross_other_data=data - peer - putx,
        private_inv=invalidations(s),
        directory_reclaims=event(s, "Directory_Controller.M.Fetch"),
        shared_forwards=event(s, "L2Cache_Controller.S.ForwardShared")
        + event(s, "L2Cache_Controller.Owned.ForwardShared"),
        **{
            k: r[k]
            for k in (
                "reads0",
                "reads1",
                "writes0",
                "writes1",
                "remote_from0",
                "remote_from1",
                "bytes0",
                "bytes1",
                "packets0",
                "packets1",
                "c2c0",
                "c2c1",
                "array_packets",
                "array_remote_packets",
                "array_merged",
                "array_dram_reads",
                "array_remote_dram_reads",
                "code_dram_reads",
                "code_remote_dram_reads",
            )
        },
        checksum=checksum,
        elf_sha256=digest,
    )
    for kind in ("local", "remote"):
        n = r[f"{kind}_loads"]
        row[f"array_{kind}_loads"] = n
        row[f"array_{kind}_load_cycles"] = (
            round(r[f"{kind}_load_ticks"] / CLOCK / n, 3) if n else ""
        )
    row.update(memory_activity(s))
    row["ifetch_invalid"] = event(s, "L0Cache_Controller.I.Ifetch")
    row["ifetch_events"] = event(s, "L0Cache_Controller.Ifetch")
    assert 0 <= row["ifetch_invalid"] <= row["ifetch_events"]
    print(
        case,
        protocol,
        cycles,
        "cycles",
        remote,
        "remote MemCtrl reads",
        row["link_bytes"],
        "link bytes",
        flush=True,
    )
    return cfg, (pages, code), row


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    subprocess.run(
        [
            "git",
            "diff",
            "--exit-code",
            "HEAD",
            "--",
            "configs/ruby/MESI_Three_Level.py",
            "src/mem/ruby/protocol/MESI_Three_Level*",
            "src/mem/ruby/protocol/MESI_Two_Level*",
        ],
        cwd=GEM5,
        check=True,
    )
    if not args.analyze_only:
        for case in CASES:
            subprocess.run([ROOT / "tools/build-workload", f"numa-{case}"], check=True)
        jobs = [(p, c) for c in CASES for p in PROTOCOLS]
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(lambda job: run(job, loader=True), jobs))
            list(pool.map(run, jobs))
    rows = []
    for case in CASES:
        ref, map_a, a = analyze(NATIVE, case)
        cfg, map_b, b = analyze(EX, case)
        same_machine(ref, cfg)
        assert (
            map_a == map_b
            and a["elf_sha256"] == b["elf_sha256"]
            and a["checksum"] == b["checksum"]
        )
        for row in (a, b):
            row["speedup_vs_native"] = round(a["cycles"] / row["cycles"], 6)
            rows.append(row)
    with RESULT.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    template = (ROOT / "tests/numa_report.html").read_text()
    RESULT.with_suffix(".html").write_text(
        template.replace("__ROWS__", json.dumps(rows))
    )


if __name__ == "__main__":
    main()
