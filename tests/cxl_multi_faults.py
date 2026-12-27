#!/usr/bin/env python3
"""Corrupt copies of a real backpressured trace to test the DMA checker."""

import re
import unittest

from cxl_multi import (
    CASES,
    OUT,
    Trace,
    audit_port,
    audit_protocol,
    check_config,
    guest,
)


class Faults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = next(c for c in CASES if c.name == "backpressure")
        cls.log, va, cls.pa = guest(cls.case)
        folder = OUT / cls.case.name
        cls.clock, shift = check_config(folder, cls.case, va)
        cls.t = Trace(folder, va, cls.pa, shift)
        cls.packets, _ = audit_port(cls.case, cls.log, cls.pa, cls.clock)
        audit_protocol(cls.case, cls.t, cls.packets, cls.clock)

    def test_same_line_wrong_id(self):
        log = self.log.replace("returned id=5 index=1 ", "returned id=5 index=3 ", 1)
        with self.assertRaisesRegex(AssertionError, "Misdirected response"):
            audit_port(self.case, log, self.pa, self.clock)

    def test_bad_read(self):
        log = re.sub(r"(returned id=1 index=0 .*value=)\d+", r"\g<1>0", self.log)
        with self.assertRaisesRegex(AssertionError, "Misdirected response"):
            audit_port(self.case, log, self.pa, self.clock)

    def test_retry_switched_line(self):
        # Replace the accepted retry with the following request.
        log = re.sub(
            r"issued id=1 index=3 (tick=\d+) PA=\w+",
            rf"issued id=1 index=4 \1 PA={self.pa + 1280:#x}",
            self.log,
        )
        with self.assertRaisesRegex(AssertionError, "Retry changed packet"):
            audit_port(self.case, log, self.pa, self.clock)

    def test_missing_response(self):
        log = re.sub(r"CXL returned id=6 index=0 .*", "", self.log)
        with self.assertRaisesRegex(AssertionError, "Unfinished/wrong batch"):
            audit_port(self.case, log, self.pa, self.clock)

    def omit_event(self, seq, field, reason):
        tx = next(p for p in self.packets if p.seq == seq and p.index == 0)
        trace = self.t.protocol
        for i, line in enumerate(trace):
            if (
                field in line
                and f"line {self.pa + tx.off:#x}]" in line
                and tx.issued < int(line.split()[0]) < tx.returned
            ):
                break
        else:
            self.fail(f"Cannot inject fault in {field}")
        self.t.protocol = trace[:i] + trace[i + 1 :]
        self.addCleanup(setattr, self.t, "protocol", trace)
        with self.assertRaisesRegex(AssertionError, reason):
            audit_protocol(self.case, self.t, self.packets, self.clock)

    def test_missing_last_ack(self):
        self.omit_event(4, "LastAck", "Early response on shared line")

    def test_missing_writeback_ack(self):
        self.omit_event(1, "BI_WB>BI_Ready", "Device access allowed too early")


if __name__ == "__main__":
    unittest.main()
