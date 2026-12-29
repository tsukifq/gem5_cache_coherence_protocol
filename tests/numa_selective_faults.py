"""Inject faults into selective Home decisions from a completed LU trace."""

import configparser
import unittest
from collections import Counter

from numa import CLOCK, ROOT, Case, replay
from numa_protocol_audit import parse


class SelectiveFaults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = ROOT / ".build/numa-selective/selective/MESI_Ex/lu"
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(folder / "config.ini")
        cls.case = Case("lu")
        cls.delay = cfg["system.ruby.home0"].getint("owner_decision_latency")
        assert cls.delay > 0
        cls.lines, _ = parse(folder / "events.trace", 0, 2**63, capture_putx=False)

    def check(self, rows):
        replay(
            self.case,
            self.home,
            rows,
            Counter(),
            local_c2c=True,
            owned=True,
            owner_migration=True,
            decision_latency=self.delay,
        )

    def transaction(self, readers, used=0):
        # Select by fanout and history, never by a particular PA. Require
        # the intact line to pass before mutating any of its transitions.
        for addr, rows in self.lines.items():
            for i, (_, core, machine, event, _, tag) in enumerate(rows):
                if event != "Decide" or not tag.endswith(f":{used}:{readers}"):
                    continue
                self.home = addr // self.case.split
                self.assertEqual((core, machine), (self.home, "L2Cache"))
                self.check(rows)
                self.owner = int(tag[6:].partition(":")[0])
                self.start = i
                self.end = next(
                    j
                    for j in range(i + 1, len(rows))
                    if rows[j][3] in ("Migrate", "OwnerPut")
                )
                return list(rows)
        self.fail(f"Missing LU coverage for {readers} readers, used={used}")

    def reject(self, rows, i):
        # Check that the fault is caught at its point of introduction. A
        # later inconsistent transition or incomplete trace cannot pass.
        def prefix():
            yield from rows[: i + 1]
            raise RuntimeError("Replay accepted the corrupted transition")

        with self.assertRaises(AssertionError):
            self.check(prefix())

    def bad_tag(self, rows, tag):
        old = rows[self.start]
        self.assertNotEqual(old[5], tag)
        rows[self.start] = (*old[:5], tag)
        self.reject(rows, self.start)

    def test_forged_owner(self):
        rows = self.transaction(1)
        self.bad_tag(rows, f"check={self.owner ^ 1}:0:1")

    def test_wrong_reader_count(self):
        rows = self.transaction(3)
        self.bad_tag(rows, f"check={self.owner}:0:2")

    def test_false_history_on_first_exit(self):
        rows = self.transaction(2)
        self.bad_tag(rows, f"check={self.owner}:1:2")

    def test_erased_history_after_takeover(self):
        rows = self.transaction(1, used=1)
        self.bad_tag(rows, f"check={self.owner}:0:1")

    def illegal_migration(self, rows):
        # Reconstruct a valid target so an unrelated probe-destination
        # failure cannot conceal a missed policy violation.
        holders = set()
        for _, _, machine, event, edge, tag in rows[: self.start]:
            if machine != "L2Cache":
                continue
            if tag.startswith("req="):
                requester = int(tag[4:])
            if event == "Installed":
                if edge.startswith("Grant>"):
                    holders = {requester}
                else:
                    holders.add(requester)
            if tag.startswith("put="):
                holders.remove(int(tag[4:]))
            if event == "Migrate":
                departing = int(tag[5:].partition(":")[0])
            if event == "Adopted":
                holders.remove(departing)
            if event in ("RetryAdopt", "KeepOwner"):
                holders.remove(int(tag.partition("=")[2].partition(":")[0]))
        holders.remove(self.owner)
        target = min(holders, key=lambda c: (c // 4 != self.home, c))
        old = rows[self.end]
        self.assertEqual(old[3], "OwnerPut")
        rows[self.end] = (
            *old[:3],
            "Migrate",
            "Deciding>Migrating",
            f"move={self.owner}:{target}",
        )
        self.reject(rows, self.end)

    def test_three_readers_cannot_migrate(self):
        self.illegal_migration(self.transaction(3))

    def test_second_exit_cannot_migrate_even_with_one_reader(self):
        self.illegal_migration(self.transaction(1, used=1))

    def test_first_exit_with_two_readers_must_migrate(self):
        rows = self.transaction(2)
        old = rows[self.end]
        self.assertEqual(old[3], "Migrate")
        rows[self.end] = (*old[:3], "OwnerPut", "Deciding>OwnerWB", f"put={self.owner}")
        self.reject(rows, self.end)

    def test_wrong_recycled_sender(self):
        rows = self.transaction(3)
        rows[self.end] = (*rows[self.end][:5], f"put={self.owner ^ 1}")
        self.reject(rows, self.end)

    def early_action(self, readers):
        rows = self.transaction(readers)
        early = rows[self.start][0] + (self.delay - 1) * CLOCK
        rows[self.end] = (early, *rows[self.end][1:])
        self.reject(rows, self.end)

    def test_early_migrate(self):
        self.early_action(1)

    def test_early_writeback(self):
        self.early_action(3)

    def test_bypass_decision(self):
        for count in (1, 3):
            with self.subTest(count=count):
                rows = self.transaction(count)
                tick, core, m, event, edge, tag = rows[self.end]
                rows[self.start] = (
                    tick,
                    core,
                    m,
                    event,
                    edge.replace("Deciding>", "Owned>"),
                    tag,
                )
                self.reject(rows, self.start)

    def test_duplicate_decision(self):
        rows = self.transaction(1)
        first = rows[self.start]
        rows.insert(self.start + 1, (*first[:4], "Deciding>Deciding", first[5]))
        self.reject(rows, self.start + 1)

    def test_tagged_putx_during_decision(self):
        rows = self.transaction(1)
        rows.insert(
            self.start + 1,
            (
                *rows[self.start][:3],
                "PutShared",
                "Deciding>Deciding",
                f"put={self.owner}",
            ),
        )
        self.reject(rows, self.start + 1)

    def test_premature_wb_ack(self):
        rows = self.transaction(1)
        prior = next(
            r for r in reversed(rows[: self.start]) if r[1:3] == (self.owner, "L1Cache")
        )
        state = prior[4].partition(">")[2]
        self.assertIn(state, ("M_I", "SINK_WB_ACK"))
        rows.insert(
            self.start + 1,
            (rows[self.start][0], self.owner, "L1Cache", "WB_Ack", f"{state}>I", ""),
        )
        self.reject(rows, self.start + 1)

    def test_premature_adoption(self):
        rows = self.transaction(1)
        target = int(rows[self.end][5].partition(":")[2])
        prior = next(
            r for r in reversed(rows[: self.start]) if r[1:3] == (target, "L1Cache")
        )
        state = prior[4].partition(">")[2]
        rows.insert(
            self.start + 1,
            (rows[self.start][0], target, "L1Cache", "Adopt", f"{state}>{state}", ""),
        )
        self.reject(rows, self.start + 1)

    def test_premature_memory_write(self):
        rows = self.transaction(3)
        rows.insert(
            self.start + 1, (rows[self.start][0], self.home, "Port", "WriteReq", "", "")
        )
        self.reject(rows, self.start + 1)


if __name__ == "__main__":
    unittest.main()
