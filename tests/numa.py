#!/usr/bin/env python3
"""Run and independently replay 2x4 ccNUMA on the v23.1 debug simulator."""

import argparse
import configparser
import csv
import os
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from statistics import median

from cpu_regression import check_o3
from regression import ROOT

OUT = ROOT / ".build/numa"
RESULT = ROOT / "results/numa.csv"
CLOCK, VA, REGION = 1000, 0x40000000, 65536
FLAGS = "ProtocolTrace,SyscallBase,TierRequests,MemCtrl"


@dataclass(frozen=True)
class Case:
    name: str
    rounds: int = 8
    link: int = 20
    mib: int = 64
    shared: bool = True
    directed: bool = True

    @property
    def split(self):
        return self.mib << 20


CASES = (
    Case("base"),
    Case("off", shared=False),
    Case("fast", link=1),
    Case("slow", link=60),
    Case("stress", 32, mib=48),
    Case("pthread", 16, directed=False),
    Case("long", 128, link=40),
)


def experiment(downgrade, local_c2c):
    suffix = "-local-c2c" if local_c2c else "-downgrade" if downgrade else ""
    return OUT.with_name(OUT.name + suffix), RESULT.with_stem(RESULT.stem + suffix)


def run(case, *, downgrade=False, local_c2c=False):
    folder, _ = experiment(downgrade, local_c2c)
    path = folder / case.name
    path.mkdir(exist_ok=True, parents=True)
    cmd = [
        ROOT / "tools/run-cpu",
        "--num-sockets=2",
        "--memory-mode=local",
        "--cpu-type=RiscvO3CPU",
        f"--rounds={case.rounds}",
        f"--mem-size={case.mib}MiB",
        f"--socket-link-latency={case.link}",
        "--mem-type=DDR3_1600_8x8",
        "--abs-max-tick=1500000000",
    ]
    if case.directed:
        cmd.append("--numa-test")
    if not case.shared:
        cmd.append("--no-shared-c2c")
    # Pin both policies. Old results must not depend on the current defaults.
    cmd.append("--read-downgrade" if downgrade or local_c2c else "--no-read-downgrade")
    cmd.append("--local-c2c" if local_c2c and case.shared else "--no-local-c2c")
    with (path / "run.log").open("w") as log:
        subprocess.run(
            cmd,
            env={**os.environ, "OUTDIR": str(path), "DEBUG_FLAGS": FLAGS},
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=480,
        )


def topology(case, path, counts, *, native=False, downgrade=None, local_c2c=None):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(path / "config.ini")
    kinds = Counter(cfg[k].get("type") for k in cfg)
    for kind in (
        "MemCtrl",
        "L2Cache_Controller",
        "Directory_Controller",
        "RubyDirectoryMemory",
    ):
        assert kinds[kind] == 2, kind
    assert (
        not {"SnoopFilter_Controller", "DMA_Controller", "DMASequencer", "MESIExDevice"}
        & kinds.keys()
    )
    ranges = [f"0:{case.split}", f"{case.split}:{2 * case.split}"]
    assert cfg["system"]["mem_ranges"].split() == ranges
    info = (path / "fs/proc/cpuinfo").read_text()
    assert re.findall(r"physical id\s+: (\d+)", info) == ["0"] * 4 + ["1"] * 4
    assert re.findall(r"cpu MHz\s+: ([\d.]+)", info) == ["1000.000"] * 8
    assert (
        cfg["system.clk_domain"]["clock"]
        == cfg["system.ruby.clk_domain"]["clock"]
        == str(CLOCK)
    )
    for i in range(8):
        cpu = cfg[f"system.cpu{i}"]
        l0 = cfg[f"system.ruby.l0_cntrl{i}"]
        # A missing key is valid only on a historical, pre-feature build.
        if not native and downgrade is not None:
            l1 = cfg[f"system.ruby.l1_cntrl{i}"]
            assert l1.getboolean("read_downgrade", fallback=False) == downgrade
        assert cpu["type"] == "BaseO3CPU" and cfg[cpu["isa"]]["type"] == "RiscvISA"
        assert cpu.getint("socket_id") == i // 4 and cpu.getint("numThreads") == 1
        assert cpu["workload"] == cfg["system.cpu0"]["workload"] and l0.getboolean(
            "send_evictions"
        )
        assert all(
            cpu[p].startswith(l0["sequencer"] + ".in_ports")
            for p in ("icache_port", "dcache_port")
        )
        assert counts[f"system.cpu{i}.commitStats0.numInsts"] > 0
    check_o3(cfg, counts, 8, counts["system.ruby.m_outstandReqHistSeqr::mean"])
    net = cfg["system.ruby.network"]
    assert net["topology"] == "DualSocket" and net.getint("endpoint_bandwidth") == 1000
    hubs = net["routers"].split()[:2]
    links = [cfg[k] for k in net["int_links"].split()]
    endpoints = [cfg[k] for k in net["ext_links"].split()]
    assert len(links) == 42 and len(endpoints) == 20
    traffic = {}
    for i, region in enumerate(ranges):
        cpumap = path / f"fs/sys/devices/system/node/node{i}/cpumap"
        assert int(cpumap.read_text(), 16) == 0xF << (4 * i)
        name_llc, name_dir = (
            (f"l2_cntrl{i}", f"dir_cntrl{i}") if native else (f"home{i}", f"backend{i}")
        )
        home = cfg["system.ruby." + name_llc]
        backend = cfg["system.ruby." + name_dir]
        assert home.getint("version") == backend.getint("version") == i
        if native:
            assert home.getint("cluster_id") == i
            for j in range(4 * i, 4 * i + 4):
                l1 = cfg[f"system.ruby.l1_cntrl{j}"]
                assert (
                    l1.getint("cluster_id") == i
                    and l1.getint("l2_select_num_bits") == 0
                )
            assert (
                cfg[backend["directory"]]["addr_ranges"]
                == backend["addr_ranges"]
                == region
            )
        else:
            assert not home.getboolean("use_cxl")
            assert home.getboolean("shared_c2c") == case.shared
            if local_c2c is not None:
                assert home.getboolean("local_c2c", fallback=False) == (
                    local_c2c and case.shared
                )
            assert all(
                x["addr_ranges"] == region
                for x in (home, cfg[home["directory"]], backend)
            )
            assert (backend["fromClient"], backend["toClient"]) == (
                home["toBackend"],
                home["fromBackend"],
            )
        assert cfg[home["L2cache"]].getint("size") == 32768
        assert backend["memory_out_port"] == f"system.mem_ctrls{i}.port"
        assert cfg[f"system.mem_ctrls{i}.dram"]["range"] == region
        hub = hubs[i]
        assert cfg[hub].getint("router_id") == i
        cross = links[40 + i]
        assert (cross["src_node"], cross["dst_node"]) == (hub, hubs[1 - i])
        assert (
            cross.getint("latency") == case.link
            and cross.getint("bandwidth_factor") == 16
        )
        names = [
            f"l{level}_cntrl{j}" for level in (0, 1) for j in range(4 * i, 4 * i + 4)
        ]
        for idx, name in enumerate(names + [name_llc, name_dir], 10 * i):
            ext = endpoints[idx]
            assert ext["ext_node"] == "system.ruby." + name
            for link, src, dst in (
                (links[2 * idx], ext["int_node"], hub),
                (links[2 * idx + 1], hub, ext["int_node"]),
            ):
                assert (link["src_node"], link["dst_node"]) == (src, dst)
        # Stats omit SimObject vector index padding. The other hub is
        # the lowest numbered destination, hence output throttle00.
        prefix = re.sub(r"int_links0+(\d+)", r"int_links\1", hub) + ".throttle00.total_"
        messages, size, data = (
            counts[prefix + k] for k in ("msg_count", "msg_bytes", "data_msg_bytes")
        )
        assert size == messages * 8 + data and data > 0 and not data % 64
        traffic[f"data_responses{i}"] = counts[
            prefix.removesuffix("total_") + "msg_count.Response_Data::1"
        ]
        traffic[f"messages_{i}{1 - i}"] = messages
        traffic[f"bytes_{i}{1 - i}"] = size
    return traffic


