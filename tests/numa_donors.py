#!/usr/bin/env python3
"""A/B replay of shared-read source selection on dual RiscvO3CPU sockets."""

import argparse
import csv
import hashlib
import json
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from numa import Case, check_shared, replay
from numa_compare import (
    CASES,
    CLOCK,
    EX,
    ROOT,
    SPLIT,
    analyze,
    counters,
    guest,
    invalidations,
    run,
)
from numa_protocol_audit import parse

OUT = ROOT / ".build/numa-donors"
RESULT = ROOT / "results/numa-donors.csv"
POLICIES = ("global", "local")


def simulate(job):
    case, policy = job
    for loader in (True, False):
        run((EX, case), root=OUT / policy, loader=loader, local_c2c=policy == "local")


def timing_control(
    job,
    analyze_only=False,
    *,
    out=OUT,
    index_mode=None,
    owned=False,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
):
    """Repeat without trace hooks and compare all three simulator snapshots."""
    case, policy = job
    root = out / "untraced" / policy
    if not analyze_only:
        run(
            (EX, case),
            root=root,
            local_c2c=index_mode is not None or policy == "local",
            trace_enabled=False,
            index_mode=index_mode,
            owned=owned,
            owner_migration=owner_migration,
            decision_latency=decision_latency,
            lru_latency=lru_latency,
        )

    def snapshots(folder):
        log = (folder / "run.log").read_text()
        markers = re.findall(
            r"^(?:RESULT |ROI start=|NUMA settled ).*$", log, re.MULTILINE
        )
        assert (
            len(markers) == 3
            and "exiting with last active thread context (code 0)" in log
        )
        parts = (
            (folder / "stats.txt").read_text().split("End Simulation Statistics")[:-1]
        )
        assert len(parts) == 3
        samples = [
            {k: v for k, v in counters(part).items() if not k.startswith("host")}
            for part in parts
        ]
        cfg = (folder / "config.ini").read_text().replace(str(folder) + "/fs/", "/fs/")
        return markers, samples, cfg, (folder / "elf.sha256").read_text()

    assert snapshots(root / EX / case) == snapshots(out / policy / EX / case)
    print(case, policy, "untraced snapshots match", flush=True)


def verify_data(path, pages):
    """Independently merge stores on fresh pages, including non-ROI initialization."""
    memory = {}
    packets = None
    peers = Counter()
    accesses = 0
    with path.open() as stream:
        for line in stream:
            if line.startswith("LINK "):
                _, _, hub, _, _, peer = line.split()
                peers[int(hub)] += int(peer)
            elif line.startswith("TIER "):
                _, done, _, core, va, pa, size, write, _ = line.split()
                assert packets is None
                packets = (done, core, va, pa, size, write)
            elif line.startswith("VERSION "):
                _, t, c, v, p, n, op, ok, amo, before, payload, after = line.split()
                # These kernels use plain loads/stores in the /dev/numa arena.
                assert op in ("LD", "ST") and ok == "1" and amo == "0"
                assert packets == (t, c, v, p, n, str(int(op == "ST")))
                packets = None
                accesses += 1
                va, addr, size = int(v, 16), int(p, 16), int(n)
                assert addr == pages[va & ~4095] + va % 4096
                block, off = addr & ~63, addr % 64
                value = bytes.fromhex(payload)
                assert 0 < size == len(value) and off + size <= 64
                data = memory.setdefault(block, bytearray(64))
                assert before == data.hex(), (t, c, p, op, before, data.hex())
                if op == "LD":
                    assert data[off : off + size] == value, (t, c, p, payload)
                else:
                    data[off : off + size] = value
                assert after == data.hex(), (t, c, p, op, after, data.hex())
    assert packets is None and accesses
    return accesses, peers


