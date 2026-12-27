#!/usr/bin/env python3
"""Compare immediate downgrade writeback with dirty sharing on dual DRAM."""

import argparse
import csv
import json
import re
import subprocess
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import partial

from numa_compare import CASES, EX, ROOT, SPLIT, counters, memory_activity, run
from numa_donors import timing_control, validate
from numa_migration import RESULT as PREVIOUS
from numa_migration import normalized, write_csv
from numa_owned_audit import MIGRATION_FIELDS, audit

OUT = ROOT / ".build/numa-owned"
RESULT = ROOT / "results/numa-owned.csv"
LINEAR = ("baseline", "owned")
HASHED = ("xor", "xor-owned")


def index(mode):
    return "xor" if mode in HASHED else "baseline"


def simulate(job):
    case, mode = job
    for loader in (True, False):
        run(
            (EX, case),
            root=OUT / mode,
            loader=loader,
            local_c2c=True,
            index_mode=index(mode),
            owned=mode.endswith("owned"),
        )


def verify_packets(path, arena_pages, start, end, owned):
    """Match the private response to each Home downgrade decision.

    Track all byte versions in the zero-initialized /dev/numa pages. Compare
    the full 64 bytes on a backend write and check that any later read is
    legal. A dirty resident line at drain need not have been sent to DRAM.
    """
    zero = "00" * 64
    current, backend = {}, {}
    changed, messages = set(), Counter()
    notices, grants = {}, {}
    counts = Counter()
    boundaries = [(end, "end"), (start, "start")]

    def snapshot_before(tick):
        while boundaries and tick > boundaries[-1][0]:
            counts["arena_unsent_" + boundaries.pop()[1]] = len(changed)

    with path.open() as stream:
        for row in stream:
            if row.startswith("PORT "):
                messages[row.split()[4] == "1"] -= 1
                continue
            if row.startswith("VERSION "):
                _, tick, _, _, addr, _, op, _, _, _, _, after = row.split()
                if boundaries:
                    snapshot_before(int(tick))
                if op != "ST":
                    continue
                line = int(addr, 16) & ~63
                assert (line & ~4095) in arena_pages
                current[line] = after
                if after != backend.get(line, zero):
                    changed.add(line)
                else:
                    changed.discard(line)
                continue
            if "Enqueue arrival_time:" in row and "system.ruby.home" in row:
                if ".toBackend:" in row:
                    t = int(row.partition(":")[0])
                    line = int(row.split(", line ")[1].split("]")[0], 16)
                    read = " Type = MEMORY_READ " in row
                    assert read or " Type = MEMORY_WB " in row
                    messages[read] += 1
                    if (line & ~4095) not in arena_pages:
                        continue
                    snapshot_before(t)
                    if read:
                        assert line not in changed, ("stale fill", t, hex(line))
                        counts["arena_reads_checked"] += 1
                    else:
                        raw = row.split(" DataBlk = [ ")[1].split(" ]")[0].split()
                        payload = bytes(int(b, 16) for b in raw).hex()
                        assert payload == current.get(line, zero), ("WB", t, hex(line))
                        counts["arena_writes_checked"] += 1
                        backend[line] = payload
                        changed.discard(line)
                elif ".responses:" in row and (
                    " MessageSize = Response_Data " in row
                    or (" Type = ACK " in row and " AckCount = 0 " in row)
                ):
                    line = int(row.split(", line ")[1].split("]")[0], 16)
                    sender = int(row.split("Sender = L1Cache-")[1].split()[0])
                    assert line not in notices
                    assert (" Type = ACK " in row) == owned
                    assert (" MessageSize = Response_Control " in row) == owned
                    notices[line] = sender, " Dirty = 1 " in row
                elif ".grants:" in row and " Type = ACK " in row:
                    line = int(row.split(", line ")[1].split("]")[0], 16)
                    assert (
                        line not in grants and " MessageSize = Response_Control " in row
                    )
                    grants[line] = int(row.partition(":")[0]), " Dirty = 1 " in row
            elif " L2Cache " in row and ", line " in row:
                tick, home, _, event, edge, _, _, addr, *tag = row.split()
                t, line = int(tick), int(addr[:-1], 16)
                if event in ("DirtyOwner", "CleanAck", "OwnerData", "CleanOwner"):
                    sender, dirty = notices.pop(line)
                    assert dirty == (event in ("DirtyOwner", "OwnerData"))
                    assert line // SPLIT == int(home)
                    if owned:
                        assert tag == [f"owner={sender}"]
                    if start < t <= end and sender // 4 != int(home):
                        counts["remote_notices"] += 1
                        counts["remote_dirty_notices"] += dirty
                        counts["remote_notice_bytes"] += 8 if owned else 72
                if event in ("LocalGetXAlone", "LocalLastUpgrade"):
                    sent, dirty = grants.pop(line)
                    assert sent == t and dirty == edge.startswith(
                        ("Owned>", "OwnedUpgrade>")
                    )
                    counts["full_dirty_grants"] += dirty
    assert not notices and not grants and not boundaries and not any(messages.values())
    return dict(
        arena_unsent_drain=len(changed),
        **{
            k: counts[k]
            for k in (
                "arena_unsent_start",
                "arena_unsent_end",
                "arena_reads_checked",
                "arena_writes_checked",
                "remote_notices",
                "remote_dirty_notices",
                "remote_notice_bytes",
                "full_dirty_grants",
            )
        },
    )


