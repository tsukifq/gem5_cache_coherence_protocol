#!/usr/bin/env python3
"""Force last-owner transfers, upgrades and both dirty-shared eviction paths."""

import argparse
import configparser
import csv
import re
import subprocess
from collections import Counter, defaultdict

from numa import CLOCK, REGION, VA, Case, check_shared, replay, topology
from numa_compare import ENTRY, GEM5, ROOT, counters, invalidations
from numa_donors import verify_data
from numa_p0 import add_selection, check_selection, selection_latency, selective_dir
from numa_protocol_audit import parse

OUT = ROOT / ".build/numa-owned/directed"
MIGRATION_OUT = ROOT / ".build/numa-owner-migration/directed"


def location(owner_migration, delay):
    if delay:
        return selective_dir(delay) / "directed"
    return MIGRATION_OUT if owner_migration else OUT


def run(owner_migration=False, delay=0):
    out = location(owner_migration, delay)
    run_directed(out, "numa_owned", 20, owner_migration, delay=delay)


def run_directed(out, target, link, owner_migration, *, schedule=None, delay=0):
    subprocess.run([ROOT / "tools/build-workload", target], check=True)
    out.mkdir(parents=True, exist_ok=True)
    cmd = [
        GEM5 / "build/RISCV_MESI_Ex/gem5.debug",
        "-d",
        out,
        "--debug-flags=SyscallBase,TierRequests,NumaVersions,NumaTransactions,ProtocolTrace",
        "--debug-file=events.trace",
        ENTRY,
        "--binary",
        ROOT / f".build/{target}-rv64",
        "--numa-test",
        "--num-sockets=2",
        "-n",
        "8",
        "--rounds=1",
        "--memory-mode=local",
        "--cpu-type=RiscvO3CPU",
        "--mem-type=DDR3_1600_8x8",
        "--mem-size=64MiB",
        "--l2_size=32KiB",
        f"--socket-link-latency={link}",
        "--abs-max-tick=1500000000",
        "--shared-c2c",
        "--read-downgrade",
        "--local-c2c",
        "--owned",
    ]
    if owner_migration:
        cmd.append("--owner-migration")
    if delay:
        assert owner_migration
        cmd.extend(["--selective-owner-migration", f"--owner-decision-latency={delay}"])
    if schedule:
        cmd.extend(["--numa-probes", schedule])
    with (out / "run.log").open("w") as log:
        subprocess.run(
            cmd, stdout=log, stderr=subprocess.STDOUT, timeout=480, check=True
        )


