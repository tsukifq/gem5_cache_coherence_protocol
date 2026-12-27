"""Negative controls on a completed linear-index Owned run. Never edit the trace."""

import re
import unittest
from collections import Counter

from numa import ROOT, Case, replay, stalled_probe
from numa_protocol_audit import parse


class OwnedFaults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = Case("radix")
        path = ROOT / ".build/numa-owned/owned/MESI_Ex" / cls.case.name
        log = (path / "run.log").read_text()
        start, end = map(int, re.search(r"ROI start=(\d+) end=(\d+)", log).groups())
        cls.events, _ = parse(path / "events.trace", start, end, capture_putx=False)

    def transaction(self, event, edge=None):
        # Select by the protocol action, not a hard-coded address or trace offset.
        for addr, rows in self.events.items():
            for i, (_, _, machine, name, route, _) in enumerate(rows):
                if machine != "L2Cache" or name != event or (edge and route != edge):
                    continue
                self.home = addr // self.case.split
                self.check(rows)
                return list(rows), i
        self.fail(f"Missing {event} {edge or ''} coverage")

    def check(self, rows):
        replay(self.case, self.home, rows, Counter(), local_c2c=True, owned=True)

    def corrupt(self, rows, index, field, value):
        changed = list(rows[index])
        self.assertNotEqual(changed[field], value)
        changed[field] = value
        rows[index] = tuple(changed)
        with self.assertRaises(AssertionError):
            self.check(rows)

    @staticmethod
    def owner(rows, index):
        return int(
            next(
                tag
                for _, _, _, e, _, tag in reversed(rows[:index])
                if e == "DirtyOwner"
            )[6:]
        )

    @staticmethod
    def next_event(rows, index, machine, event):
        return next(
            j
            for j in range(index + 1, len(rows))
            if rows[j][2:4] == (machine, event)
            and (machine != "L1Cache" or not stalled_probe(event, rows[j][4]))
        )

    def test_spoofed_owner_ack(self):
        rows, i = self.transaction("DirtyOwner")
        self.corrupt(rows, i, 5, f"owner={int(rows[i][5][6:]) ^ 1}")

    def test_writer_miss_cannot_name_an_existing_sharer(self):
        rows, i = self.transaction("GetX", "Owned>OwnedX")
        self.corrupt(rows, i, 5, f"req={self.owner(rows, i)}")

    def test_owner_not_a_reader_invalidation_target(self):
        rows, i = self.transaction("LastOwnedAck")
        self.corrupt(rows, i, 5, f"ack={self.owner(rows, i)}")

    def test_owner_transfer_waits_for_last_invalidation(self):
        rows, i = self.transaction("LastOwnedAck")
        j = self.next_event(rows, i, "L1Cache", "Fwd_GETX")
        self.corrupt(rows, j, 0, rows[i][0])

    def test_writer_miss_must_receive_data(self):
        rows, i = self.transaction("LastOwnedAck")
        j = self.next_event(rows, i, "L1Cache", "Data_all_Acks")
        self.corrupt(rows, j, 3, "Ack_all")

    def test_upgrade_must_not_refill_from_memory(self):
        rows, i = self.transaction("OwnedHasCopy")
        j = self.next_event(rows, i, "L1Cache", "Ack_all")
        self.corrupt(rows, j, 3, "Data_all_Acks")

    def test_other_sharer_cannot_release_owner_duty(self):
        rows, i = self.transaction("OwnerPut")
        self.corrupt(rows, i, 5, f"put={self.owner(rows, i) ^ 1}")

    def test_owner_eviction_requires_writeback(self):
        rows, i = self.transaction("OwnerPut")
        j = self.next_event(rows, i, "Port", "WriteReq")
        self.corrupt(rows, j, 3, "ReadReq")


if __name__ == "__main__":
    unittest.main()