def write_queue(stats, cfg):
    """At a cumulative snapshot, accepted minus merged minus issued is queued."""
    pending = merged = 0
    for i in range(2):
        name = f"system.mem_ctrls{i}"
        prefix = name + "."
        capacity = int(cfg[name + ".dram"]["write_buffer_size"])
        requests = stats[prefix + "writeReqs"]
        assert requests == stats[prefix + "writeBursts"]
        collapsed = stats[prefix + "mergedWrBursts"]
        left = requests - collapsed - stats[prefix + "dram.writeBursts"]
        assert 0 <= left <= capacity
        merged += collapsed
        pending += left
    return pending, merged


def measure(
    case,
    mode,
    *,
    out=OUT,
    migration_pair=False,
    decision_latency=0,
    lru_latency=0,
    ignore_veto=False,
    selective_run=False,
):
    owned = migration_pair or mode.endswith("owned")
    migration = migration_pair and (mode.endswith("migrate") or bool(decision_latency))
    assert not decision_latency or (selective_run and migration_pair)
    xor = mode.startswith("xor")
    folder = out / mode / EX / case
    config, mapping, row = validate(
        case,
        "local",
        root=out / mode,
        owned=owned,
        owner_migration=migration,
        decision_latency=decision_latency,
        lru_latency=lru_latency,
        audit_lines=partial(
            audit,
            owner_migration=migration,
            release_delays=migration_pair,
            decision_latency=decision_latency,
            lru_latency=lru_latency,
            phases=selective_run,
        ),
    )
    cfg = normalized(config, "xor" if xor else "baseline")
    for name, count in (("home", 2), ("l1_cntrl", 8)):
        for i in range(count):
            section = cfg[f"system.ruby.{name}{i}"]
            enable_lru = bool(lru_latency) and (name == "home" or not ignore_veto)
            assert (
                section.pop("lru_owner_migration", "false") == str(enable_lru).lower()
            )
            if name == "l1_cntrl":
                assert section.pop("lru_latency", "0") == str(lru_latency)
                assert int(section.pop("cxl_start", "0")) == 0
            if name == "home":
                assert (
                    section.pop(
                        "selective_owner_migration", None if selective_run else "false"
                    )
                    == str(bool(decision_latency)).lower()
                )
                assert section.pop(
                    "owner_decision_latency", None if selective_run else "0"
                ) == str(decision_latency)
            assert section.pop("owned") == str(owned).lower()
            # Older Owned traces predate the opt-in parameter.
            assert (
                section.pop("owner_migration", None if migration_pair else "false")
                == str(migration).lower()
            )
    if migration_pair:
        row["owner_migration"] = int(migration)
        if decision_latency:
            assert row["owned_evictions"] == row["decision_count"]
        elif migration:
            assert row["owner_writes"] == 0
            assert row["owned_evictions"] == row["migration_started"]
        else:
            row.update(dict.fromkeys(MIGRATION_FIELDS.split(), 0))
            row.update(
                migration_cycles="",
                migration_probe_cycles="",
                migration_response_cycles="",
            )
    assert (
        row["downgrade_writes"] + row["owner_writes"] + row["victim_writes"]
        == row["writes"]
    )
    assert row["writer_fill_reads"] + row["cold_or_refill_reads"] == row["reads"]
    assert (
        row["remote_writer_fill_reads"] + row["remote_cold_or_refill_reads"]
        == row["remote_reads"]
    )
    assert row["owned_downgrades"] == (row["dirty_downgrades"] if owned else 0)
    assert not row["downgrade_writes" if owned else "owner_writes"]
    log = (folder / "run.log").read_text()
    start, end = map(int, re.search(r"ROI start=(\d+) end=(\d+)", log).groups())
    row.update(
        verify_packets(
            folder / "events.trace", set(mapping[0].values()), start, end, owned
        )
    )
    # The guest verifies results after workend. Keep those writes separate,
    # and expose both the timed and final controller command counters.
    start_stats, end_stats, final_stats = [
        counters(part)
        for part in (folder / "stats.txt")
        .read_text()
        .split("End Simulation Statistics")[:-1]
    ]
    key = "dram_write_bursts"
    row["full_dram_write_bursts"] = memory_activity(final_stats)[key]
    row["post_roi_dram_write_bursts"] = (
        row["full_dram_write_bursts"] - memory_activity(end_stats)[key]
    )
    assert row["post_roi_dram_write_bursts"] >= 0
    row["wrq_start"], before = write_queue(start_stats, cfg)
    row["wrq_end"], after = write_queue(end_stats, cfg)
    row["wrq_exit"], _ = write_queue(final_stats, cfg)
    row["write_merges"] = after - before
    row["write_insertions"] = row["writes"] - row["write_merges"]
    assert 0 <= row["write_merges"] <= row["writes"]
    assert row["write_insertions"] == row[key] + row["wrq_end"] - row["wrq_start"]
    row.update(policy=mode, owned=int(owned), xor_index=int(xor))
    return (cfg, mapping, row["elf_sha256"], row["checksum"]), row


