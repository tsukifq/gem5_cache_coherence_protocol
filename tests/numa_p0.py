#!/usr/bin/env python3
"""Dual DRAM replay with independent data, progress and functional checks."""

import argparse
import configparser
import csv
import hashlib
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import numa
from numa import REGION, ROOT, VA, Case

BUILD = ROOT / ".build"
OUT = BUILD / "p0"
OWNED_OUT = BUILD / "numa-owned" / "p0"
MIGRATION_OUT = BUILD / "numa-owner-migration" / "p0"
SELECTIVE_OUT = BUILD / "numa-selective"
XOR_OUT = BUILD / "numa-migration" / "p0"
XOR_BINARY = XOR_OUT / "numa_p0_xor-rv64"
GEM5 = BUILD / "gem5"
FLAGS = "ProtocolTrace,NumaVersions,NumaTransactions,SyscallBase"


def add_selection(parser):
    parser.add_argument(
        "--selective-owner-migration",
        action="store_true",
        help="Apply the bounded reader count and one-transfer rule at Home",
    )
    parser.add_argument(
        "--owner-decision-latency",
        type=int,
        help="Selection latency in cycles (default 2)",
    )


def selection_latency(parser, args):
    if not args.selective_owner_migration:
        if args.owner_decision_latency is not None:
            parser.error(
                "--owner-decision-latency requires --selective-owner-migration"
            )
        return 0
    delay = args.owner_decision_latency
    if delay is not None and delay < 1:
        parser.error("--owner-decision-latency must be positive")
    return delay or 2


def selective_dir(delay):
    return SELECTIVE_OUT if delay == 2 else SELECTIVE_OUT / f"delay-{delay}"


def check_selection(home, delay):
    assert home.getboolean("selective_owner_migration", fallback=False) == bool(delay)
    assert home.getint("owner_decision_latency", fallback=0) == delay


def run_dir(
    local_c2c,
    l1_xor_index,
    owned=False,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
):
    if owned:
        root = MIGRATION_OUT if owner_migration else OWNED_OUT
        if decision_latency:
            root = selective_dir(decision_latency) / "p0"
        if lru_latency:
            root = BUILD / "numa-lru" / "p0"
        return root / "xor" if l1_xor_index else root
    if l1_xor_index:
        return XOR_OUT / ("local-c2c" if local_c2c else "default")
    return OUT.with_name("p0-local-c2c") if local_c2c else OUT


def xor_set(addr):
    return ((addr >> 6) ^ (addr >> 11)) & 31


def check_peer_read(records, core, start, end):
    """Verify the dirty LR -> opposite socket read -> SC path on one line."""
    requests = [
        (edge, tag)
        for tick, _, machine, event, edge, tag in records
        if start < tick <= end and machine == "L2Cache" and tag.startswith("req=")
    ]
    assert requests == [
        ("O>Downgrade", f"req={core ^ 4}"),
        ("Owned>OwnedUpgrade", f"req={core}"),
    ], (core, start, end, requests)
    # Reader install can precede the dirty ACK. Either ordering must leave
    # the original LR holder responsible for the line until its own upgrade.
    notices = [
        tag
        for tick, _, machine, event, _, tag in records
        if start < tick <= end and machine == "L2Cache" and event == "DirtyOwner"
    ]
    assert notices == [f"owner={core}"]
    assert not any(
        machine == "Port" and start < tick <= end
        for tick, _, machine, _, _, _ in records
    )