def handoff(slot, peer, rows, end):
    """Check the actual probe, ACK, PUTX retirement and return of writer data."""
    keys = [
        ("L1Cache", slot, "L1_Replacement"),
        ("L2Cache", slot // 4, "Migrate"),
        ("L1Cache", peer, "Adopt"),
        ("L2Cache", slot // 4, "Adopted"),
        ("L2Cache", slot // 4, "PutStale"),
        ("L1Cache", slot, "WB_Ack"),
        ("L2Cache", slot // 4, "OwnedAlone"),
        ("L1Cache", peer, "Fwd_GETX"),
    ]
    trace = [
        (t, (m, c, e)) for t, c, m, e, _, _ in rows if t <= end and (m, c, e) in keys
    ]
    assert [key for _, key in trace] == keys, trace
    retire, start, adopt, commit, stale, done, write, direct = [t for t, _ in trace]
    # Waking request_in can consume the stalled PUTX in the same cycle.
    assert retire < start < adopt < commit <= stale < done < write < direct
    # Both homes are local to the old owner. Control must travel to the
    # other socket and return before the original PUTX can be retired.
    assert peer // 4 != slot // 4
    assert min(adopt - start, commit - adopt) >= (8 + 20 + 1) * CLOCK
    return (commit - start) // CLOCK, (done - retire) // CLOCK


def probe(slot, address, packets, rows, transfers, *, owner_migration=False, delay=0):
    """Follow one line through the last verified load, excluding later spills."""
    lane, peer = slot % 4, slot ^ 4
    label = ("OwnedAlone", "LocalGetXAlone", "PutLast", "OwnerPut")[lane]
    writer = peer if lane == 0 else slot
    reader = slot if lane == 0 else peer
    accesses = [(slot, "ST", off) for off in range(0, 64, 8)]
    accesses.extend((peer, "LD", off) for off in range(0, 64, 8))
    if lane != 2:
        accesses.append((writer, "ST", 24))
    accesses.extend((reader, "LD", off) for off in range(0, 64, 8))
    # Threads synchronize between phases. The O3 may complete words in a
    # different order within a phase. Check payloads separately in verify_data.
    for lo, hi in ((0, 8), (8, 16), (16, len(accesses) - 8), (len(accesses) - 8, None)):
        assert sorted(p[1:] for p in packets[lo:hi]) == sorted(accesses[lo:hi])
    end = packets[-1][0]
    ports = "".join(e[0] for t, _, m, e, _, _ in rows if m == "Port" and t <= end)
    assert ports == ("RWR" if lane == 3 and not owner_migration else "R")
    # Use the actual serialized Home decisions, independent of the relative
    # arrival order of the original reader install and the downgrade ACK.
    actual = [
        (e, edge, tag)
        for t, _, m, e, edge, tag in rows
        if t <= end and m == "L2Cache" and (tag or e == "Cmp") and e != "DirtyOwner"
    ]
    expected = [
        ("GetX", "I>Fill", f"req={slot}"),
        ("GetS", "O>Downgrade", f"req={peer}"),
    ]
    if lane != 3:
        expected.append(("PutShared", "Owned>Owned", f"put={peer}"))
    forwards = [("Fwd_GETS", slot, peer)]
    migrate_cycles = put_cycles = decision_cycles = 0
    if lane in (0, 1):
        expected.append((label, "Owned>Grant", f"req={writer}"))
        if lane == 0:
            forwards.append(("Fwd_GETX", slot, peer))
    elif lane == 2:
        expected.extend(
            [
                ("PutLast", "Owned>V", f"put={slot}"),
                ("GetS", "V>Grant", f"req={peer}"),
            ]
        )
    elif owner_migration:
        label = "Migrate"
        if delay:
            expected.append(("Decide", "Owned>Deciding", f"check={slot}:0:1"))
            check, issue = [
                t
                for t, _, m, e, _, _ in rows
                if t <= end and m == "L2Cache" and e in ("Decide", "Migrate")
            ]
            assert issue - check >= delay * CLOCK
            decision_cycles = (issue - check) // CLOCK
        expected.extend(
            [
                (
                    "Migrate",
                    "Deciding>Migrating" if delay else "Owned>Migrating",
                    f"move={slot}:{peer}",
                ),
                ("Adopted", "Migrating>Owned", f"new={peer}"),
                ("PutStale", "Owned>Owned", f"stale={slot}"),
                ("OwnedAlone", "Owned>Grant", f"req={slot}"),
            ]
        )
        forwards.append(("Fwd_GETX", peer, slot))
        migrate_cycles, put_cycles = handoff(slot, peer, rows, end)
    else:
        expected.extend(
            [
                ("OwnerPut", "Owned>OwnerWB", f"put={slot}"),
                ("Cmp", "OwnerWB>S", ""),
                ("GetX", "S>Upgrade", f"req={slot}"),
                ("LastAck", "Upgrade>Fill", f"ack={peer}"),
            ]
        )
    if lane != 2:
        expected.append(("GetS", "O>Downgrade", f"req={reader}"))
        forwards.append(("Fwd_GETS", writer, reader))
    assert actual == expected, (hex(address), actual, expected)
    assert transfers == forwards, (hex(address), transfers)
    result = {
        "home": slot // 4,
        "owner": slot,
        "reader": peer,
        "pa": hex(address),
        "path": label,
        "ports": ports,
        "c2c": len(transfers),
        "accesses": len(packets),
        "last_load_tick": end,
    }
    if owner_migration:
        result.update(migrate_cycles=migrate_cycles, owner_put_cycles=put_cycles)
    if delay:
        result.update(decision_latency=delay, decision_cycles=decision_cycles)
    return result


def inspect_run(out, case, signature, owner_migration, delay=0):
    log = (out / "run.log").read_text()
    assert signature in log
    assert "exiting with last active thread context (code 0)" in log
    assert "More than one Abstract Controller with RW" not in log
    exit_tick = int(re.search(r"Exit at tick (\d+)", log)[1])
    assert f"NUMA settled at tick {exit_tick + 2000000}" in log
    pages = {
        int(v, 16): int(p, 16)
        for v, p in re.findall(r"NUMA page VA=(\w+) PA=(\w+)", log)
    }
    assert len(set(pages.values())) == 32 and set(pages) == set(
        range(VA, VA + 2 * REGION, 4096)
    )
    assert all(
        p // case.split == (v - VA) // REGION and not p % 4096 for v, p in pages.items()
    )
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(out / "config.ini")
    for i in range(8):
        l1 = cfg[f"system.ruby.l1_cntrl{i}"]
        check_selection(cfg[f"system.ruby.home{i // 4}"], delay)
        for controller in (l1, cfg[f"system.ruby.home{i // 4}"]):
            assert controller.getboolean("owned")
            assert (
                controller.getboolean("owner_migration", fallback=False)
                == owner_migration
            )
        cache = cfg[l1["cache"]]
        assert cache.getint("size") == 8192 and cache.getint("assoc") == 4
        assert not cache.getboolean("xor_index")
    stats = (out / "stats.txt").read_text()
    full = counters(stats)
    key = "system.ruby.m_outstandReqHistSeqr::mean"
    full[key] = float(re.search(rf"{re.escape(key)}\s+([\d.]+)", stats)[1])
    traffic = topology(case, out, full, downgrade=True, local_c2c=True)
    path = out / "events.trace"
    return path, pages, exit_tick, full, traffic


def replay_run(case, path, exit_tick, full, traffic, peers, owner_migration, delay=0):
    records, _ = parse(path, 0, exit_tick, capture_putx=False)
    totals = Counter()
    transfers = {
        a: replay(
            case,
            a // case.split,
            rs,
            totals,
            local_c2c=True,
            owned=True,
            owner_migration=owner_migration,
            decision_latency=delay,
        )
        for a, rs in records.items()
    }
    check_shared(case, full, totals, local_c2c=True, owned=True)
    assert totals["inv"] == totals["ack"] == invalidations(full)
    for i in (0, 1):
        assert traffic[f"data_responses{i}"] == totals[f"data_responses{i}"]
        assert peers[i] == totals[f"c2c_{i}{1 - i}"]
        for op in ("read", "write"):
            assert totals[f"{op}s{i}"] == full[f"system.mem_ctrls{i}.{op}Reqs"]
    return records, totals, transfers


def analyze(owner_migration=False, delay=0):
    out = location(owner_migration, delay)
    case = Case("directed", rounds=1)
    path, pages, exit_tick, full, traffic = inspect_run(
        out, case, "OWNED PASS threads=8 lines=8 errors=0", owner_migration, delay
    )
    accesses, peers = verify_data(path, pages)
    # All ten eviction sweeps must be present. An O3 can also issue a
    # speculative first load on the path that skips a sweep. Check these
    # extra packets too, without counting them as architectural accesses.
    fills = set()
    packets, clones = defaultdict(list), 0
    with path.open() as stream:
        for line in stream:
            if line.startswith("VERSION "):
                _, done, core, va, pa, size, op, *_ = line.split()
                addr = int(pa, 16)
                assert size == "8" and addr % 8 == 0
                node, offset = divmod(int(va, 16) - VA, REGION)
                page, off = divmod(offset, 4096)
                core = int(core)
                assert off & ~63 == 0x240 + (core % 4) * 128
                if page:
                    first = 7 if core // 4 == node else 1
                    assert op == "LD" and off % 64 == 0 and first <= page < first + 6
                    fills.add((node, core, page))
                else:
                    packets[addr & ~63].append((int(done), core, op, addr % 64))
            elif "Calling clone(" in line:
                clones += 1
    assert clones == 7
    records, totals, transfers = replay_run(
        case, path, exit_tick, full, traffic, peers, owner_migration, delay
    )
    results = []
    for slot in range(8):
        if slot % 4 != 3:
            assert all((slot // 4, slot ^ 4, j) in fills for j in range(1, 7))
        if slot % 4 >= 2:
            assert all((slot // 4, slot, j) in fills for j in range(7, 13))
        addr = pages[VA + REGION * (slot // 4)] + 0x240 + slot % 4 * 128
        results.append(
            probe(
                slot,
                addr,
                packets[addr],
                records[addr],
                transfers[addr],
                owner_migration=owner_migration,
                delay=delay,
            )
        )
    with (out / "directed.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(results[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(results)
    if owner_migration and delay in (0, 2):
        prefix = "numa-selective" if delay else "numa-owner-migration"
        (ROOT / f"results/{prefix}-directed.csv").write_bytes(
            (out / "directed.csv").read_bytes()
        )
    print(
        "PASS",
        exit_tick // 1000,
        "cycles",
        accesses,
        "checked accesses",
        totals["ack"],
        "INV/ACK pairs",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--owner-migration", action="store_true")
    add_selection(parser)
    if not __debug__:
        parser.error("Assertions must be enabled")
    args = parser.parse_args()
    delay = selection_latency(parser, args)
    migrate = args.owner_migration or bool(delay)
    if not args.analyze_only:
        run(migrate, delay)
    analyze(migrate, delay)
