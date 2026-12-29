#!/usr/bin/env python3
"""Cross-check dual-socket Jacobi with ProtocolTrace and a directed NUMA test."""

import argparse
import hashlib
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from numa_compare import (
    CASES,
    CLOCK,
    ENTRY,
    EX,
    GEM5,
    NATIVE,
    OUT,
    PROTOCOLS,
    ROOT,
    executable_lines,
    guest,
    roi_stats,
)

WINDOW = 20_000 * CLOCK
CHECKS = OUT / "control"


def markers(folder):
    log = (folder / "run.log").read_text()
    (bounds,) = re.findall(r"^ROI start=(\d+) end=(\d+)", log, re.MULTILINE)
    (result,) = re.findall(r"^RESULT jacobi checksum=\d+ errors=0$", log, re.MULTILINE)
    return int(bounds[0]), int(bounds[1]), result


def run(job):
    protocol, case = job
    folder = CHECKS / protocol / case
    folder.mkdir(exist_ok=True, parents=True)
    cmd = [
        GEM5 / f"build/RISCV_{protocol}/gem5.debug",
        "-d",
        folder,
        "--debug-flags=ProtocolTrace",
        "--debug-file=check.trace",
    ]
    if case == "jacobi":
        start, end, _ = markers(OUT / protocol / case)
        assert end - start > WINDOW
        cmd.extend([f"--debug-start={start}", f"--debug-end={start + WINDOW}"])
        size, rounds = CASES[case]
        args = [
            "--binary",
            guest(case),
            f"--rounds={rounds}",
            f"--benchmark-size={size}",
            "--snapshot-roi",
        ]
    else:
        args = ["--binary", ROOT / ".build/numa-rv64", "--numa-test", "--rounds=8"]
    cmd.extend(
        [
            ENTRY,
            "--num-sockets=2",
            "--cpu-type=RiscvO3CPU",
            "--mem-type=DDR3_1600_8x8",
            "--abs-max-tick=20000000000",
            *args,
        ]
    )
    if protocol == EX:
        cmd.extend(["--no-read-downgrade", "--no-local-c2c"])
    with (folder / "run.log").open("w") as stream:
        subprocess.run(
            cmd, stdout=stream, stderr=subprocess.STDOUT, timeout=1200, check=True
        )


def verify(protocol):
    case = "jacobi"
    ref = OUT / protocol / case
    check = CHECKS / protocol / case
    for folder in (check, check.parent / "numa"):
        log = (folder / "run.log").read_text()
        assert "exiting with last active thread context (code 0)" in log
        assert "NUMA settled at tick" in log
        if folder.name == "numa":
            assert (
                "NUMA PASS threads=8 rounds=8 cold=68 shared=2 dirty=2 cas0=64 cas1=64 errors=0"
                in log
            )
    start, end, result = markers(ref)
    assert markers(check) == (start, end, result)

    # Include all integer architectural counters, excluding host simulation rates.
    def snapshot(path):
        counters = roi_stats(path / "stats.txt", start, end, True)
        return {k: v for k, v in counters.items() if not k.startswith("host")}

    assert snapshot(check) == snapshot(ref)
    digest = hashlib.sha256(guest(case).read_bytes()).hexdigest()
    assert digest == (ref / "elf.sha256").read_text().strip()
    code = executable_lines(protocol, case, digest)
    rows = []
    with (check / "check.trace").open() as f:
        for line in f:
            parts = line.split()
            if len(parts) < 8 or parts[6] != "line":
                continue
            assert start <= int(parts[0]) < start + WINDOW
            addr = int(parts[7].rstrip("]"), 16)
            if addr in code:
                rows.append((addr, int(parts[1]), *parts[2:5]))
    return rows


def compare(native, ex):
    # Pick the most re-fetched executable line from the native trace.
    reads = Counter(
        a for a, _, m, e, t in native if (m, e, t) == ("Directory", "Fetch", "I>IM")
    )
    addr, count = reads.most_common(1)[0]

    def events(rows):
        line = [(i, m, e, t) for a, i, m, e, t in rows if a == addr]
        assert {i // 4 for i, m, e, _ in line if (m, e) == ("L0Cache", "Ifetch")} == {
            0,
            1,
        }
        assert not any(m == "L0Cache" and e in ("Load", "Store") for _, m, e, _ in line)
        return Counter((m, e, t) for _, m, e, t in line)

    a, b = events(native), events(ex)
    owners = [
        i for p, i, m, e, _ in native if p == addr and (m, e) == ("L2Cache", "Mem_Data")
    ]
    assert count - 1 <= len(owners) <= count and len(owners) > 1
    assert all(owner == (owners[0] + i) % 2 for i, owner in enumerate(owners))
    # One transaction may still be in progress at the end of the window.
    releases = a["Directory", "Memory_Ack", "MI>I"]
    assert count - 1 <= releases <= a["Directory", "Data", "M>MI"] <= count
    misses = b["L2Cache", "GetS", "I>Fill"]
    forwards = b["L2Cache", "ForwardShared", "S>SharedFwd"]
    assert misses == b["Directory", "MemoryRequest", "Ready>Ready"]
    assert 0 < misses < count and forwards > 0
    print("PASS directed NUMA and Jacobi replay for both protocols")
    print(
        f"First {WINDOW // CLOCK} cycles, executable line {addr:#x}, native reads={count}, "
        f"alternating LLC fills={len(owners)}, releases={releases}, "
        f"Ex reads={misses}, shared forwards={forwards}"
    )


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analyze-only", action="store_true")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    if not args.analyze_only:
        subprocess.run([ROOT / "tools/build-workload", "numa"], check=True)
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(run, [(p, c) for c in ("numa", "jacobi") for p in PROTOCOLS]))
    compare(verify(NATIVE), verify(EX))


if __name__ == "__main__":
    main()