def compare(job):
    case, modes, reference = job
    rows = []
    for mode in modes:
        identity, row = measure(case, mode)
        if not rows:
            expected = identity
        assert identity == expected, (case, mode)
        if not row["owned"]:
            if reference:
                with PREVIOUS.open() as f:
                    (prior,) = (
                        x
                        for x in csv.DictReader(f)
                        if x["workload"] == case and x["policy"] == mode
                    )
                for k in (row.keys() & prior.keys()) - {"speedup"}:
                    assert str(row[k]) == prior[k], (case, mode, k, row[k], prior[k])
            baseline = row
        row["speedup"] = round(baseline["cycles"] / row["cycles"], 6)
        for k in (
            "cycles",
            "remote_reads",
            "writes",
            "dram_write_bursts",
            "link_bytes",
            "cross_c2c",
            "cross_private_putx",
        ):
            row[k + "_delta"] = row[k] - baseline[k]
        rows.append(row)
    return rows


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument(
        "--with-xor",
        action="store_true",
        help="Add an independent XOR-indexed A/B pair",
    )
    parser.add_argument(
        "--timing-control",
        action="store_true",
        help="Repeat both linear modes without tracing",
    )
    parser.add_argument(
        "--check-reference",
        action="store_true",
        help="Require the original workload hashes and metrics",
    )
    args = parser.parse_args()
    modes = LINEAR + (HASHED if args.with_xor else ())
    if not args.analyze_only:
        for case in CASES:
            subprocess.run([ROOT / "tools/build-workload", f"numa-{case}"], check=True)
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(simulate, [(c, m) for m in modes for c in CASES]))
    if args.timing_control:
        with ThreadPoolExecutor(args.jobs) as pool:
            list(
                pool.map(
                    lambda j: timing_control(
                        j,
                        args.analyze_only,
                        out=OUT,
                        index_mode="baseline",
                        owned=j[1] == "owned",
                    ),
                    [(c, m) for c in CASES for m in LINEAR],
                )
            )
    with ProcessPoolExecutor(min(args.jobs, len(CASES))) as pool:
        rows = [
            r
            for group in pool.map(
                compare, [(c, modes, args.check_reference) for c in CASES]
            )
            for r in group
        ]
    write_csv(RESULT, rows)
    template = (ROOT / "tests/numa_owned.html").read_text()
    RESULT.with_suffix(".html").write_text(
        template.replace("__ROWS__", json.dumps(rows))
    )


if __name__ == "__main__":
    main()
