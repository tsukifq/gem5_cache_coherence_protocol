#!/usr/bin/env python3
"""Replay CPU-only MESI_Ex transactions and inspect packets on both socket links."""

import argparse
import csv
import hashlib
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from numa import Case, replay, stalled_probe
from numa_compare import (
    CASES,
    CLOCK,
    ENTRY,
    EX,
    GEM5,
    OUT,
    ROOT,
    SPLIT,
    counters,
    guest,
    invalidations,
    placement,
    roi_stats,
)
from numa_compare import event as count_event

AUDIT = OUT / "audit"
RESULT = ROOT / "results/numa-protocol-audit.csv"


def run(case):
    folder = AUDIT / case
    folder.mkdir(exist_ok=True, parents=True)
    size, rounds = CASES[case]
    cmd = [
        GEM5 / f"build/RISCV_{EX}/gem5.debug",
        "-d",
        folder,
        "--debug-flags=RubyQueue,ProtocolTrace,NumaTransactions",
        "--debug-activate=global,system.ruby.network.int_links40.buffers0,system.ruby.network.int_links41.buffers0",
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
        "--shared-c2c",
        "--no-read-downgrade",
        "--no-local-c2c",
    ]
    digest = hashlib.sha256(guest(case).read_bytes()).hexdigest()
    assert digest == (OUT / EX / case / "elf.sha256").read_text().strip()
    print("Tracing", case, flush=True)
    with (folder / "run.log").open("w") as stream:
        subprocess.run(
            cmd, stdout=stream, stderr=subprocess.STDOUT, check=True, timeout=3600
        )
    assert digest == hashlib.sha256(guest(case).read_bytes()).hexdigest()
    (folder / "elf.sha256").write_text(digest + "\n")
    print("Finished", case, flush=True)


def parse(path, start, end, *, capture_putx=True):
    """Retain state transitions, each memory acceptance and only actual link PUTX."""
    events = defaultdict(list)
    links = Counter()
    busy = [set(), set()]
    peaks = [0, 0]
    stable = {"I", "O", "S", "V", "VS", "Owned"}
    with path.open() as f:
        for row in f:
            if row.startswith("PORT "):
                _, t, port, addr, rd, _ = row.split()
                events[int(addr, 16)].append(
                    (
                        int(t),
                        int(port),
                        "Port",
                        "ReadReq" if int(rd) else "WriteReq",
                        "",
                        "",
                    )
                )
            elif capture_putx and row.startswith("LINK "):
                _, t, hub, vnet, size, _ = row.split()
                if vnet == "0" and size == "72":
                    links[int(t), int(hub)] -= 1
            elif capture_putx and "system.ruby.network." in row:
                if "Enqueue arrival_time:" not in row or "Type = PUTX " not in row:
                    continue
                assert "MessageSize = Writeback_Data " in row
                fields = row.split()
                tick = int(fields[0][:-1])
                link = int(fields[1].split("int_links")[1].split(".")[0]) - 40
                addr = int(fields[11][:-1], 16)
                sender = int(fields[20].split("-")[-1])
                dirty = int(row.split(" Dirty = ")[1].split()[0])
                assert dirty in (0, 1) and 0 <= sender < 8
                assert sender // 4 == link and addr // SPLIT == 1 - link
                links[tick, link] += 1
                events[addr].append((tick, sender, "Wire", "PUTX", "", dirty))
            elif (
                ", line " in row
                and " Seq " not in row
                # ProtocolTrace uses a bare tick, RubyQueue uses "tick:".
                and row.split(None, 1)[0].isdigit()
            ):
                t, c, m, e, edge, _, _, raw, *tags = row.split()
                addr, tick, core = int(raw[:-1], 16), int(t), int(c)
                old, new = edge.split(">")
                if m == "L0Cache" and old == new and e != "Fwd_GETS":
                    continue
                if m == "L2Cache" and old != new:
                    assert (addr in busy[core]) == (old not in stable)
                    if start < tick <= end:
                        peaks[core] = max(peaks[core], len(busy[core]))
                    if new in stable:
                        busy[core].discard(addr)
                    else:
                        busy[core].add(addr)
                    if start < tick <= end:
                        peaks[core] = max(peaks[core], len(busy[core]))
                events[addr].append((tick, core, m, e, edge, tags[0] if tags else ""))
    if capture_putx:
        assert links and not any(links.values())
    assert not any(busy)
    return events, peaks


