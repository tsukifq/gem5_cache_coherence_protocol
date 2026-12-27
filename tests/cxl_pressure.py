#!/usr/bin/env python3
"""Check repeated same-line contention and progress at all nine endpoints.

Run with --baseline PATH to measure an old gem5.debug without imposing the
single-recall rule. Run without arguments to check the current build.
Use --streams to keep issuing independently on every port without round barriers.
"""

import argparse
import csv
from collections import Counter
from pathlib import Path

import cxl_audit
import regression

HOSTS = 8
PORTS = [f"h{i}" for i in range(HOSTS)] + ["dev"]
LINES = [0x1000 + i * 1024 for i in range(len(PORTS))]


def write_trace(path, rounds):
    """Every round ends with a byte-for-byte check of all participating lines."""
    image = {a: bytearray(range(64)) for a in LINES}
    with path.open("w") as stream:
        # Use a separate batch for each device initialization.
        for i, addr in enumerate(LINES):
            print(i, "dev W", hex(addr), image[addr].hex(), file=stream)

        for i in range(rounds):
            batch = len(LINES) + 2 * i
            # Seven write/read pairs on the same line, then independent
            # accesses to lines mapping to the same cache set.
            targets = [LINES[0]] * len(PORTS)
            if i % 8 == 7:
                start = (i // 8) % len(LINES)
                targets = LINES[start:] + LINES[:start]

            # Disjoint slices make the result independent of writer order.
            # Leave byte 63 untouched to detect clobbering of unwritten data.
            for p, (port, addr) in enumerate(zip(PORTS, targets)):
                offset = 7 * p
                data = bytes((i * 31 + offset + j + 1) % 256 for j in range(7))
                image[addr][offset : offset + len(data)] = data
                print(batch, port, "W", hex(addr + offset), data.hex(), file=stream)

            # Rotate readers on independent lines so every writer is checked
            # by another initiator, including reads in both directions.
            for port, addr in zip(PORTS, targets[1:] + targets[:1]):
                print(batch + 1, port, "R", hex(addr), image[addr].hex(), file=stream)


def write_streams(path, rounds):
    """Each port owns seven bytes. Race all streams before checking the line."""
    image = bytearray(range(64))
    with path.open("w") as stream:
        print(0, "dev W", hex(LINES[0]), image.hex(), file=stream)
        for p, port in enumerate(PORTS):
            offset = p * 7
            addr = hex(LINES[0] + offset)
            for i in range(rounds):
                # Phase-shift alternate readers to exercise shared fills
                # and upgrades as well as repeated owner transfers.
                if p % 2:
                    prior = image[offset : offset + 7]
                    print(1, port, "R", addr, prior.hex(), file=stream)
                data = bytes((i * 31 + offset + j + 1) % 256 for j in range(7))
                image[offset : offset + 7] = data
                print(1, port, "W", addr, data.hex(), file=stream)
                if p % 2 == 0:
                    print(1, port, "R", addr, data.hex(), file=stream)
        for port in PORTS:
            print(2, port, "R", hex(LINES[0]), image.hex(), file=stream)


def check_hosts(folder, rounds, streams):
    done = Counter()
    longest = 0
    # Discount the initialization write. Sample progress immediately
    # before the first independent stream runs out of work.
    device_done = -1
    minimum = None
    with (folder / "protocol.trace").open() as stream:
        for line in stream:
            fields = line.split()
            if fields[2:4] == ["Seq", "Done"]:
                done[int(fields[1])] += 1
                longest = max(longest, int(fields[-2]))
            elif fields[2:4] in (["DMA", "Data"], ["DMA", "Ack"]):
                device_done += 1
            else:
                continue
            if streams and minimum is None:
                counts = [done[i] for i in range(HOSTS)] + [device_done]
                if max(counts) == rounds * 2:
                    minimum = min(counts)
    if streams and not minimum:
        raise AssertionError(f"A port made no progress under contention in {folder}")
    if done != {i: 2 * rounds + int(streams) for i in range(HOSTS)}:
        raise AssertionError(f"Unexpected host completion counts in {folder}: {done}")
    return sum(done.values()), longest, minimum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--baseline", type=Path, metavar="OLD_GEM5_DEBUG")
    mode.add_argument("--streams", action="store_true")
    parser.add_argument("--rounds", type=int, default=128)
    args = parser.parse_args()
    if args.rounds < 8:
        parser.error("Use at least 8 rounds to exercise both access patterns")
    if args.baseline:
        regression.EXE = args.baseline.resolve()
    variant = "baseline" if args.baseline else "current"
    if args.streams:
        variant = "streams"
    root = regression.ROOT / ".build/pressure" / variant
    root.mkdir(parents=True, exist_ok=True)
    trace = root / "pressure.trace"
    if args.streams:
        write_streams(trace, args.rounds)
    else:
        write_trace(trace, args.rounds)
    rows = []
    for latency in (1, 20):
        for randomize in (False, True):
            name = f"{'random' if randomize else 'fixed'}-{latency}"
            folder, stats = regression.simulate(
                root / name,
                "-n",
                str(HOSTS),
                "--stream-trace" if args.streams else "--access-trace",
                trace,
                f"--cxl-latency={latency}",
                *(["--randomize"] if randomize else []),
                mode="cxl",
                trace=True,
            )
            row = cxl_audit.analyze(name, folder, stats, legacy=bool(args.baseline))
            row["host_completed"], row["host_max_cycles"], minimum = check_hosts(
                folder, args.rounds, args.streams
            )
            if args.streams:
                row["min_progress_at_first_finish"] = minimum
            if (
                row["device_writes"]
                != args.rounds + (1 if args.streams else len(LINES))
                or row["device_reads"] != args.rounds + int(args.streams)
                or not row["requests_recalled"]
            ):
                raise AssertionError(f"Unexpected device progress in {folder}")
            rows.append(row)
    with (root / "summary.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"Pressure checks passed. Results in {root / 'summary.csv'}")


if __name__ == "__main__":
    main()
