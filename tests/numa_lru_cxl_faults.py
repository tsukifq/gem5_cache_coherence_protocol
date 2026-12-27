"""Single-event failures against the coupled CXL and DRAM trace audit."""

import re
import unittest
from contextlib import contextmanager

from benchmarks import counters
from cxl_multi import audit_port, guest
from numa_lru_cxl import BASE, CASES, CLOCK, OUT, routes


class CorruptedTrace:
    """Substitute a single row on read without touching the source trace."""

    def __init__(self, path, pattern, replacement):
        self.path = path
        self.pattern = re.compile(pattern)
        self.replacement = replacement
        self.changed = False

    def with_name(self, name):
        return self.path.with_name(name)

    @contextmanager
    def open(self):
        with self.path.open() as stream:
            yield self.mutate(stream)

    def mutate(self, stream):
        for row in stream:
            if not self.changed:
                updated = self.pattern.sub(self.replacement, row, count=1)
                self.changed = row != updated
                row = updated
            yield row


class CxlFaults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = CASES[0]
        folder = OUT / cls.case.name
        cls.trace = folder / "cpu.trace"
        cls.stats = counters((folder / "stats.txt").read_text())
        routes(cls.trace, cls.stats)
        cls.log = guest(cls.case, OUT)[0]
        audit_port(cls.case, cls.log, BASE, CLOCK)

    def reject(self, pattern, replacement):
        altered = CorruptedTrace(self.trace, pattern, replacement)
        with self.assertRaises(AssertionError):
            routes(altered, self.stats)
        self.assertTrue(altered.changed)

    def test_bi_to_dram(self):
        self.reject(
            r"( SnoopFilter +Device(?:Read|Write) +[AS]>BI_[AS] .*line )0x[0-9a-f]+",
            r"\g<1>0x4000",
        )

    def test_cxl_at_wrong_home(self):
        self.reject(r" 2( +L2Cache +Get[XS] +I>Fill )", r" 1\1")

    def test_cxl_port_on_dram(self):
        self.reject(r"^(PORT \d+ )2( 0x8[0-9a-f]+ [01] )2$", r"\g<1>0\g<2>0")

    def test_cold_conflict_accepted(self):
        self.reject(r"( L1Cache +)ColdAdopt ", r"\1Adopt ")

    def test_dirty_sharing_on_device(self):
        self.reject(r"( 2 +L2Cache +)GetS( +O>Downgrade )", r"\1Decide\2")

    def test_wrong_device_data(self):
        wrong, n = re.subn(
            r"(CXL returned id=1 index=\d+ .*value=)\d+", r"\g<1>0", self.log, count=1
        )
        self.assertEqual(n, 1)
        with self.assertRaisesRegex(AssertionError, "Misdirected response"):
            audit_port(self.case, wrong, BASE, CLOCK)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Keep assertions enabled")
    unittest.main()