def versions(
    path,
    case,
    *,
    local_c2c=False,
    l1_xor_index=False,
    owned=False,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
):
    log = (path / "run.log").read_text()
    pages = {
        int(v, 16): int(p, 16)
        for v, p in re.findall(r"NUMA page VA=(0x[0-9a-f]+) PA=(0x[0-9a-f]+)", log)
    }
    assert set(pages) == set(range(VA, VA + 2 * REGION, 4096))
    assert len(set(pages.values())) == 32
    for v, p in pages.items():
        assert p % 4096 == 0 and p // case.split == (v - VA) // REGION
    reverse = {p: v for v, p in pages.items()}
    fills = set()
    data, lr, events = {}, {}, defaultdict(list)
    # A sharer may accept the duty while its own SC is waiting for an
    # upgrade. Distinguish that race from an LR followed by a later SC.
    pending_sc, adopting_sc = set(), set()
    starts, tries = {}, Counter()
    peer_reads, observed = {}, set()
    counts, per_core = Counter(), Counter()
    schedule = {}
    # Schedules run one tick after all operations of a cycle. Multiple same-tick
    # operations can coalesce only when the line and sampled tick are identical.
    targets = {}
    previous = -1

    def sample():
        for pa, stage in targets.items():
            if pa not in data:
                continue
            for off, size in ((0, 64), (13, 17)):
                key = (previous + 1, pa + off, size)
                delta = reverse[pa & ~4095] + pa % 4096 + off - VA
                schedule[key] = delta, data[pa][off : off + size].hex(), stage
        targets.clear()

    with (path / "events.trace").open() as stream:
        for line in stream:
            if line.startswith("VERSION "):
                _, t, c, v, p, n, op, ok, amo, before, payload, after = line.split()
                tick, core, va, addr, size = (
                    int(t),
                    int(c),
                    int(v, 16),
                    int(p, 16),
                    int(n),
                )
                assert addr == pages[va & ~4095] + va % 4096 and amo == "0"
                pa, off = addr & ~63, addr % 64
                if tick != previous:
                    assert tick > previous
                    sample()
                    previous = tick
                counts["accesses"] += 1
                assert 0 <= core < 8 and size in (4, 8) and off + size <= 64
                # The arena is fresh zeroed DRAM. Only successful stores can
                # change this reference, including bytes in other writers' lanes.
                old = data.setdefault(pa, bytes(64))
                offset = va % REGION
                if l1_xor_index and va % 4096 in (0xA40, 0xAC0, 0xB40, 0xBC0):
                    assert op == "LD" and size == 8 and core == 4 * (addr // case.split)
                    fills.add(addr)
                key = core, va, size
                constrained = offset == 0x180 or 0x600 <= offset < 0x800
                direct = offset in (0x200 + 64 * (core % 4), 0x400 + 64 * (core % 4))
                if owned and op == "LD" and (core ^ 4, addr, size) in peer_reads:
                    observed.add((core ^ 4, addr, size))
                if op == "Load_Linked":
                    lr[core] = (addr, size)
                    counts["lr"] += 1
                    per_core[core, offset, "lr"] += 1
                    if owned and direct and per_core[core, offset, "lr"] % 4 == 1:
                        assert (core, addr, size) not in peer_reads
                        peer_reads[core, addr, size] = tick
                    if constrained:
                        starts.setdefault(key, tick)
                        tries[key] += 1
                if op == "Store_Conditional":
                    monitor = lr.pop(core, None)
                    if (core, pa) in adopting_sc:
                        adopting_sc.remove((core, pa))
                        counts[
                            "adopt_sc_success" if ok == "1" else "adopt_sc_failure"
                        ] += 1
                    if ok == "0":
                        assert before == payload == after == "-"
                        counts["ruby_fail"] += 1
                        continue
                    assert monitor == (addr, size), (tick, core, monitor, addr, size)
                    if constrained:
                        name = "ticket" if offset == 0x180 else "read"
                        retries = tries.pop(key) - 1
                        elapsed = tick - starts.pop(key)
                        assert elapsed > 0 and elapsed % numa.CLOCK == 0
                        per_core[core, name, "retry"] += retries
                        per_core[core, name, "max"] = max(
                            per_core[core, name, "max"], retries
                        )
                        per_core[core, name, "cycles"] = max(
                            per_core[core, name, "cycles"], elapsed // numa.CLOCK
                        )
                        per_core[core, name, retries] += 1
                    if direct:
                        action = (per_core[core, offset, "lr"] - 1) % 4
                        if owned and action == 0:
                            observed.remove((core, addr, size))
                            check_peer_read(
                                events[pa],
                                core,
                                peer_reads.pop((core, addr, size)),
                                tick,
                            )
                            counts["peer_read_" + n] += 1
                        per_core[core, "direct", action] += 1
                    per_core[core, va % REGION, size] += 1
                    counts["sc"] += 1
                assert ok == "1" and before == old.hex(), (
                    tick,
                    core,
                    hex(addr),
                    op,
                    before,
                    old.hex(),
                )
                value = bytes.fromhex(payload)
                assert len(value) == size
                if op in ("LD", "Load_Linked"):
                    assert value == old[off : off + size]
                else:
                    assert op in ("ST", "Store_Conditional")
                    if constrained and op == "Store_Conditional":
                        assert (
                            int.from_bytes(value, "little")
                            == int.from_bytes(old[off : off + size], "little") + 1
                        )
                    for i, (a, nbytes) in list(lr.items()):
                        if i != core and addr < a + nbytes and a < addr + size:
                            del lr[i]
                    data[pa] = old[:off] + value + old[off + size :]
                    counts["writes"] += 1
                assert data[pa].hex() == after, (tick, core, hex(addr), op, after)
                continue
            if line.startswith("PORT "):
                _, t, c, addr, read, sender = line.split()
                assert sender == c
                events[int(addr, 16)].append(
                    (
                        int(t),
                        int(c),
                        "Port",
                        "ReadReq" if read == "1" else "WriteReq",
                        "",
                        "",
                    )
                )
            elif ", line " in line:
                t, c, m, e, edge, _, _, raw, *rest = line.split()
                if m == "Seq":
                    if owner_migration:
                        key = int(c), int(raw[:-1], 16)
                        if e == "Begin" and rest == ["Store_Conditional"]:
                            pending_sc.add(key)
                        elif e in ("Done", "SC_Failed"):
                            pending_sc.discard(key)
                    continue
                tick, core, pa = int(t), int(c), int(raw[:-1], 16)
                events[pa].append((tick, core, m, e, edge, rest[0] if rest else ""))
                if (pa & ~4095) not in reverse:
                    continue
                if (
                    owner_migration
                    and m == "L1Cache"
                    and e == "Adopt"
                    and edge == "SM>SM"
                ):
                    counts["arena_adopt_sm"] += 1
                    if (core, pa) in pending_sc:
                        adopting_sc.add((core, pa))
                if tick != previous:
                    assert tick > previous
                    sample()
                    previous = tick
                # Sample transitions involving the dirty sharer, including
                # windows with no valid DRAM copy and no resident LLC line.
                if (
                    owned
                    and m == "L2Cache"
                    and (
                        "Owned" in edge
                        or "Migrating" in edge
                        or "Deciding" in edge
                        or "Fallback" in edge
                        or e in ("OwnerPut", "DirtyOwner", "CleanAck")
                    )
                ):
                    counts["arena_" + e] += 1
                    targets[pa] = m + "." + e + "." + edge
                elif (
                    owned
                    and m == "L1Cache"
                    and e
                    in (
                        "ReadShared",
                        "L0_Ack",
                        "WB_Ack",
                        "Ack_all",
                        "Adopt",
                        "RejectAdopt",
                        "ColdAdopt",
                    )
                ):
                    # In particular SM_IL0 -> IM may have to surrender
                    # dirty data from its TBE before retrying an upgrade.
                    targets[pa] = m + "." + e + "." + edge
                elif e in (
                    "L0_Replacement",
                    "InvOwn",
                    "InvElse",
                    "Fwd_GETS",
                    "Fwd_GETX",
                    "L1_Replacement",
                    "WriteBack",
                    "L0_DataAck",
                    "Evict",
                    "PutLast",
                    "OwnerData",
                    "MemoryRequest",
                    "Cmp",
                    "Data_Exclusive",
                    "Data_all_Acks",
                    "DataS_fromL1",
                    "GetS",
                    "GetX",
                    "LocalHit",
                    "Data",
                    "LastAck",
                    "LocalLastUpgrade",
                    "Inv",
                    "LostUpgrade",
                ):
                    targets[pa] = m + "." + e + "." + edge
    sample()
    assert not starts and not tries and not adopting_sc
    if owned:
        assert not peer_reads and not observed
        assert counts["peer_read_4"] == counts["peer_read_8"] == 8 * case.rounds
    for node in range(2):
        if l1_xor_index:
            # Check the guest really filled the four ways of each spill set.
            spill_sets = {
                xor_set(pages[VA + node * REGION + j * 4096] + 0x580) for j in range(16)
            }
            indices = Counter(
                xor_set(addr) for addr in fills if addr // case.split == node
            )
            assert spill_sets == set(range(0, 32, 2))
            assert indices == {i: 4 for i in spill_sets}, indices
        for j in range(16):
            pa = pages[VA + node * REGION + j * 4096] + 0x580
            expected = b"".join(
                (0xA17E000000000001 | node << 32 | j << 16 | k << 8).to_bytes(
                    8, "little"
                )
                for k in range(8)
            )
            assert data[pa] == expected
    for addr, records in events.items():
        assert 0 <= addr < 2 * case.split and addr % 64 == 0
        try:
            numa.replay(
                case,
                addr // case.split,
                records,
                counts,
                local_c2c=local_c2c and case.shared,
                owned=owned,
                owner_migration=owner_migration,
                decision_latency=decision_latency,
                lru_latency=lru_latency,
            )
        except Exception as exc:
            raise AssertionError(f"{case.name} PA {addr:#x}") from exc
    return counts, per_core, schedule


def plan(path, schedule):
    with path.open("w") as f:
        # Insert future events in descending order on the gem5 event queue.
        for (tick, _, size), (delta, _, _) in reversed(schedule.items()):
            print(tick, delta, size, file=f)


def compare(path, schedule):
    seen = set()
    bad = Counter()
    log = (path / "run.log").read_text()
    for t, p, n, ok, data in re.findall(
        r"PROBE (\d+) (0x[0-9a-f]+) (\d+) (\d+) ([0-9a-f]+)", log
    ):
        key = (int(t), int(p, 16), int(n))
        assert key not in seen
        seen.add(key)
        _, expected, stage = schedule[key]
        if ok != "1" or data != expected:
            bad[stage, "stale" if ok == "1" else "missing"] += 1
    assert seen == schedule.keys(), (len(seen), len(schedule))
    return bad


def marker_plan(path, schedule):
    """Write a marker in transit, verify after dequeue, restore before reuse."""
    pairs = {
        "L0Cache.L0_Replacement.M>I": ("L1Cache.WriteBack.", "private"),
        "L1Cache.L1_Replacement.MM>M_I": ("L2Cache.PutLast.O>V", "network"),
        "L2Cache.Evict.V>Retire": ("Directory.MemoryRequest.", "backend"),
    }
    pending, output, markers, reads = {}, {}, {}, {}
    covered = Counter()
    for (tick, addr, size), (delta, data, stage) in schedule.items():
        if size != 64 or delta % 4096 != 0x580:
            continue
        if addr in pending:
            start, finish, label = pending.pop(addr)
            if not stage.startswith(finish):
                continue
            assert data[6:8] == "00" and tick - start > 4
            for when, value in ((start, 90), (tick + 1, 0)):
                markers[when, addr + 3] = value
                output[when, addr + 3] = f"{when} {delta + 3} 1 {value}"
            for when, byte in ((start + 1, "5a"), (tick, "5a"), (tick + 2, "00")):
                reads[when, addr, 64] = delta, data[:6] + byte + data[8:], label
                output[when, addr] = f"{when} {delta} 64"
            covered[label] += 1
        if stage in pairs:
            pending[addr] = (tick, *pairs[stage])
    assert set(covered) == {"private", "network", "backend"}, covered
    path.write_text("".join(output[k] + "\n" for k in sorted(output, reverse=True)))
    return markers, reads, covered


def check_markers(path, markers, reads):
    writes = re.findall(
        r"POKE (\d+) (0x[0-9a-f]+) 1 1 ([0-9a-f]{2})", (path / "run.log").read_text()
    )
    assert len(writes) == len(markers)
    assert {(int(t), int(p, 16)): int(b, 16) for t, p, b in writes} == markers
    bad = compare(path, reads)
    assert not bad, bad


CASES = (
    Case("control", 4),
    Case("downgrade", 4),
    Case("slow-control", 16, 60),
    Case("slow", 16, 60),
    Case("pressure", 4, 1, shared=False),
)


def enabled(case):
    return not case.name.endswith("control")


def simulate(
    case,
    path,
    schedule=None,
    *,
    flags=FLAGS,
    local_c2c=False,
    l1_xor_index=False,
    owned=False,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
):
    path.mkdir(exist_ok=True, parents=True)
    cmd = [
        GEM5 / "build/RISCV_MESI_Ex/gem5.debug",
        "-d",
        path,
        "--debug-flags=" + flags,
        "--debug-file=events.trace",
        GEM5 / "configs/example/mesi_ex_cpu.py",
        "--binary",
        XOR_BINARY if l1_xor_index else BUILD / "numa_p0-rv64",
        "--num-sockets=2",
        "--numa-test",
        f"--rounds={case.rounds}",
        "--abs-max-tick=3000000000",
        f"--socket-link-latency={case.link}",
    ]
    cmd.append("--read-downgrade" if enabled(case) else "--no-read-downgrade")
    cmd.append("--local-c2c" if local_c2c and case.shared else "--no-local-c2c")
    if l1_xor_index:
        cmd.append("--l1-xor-index")
    if owned:
        assert enabled(case) and local_c2c
        cmd.append("--owned")
    if owner_migration:
        assert owned
        cmd.append("--owner-migration")
    if decision_latency:
        assert owner_migration
        cmd.extend(
            [
                "--lru-owner-migration"
                if lru_latency
                else "--selective-owner-migration",
                f"--owner-decision-latency={decision_latency}",
            ]
        )
    if lru_latency:
        cmd.append(f"--lru-latency={lru_latency}")
    if not case.shared:
        cmd.append("--no-shared-c2c")
    if case.name == "pressure":
        cmd.extend(["--l0d_size=1KiB", "--l0d_assoc=1"])
    if schedule:
        cmd.extend(["--numa-probes", schedule])
    with (path / "run.log").open("w") as log:
        subprocess.run(
            cmd, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=900
        )


def progress(case, log, per_core):
    r = case.rounds
    info = [
        {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", row)}
        for row in re.findall(r"^P0 core=.*$", log, re.MULTILINE)
    ]
    assert [d["core"] for d in info] == list(range(8))
    totals = Counter()
    details = []
    for i, d in enumerate(info):
        assert d["errors"] == 0 and d["reads"] >= d["observed"] >= 4
        assert d["wrong_path"] == r and d["conflict_fail"] == d["tickets"] == 2 * r
        assert d["progress"] == 8 * r
        lane = 64 * (i % 4)
        for base, width in [(0x600, 8), (0x700, 4)]:
            assert per_core[i, base + lane, width] == 4 * r
        assert per_core[i, 0x180, 8] == 2 * r
        assert per_core[i, 0x800 + lane, "lr"] == r and not per_core[i, 0x800 + lane, 8]
        assert per_core[i, 0x900 + lane, "lr"] == 12 * r
        assert (
            per_core[i, 0x200 + lane, "lr"] == per_core[i, 0x400 + lane, "lr"] == 4 * r
        )
        for j, k in enumerate(
            ("read_fail", "conflict_fail", "other_fail", "same_line_fail")
        ):
            assert per_core[i, "direct", j] == 2 * r - d[k]
            totals[k] += d[k]
        for label, retries, maximum in (
            ("read", "retries", "max_retry"),
            ("ticket", "ticket_retries", "ticket_max"),
        ):
            assert (
                d[retries] == per_core[i, label, "retry"]
                and d[maximum] == per_core[i, label, "max"]
            )
            totals[retries] += d[retries]
            totals[maximum] = max(totals[maximum], d[maximum])
            cycles = per_core[i, label, "cycles"]
            totals[label + "_cycles"] = max(totals[label + "_cycles"], cycles)
            hist = {
                k: per_core[i, label, k]
                for k in range(d[maximum] + 1)
                if per_core[i, label, k]
            }
            successes = d["progress" if label == "read" else "tickets"]
            assert sum(hist.values()) == successes
            details.append(
                {
                    "case": case.name,
                    "core": i,
                    "loop": label,
                    "successes": successes,
                    "retries": d[retries],
                    "max_retries": d[maximum],
                    "max_cycles": cycles,
                    "retry_counts": " ".join(f"{k}={v}" for k, v in hist.items()),
                }
            )
    assert (
        f"P0 PASS threads=8 rounds={r} versions={48 * r} conflict_fail={16 * r} "
        f"progress={64 * r} tickets={16 * r} same_line_fail={totals['same_line_fail']} "
        f"wrong_path={8 * r} errors=0"
    ) in log
    return totals, details


def guarded_branch(
    pc,
    analyze_only,
    *,
    local_c2c=False,
    l1_xor_index=False,
    owned=False,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
):
    """Count confirmed direction misses within the guarded post-store windows."""
    case = CASES[1]
    root = run_dir(
        local_c2c, l1_xor_index, owned, owner_migration, decision_latency, lru_latency
    )
    path = root / "branch"
    if not analyze_only:
        simulate(
            case,
            path,
            flags="Branch,NumaVersions",
            local_c2c=local_c2c,
            l1_xor_index=l1_xor_index,
            owned=owned,
            owner_migration=owner_migration,
            decision_latency=decision_latency,
            lru_latency=lru_latency,
        )
    assert finish(path) == finish(root / case.name)
    predicted, active, observed = {}, {}, Counter()
    trace = hashlib.sha256()
    with (path / "events.trace").open() as stream:
        for line in stream:
            if line.startswith("VERSION "):
                trace.update(line.encode())
                fields = line.split()
                core, v, op = int(fields[2]), int(fields[3], 16) - VA, fields[6]
                if v % REGION // 256 != 8:
                    continue
                writer = (v // REGION) * 4 + (v % 256) // 64
                if core == (writer ^ 4) and op == "ST":
                    assert writer not in active
                    active[writer] = [0, False]
                if writer in active and core == writer:
                    assert op != "Load_Linked"
                    if op == "LD":
                        active[writer][0] += 1
                        if active[writer][0] == 2:
                            observed[writer] += active.pop(writer)[1]
            elif f"{pc:#x}" in line:
                match = re.match(r"\d+: system.cpu(\d+)\.branchPred: .*sn:(\d+)", line)
                if not match:
                    continue
                core, seq = map(int, match.groups())
                fallthrough = re.search(
                    rf"PC:{pc:#x}, DirectCond\) -> taken:0, target:\((0x\w+)=>", line
                )
                if fallthrough:
                    predicted[core, seq] = int(fallthrough[1], 16)
                # An actual target four bytes beyond the predicted LR.D
                # skips exactly that instruction. Exclude training misses.
                if core in active and (core, seq) in predicted:
                    target = predicted[core, seq] + 4
                    if f"PC {pc:#x} -> T: {target:#x}" in line:
                        active[core][1] = True
    reference = hashlib.sha256()
    with (root / case.name / "events.trace").open("rb") as stream:
        for line in stream:
            if line.startswith(b"VERSION "):
                reference.update(line)
    assert (
        reference.digest() == trace.digest() and not active and sum(observed.values())
    )
    print("Guarded branch mispredictions by core", sorted(observed.items()))


def config(
    case,
    path,
    c,
    *,
    local_c2c=False,
    l1_xor_index=False,
    owned=False,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(path / "config.ini")
    assert not cfg["system.ruby"].getboolean("access_backing_store")
    for node in range(2):
        home = cfg[f"system.ruby.home{node}"]
        assert home.getboolean("owned", fallback=False) == owned
        assert home.getboolean("owner_migration", fallback=False) == owner_migration
        check_selection(home, decision_latency)
        assert home.getboolean("lru_owner_migration", fallback=False) == bool(
            lru_latency
        )
    hashed = {s for s in cfg if cfg[s].getboolean("xor_index", fallback=False)}
    private = {cfg[f"system.ruby.l1_cntrl{i}"]["cache"] for i in range(8)}
    assert hashed == (private if l1_xor_index else set())
    for name in private:
        assert [cfg[name].getint(k) for k in ("size", "assoc", "start_index_bit")] == [
            8192,
            4,
            6,
        ]
    for i in range(8):
        l1 = cfg[f"system.ruby.l1_cntrl{i}"]
        assert l1.getboolean("read_downgrade") == enabled(case)
        assert l1.getboolean("owned", fallback=False) == owned
        assert l1.getboolean("owner_migration", fallback=False) == owner_migration
        assert l1.getboolean("lru_owner_migration", fallback=False) == bool(lru_latency)
        assert l1.getint("lru_latency", fallback=0) == lru_latency
        if l1_xor_index or owned:
            l0d = cfg[cfg[f"system.ruby.l0_cntrl{i}"]["Dcache"]]
            expected = (1024, 1) if case.name == "pressure" else (4096, 2)
            assert (l0d.getint("size"), l0d.getint("assoc")) == expected
        for q in ("bufferFromL0", "bufferToL0"):
            assert cfg[l1[q]].getboolean("ordered")
    stats = {}
    for line in (path / "stats.txt").read_text().splitlines():
        f = line.split()
        if len(f) >= 2 and f[1].isdigit():
            stats[f[0]] = int(f[1])
        elif f and f[0] == "system.ruby.m_outstandReqHistSeqr::mean":
            stats[f[0]] = float(f[1])
    traffic = numa.topology(case, path, stats, local_c2c=local_c2c)
    for i in (0, 1):
        for op in ("read", "write"):
            assert c[f"{op}s{i}"] == stats[f"system.mem_ctrls{i}.{op}Reqs"]
        assert c[f"data_responses{i}"] == traffic[f"data_responses{i}"]
        assert c[f"c2c_{i}{1 - i}"]
    assert c["inv"] == c["ack"] and c["cross_inv"] and c["remote_reads"]
    if local_c2c:
        assert bool(c["shared_local"] - c["owned_shared_local"]) == case.shared
    assert c["read_probes"] == c["downgrade_E"] + c["downgrade_M"] + c["raced"]
    assert bool(c["read_probes"]) == enabled(case)
    if enabled(case):
        assert min(c["downgrade_E"], c["downgrade_M"], c["cross_probes"]) > 0
    shared = numa.check_shared(
        case, stats, c, local_c2c=local_c2c and (case.shared or not owned), owned=owned
    )
    # The pressure control disables forwarding from clean S only. Owned
    # readers still need a private copy, even with donor preference off.
    if owned and not case.shared:
        for key in (
            "shared_local",
            "shared_remote_required",
            "shared_remote_avoidable",
            "shared_cross_probe",
        ):
            shared[key] = c[key]
    return shared


def trace_digest(path):
    h = hashlib.sha256()
    # SLICC source line numbers move on recompilation. Compare the complete
    # ordered transitions, data bytes, accepted memory and network traffic.
    with (path / "events.trace").open("rb") as f:
        for line in f:
            if b"NUMA_ORIGIN " in line:
                line = line.split(b"NUMA_ORIGIN ")[1]
            h.update(line)
    return h.digest()


def finish(path):
    log = (path / "run.log").read_text()
    end = int(
        re.search(
            r"Exit at tick (\d+) - exiting with last active thread context \(code 0\)",
            log,
        )[1]
    )
    assert "P0 PASS" in log and f"NUMA settled at tick {end + 2000000}" in log
    assert "More than one Abstract Controller with RW" not in log
    return end


def validate(
    case,
    analyze_only,
    *,
    local_c2c=False,
    l1_xor_index=False,
    owned=False,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
):
    options = {
        "local_c2c": local_c2c,
        "l1_xor_index": l1_xor_index,
        "owned": owned,
        "owner_migration": owner_migration,
        "decision_latency": decision_latency,
        "lru_latency": lru_latency,
    }
    root = run_dir(**options)
    path = root / case.name
    if not analyze_only:
        simulate(case, path, **options)
    tick = finish(path)
    c, per_core, s = versions(path, case, **options)
    traffic = config(case, path, c, **options)
    p, details = progress(case, (path / "run.log").read_text(), per_core)
    digest = trace_digest(path)
    stages = Counter(stage for (_, _, n), (_, _, stage) in s.items() if n == 64)
    assert stages["L0Cache.L0_Replacement.M>I"] and stages["L2Cache.Evict.V>Retire"]
    if enabled(case):
        assert stages["L0Cache.Fwd_GETS.M>S"]
    if case.name == "pressure":
        assert c["raced"] > 0
    plan(path / "plan", s)
    covered = Counter()
    for variant, filename in (("read", "plan"), ("mark", "markers")):
        if variant == "mark":
            if case.name not in ("control", "downgrade"):
                continue
            writes, reads, covered = marker_plan(path / filename, s)
        check = root / (case.name + "-" + variant)
        if not analyze_only:
            simulate(case, check, path / filename, **options)
        assert finish(check) == tick and trace_digest(check) == digest, (
            case.name,
            variant,
            "timing changed",
        )
        if variant == "read":
            bad = compare(check, s)
            assert not bad, (case.name, bad)
        else:
            check_markers(check, writes, reads)
    markers = sum(covered.values())
    row = {
        "case": case.name,
        "rounds": case.rounds,
        "link": case.link,
        "downgrade": int(enabled(case)),
        "c2c": int(case.shared),
        "cycles": tick // numa.CLOCK,
        "accesses": c["accesses"],
        "writes": c["writes"],
        "probes": len(s),
        "markers": markers,
        "direct_pairs": 16 * case.rounds,
        "read_fail": p["read_fail"],
        "conflict_fail": p["conflict_fail"],
        "other_fail": p["other_fail"],
        "same_line_fail": p["same_line_fail"],
        "guarded": 8 * case.rounds,
        "progress": 64 * case.rounds,
        "retries": p["retries"],
        "max_retry": p["max_retry"],
        "read_max_cycles": p["read_cycles"],
        "tickets": 16 * case.rounds,
        "ticket_retries": p["ticket_retries"],
        "ticket_max": p["ticket_max"],
        "ticket_max_cycles": p["ticket_cycles"],
        "downgrade_E": c["downgrade_E"],
        "downgrade_M": c["downgrade_M"],
        "raced": c["raced"],
        "cross_probes": c["cross_probes"],
        "inv": c["inv"],
        "acks": c["ack"],
        **traffic,
    }
    if owned:
        owned_probes = sum(
            1
            for _, _, stage in s.values()
            if stage.startswith("L2Cache.") and "Owned" in stage
        )
        assert owned_probes and c["arena_DirtyOwner"]
        row.update(
            owned=1,
            local_c2c=int(local_c2c and case.shared),
            owned_probes=owned_probes,
            peer_read_no_dram_w=c["peer_read_4"],
            peer_read_no_dram_d=c["peer_read_8"],
            arena_dirty_owners=c["arena_DirtyOwner"],
            arena_owner_puts=c["arena_OwnerPut"],
            dirty_owners=c["DirtyOwner"],
            owner_puts=c["OwnerPut"],
            owned_x_last_ack=c["LastOwnedAck"],
            owned_shared=c["owned_shared"],
            owned_shared_cross=c["owned_shared_cross"],
            mem_reads=c["reads0"] + c["reads1"],
            mem_writes=c["writes0"] + c["writes1"],
        )
    if owner_migration:
        # A reader evicting concurrently can refuse to adopt. The original
        # dirty PUTX remains live until another reader accepts or none remain.
        fallback = c["FallCold"] + c["FallGone"]
        assert c["Migrate"] == c["Adopted"] + c["KeepOwner"] + fallback
        if lru_latency:
            row.update(
                lru_latency=lru_latency,
                cold=c["ColdAdopt"],
                retried_cold=c["RetryCold"],
                fallback=fallback,
                fall_gone=c["FallGone"],
            )
        assert c["Adopted"] == c["Adopt"]
        if decision_latency:
            assert c["Decide"] == c["Migrate"] + c["OwnerPut"] - fallback
            assert (
                c["arena_Decide"]
                == c["arena_Migrate"]
                + c["arena_OwnerPut"]
                - c["arena_FallCold"]
                - c["arena_FallGone"]
            )
            decision_probes = sum("Deciding" in stage for _, _, stage in s.values())
            assert decision_probes and c["arena_Decide"]
            row.update(
                decision_latency=decision_latency,
                lru_latency=lru_latency,
                decisions=c["Decide"],
                arena_decisions=c["arena_Decide"],
                decision_probes=decision_probes,
                history_bypass=c["decide_used"],
                fanout_bypass=c["decide_wide"],
                decision_cycles=c["decide_cycles"],
                decision_stalls=c["decide_stalls"],
            )
        else:
            assert not c["OwnerPut"]
        assert c["RejectAdopt"] == c["RetryAdopt"] + c["KeepOwner"] + c["FallGone"]
        probes = sum(
            1
            for _, _, stage in s.values()
            if "Migrating" in stage
            or "Fallback" in stage
            or stage.startswith(
                ("L1Cache.Adopt.", "L1Cache.RejectAdopt.", "L1Cache.ColdAdopt.")
            )
        )
        assert probes and c["arena_Migrate"] and c["arena_Adopted"]
        row.update(
            owner_migration=1,
            migration_probes=probes,
            arena_migrations=c["arena_Migrate"],
            arena_adopted=c["arena_Adopted"],
            arena_adopt_sm=c["arena_adopt_sm"],
            adopt_sc_success=c["adopt_sc_success"],
            adopt_sc_failure=c["adopt_sc_failure"],
            migrations=c["Migrate"],
            adopted=c["Adopted"],
            retried=c["RetryAdopt"],
            kept=c["KeepOwner"],
            rejected=c["RejectAdopt"],
        )
    if l1_xor_index or owned:
        for stage in ("private", "network", "backend"):
            row["markers_" + stage] = covered[stage]
    print(
        case.name,
        "PASS",
        len(s),
        "functional reads",
        markers,
        "marker transfers",
        flush=True,
    )
    return row, details


def export_ticket_race(path, target):
    """Extract an LR/SC window where adoption overlaps a stalled shared read."""
    # Resolve the ticket on node 1 using the guest page map. Select by
    # protocol events instead of fixing a tick range or an adopting core.
    log = (path / "run.log").read_text()
    base = re.search(rf"NUMA page VA={VA + REGION:#x} PA=(0x[0-9a-f]+)", log)
    ticket = hex(int(base[1], 16) + 0x180)
    records, linked, pending = [], {}, {}
    adopter = None
    with (path / "events.trace").open() as f:
        for line in f:
            if ticket not in line:
                continue
            if line.startswith("VERSION "):
                _, t, c, _, p, n, event, ok, _, _, val, _ = line.split()
                if p != ticket or event not in ("Load_Linked", "Store_Conditional"):
                    continue
                assert n == "8"
                machine, edge = "VERSION", ""
                tag = f"ok={ok}"
                if ok == "1":
                    tag += f" value={int.from_bytes(bytes.fromhex(val), 'little')}"
                if event == "Load_Linked":
                    linked[c] = len(records)
                else:
                    pending.pop(c, None)
            elif f", line {ticket}]" in line:
                t, c, machine, event, edge, _, _, _, *rest = line.split()
                tag = rest[0] if rest else ""
                if machine == "Seq" and event == "Begin" and tag == "Store_Conditional":
                    pending[c] = linked[c]
                    edge = ""
                elif machine == "L1Cache":
                    if event == "Adopt" and edge == "SM>SM" and c in pending:
                        adopter, start = c, pending[c]
                    elif event not in (
                        "Store",
                        "ReadShared",
                        "WB_Ack",
                        "Ack_all",
                        "DataS_fromL1",
                        "Inv",
                    ):
                        continue
                elif machine == "L2Cache":
                    old, new = edge.split(">")
                    if old == new and not tag and old not in ("Deciding", "Migrating"):
                        continue
                else:
                    continue
            else:
                continue
            records.append((int(t) // numa.CLOCK, ticket, machine, c, event, edge, tag))
            if machine == "VERSION" and event == "Store_Conditional" and c == adopter:
                window = records[start:]
                if any(row[4:6] == ("GetS", "Deciding>Deciding") for row in window):
                    assert ok == "1"
                    break
                adopter = None
        else:
            raise AssertionError("No concurrent ticket SC, adoption and stalled GetS")
    with target.open("w", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(
            ("cycle", "pa", "machine", "id", "event", "transition", "detail")
        )
        writer.writerows(window)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_selection(parser)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument(
        "--owned",
        action="store_true",
        help="Test dirty shared ownership on the three read-downgrade cases with local C2C",
    )
    parser.add_argument(
        "--owner-migration",
        action="store_true",
        help="Test migration of dirty responsibility on owner eviction, requires --owned",
    )
    parser.add_argument(
        "--l1-xor-index",
        action="store_true",
        help="Exercise hashed private L1s with the dedicated conflict guest under .build/numa-migration/p0",
    )
    parser.add_argument(
        "--local-c2c",
        action="store_true",
        help="Run the downgraded cases with local donor preference and the no-forwarding pressure control",
    )
    parser.add_argument(
        "--branch-pc",
        type=lambda value: int(value, 0),
        help="Also verify the bnez PC in this build's guarded_lr",
    )
    parser.add_argument("--lru-owner-migration", action="store_true")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Assertions must be enabled")
    if args.lru_owner_migration:
        if args.selective_owner_migration or args.owner_decision_latency not in (
            None,
            2,
        ):
            parser.error("LRU P0 uses the default two-stage timing")
        args.selective_owner_migration = True
    delay = selection_latency(parser, args)
    if delay:
        args.owner_migration = True
    if args.owner_migration and not args.owned:
        parser.error("--owner-migration requires --owned")
    if args.owned:
        args.local_c2c = True
    options = {
        "local_c2c": args.local_c2c,
        "l1_xor_index": args.l1_xor_index,
        "owned": args.owned,
        "owner_migration": args.owner_migration,
        "decision_latency": delay,
        "lru_latency": 2 if args.lru_owner_migration else 0,
    }
    if not args.analyze_only:
        target = "numa_p0_xor" if args.l1_xor_index else "numa_p0"
        subprocess.run([ROOT / "tools/build-workload", target], check=True)
    cases = [c for c in CASES if not args.local_c2c or enabled(c)]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        result = list(
            pool.map(
                lambda case: validate(case, args.analyze_only, **options),
                cases,
            )
        )
    rows = [row for row, _ in result]
    if args.branch_pc:
        guarded_branch(args.branch_pc, args.analyze_only, **options)
    for row in rows:
        expected = 0 if row["downgrade"] else row["direct_pairs"]
        assert row["read_fail"] == expected, (row["case"], row["read_fail"], expected)
    prefix = "numa-p0-local-c2c" if args.local_c2c else "numa-p0"
    results = ROOT / "results"
    if delay == 2 and not args.l1_xor_index:
        target = (
            "numa-lru-sc.csv" if args.lru_owner_migration else "numa-selective-sc.csv"
        )
        export_ticket_race(run_dir(**options) / "slow", results / target)
    if args.owned:
        prefix = "numa-p0-owner-migration" if args.owner_migration else "numa-p0-owned"
        if delay:
            prefix = "numa-p0-lru" if args.lru_owner_migration else "numa-p0-selective"
            if delay != 2:
                results = run_dir(**options)
        if args.l1_xor_index:
            prefix += "-xor"
    elif args.l1_xor_index:
        results = run_dir(**options)
        prefix += "-xor"
    for name, data in (
        (prefix, rows),
        (prefix + "-cores", [d for _, details in result for d in details]),
    ):
        with (results / (name + ".csv")).open("w", newline="") as f:
            writer = csv.DictWriter(f, data[0], lineterminator="\n")
            writer.writeheader()
            writer.writerows(data)


if __name__ == "__main__":
    main()
