#!/usr/bin/env python3
"""Check rejection of corrupted copies of a real LU sideband trace."""

import io
import re
import unittest
from unittest.mock import patch

from tier_bench import CLOCK, WINDOW, N, observe, path
from tier_stats import analyze_roi


class TierFaults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = path("lu", "local", "bi")
        cls.log = (cls.folder / "run.log").read_text()
        cls.start, cls.end = map(
            int, re.search(r"ROI start=(\d+) end=(\d+)", cls.log).groups()
        )
        cls.stats = analyze_roi(cls.folder, "lu", N)
        # The full protocol burst plus initial array requests suffice.
        lines = []
        with (cls.folder / "threads.trace").open() as trace:
            for s in trace:
                if (
                    s.startswith("TIER ")
                    and int(s.split()[1]) > cls.start + 2 * WINDOW * CLOCK
                ):
                    break
                lines.append(s)
        cls.trace = "".join(lines)
        cls.replay(cls.log, cls.trace)

    @classmethod
    def replay(cls, log, trace):
        with patch("pathlib.Path.open", return_value=io.StringIO(trace)):
            return observe(
                cls.folder, "lu", "local", "bi", log, cls.start, cls.end, cls.stats
            )

    def mutate(self, pattern, replacement, expected, log=False):
        data = self.log if log else self.trace
        bad, count = re.subn(pattern, replacement, data, count=1, flags=re.MULTILINE)
        self.assertEqual(count, 1)
        with self.assertRaisesRegex(AssertionError, expected):
            self.replay(bad, self.trace) if log else self.replay(self.log, bad)

    def test_physical_translation(self):
        self.mutate(
            r"^(TIER \d+ \d+ \d+ \w+) \w+",
            r"\1 0x4000000",
            "Invalid physical translation",
        )

    def test_late_injection(self):
        self.mutate(
            r"bench start mode=bi tick=\d+",
            "bench start mode=bi tick=0",
            "Device launch",
            True,
        )

    def test_local_bi(self):
        self.mutate(
            r"(L2Cache\s+BI\s+.*line )0x\w+",
            r"\g<1>0x1000",
            "CXL transaction reached DRAM",
        )

    def test_bad_payload(self):
        self.mutate(
            r"(CXL returned .*value=)\d+", r"\g<1>0", "Wrong DMA response", True
        )

    def test_misdirected_dma(self):
        self.mutate(
            r"(CXL issued .*PA=)0x\w+",
            r"\g<1>0x4000004",
            "Unexpected sideband packet",
            True,
        )

    def test_lost_writeback(self):
        self.mutate(r"^.*BI_WB>BI_Ready.*$", "", "Device access allowed too early")

    def test_missing_preload(self):
        self.mutate(r"^TIER .* 0x40020000 \w+ 8 1 \d+$", "", "Missing primed lines")


if __name__ == "__main__":
    unittest.main()
