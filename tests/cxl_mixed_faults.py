#!/usr/bin/env python3
"""Negative tests using in-memory edits to real O3 mixed-mode events."""

import re
import unittest

from cxl_mixed import CASES, OUT, placement, reservations, routing
from cxl_multi import Trace, audit_port, check_config, check_topology, guest


class Faults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = next(c for c in CASES if c.name == "slow")
        folder = OUT / cls.case.name
        cls.log, va, cls.split = guest(cls.case, OUT)
        cls.cfg = check_topology(folder, "mixed")
        cls.clock, shift = check_config(folder, cls.case, va, "mixed")
        (local_va, cls.local), cls.victims = placement(
            cls.case, cls.cfg, cls.log, cls.split
        )
        cls.cxl = Trace(folder, va, cls.split, shift)
        cls.dram = Trace(folder, local_va, cls.local, shift)
        cls.packets, _ = audit_port(cls.case, cls.log, cls.split, cls.clock)
        cls.lines = [
            s
            for s in (folder / "cpu.trace").read_text().splitlines()
            if ", line 0x" in s or " system.ruby.crossbars: recvTiming" in s
        ]
        cls.replay(cls.lines)
        reservations(cls.case, cls.dram, cls.cxl, cls.packets)

    @classmethod
    def replay(cls, lines):
        return routing(lines, cls.case, cls.local, cls.victims, cls.packets, cls.clock)

    def corrupt(self, pattern, replacement, reason):
        trace = self.lines.copy()
        for i, line in enumerate(trace):
            if re.search(pattern, line):
                trace[i] = re.sub(pattern, replacement, line)
                break
        else:
            self.fail(f"Cannot find {pattern}")
        with self.assertRaisesRegex(AssertionError, reason):
            self.replay(trace)

    def test_alias(self):
        log = self.log.replace(f"PA={self.split:#x}", f"PA={self.local:#x}", 1)
        with self.assertRaisesRegex(AssertionError, "Aliased or misplaced"):
            placement(self.case, self.cfg, log, self.split)

    def test_bi_on_local_line(self):
        self.corrupt(
            r"(L2Cache\s+BI\s+.*line )0x\w+",
            rf"\g<1>{self.local:#x}",
            "Device path reached local",
        )

    def test_cxl_on_direct_queue(self):
        self.corrupt(
            r"MemoryRequest\s+Ready>Ready",
            "LocalRequest Ready>Ready",
            "Wrong directory route",
        )

    def test_wrong_physical_port(self):
        self.corrupt(
            r"mem_side_port\[1\] WriteResp (0x\w+)$",
            r"mem_side_port[0] WriteResp \1",
            "Wrong memory response",
        )

    def test_missing_dirty_write(self):
        self.corrupt(
            r"^.*mem_side_port\[0\] WriteResp 0x\w+c00$",
            "",
            "Early or unmatched backend response",
        )

    def test_local_reservation_cleared(self):
        key = (0, 1024)
        [(lr, _, _)] = self.dram.lrsc[key]
        event = (lr + self.clock, *key)
        self.dram.cleared.add(event)
        self.addCleanup(self.dram.cleared.remove, event)
        with self.assertRaisesRegex(AssertionError, "Local reservation affected"):
            reservations(self.case, self.dram, self.cxl, self.packets)

    def test_exit_without_settling(self):
        stop = int(re.search(r"Exit at tick (\d+)", self.log)[1])
        early = (s for s in self.lines if int(s.split()[0].rstrip(":")) <= stop)
        with self.assertRaisesRegex(AssertionError, "Unsettled|Outstanding"):
            self.replay(early)


if __name__ == "__main__":
    unittest.main()