def trace(case, path, log):
    pages = {
        int(v, 16): int(p, 16)
        for v, p in re.findall(r"NUMA page VA=(0x[0-9a-f]+) PA=(0x[0-9a-f]+)", log)
    }
    if case.directed:
        assert (
            set(pages) == set(range(VA, VA + 2 * REGION, 4096))
            and len(set(pages.values())) == 32
        )
        for v, p in pages.items():
            assert p % 4096 == 0 and p // case.split == (v - VA) // REGION
    else:
        assert not pages
    events, packets = defaultdict(list), defaultdict(list)
    clones = 0
    pending, sc = Counter(), Counter()
    failures, rejected = set(), set()
    with (path / "cpu.trace").open() as stream:
        for line in stream:
            if line.startswith("TIER "):
                _, done, start, core, va, pa, size, write, merged = line.split()
                va, pa = int(va, 16), int(pa, 16)
                assert pa == pages[va & ~4095] + va % 4096
                packets[va].append(
                    (
                        int(core),
                        int(start),
                        int(done),
                        int(size),
                        int(write),
                        int(merged),
                    )
                )
            elif "recvTimingReq: request" in line:
                tick, ctrl, _, _, op, _, byte, _, size = line.split()
                assert size == "64" and op in ("ReadReq", "WriteReq")
                events[int(byte, 16)].append(
                    (int(tick[:-1]), int(ctrl[-2]), "Port", op, "", "")
                )
            elif "queue full, not accepting" in line:
                raise AssertionError(
                    "Rejected port attempt requires explicit retry accounting"
                )
            elif "Calling clone(" in line:
                clones += 1
            elif ", line " in line:
                t, c, m, e, edge, _, _, raw, *rest = line.split()
                tick, core, addr = int(t), int(c), int(raw[:-1], 16)
                assert 0 <= addr < 2 * case.split and addr % 64 == 0
                if m == "Seq":
                    key = core, addr
                    if e == "Begin":
                        pending[key] += 1
                        if rest[0] == "Store_Conditional":
                            sc[key] += 1
                    else:
                        assert e in ("Done", "SC_Failed") and pending[key] > 0
                        pending[key] -= 1
                        if e == "SC_Failed":
                            failures.add((core, addr, tick))
                            sc[key] -= 1
                else:
                    if m == "L0Cache" and e == "LostUpgrade":
                        rejected.add((core, addr, tick))
                    events[addr].append(
                        (tick, core, m, e, edge, rest[0] if rest else "")
                    )
    assert (
        clones == 7 and not any(pending.values()) and rejected and rejected <= failures
    )
    if case.directed:
        for v in (VA, VA + REGION):
            for i in range(8):
                assert sc[i, pages[v] + 0x300] == case.rounds, (i, v)
    return events, pages, packets, len(failures)


FORWARD = {
    "S>SharedFwd": "ReadShared",
    "Owned>OwnedFwd": "ReadShared",
    "O>Downgrade": "Fwd_GETS",
    "O>Grant": "Fwd_GETX",
}


