"""Negative controls using a completed P0 run. Never edit the recorded traces."""

import tempfile
import unittest
from collections import Counter
from pathlib import Path

from numa import replay
from numa_p0 import CASES, OUT, compare, versions


class Faults(unittest.TestCase):
    def test_corrupt_version(self):
        # The next load must not be needed to catch an incorrect store merge.
        case = CASES[0]
        run = OUT / case.name
        with (run / "events.trace").open() as stream:
            row = next(
                s.split() for s in stream if s.startswith("VERSION ") and " ST " in s
            )
        row[-1] = bytes([int(row[-1][:2], 16) ^ 1]).hex() + row[-1][2:]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "run.log").write_text((run / "run.log").read_text())
            (path / "events.trace").write_text(" ".join(row) + "\n")
            with self.assertRaises(AssertionError) as error:
                versions(path, case)
            self.assertIn(hex(int(row[4], 16)), str(error.exception))

    def test_stale_or_unreadable_probe(self):
        schedule = {(1001, 0x20, 1): (32, "42", "test")}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            for ok, data, reason in [(1, "00", "stale"), (0, "42", "missing")]:
                (path / "run.log").write_text(f"PROBE 1001 0x20 1 {ok} {data}\n")
                self.assertEqual(compare(path, schedule), {("test", reason): 1})
            (path / "run.log").write_text("")
            with self.assertRaises(AssertionError):
                compare(path, schedule)

    def test_probe_racing_eviction(self):
        case = next(c for c in CASES if c.name == "pressure")
        trace = OUT / case.name / "events.trace"
        with trace.open() as stream:
            addr = next(s.split()[7] for s in stream if "DowngradeGone>SS" in s)
        records = []
        with trace.open() as stream:
            for line in stream:
                if line.startswith("PORT "):
                    _, t, c, p, r, _ = line.split()
                    if p == addr[:-1]:
                        records.append(
                            (
                                int(t),
                                int(c),
                                "Port",
                                "ReadReq" if r == "1" else "WriteReq",
                                "",
                                "",
                            )
                        )
                elif ", line " + addr in line:
                    t, c, m, e, edge, _, _, _, *tag = line.split()
                    if m != "Seq":
                        records.append(
                            (int(t), int(c), m, e, edge, tag[0] if tag else "")
                        )
        home = int(addr[:-1], 16) // case.split
        replay(case, home, records, Counter())
        i = next(i for i, r in enumerate(records) if r[4] == "DowngradeGone>SS")
        t, c, m, _, edge, tag = records[i]
        replacements = [[], [(t, c, m, "L0_DataAck", edge, tag)], [records[i]] * 2]
        for replacement in replacements:
            with self.assertRaises(AssertionError):
                replay(
                    case, home, records[:i] + replacement + records[i + 1 :], Counter()
                )


if __name__ == "__main__":
    unittest.main()
