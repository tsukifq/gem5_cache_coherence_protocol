"""Verify that ccNUMA trace checks reject deliberately corrupted records."""

import unittest
from collections import Counter

from numa import CASES, CLOCK, OUT, VA, replay, trace


class Faults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = CASES[0]
        folder = OUT / cls.case.name
        records, pages, _, _ = trace(cls.case, folder, (folder / "run.log").read_text())
        cls.line = records[pages[VA] + 0x200]
        replay(cls.case, 0, cls.line, Counter())

    def corrupt(self, event, field, value, *, actor=None):
        rows = self.line.copy()
        index = next(
            i
            for i, r in enumerate(rows)
            if r[3] == event and (actor is None or r[1] == actor)
        )
        modified = list(rows[index])
        modified[field] = value
        rows[index] = tuple(modified)
        with self.assertRaises(AssertionError):
            replay(self.case, 0, rows, Counter())

    def test_wrong_home(self):
        self.corrupt("ForwardShared", 1, 1)

    def test_wrong_dram(self):
        self.corrupt("ReadReq", 1, 1)

    def test_untracked_donor(self):
        self.corrupt("ReadShared", 1, 7)

    def test_remote_when_local_available(self):
        # Last reader is core 4. The old policy uses core 0 even though
        # holder 5 is on the requester's socket.
        old = Counter()
        replay(self.case, 0, self.line, old, local_c2c=False)
        self.assertEqual(old["shared_remote_avoidable"], 1)
        with self.assertRaises(AssertionError):
            replay(self.case, 0, self.line, Counter(), local_c2c=True)

        # Swap which leg crosses the link. Both data and probe must meet
        # their minimum latency, and the state must match the actual donor.
        rows = self.line.copy()
        i = max(i for i, r in enumerate(rows) if r[3] == "ReadShared")
        t, _, m, e, _, tag = rows[i]
        rows[i] = (t + (self.case.link + 1) * CLOCK, 5, m, e, "SS>SS", tag)
        new = Counter()
        replay(self.case, 0, rows, new, local_c2c=True)
        self.assertEqual(new["shared_local"], 2)
        self.assertEqual(new["shared_remote_required"], 1)
        self.assertEqual(new["shared_cross_probe"], 1)
        with self.assertRaises(AssertionError):
            replay(self.case, 0, rows, Counter(), local_c2c=False)

        # Correct donor but no time for the cross-socket control message.
        rows[i] = (t, 5, m, e, "SS>SS", tag)
        with self.assertRaises(AssertionError):
            replay(self.case, 0, rows, Counter(), local_c2c=True)

    def test_remote_fallback_requires_lowest_holder(self):
        # The first reader on socket 1 has remote holders 0 and 1. A
        # legal shared copy on core 1 still violates the tie-break rule.
        rows = self.line.copy()
        i = next(i for i, r in enumerate(rows) if r[3] == "ReadShared")
        t, _, m, e, _, tag = rows[i]
        rows[i] = (t, 1, m, e, "S>S", tag)
        replay(self.case, 0, rows, Counter())
        for policy in (False, True):
            with self.assertRaises(AssertionError) as caught:
                replay(self.case, 0, rows, Counter(), local_c2c=policy)
            self.assertEqual(caught.exception.args[0], (t, 4, 1, 0))

    def test_missing_delivery(self):
        self.corrupt("DataS_fromL1", 3, "Dropped", actor=4)

    def test_early_delivery(self):
        t = next(r[0] for r in self.line if r[3] == "ReadShared")
        self.corrupt("DataS_fromL1", 0, t + 1000, actor=4)

    def test_duplicate_ack_with_unchanged_count(self):
        ack = next(r[5] for r in self.line if r[3] == "Ack")
        self.corrupt("LastAck", 5, ack)

    def test_missing_invalidation(self):
        self.corrupt("Inv", 3, "Dropped", actor=4)

    def test_premature_last_ack(self):
        self.corrupt("Ack", 3, "LastAck")

    def test_probe_waiting_for_l0_is_not_a_second_response(self):
        # Radix can replace an M line just as another core requests GetS.
        # Recreate the mixed eviction/probe path on the directed shared line.
        rows = self.line.copy()
        idx = next(
            i for i, r in enumerate(rows) if r[3:5] == ("L0_DataAck", "M_IL0>MM")
        )
        tick, core, *_ = rows[idx]
        rows[idx : idx + 1] = [
            (tick - 1000, core, "L1Cache", "WriteBack", "M_IL0>MM_IL0", ""),
            (tick - 1000, core, "L1Cache", "Fwd_GETS", "MM_IL0>MM_IL0", ""),
            (tick, core, "L1Cache", "L0_Ack", "MM_IL0>MM", ""),
        ]
        self.assertEqual(
            replay(self.case, 0, rows, Counter()),
            replay(self.case, 0, self.line, Counter()),
        )
        retry = idx + 3
        self.assertEqual(rows[retry][3], "Fwd_GETS")
        with self.assertRaises(AssertionError):
            replay(self.case, 0, rows[:retry] + rows[retry + 1 :], Counter())
        with self.assertRaises(AssertionError):
            rows[idx + 1] = (
                tick - 1000,
                core,
                "L1Cache",
                "Fwd_GETX",
                "MM_IL0>MM_IL0",
                "",
            )
            replay(self.case, 0, rows, Counter())


if __name__ == "__main__":
    unittest.main()