def stalled_probe(event, edge):
    # These exact self-loops stall the L2 input until the L0 reply arrives.
    # ReadShared can also be a self-loop, but it consumes its probe.
    before, after = edge.split(">")
    return (
        event in ("Inv", "Fwd_GETS", "Fwd_GETX")
        and before == after
        and before in ("S_IL0", "M_IL0", "E_IL0", "MM_IL0")
    )


class _Migration:
    """One PA. Track private writeback TBEs separately from directory membership."""

    def __init__(self, case, home, totals, decision_latency, lru_latency):
        self.home = home
        self.totals = totals
        self.delay = decision_latency * CLOCK
        self.lookup = lru_latency * CLOCK
        self.used = False
        self.decision = None
        self.declined = self.fallback = None
        self.flight = [
            (8 + (case.link + 1 if i // 4 != home else 0)) * CLOCK for i in range(8)
        ]
        self.puts, self.released = {}, {}
        self.probe = self.reply = None

    def private(self, tick, core, event, before, after):
        if event == "L1_Replacement" and after == "M_I" and before != after:
            assert core not in self.puts and core not in self.released
            self.puts[core] = tick
        elif event == "WB_Ack":
            # A stale PUTX still consumes exactly one WB_ACK. In particular
            # the old owner's TBE cannot disappear during the handshake.
            assert core in self.released and after == "I"
            assert tick - self.released.pop(core) >= self.flight[core]
        elif event in ("Adopt", "RejectAdopt", "ColdAdopt"):
            assert self.probe and self.reply is None
            target, sent = self.probe
            assert core == target and tick - sent >= self.flight[core]
            assert before == after
            if event == "RejectAdopt":
                assert before in ("M_I", "SINK_WB_ACK") and core in self.puts
            else:
                assert event == "Adopt" or self.lookup
                assert before in ("S", "SS", "SM", "S_IL0") and core not in self.puts
            self.reply = event, tick
            self.totals[event] += 1

    def select(self, holders, owner, tick):
        # Use only the full map, even if the replay already knows a
        # preferred candidate has a PUTX racing the probe.
        candidates = holders - {owner, self.declined}
        assert candidates
        target = min(candidates, key=lambda c: (c // 4 != self.home, c))
        self.probe = target, tick
        return target

    def check_policy(self, tick, event, before, after, tag, holders, owner):
        if self.fallback:
            # The cold reader remains a directory member. Re-evaluate the
            # original PUTX without charging a second policy decision.
            sender, snapshot = self.fallback
            assert before == "Fallback" and sender == owner and holders == snapshot
            assert sender in self.puts and self.probe is self.reply is None
            if after == "Fallback":
                assert not tag and event in (
                    "GetS",
                    "GetX",
                    "PutLast",
                    "PutShared",
                    "PutStale",
                )
                return
            assert event == "OwnerPut" and after == "OwnerWB"
            assert tag == f"put={sender}" and len(holders) > 1
            self.fallback = None
            return
        assert before != "Fallback"
        if after == "Fallback":
            assert self.lookup and event in ("FallCold", "FallGone")
        # Reconstruct the one-bit history from successful takeovers. Only a
        # new dirty downgrade resets it. Shared reads and retries preserve it.
        if event == "Decide":
            assert self.delay and self.decision is None and self.probe is None
            assert before == "Owned" and after == "Deciding"
            assert owner in holders and owner in self.puts and len(holders) > 1
            assert tick - self.puts[owner] >= self.flight[owner]
            readers = len(holders) - 1
            assert tag == f"check={owner}:{int(self.used)}:{readers}"
            wide = not self.lookup and readers > 2
            reason = "used" if self.used else "wide" if wide else "migrate"
            self.decision = tick, owner, holders.copy(), reason
            self.totals["Decide"] += 1
            self.totals["decide_" + reason] += 1
        elif self.decision:
            admitted, sender, snapshot, reason = self.decision
            assert before == "Deciding" and owner == sender and holders == snapshot
            assert sender in self.puts and self.probe is None
            if after == "Deciding":
                assert not tag and event in (
                    "GetS",
                    "GetX",
                    "PutLast",
                    "PutShared",
                    "PutStale",
                )
                self.totals["decide_stalls"] += 1
                return
            assert tick - admitted >= self.delay and (tick - admitted) % CLOCK == 0
            if reason == "migrate":
                assert event == "Migrate" and after == "Migrating"
            else:
                assert (
                    event == "OwnerPut"
                    and after == "OwnerWB"
                    and tag == f"put={sender}"
                )
            self.totals["decide_cycles"] += (tick - admitted) // CLOCK
            self.decision = None
        else:
            assert "Deciding" not in (before, after)
            assert event != "OwnerPut" and not (self.delay and event == "Migrate")
            if event == "DirtyOwner":
                self.used = False

    def directory(self, tick, event, before, after, tag, holders, owner):
        self.check_policy(tick, event, before, after, tag, holders, owner)
        if event == "Migrate":
            assert before == ("Deciding" if self.delay else "Owned")
            assert self.probe is None and after == "Migrating"
            assert owner in holders and owner in self.puts
            assert tick - self.puts[owner] >= self.flight[owner]
            target = self.select(holders, owner, tick)
            assert tag == f"move={owner}:{target}"
        elif event in (
            "Adopted",
            "RetryAdopt",
            "KeepOwner",
            "RetryCold",
            "FallCold",
            "FallGone",
        ):
            assert before == "Migrating" and self.probe and self.reply
            target, _ = self.probe
            response, sent = self.reply
            assert tick - sent >= self.flight[target] + self.lookup
            assert owner in self.puts and owner in holders and target in holders
            assert self.declined is None or self.declined in holders - {owner, target}
            self.probe = self.reply = None
            if response == "Adopt":
                assert event == "Adopted" and tag == f"new={target}"
                assert after == "Owned"
                holders.remove(owner)
                owner = target
                if self.delay:
                    assert not self.used
                    self.used = True
            elif response == "ColdAdopt":
                assert self.lookup
                if self.declined is None and len(holders) > 2:
                    assert event == "RetryCold" and after == "Migrating"
                    self.declined = target
                    successor = self.select(holders, owner, tick)
                    assert tag == f"cold={target}:{successor}"
                else:
                    assert event == "FallCold" and after == "Fallback"
                    assert tag == f"cold={target}"
            else:
                assert response == "RejectAdopt"
                holders.remove(target)
                if holders == {owner}:
                    assert event == "KeepOwner" and tag == f"nack={target}"
                    assert after == "Owned"
                elif holders == {owner, self.declined}:
                    assert event == "FallGone" and after == "Fallback"
                    assert tag == f"nack={target}"
                else:
                    assert event == "RetryAdopt" and after == "Migrating"
                    successor = self.select(holders, owner, tick)
                    assert tag == f"retry={target}:{successor}"
            if after == "Fallback":
                self.fallback = owner, holders.copy()
            if after != "Migrating":
                self.declined = None
        else:
            if self.probe:
                assert before == after == "Migrating" and not tag
                assert event in ("GetS", "GetX", "PutLast", "PutShared", "PutStale")
            else:
                assert "Migrating" not in (before, after)
            if tag.startswith(("put=", "stale=")):
                sender = int(tag.partition("=")[2])
                stale = event == "PutStale"
                assert stale == tag.startswith("stale=") == (sender not in holders)
                assert sender in self.puts
                assert tick - self.puts.pop(sender) >= self.flight[sender]
                self.released[sender] = tick
            return owner
        self.totals[event] += 1
        return owner

    def finish(self):
        assert not self.puts and not self.released
        assert self.probe is self.reply is self.decision is None
        assert self.fallback is self.declined is None


def replay(
    case,
    home,
    records,
    totals,
    *,
    local_c2c=None,
    owned=False,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
):
    """Replay one PA. Request order at its home determines the expected holders."""
    state, holders = {}, set()
    outstanding, invalidated = set(), set()
    waiting = {}
    readable, writable = set(), set()
    downgrading = None
    owner_reply = None
    # Infer the unique dirty sharer from its original response, independently
    # of the Home's later choice of supplier for each shared read.
    dirty_owner = None
    assert not owner_migration or owned
    assert isinstance(decision_latency, int) and decision_latency >= 0
    assert not decision_latency or owner_migration
    assert isinstance(lru_latency, int) and lru_latency >= 0
    assert not lru_latency or decision_latency
    migration = (
        _Migration(case, home, totals, decision_latency, lru_latency)
        if owner_migration
        else None
    )
    transfer_probe = None
    donor_probe = None
    lost = Counter()
    memory = request = forward = source = delivery = None
    transfers = []
    for tick, core, machine, event, edge, tag in records:
        if machine in ("L2Cache", "Directory", "Port"):
            assert core == home, (machine, core, home)
        if machine in ("Directory", "Port"):
            assert memory is not None
            op, stage, at = memory
            assert tick > at
            assert (machine, event) == [
                ("Directory", "MemoryRequest"),
                ("Port", op + "Req"),
                ("Directory", "MemoryResponse"),
            ][stage]
            memory = op, stage + 1, tick
            if machine == "Port":
                totals[f"{op.lower()}s{home}"] += 1
            continue
        before, after = edge.split(">")
        assert machine in ("L2Cache", "L1Cache", "L0Cache")
        assert state.get((machine, core), "I") == before, (machine, core, edge)
        state[machine, core] = after
        if event == "LostUpgrade":
            lost[machine] += 1
            if machine == "L1Cache" and before == "I":
                lost["local"] += 1
        if machine == "L0Cache":
            readable.discard(core)
            writable.discard(core)
            if after in ("E", "M", "S", "SM"):
                readable.add(core)
            if after in ("E", "M"):
                writable.add(core)
            assert not writable or len(readable) == 1, (tick, readable, writable)
            if migration and (
                migration.probe or migration.decision or migration.fallback
            ):
                assert not writable
            if event == "Fwd_GETS":
                assert downgrading == (core, "probe")
                if before in ("E", "M"):
                    assert after == "S"
                    downgrading = core, "data"
                    totals[f"downgrade_{before}"] += 1
                else:
                    assert before == after and before in (
                        "I",
                        "IS",
                        "IM",
                        "Inst_IS",
                        "PF_IS",
                        "PF_IE",
                        "PF_Inst_IS",
                    )
                    downgrading = core, "gone"
            if event in ("InvOwn", "InvElse"):
                assert not downgrading or core != downgrading[0]
            continue
        if machine == "L1Cache":
            if migration:
                migration.private(tick, core, event, before, after)
            else:
                assert event not in ("Adopt", "RejectAdopt", "ColdAdopt")
            if event == "Fwd_GETS" and after == "DowngradeL0":
                assert forward == event and source is None and downgrading is None
                assert before in ("E", "M") and core in holders and core != request
                downgrading = core, "probe"
                totals["read_probes"] += 1
                totals["cross_probes"] += core // 4 != request // 4
                continue
            if edge == "DowngradeL0>DowngradeGone":
                assert event == "WriteBack" and downgrading[0] == core
            if before in ("DowngradeL0", "DowngradeGone") and after in ("S", "SS"):
                if after == "S":
                    assert before == "DowngradeL0" and event == "L0_DataAck"
                    assert downgrading == (core, "data")
                else:
                    assert before == "DowngradeGone" and event == "L0_Ack"
                    assert downgrading == (core, "gone")
                    totals["raced"] += 1
                downgrading = None
                # The donor's network latency starts when data leave L1.
                event = "Fwd_GETS"
            if stalled_probe(event, edge):
                if event == "Inv":
                    totals["inv_stalls"] += 1
                assert waiting.setdefault(core, event) == event
                continue
            if event in ("Inv", "Fwd_GETS", "Fwd_GETX") and core in waiting:
                assert waiting.pop(core) == event
            if event == "Inv":
                assert core in outstanding and core not in invalidated
                invalidated.add(core)
                totals["inv"] += 1
                totals["cross_inv"] += int(request // 4 != core // 4)
            if event in FORWARD.values():
                assert (
                    event == forward
                    and source is None
                    and core in holders
                    and core != request
                )
                source = core, tick
                if event == "ReadShared" and state["L2Cache", home] == "OwnedFwd":
                    totals[
                        "owned_shared_cross"
                        if core // 4 != request // 4
                        else "owned_shared_local"
                    ] += 1
                if event == "ReadShared" and local_c2c is not None:
                    assert donor_probe is not None
                    assert before == after and before in (
                        "S",
                        "SS",
                        "SM",
                        "S_IL0",
                        "M_I",
                        "SINK_WB_ACK",
                    )
                    expected_donor, issued = donor_probe
                    assert core == expected_donor, (tick, request, core, expected_donor)
                    # Bringing data closer to the reader can move the probe
                    # in the opposite direction. Charge both legs separately.
                    remote = home != core // 4
                    assert (
                        tick - issued >= (8 + (case.link + 1 if remote else 0)) * CLOCK
                    )
                    totals["shared_cross_probe"] += remote
                    donor_probe = None
                if event == "Fwd_GETS":
                    assert owner_reply is None
                    owner_reply = core, tick
                    # Only the baseline sends a second data packet to Home.
                    if not owned and core // 4 != home:
                        totals[f"data_responses{core // 4}"] += 1
                if event == "Fwd_GETX" and dirty_owner is not None:
                    # The owner may already be evicting. Its TBE must still
                    # forward directly, after all other invalidations finish.
                    assert core == dirty_owner and transfer_probe is not None
                    assert not outstanding and not invalidated
                    assert (
                        tick - transfer_probe
                        >= (8 + (case.link + 1 if core // 4 != home else 0)) * CLOCK
                    )
                    transfer_probe = None
            if event in ("DataS_fromL1", "Data_all_Acks", "Data_Exclusive", "Ack_all"):
                assert core == request and not outstanding and delivery is None
                delivery = tick
                if forward:
                    assert source is not None
                    donor, sent = source
                    assert event == (
                        "Data_all_Acks" if forward == "Fwd_GETX" else "DataS_fromL1"
                    )
                    cross = donor // 4 != core // 4
                    assert tick - sent >= (8 + (case.link + 1 if cross else 0)) * CLOCK
                    transfers.append((forward, donor, core))
                    if cross:
                        totals[forward] += 1
                        totals[f"c2c_{donor // 4}{core // 4}"] += 1
                        totals[f"data_responses{donor // 4}"] += 1
                else:
                    assert event != "DataS_fromL1"
                    if dirty_owner is not None:
                        # Writers without a copy must receive owner data.
                        # A control grant suffices only for existing copies.
                        assert request in holders and event == "Ack_all"
                    if event != "Ack_all" and core // 4 != home:
                        totals[f"data_responses{home}"] += 1
            continue

        assert event != "BI" and "Recall" not in edge
        if migration:
            dirty_owner = migration.directory(
                tick, event, before, after, tag, holders, dirty_owner
            )
        else:
            assert event != "Decide"
            assert before not in ("Migrating", "Deciding", "Fallback")
            assert after not in ("Migrating", "Deciding", "Fallback")
        if event in ("OwnerData", "CleanOwner", "DirtyOwner", "CleanAck"):
            assert not downgrading and owner_reply is not None
            sender, sent = owner_reply
            assert sender in holders and sent < tick and dirty_owner is None
            assert owned == (event in ("DirtyOwner", "CleanAck"))
            if owned:
                assert tag == f"owner={sender}"
                assert before in ("Downgrade", "ShareData")
                if event == "DirtyOwner":
                    dirty_owner = sender
                    assert after == ("GrantOwned" if before == "Downgrade" else "Owned")
                else:
                    assert after == ("GrantS" if before == "Downgrade" else "S")
                totals[event] += 1
            owner_reply = None
        if tag.startswith("req="):
            assert request is None and not outstanding and not memory
            request = int(tag[4:])
            assert 0 <= request < 8
            forward = FORWARD.get(edge)
            if (
                before in ("S", "O")
                and after in ("SharedFwd", "SharedFill", "Downgrade", "Grant")
                and event != "LocalGetXAlone"
            ):
                assert holders and request not in holders
            if before == "O":
                assert len(holders) == 1
            if edge in ("S>Upgrade", "Owned>OwnedUpgrade"):
                outstanding = holders - {request}
                assert outstanding
            if before == "Owned":
                assert owned and dirty_owner in holders
                if event in ("GetX", "OwnedAlone"):
                    assert request not in holders
                    # Keep the owner as the data source. It will lose its
                    # copy through Fwd_GETX rather than an ordinary INV.
                    outstanding = holders - {dirty_owner}
                    if outstanding:
                        assert event == "GetX" and after == "OwnedX"
                    else:
                        assert event == "OwnedAlone" and after == "Grant"
                        forward = "Fwd_GETX"
                        transfer_probe = tick
                elif event == "LocalGetXAlone":
                    assert after == "Grant" and request == dirty_owner
                elif event == "ForwardShared":
                    assert after == "OwnedFwd" and request not in holders
                    totals["owned_shared"] += 1
                else:
                    assert event == "OwnedHasCopy" and request in holders
                    assert after == "OwnedUpgrade"
            if event == "LocalGetXAlone":
                assert holders == {request}
            if edge == "S>SharedFill":
                assert not case.shared
            if edge in ("S>SharedFwd", "Owned>OwnedFwd"):
                assert case.shared or before == "Owned"
                if local_c2c is not None:
                    # Snapshot the directory at arbitration. Pending PUTX
                    # senders can still supply from their TBE until removed.
                    assert donor_probe is None
                    nearby = {h for h in holders if h // 4 == request // 4}
                    expected_donor = min(nearby if local_c2c and nearby else holders)
                    donor_probe = expected_donor, tick
                    if not nearby:
                        totals["shared_remote_required"] += 1
                    elif expected_donor in nearby:
                        totals["shared_local"] += 1
                    else:
                        totals["shared_remote_avoidable"] += 1
            if before in ("V", "VS"):
                totals["remote_llc_hits"] += int(request // 4 != home)
        if event in ("Ack", "LastAck", "LocalLastUpgrade", "LastOwnedAck"):
            assert tag.startswith("ack=")
            sender = int(tag[4:])
            assert sender in invalidated and sender in outstanding
            invalidated.remove(sender)
            outstanding.remove(sender)
            assert (event == "Ack") == bool(outstanding)
            if not outstanding:
                assert (event == "LocalLastUpgrade") == (request in holders)
                if before == "OwnedX":
                    assert event == "LastOwnedAck" and after == "Grant"
                    assert dirty_owner in holders and request not in holders
                    forward = "Fwd_GETX"
                    transfer_probe = tick
                    totals[event] += 1
                elif before == "OwnedUpgrade":
                    assert event == "LocalLastUpgrade" and after == "Grant"
                else:
                    assert event != "LastOwnedAck"
            totals["ack"] += 1
        if tag.startswith("put="):
            sender = int(tag[4:])
            if before in ("Owned", "Deciding", "Fallback"):
                assert owned and dirty_owner in holders
                if sender == dirty_owner:
                    if len(holders) == 1:
                        assert event == "PutLast" and after == "V"
                    else:
                        assert event == "OwnerPut" and after == "OwnerWB"
                        totals[event] += 1
                    dirty_owner = None
                else:
                    assert event == "PutShared" and after == "Owned"
            holders.remove(sender)
        if event == "Installed":
            assert (
                request is not None and not outstanding and delivery and delivery < tick
            )
            if forward in ("ReadShared", "Fwd_GETS") or before == "GrantS":
                holders.add(request)
            else:
                assert before == "Grant"
                holders = {request}
                dirty_owner = None
            request = source = forward = delivery = None
        if (before != after and after in ("Fill", "SharedFill", "Retire")) or event in (
            "OwnerData",
            "OwnerPut",
        ):
            assert memory is None and forward != "ReadShared"
            assert dirty_owner is None
            op = "Read" if after in ("Fill", "SharedFill") else "Write"
            if op == "Read":
                assert request is not None
                totals["remote_reads" if request // 4 != home else "local_reads"] += 1
            memory = op, 0, tick
        if event in ("Data", "Cmp"):
            assert memory is not None
            op, stage, at = memory
            assert (
                stage == 3
                and tick > at
                and op == ("Read" if event == "Data" else "Write")
            )
            memory = None
        if after in ("I", "V", "VS", "S", "O", "Owned"):
            assert not memory and request is None and owner_reply is None
            assert (dirty_owner is not None) == (after == "Owned")
            if after == "Owned":
                assert owned and dirty_owner in holders and not writable
            assert (
                len(holders) == 1
                if after == "O"
                else bool(holders) == (after in ("S", "Owned"))
            )
    assert owner_reply is None and donor_probe is None and transfer_probe is None
    if migration:
        migration.finish()
    assert not (
        waiting
        or memory
        or outstanding
        or invalidated
        or request is not None
        or downgrading
    )
    assert lost["L0Cache"] == lost["L1Cache"] == lost["L2Cache"] + lost["local"]
    status = state.get(("L2Cache", home), "I")
    assert status in ("I", "V", "VS", "S", "O", "Owned")
    copies = set()
    for i in range(8):
        l0, l1 = (state.get((level, i), "I") for level in ("L0Cache", "L1Cache"))
        if l1 == "I":
            assert l0 == "I"
            continue
        copies.add(i)
        if status == "O":
            assert (l1 in ("M", "E") and l0 in ("M", "E")) or (
                l1 in ("MM", "EE") and l0 == "I"
            )
        else:
            assert status in ("S", "Owned") and (
                l1 == "S" and l0 in ("I", "S") or l1 == "SS" and l0 == "I"
            )
    assert copies == holders, (copies, holders)
    return transfers


def directed(case, events, pages, packets, transfers, *, local_c2c=False):
    results = {}
    for node in range(2):
        v = VA + node * REGION
        base = pages[v]
        a, b = 4 * node, 4 * (1 - node)
        for which, cpu, offsets in (
            ("local", a, [0x100, *range(0x1000, 0x1400, 64)]),
            ("remote", b, [0x180, *range(0x2000, 0x2400, 64)]),
        ):
            latency, reply = [], []
            for off in offsets:
                addr = pages[v + (off & ~4095)] + off % 4096
                ((core, start, done, size, write, merged),) = packets[v + off]
                assert (core, size, write, merged) == (cpu, 8, 0, 0)
                records = events[addr]
                assert [e for t, c, m, e, x, k in records if m == "Port"] == ["ReadReq"]
                (miss,) = [
                    t
                    for t, c, m, e, x, k in records
                    if x == "I>Fill" and e == "GetS" and k == f"req={cpu}"
                ]
                (data,) = [t for t, c, m, e, x, k in records if x == "Fill>Grant"]
                (received,) = [
                    t
                    for t, c, m, e, x, k in records
                    if m == "L1Cache" and e == "Data_Exclusive" and c == cpu
                ]
                assert start < miss < data < received < done
                latency.append((done - start) // CLOCK)
                reply.append((received - data) // CLOCK)
            # Congestion adds wait time. At least one response must show
            # exactly the configured traversal, including the extra hub.
            assert min(reply) == 8 + (case.link + 1 if cpu == b else 0)
            results[f"{which}{node}_median"] = median(latency)
        shared, dirty = base + 0x200, base + 0x280
        assert transfers[dirty] == [("Fwd_GETX", a, b), ("Fwd_GETS", b, a)]
        assert [p for p in transfers[shared] if p[0] == "Fwd_GETS"] == [
            ("Fwd_GETS", a, a + 1),
            ("Fwd_GETS", b + 1, a),
        ]
        direct = [p for p in transfers[shared] if p[0] == "ReadShared"]
        if case.shared:
            # The first b has only a and a+1 as remote candidates. After
            # b+1 overwrites the line, a reads from b+1. Both sockets now
            # have a donor, so the next two reads exercise local preference.
            assert direct == [
                ("ReadShared", a, b),
                ("ReadShared", a if local_c2c else min(a, b + 1), a + 1),
                ("ReadShared", b + 1 if local_c2c else min(a, b + 1), b),
            ], (node, direct)
        else:
            assert not direct
        assert {
            c for _, c, m, e, x, k in events[shared] if m == "L1Cache" and e == "Inv"
        } == {a, a + 1, b}
        assert [k for _, c, m, e, x, k in events[shared] if x == "S>Upgrade"] == [
            f"req={b + 1}"
        ]
        for addr, ops in (
            (shared, ("RWRW" if case.shared else "RWRRWRR")),
            (dirty, "RW"),
            (base + 0x500, "R"),
            (base + 0x580, "RWR"),
        ):
            assert (
                "".join(e[0] for t, c, m, e, x, k in events[addr] if m == "Port") == ops
            )
        for addr, route in ((base + 0x500, "V>Grant"), (base + 0x580, "I>Fill")):
            assert (route, f"req={b}") in [
                (x, k) for t, c, m, e, x, k in events[addr] if e == "GetS"
            ]
        # Compare the same third reader before the write on each shared line.
        req = next((t, x) for t, c, m, e, x, k in events[shared] if k == f"req={b}")
        assert req[1] == ("S>SharedFwd" if case.shared else "S>SharedFill")
        first = next(p for p in packets[v + 0x200] if p[0] == b)
        assert first[1] < req[0] < first[2]
        results[f"third_reader{node}"] = (first[2] - first[1]) // CLOCK
    return results


def check_shared(case, stats, totals, *, local_c2c, owned=False):
    """Match each directory decision to a private response and delivery."""
    if owned:
        assert (
            totals["owned_shared"]
            == totals["owned_shared_local"] + totals["owned_shared_cross"]
        )
        assert totals["owned_shared"] == stats.get(
            "system.ruby.L2Cache_Controller.Owned.ForwardShared::total", 0
        )
        # The no-forwarding control covers clean S only. DRAM may be stale
        # in Owned, so a dirty shared read always requires a private donor.
        if not case.shared:
            assert (
                totals["owned_shared"] == totals["shared_local"] + totals["ReadShared"]
            )
        for event in (
            "DirtyOwner",
            "CleanAck",
            "Decide",
            "OwnerPut",
            "LastOwnedAck",
            "Migrate",
            "RetryAdopt",
            "Adopted",
            "KeepOwner",
            "RetryCold",
            "FallCold",
            "FallGone",
        ):
            assert totals[event] == stats.get(
                f"system.ruby.L2Cache_Controller.{event}::total", 0
            )
        for event in ("Adopt", "RejectAdopt", "ColdAdopt"):
            assert totals[event] == stats.get(
                f"system.ruby.L1Cache_Controller.{event}::total", 0
            )
        fallback = totals["FallCold"] + totals["FallGone"]
        assert fallback == stats.get(
            "system.ruby.L2Cache_Controller.Fallback.OwnerPut::total", 0
        )
        if totals["Decide"]:
            direct = totals["OwnerPut"] - fallback
            assert totals["Decide"] == totals["Migrate"] + direct
            assert totals["Migrate"] == totals["decide_migrate"]
            assert direct == totals["decide_wide"] + totals["decide_used"]
            for event in ("Migrate", "OwnerPut"):
                expected = direct if event == "OwnerPut" else totals[event]
                assert expected == stats.get(
                    f"system.ruby.L2Cache_Controller.Deciding.{event}::total", 0
                )
        assert totals["Adopted"] == totals["Adopt"]
        assert totals["Migrate"] == totals["Adopted"] + totals["KeepOwner"] + fallback
        assert totals["RejectAdopt"] == (
            totals["RetryAdopt"] + totals["KeepOwner"] + totals["FallGone"]
        )
        assert totals["ColdAdopt"] == totals["RetryCold"] + totals["FallCold"]
    else:
        assert bool(totals["ReadShared"]) == case.shared
    assert totals["ReadShared"] == (
        totals["shared_remote_required"] + totals["shared_remote_avoidable"]
    )
    assert (
        totals["shared_local"] + totals["ReadShared"]
        == stats.get("system.ruby.L2Cache_Controller.ForwardShared::total", 0)
        == stats.get("system.ruby.L1Cache_Controller.ReadShared::total", 0)
    )
    if not local_c2c:
        return {}
    assert not totals["shared_remote_avoidable"]
    return {
        key: totals[key]
        for key in (
            "shared_local",
            "shared_remote_required",
            "shared_remote_avoidable",
            "shared_cross_probe",
        )
    }


def analyze(case, *, downgrade=False, local_c2c=False):
    folder, _ = experiment(downgrade, local_c2c)
    path = folder / case.name
    downgrade = downgrade or local_c2c
    log = (path / "run.log").read_text()
    total = 8 * case.rounds
    expected = (
        f"NUMA PASS threads=8 rounds={case.rounds} cold=68 shared=2 dirty=2 cas0={total} cas1={total} errors=0"
        if case.directed
        else f"PTHREAD PASS threads=8 rounds={case.rounds} tickets={total} cas={total} transfers={total} errors=0"
    )
    assert expected in log and "exiting with last active thread context (code 0)" in log
    end = int(re.search(r"Exit at tick (\d+)", log)[1])
    assert f"NUMA settled at tick {end + 2_000_000}" in log
    counts = {}
    for line in (path / "stats.txt").read_text().splitlines():
        f = line.split()
        if len(f) >= 2 and f[1].isdigit():
            counts[f[0]] = int(f[1])
        elif f and f[0] == "system.ruby.m_outstandReqHistSeqr::mean":
            counts[f[0]] = float(f[1])
    traffic = topology(case, path, counts, downgrade=downgrade, local_c2c=local_c2c)
    events, pages, packets, failures = trace(case, path, log)
    transfers, totals = {}, Counter()
    for addr, records in events.items():
        try:
            transfers[addr] = replay(
                case, addr // case.split, records, totals, local_c2c=local_c2c
            )
        except Exception as exc:
            raise AssertionError(
                f"{case.name}: invalid transaction at {addr:#x}"
            ) from exc
    for i in (0, 1):
        for op in ("read", "write"):
            assert totals[f"{op}s{i}"] == counts[f"system.mem_ctrls{i}.{op}Reqs"]
        k = f"data_responses{i}"
        assert totals[k] == traffic[k], (case.name, k, totals[k], traffic[k])
        assert totals[f"c2c_{i}{1 - i}"] and bool(totals[f"reads{i}"]) == (
            case.directed or i == 0
        )
    assert totals["inv"] == totals["ack"]
    assert bool(totals["read_probes"]) == downgrade
    assert (
        totals["inv"] + totals["inv_stalls"]
        == counts["system.ruby.L1Cache_Controller.Inv::total"]
    )
    assert totals["cross_inv"] and totals["remote_reads"] and totals["remote_llc_hits"]
    traffic.update(check_shared(case, counts, totals, local_c2c=local_c2c))
    if local_c2c and case.directed and case.shared:
        assert totals["shared_local"] >= 4 and totals["shared_remote_required"] >= 2
    assert (
        totals["local_reads"] + totals["remote_reads"]
        == totals["reads0"] + totals["reads1"]
    )
    timing = (
        directed(case, events, pages, packets, transfers, local_c2c=local_c2c)
        if case.directed
        else {}
    )
    print(f"PASS {case.name}, {len(events)} lines, {end // CLOCK} cycles", flush=True)
    return dict(
        case=case.name,
        rounds=case.rounds,
        mib=case.mib,
        link=case.link,
        shared=int(case.shared),
        cycles=end // CLOCK,
        lines=len(events),
        sc_fail=failures,
        **timing,
        **{
            k: totals[k]
            for k in (
                "reads0",
                "writes0",
                "reads1",
                "writes1",
                "local_reads",
                "remote_reads",
                "remote_llc_hits",
                "ReadShared",
                "Fwd_GETS",
                "Fwd_GETX",
                "c2c_01",
                "c2c_10",
                "inv",
                "ack",
                "cross_inv",
            )
        },
        **traffic,
    )


def main():
    if not __debug__:
        raise SystemExit("Validation requires Python assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--read-downgrade", action="store_true")
    parser.add_argument(
        "--local-c2c",
        action="store_true",
        help="Enable read downgrade and select a same-socket donor first",
    )
    parser.add_argument("--analyze-only", action="store_true")
    args = parser.parse_args()
    options = {"downgrade": args.read_downgrade, "local_c2c": args.local_c2c}
    if not args.analyze_only:
        for workload in ("numa", "coherence"):
            subprocess.run([ROOT / "tools/build-workload", workload], check=True)
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(lambda c: run(c, **options), CASES))
    rows = [analyze(c, **options) for c in CASES]
    base, off, fast, slow = rows[:4]
    for node in (0, 1):
        name = f"remote{node}_median"
        assert fast[name] < base[name] < slow[name]
    assert (
        base["local_reads"] + base["remote_reads"]
        < off["local_reads"] + off["remote_reads"]
    )
    _, result = experiment(**options)
    with result.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(base), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