def inspect_line(records, home, start, end, counts):
    """Count Home requests at arbitration and PUTX at inter-socket transmission."""
    holders, puts = set(), {}
    private = {}
    req = owner = source = None
    in_roi = False
    inv = None
    last_dirty_sender = None
    returning_to = None
    downgrade = None
    refill = set()
    for tick, core, m, event, edge, tag in records:
        if m == "Wire":
            assert core not in puts
            puts[core] = (tick, tag, None)
            continue
        if m == "L0Cache":
            if owner == core and event == "InvElse" and edge in ("E>I", "M>I"):
                assert inv is None
                inv = edge[0]
            continue
        if m == "L1Cache":
            if stalled_probe(event, edge):
                counts["probe_stalls"] += start < tick <= end
                continue
            if returning_to == core and event in ("Data_all_Acks", "Data_Exclusive"):
                # The earlier 72-byte PUTX and this unicast 72-byte grant
                # both crossed the link within this window, even under queuing.
                assert core // 4 != home
                counts["roundtrip_complete"] += tick <= end
                returning_to = None
            private[core] = edge.split(">")[1]
            if core in refill and edge.startswith("SS>") and edge != "SS>SS":
                if event == "Load" and edge == "SS>S" and tick <= end:
                    counts["l0_refill"] += 1
                refill.remove(core)
            if event == "WB_Ack" and core in puts:
                sent, dirty, disposition = puts.pop(core)
                assert tick > sent
                if start < sent <= end:
                    counts["cross_putx"] += 1
                    counts["dirty_flag" if dirty else "clean_flag"] += 1
                    if disposition is None:
                        assert edge == "SINK_WB_ACK>I"
                        counts["put_stale"] += 1
                    elif disposition == "O>V":
                        counts["last_owner_dirty" if dirty else "last_owner_clean"] += 1
                    elif disposition == "S>VS":
                        counts["last_shared"] += 1
                    else:
                        assert disposition == "S>S"
                        counts["other_sharers"] += 1
            if event == "ReadShared":
                assert source == core and core in holders
                source = None
                if in_roi:
                    counts["shared_reads"] += 1
                    counts["donor_socket0"] += core < 4
                    counts["shared_from_tbe"] += edge.split(">")[0] in (
                        "M_I",
                        "SINK_WB_ACK",
                    )
                    if req // 4 != core // 4:
                        counts["cross_shared"] += 1
                        if any(h // 4 == req // 4 for h in holders):
                            counts["same_socket_holder"] += 1
            if event == "Fwd_GETS":
                assert core == owner
                if in_roi:
                    counts["owner_reads"] += 1
                    counts["cross_owner_reads"] += core // 4 != req // 4
                    if inv:
                        counts[f"l0_inv_{inv}"] += 1
                        counts["cross_l0_inv"] += core // 4 != req // 4
                        if edge.endswith(">SS"):
                            refill.add(core)
                owner = inv = None
            continue
        if m != "L2Cache":
            continue
        if event in ("CleanOwner", "OwnerData"):
            assert downgrade is not None
            if downgrade:
                counts["owner_clean" if event == "CleanOwner" else "owner_wb"] += 1
            downgrade = None
        if edge.startswith("V>") and edge != "V>V" and last_dirty_sender is not None:
            # Was the next consumer of this exclusive victim the very same
            # core? Count only hits before the end of the timed region.
            if edge == "V>Grant" and tick <= end:
                counts["dirty_victim_reused"] += 1
                if tag == f"req={last_dirty_sender}":
                    assert returning_to is None
                    returning_to = last_dirty_sender
                    counts["dirty_same_core"] += 1
                    counts["dirty_same_core_getx"] += event == "GetX"
            last_dirty_sender = None
        if tag.startswith("req="):
            assert req is None
            req = int(tag[4:])
            in_roi = start < tick <= end
            if edge == "S>SharedFwd":
                assert req not in holders
                source = min(holders)
                if (
                    in_roi
                    and req // 4 != source // 4
                    and any(
                        h // 4 == req // 4 and private.get(h) in ("S", "SS")
                        for h in holders
                    )
                ):
                    counts["stable_local_candidate"] += 1
            if edge == "O>Downgrade":
                (owner,) = holders
                assert downgrade is None
                downgrade = in_roi
            if in_roi and edge == "S>Upgrade":
                counts["upgrade" if req in holders else "writer_no_copy"] += 1
        if event == "Installed":
            assert source is None and owner is None
            if edge.startswith("Grant>"):
                holders = {req}
            else:
                holders.add(req)
            req = None
        if tag.startswith("put="):
            sender = int(tag[4:])
            holders.remove(sender)
            if sender // 4 != home:
                sent, dirty, disposition = puts[sender]
                assert sent < tick and disposition is None
                puts[sender] = sent, dirty, edge
                if start < sent <= end and edge == "O>V" and dirty:
                    assert last_dirty_sender is None
                    last_dirty_sender = sender
        if event == "LastAck":
            assert edge == "Upgrade>Fill" and req not in holders
            if in_roi:
                counts["after_last_ack"] += 1
    assert not puts and req is None and source is None and owner is None
    assert downgrade is None and returning_to is None


FIELDS = [
    "shared_reads",
    "donor_socket0",
    "shared_from_tbe",
    "cross_shared",
    "same_socket_holder",
    "stable_local_candidate",
    "owner_reads",
    "owner_clean",
    "owner_wb",
    "cross_owner_reads",
    "l0_inv_E",
    "l0_inv_M",
    "cross_l0_inv",
    "l0_refill",
    "upgrade",
    "writer_no_copy",
    "after_last_ack",
    "cross_putx",
    "dirty_flag",
    "clean_flag",
    "last_owner_dirty",
    "dirty_victim_reused",
    "dirty_same_core",
    "dirty_same_core_getx",
    "roundtrip_complete",
    "last_owner_clean",
    "last_shared",
    "other_sharers",
    "put_stale",
]


def analyze(case):
    folder = AUDIT / case
    ref = OUT / EX / case

    def identity(path):
        log = (path / "run.log").read_text()
        assert "exiting with last active thread context (code 0)" in log
        assert "NUMA settled" in log and "PLACEMENT ONLY" in log
        (result,) = re.findall(
            rf"^RESULT {case} checksum=(\d+) errors=0$", log, re.MULTILINE
        )
        (markers,) = re.findall(
            r"^ROI start=(\d+) end=(\d+) ticks=(\d+)$", log, re.MULTILINE
        )
        digest = (path / "elf.sha256").read_text().strip()
        cfg = (path / "config.ini").read_text()
        assert "DMA_Controller" not in cfg and "SnoopFilter_Controller" not in cfg
        assert "shared_c2c=true" in cfg and "use_cxl=true" not in cfg
        return markers, result, digest, cfg.replace(str(path) + "/fs/", "/fs/")

    ref_data = identity(ref)
    assert ref_data == identity(folder)
    (markers, checksum, digest, _) = ref_data
    assert digest == hashlib.sha256(guest(case).read_bytes()).hexdigest()
    start, end, ticks = map(int, markers)
    assert ticks == end - start and ticks % CLOCK == 0

    def stats(path):
        raw = roi_stats(path / "stats.txt", start, end, True)
        return {k: v for k, v in raw.items() if not k.startswith("host")}

    s = stats(folder)
    assert s == stats(ref)
    pages, workspace = placement((folder / "run.log").read_text(), case)
    assert (pages, workspace) == placement((ref / "run.log").read_text(), case)
    records, peaks = parse(folder / "events.trace", start, end)
    counts, full = Counter(), Counter()
    for addr, entries in records.items():
        home = addr // SPLIT
        assert home in (0, 1) and not addr % 64
        try:
            replay(Case(case), home, [r for r in entries if r[2] != "Wire"], full)
            per_line = Counter()
            inspect_line(entries, home, start, end, per_line)
            counts.update(per_line)
            if addr in workspace:
                counts["array_same_core"] += per_line["dirty_same_core"]
                counts["array_dirty_put"] += per_line["last_owner_dirty"]
        except (AssertionError, KeyError):
            print(f"Failed {case}, PA {addr:#x}")
            raise
    final = counters(
        (folder / "stats.txt").read_text().split("Begin Simulation Statistics")[-1]
    )
    assert full["inv"] == full["ack"] == invalidations(final)
    for node in (0, 1):
        for op in ("read", "write"):
            assert full[f"{op}s{node}"] == final[f"system.mem_ctrls{node}.{op}Reqs"]
        assert (
            full[f"data_responses{node}"]
            == final[
                f"system.ruby.network.int_links{20 * node}.dst_node.throttle00.msg_count.Response_Data::1"
            ]
        )
    # Three independent observation points: captured queue messages,
    # actual throttle messages by tick, and cumulative Ruby stats.
    assert counts["cross_putx"] == sum(
        s.get(
            f"system.ruby.network.int_links{20 * i}.dst_node.throttle00.msg_count.Writeback_Data::0",
            0,
        )
        for i in (0, 1)
    )
    assert counts["cross_putx"] == counts["dirty_flag"] + counts["clean_flag"]
    assert counts["cross_putx"] == sum(
        counts[k]
        for k in (
            "last_owner_dirty",
            "last_owner_clean",
            "last_shared",
            "other_sharers",
            "put_stale",
        )
    )
    for label, transition in (
        ("shared_reads", "S.ForwardShared"),
        ("owner_reads", "O.GetS"),
    ):
        assert counts[label] == count_event(s, "L2Cache_Controller." + transition)
    assert counts["writer_no_copy"] == counts["after_last_ack"]
    assert counts["owner_clean"] + counts["owner_wb"] == counts["owner_reads"]
    link_bytes = sum(
        s[f"system.ruby.network.int_links{20 * i}.dst_node.throttle00.total_msg_bytes"]
        for i in range(2)
    )
    assert counts["roundtrip_complete"] <= counts["dirty_same_core"]
    assert counts["roundtrip_complete"] * 144 <= link_bytes
    assert (
        counts["dirty_same_core_getx"]
        <= counts["dirty_same_core"]
        <= counts["dirty_victim_reused"]
        <= counts["last_owner_dirty"]
    )
    assert counts["writer_no_copy"] + counts["upgrade"] == count_event(
        s, "L2Cache_Controller.S.GetX"
    )
    assert (
        counts["stable_local_candidate"]
        <= counts["same_socket_holder"]
        <= counts["cross_shared"]
    )
    row = dict(
        workload=case,
        cycles=ticks // CLOCK,
        lines=len(records),
        peak_busy0=peaks[0],
        peak_busy1=peaks[1],
        **{k: counts[k] for k in FIELDS},
        array_same_core=counts["array_same_core"],
        array_dirty_put=counts["array_dirty_put"],
        link_bytes=link_bytes,
        roundtrip_bytes=144 * counts["roundtrip_complete"],
        roundtrip_pct=round(14400 * counts["roundtrip_complete"] / link_bytes, 2),
        probe_stalls=counts["probe_stalls"],
        checksum=checksum,
    )
    print(case, "PASS", row, flush=True)
    return row


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    if not args.analyze_only:
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(run, CASES))
    rows = [analyze(case) for case in CASES]
    with RESULT.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
