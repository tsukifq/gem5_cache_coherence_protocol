"""Validate private-cache replacement order and inject packet faults in LU."""

import re
import unittest
from io import StringIO
from unittest.mock import Mock

from numa_compare import CLOCK, ROOT, SPLIT
from numa_lru_verify import PrivateLRU
from numa_owner_migration_packets import address, check_packets

TRACE = ROOT / ".build/numa-lru/lru/MESI_Ex/lu/events.trace"


class LRUOrder(unittest.TestCase):
    def setUp(self):
        self.trace = PrivateLRU(TRACE)
        self.lines = [n * self.trace.num_sets * 64 for n in (4, 1, 3, 2)]

    def step(self, tick, event, edge, addr):
        return self.trace.visit(
            f"{tick} 0 L1Cache {event} {edge} [{addr:#x}, line {addr:#x}]\n"
        )

    def fill(self, addresses):
        for addr in addresses:
            self.step(1, "Load", "I>IS", addr)
        for addr in addresses:
            self.step(2, "Data_all_Acks", "IS>S", addr)

    def test_same_tick_tie_by_physical_way(self):
        self.fill(self.lines)
        self.assertEqual(self.step(3, "ColdAdopt", "S>S", self.lines[0])[-1], 3)
        self.assertEqual(self.step(4, "Adopt", "S>S", self.lines[1])[-1], 2)
        with self.assertRaises(AssertionError):
            self.step(5, "ColdAdopt", "S>S", self.lines[1])

    def test_oldest_with_spare_way(self):
        self.fill(self.lines[:3])
        self.assertEqual(self.step(3, "Adopt", "S>S", self.lines[0])[-1], 2)
        with self.assertRaises(AssertionError):
            self.step(4, "ColdAdopt", "S>S", self.lines[0])

    def test_peer_supply_does_not_refresh_lru(self):
        self.fill(self.lines)
        self.step(3, "ReadShared", "S>S", self.lines[0])
        self.assertEqual(self.step(4, "ColdAdopt", "S>S", self.lines[0])[-1], 3)
        self.step(5, "Load", "S>S", self.lines[0])
        self.assertEqual(self.step(6, "Adopt", "S>S", self.lines[0])[-1], 0)
        with self.assertRaises(AssertionError):
            self.step(7, "L0_Invalidate_Own", "S>S_IL0", self.lines[0])

    def test_evicted_copy_has_only_tbe(self):
        self.fill(self.lines)
        victim = self.lines[0]
        self.step(3, "L0_Invalidate_Own", "S>S_IL0", victim)
        self.step(4, "L0_Ack", "S_IL0>SS", victim)
        self.step(5, "L1_Replacement", "SS>M_I", victim)
        self.assertIsNone(self.step(6, "RejectAdopt", "M_I>M_I", victim)[-1])
        with self.assertRaises(AssertionError):
            self.step(7, "ColdAdopt", "M_I>M_I", victim)


def example():
    """Select a real transaction with two cold readers by its event sequence."""
    events = {}
    with TRACE.open() as stream:
        for row in stream:
            if " L2Cache " not in row or ", line " not in row:
                continue
            addr = address(row)
            event = row.split()[3]
            if event in ("Decide", "Migrate", "RetryAdopt", "RetryCold", "FallCold"):
                history = events.setdefault(addr, [])
                history.append(event)
                if history == ["Decide", "Migrate", "RetryCold", "FallCold"]:
                    return addr
    raise AssertionError("Need an LU fallback after two LRU vetoes")


class PacketFaults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        addr = example()
        tracker = PrivateLRU(TRACE)
        assert not tracker.xor
        # Retain the entire congruent private set, including warm-up and
        # tie-breaking order. Unrelated probes do not update replacement.
        rows = []
        cross = 0
        with TRACE.open() as stream:
            for text in stream:
                if ".requests: Recycling." in text:
                    recycle = text
                elif f", line {addr:#x}]" in text:
                    if " L2Cache " in text:
                        event = text.split()[3]
                        if event == "Decide":
                            rows.append(recycle)
                        if event in ("Migrate", "RetryCold"):
                            cross += int(text.split(":")[-1]) // 4 != addr // SPLIT
                        if " OwnerWB>S " in text:
                            break
                    rows.append(text)
                elif (
                    " L1Cache " in text
                    and ", line " in text
                    and "Adopt " not in text
                    and (address(text) - addr) % (tracker.num_sets * 64) == 0
                ):
                    rows.append(text)
        cls.packet_text = "".join(rows)
        cls.stats = {
            "decision_latency": 2,
            "lru_latency": 2,
            "owner_migration": 1,
            "decision_all": 1,
            "decision_all_history": 0,
            "decision_all_fanout": 0,
            "migration_attempts": 2,
            "migration_cross_attempts": cross,
            "migration_accepted": 0,
            "migration_cold": 2,
            "migration_fallback": 1,
        }
        assert cls.verify(cls.packet_text)["lru_all_delayed"] == 2

    @classmethod
    def verify(cls, text):
        trace = Mock()
        trace.open.return_value = StringIO(text)
        trace.with_name = TRACE.with_name
        return check_packets(trace, 0, 2**63, cls.stats)

    def fault(self, pattern, replacement):
        mutated, n = re.subn(pattern, replacement, self.packet_text, count=1)
        self.assertEqual(n, 1)
        self.assertNotEqual(mutated, self.packet_text)
        with self.assertRaises(AssertionError):
            self.verify(mutated)

    def test_lookup_delay_skipped(self):
        self.fault(
            r"(\.responseToL2: Enqueue arrival_time: )(\d+)(?=, .*? Type = WB_ACK )",
            lambda m: m[1] + str(int(m[2]) - 2 * CLOCK),
        )

    def test_cold_line_misclassified_as_evicted(self):
        self.fault(r"( L1Cache +)ColdAdopt ", r"\1RejectAdopt ")

    def test_cold_line_misclassified_as_hot(self):
        self.fault(r"( L1Cache +)ColdAdopt ", r"\1Adopt ")

    def test_positive_and_cold_at_once(self):
        self.fault(r"Dirty = 0 AckCount = 1 ", "Dirty = 1 AckCount = 1 ")

    def test_veto_lost_in_transit(self):
        self.fault(
            r"(\.responses: Enqueue .*? Type = WB_ACK .*? AckCount = )1 ",
            lambda m: m[1] + "0 ",
        )

    def test_wrong_packet_size(self):
        self.fault(
            r"(\.responseToL2: Enqueue .*? Type = WB_ACK .*? MessageSize = )Response_Control ",
            r"\1Response_Data ",
        )

    def test_corrupt_fallback(self):
        self.fault(
            r"(\.toBackend: Enqueue .*? Type = MEMORY_WB .*? DataBlk = \[ )(0x[0-9a-f]+)",
            lambda m: m[1] + hex(int(m[2], 16) ^ 1),
        )


if __name__ == "__main__":
    unittest.main()