def observe(records, home, start, end, counts, *, owned=False):
    """Group completed shared reads by admission at Home, including boundary drains."""
    holders = set()
    req = shared = donor = sent = departing = None
    for t, core, m, event, edge, tag in records:
        if m == "L2Cache":
            if tag.startswith("req="):
                assert req is None
                req = int(tag[4:])
                if edge in ("S>SharedFwd", "Owned>OwnedFwd"):
                    assert owned or edge == "S>SharedFwd"
                    assert req not in holders and holders
                    shared = t
            if tag.startswith("put="):
                holders.remove(int(tag[4:]))
            if event == "Migrate":
                assert owned and departing is None
                departing = int(tag.split(":")[0][5:])
            if event in ("RetryAdopt", "KeepOwner", "FallGone"):
                holders.remove(int(tag.partition("=")[2].partition(":")[0]))
            if event in ("KeepOwner", "FallCold", "FallGone"):
                departing = None
            if event == "Adopted":
                holders.remove(departing)
                departing = None
            if event == "Installed":
                assert req is not None and shared is None
                if edge.startswith("Grant>"):
                    holders = {req}
                else:
                    holders.add(req)
                req = None
        elif m == "L1Cache" and event == "ReadShared":
            assert shared is not None and donor is None and core in holders
            donor, sent = core, t
            if start < shared <= end:
                local = any(h // 4 == req // 4 for h in holders)
                remote = core // 4 != req // 4
                counts["forwarded"] += 1
                counts["local_possible"] += local
                counts["cross_shared"] += remote
                counts["avoidable"] += local and remote
                counts["cross_probe"] += core // 4 != home
                counts["shared_from_tbe"] += edge.split(">")[0] in (
                    "M_I",
                    "SINK_WB_ACK",
                )
                counts[f"donor{donor}"] += 1
                if min(holders) // 4 != req // 4 and local:
                    # Cost for this transaction if only the donor were changed.
                    counts[
                        "candidate_near_home"
                        if home == req // 4
                        else "candidate_far_home"
                    ] += 1
        elif m == "L1Cache" and event == "DataS_fromL1" and shared is not None:
            assert core == req and donor is not None and shared < sent < t
            assert (t - shared) % CLOCK == 0 and (sent - shared) % CLOCK == 0
            if start < shared <= end:
                counts["probe_cycles"] += (sent - shared) // CLOCK
                counts["data_cycles"] += (t - sent) // CLOCK
            shared = donor = sent = None
    assert req is None and shared is None and donor is None and departing is None


def validate(
    case,
    policy,
    *,
    root=None,
    index_mode=None,
    owned=False,
    audit_lines=None,
    owner_migration=False,
    decision_latency=0,
    lru_latency=0,
):
    local = policy == "local"
    root = root or OUT / policy
    folder = root / EX / case
    cfg, mapping, row = analyze(
        EX, case, root=root, l0_latency=3 if index_mode == "extra" else 2
    )
    assert not cfg["system.ruby"].getboolean("access_backing_store")
    assert all(
        cfg[f"system.ruby.{name}{i}"].getboolean("owned", fallback=False) == owned
        and cfg[f"system.ruby.{name}{i}"].getboolean("owner_migration", fallback=False)
        == owner_migration
        for name, count in (("l1_cntrl", 8), ("home", 2))
        for i in range(count)
    )
    assert all(
        cfg[f"system.ruby.l1_cntrl{i}"].getboolean("read_downgrade") for i in range(8)
    )
    assert all(
        cfg[f"system.ruby.home{i}"].getboolean("local_c2c") == local for i in range(2)
    )
    for i in range(2):
        home = cfg[f"system.ruby.home{i}"]
        assert home.getboolean("selective_owner_migration", fallback=False) == bool(
            decision_latency
        )
        assert home.getint("owner_decision_latency", fallback=0) == decision_latency
    log = (folder / "run.log").read_text()
    assert "More than one Abstract Controller with RW" not in log
    start, end = map(
        int, re.search(r"^ROI start=(\d+) end=(\d+)", log, re.MULTILINE).groups()
    )
    path = folder / "events.trace"
    accesses, peers = verify_data(path, mapping[0])
    assert accesses >= row["array_packets"]
    records, _ = parse(path, start, end, capture_putx=index_mode is not None)
    if audit_lines is not None:
        row.update(audit_lines(records, start, end))
    if index_mode is not None:
        from numa_compare import placement
        from numa_migration_audit import audit

        assert local
        row.update(audit(records, start, end, placement(log, case)[1]))
        assert row["cross_putx"] == row["cross_private_putx"]
        assert row["roundtrip_bytes"] <= row["link_bytes"]
        assert row["downgrade_writes"] + row["victim_writes"] == row["writes"]
        for prefix, metric in (
            ("", "remote_reads"),
            ("array_", "array_remote_dram_reads"),
        ):
            assert row[metric] == sum(
                row[prefix + "remote_" + reason]
                for reason in ("first", "after_v", "after_vs", "writer_fill")
            )
    counts, full = Counter(), Counter()
    for addr, entries in records.items():
        home = addr // SPLIT
        assert home in (0, 1) and addr % 64 == 0
        try:
            if index_mode is not None:
                entries = [e for e in entries if e[2] != "Wire"]
            replay(
                Case(case),
                home,
                entries,
                full,
                local_c2c=local,
                owned=owned,
                owner_migration=owner_migration,
                decision_latency=decision_latency,
                lru_latency=lru_latency,
            )
            observe(entries, home, start, end, counts, owned=owned)
        except Exception as exc:
            raise AssertionError(f"{case} {policy} PA {addr:#x}") from exc
    stats = counters(
        (folder / "stats.txt").read_text().split("Begin Simulation Statistics")[-1]
    )
    assert full["inv"] == full["ack"] == invalidations(stats)
    check_shared(Case(case), stats, full, local_c2c=local, owned=owned)
    for i in (0, 1):
        for op in ("read", "write"):
            assert full[f"{op}s{i}"] == stats[f"system.mem_ctrls{i}.{op}Reqs"]
        assert full[f"c2c_{i}{1 - i}"] == peers[i]
        prefix = f"system.ruby.network.int_links{20 * i}.dst_node.throttle00."
        assert (
            full[f"data_responses{i}"] == stats[prefix + "msg_count.Response_Data::1"]
        )
    n = counts["forwarded"]
    assert n == row["shared_forwards"] and n > 0
    assert counts["cross_shared"] == n - counts["local_possible"] + counts["avoidable"]
    candidates = counts["candidate_near_home"] + counts["candidate_far_home"]
    assert counts["avoidable"] == (0 if local else candidates)
    assert not local or not full["shared_remote_avoidable"]
    row.update(
        policy=policy,
        lines=len(records),
        verified_accesses=accesses,
        shared_local=n - counts["cross_shared"],
        shared_required=n - counts["local_possible"],
        **{
            k: counts[k]
            for k in (
                "cross_shared",
                "avoidable",
                "local_possible",
                "cross_probe",
                "shared_from_tbe",
                "candidate_near_home",
                "candidate_far_home",
                *(f"donor{i}" for i in range(8)),
            )
        },
        shared_probe_cycles=round(counts["probe_cycles"] / n, 3),
        shared_data_cycles=round(counts["data_cycles"] / n, 3),
        shared_response_cycles=round(
            (counts["probe_cycles"] + counts["data_cycles"]) / n, 3
        ),
        full_inv_ack=full["ack"],
        full_shared_cross=full["ReadShared"],
    )
    assert sum(row[f"donor{i}"] for i in range(8)) == n
    # All model parameters must match after normalizing the SE host mount
    # and the single tested switch. Verify each switch value above first.
    config = (folder / "config.ini").read_text().replace(str(folder) + "/fs/", "/fs/")
    config = config.replace("local_c2c=true", "local_c2c=false")
    return config, mapping, row


def pair(case):
    baseline, optimized = [validate(case, name) for name in POLICIES]
    assert baseline[:2] == optimized[:2], case
    a, b = baseline[2], optimized[2]
    assert (
        a["elf_sha256"]
        == b["elf_sha256"]
        == hashlib.sha256(guest(case).read_bytes()).hexdigest()
    )
    assert a["checksum"] == b["checksum"]
    for row in (a, b):
        row["speedup_vs_global"] = round(a["cycles"] / row["cycles"], 6)
        for metric in (
            "cycles",
            "remote_reads",
            "link_bytes",
            "cross_c2c",
            "cross_shared",
        ):
            row[metric + "_delta"] = row[metric] - a[metric]
    print(
        f"{case} PASS, cross-socket shared data {a['cross_shared']} -> {b['cross_shared']}",
        flush=True,
    )
    return a, b


def main():
    if not __debug__:
        raise SystemExit("Validation requires assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument(
        "--timing-control",
        action="store_true",
        help="Also compare untraced LU and Radix to the captured runs",
    )
    args = parser.parse_args()
    if not args.analyze_only:
        for case in CASES:
            subprocess.run([ROOT / "tools/build-workload", f"numa-{case}"], check=True)
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(simulate, [(c, p) for c in CASES for p in POLICIES]))
    if args.timing_control:
        with ThreadPoolExecutor(args.jobs) as pool:
            list(
                pool.map(
                    lambda j: timing_control(j, args.analyze_only),
                    [(c, p) for c in ("lu", "radix") for p in POLICIES],
                )
            )
    rows = [row for case in CASES for row in pair(case)]
    with RESULT.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    template = (ROOT / "tests/numa_donors.html").read_text()
    RESULT.with_suffix(".html").write_text(
        template.replace("__ROWS__", json.dumps(rows, ensure_ascii=False))
    )


if __name__ == "__main__":
    main()
