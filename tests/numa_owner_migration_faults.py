"""Inject owner migration faults into copies of a completed LU trace."""

import re
import unittest
from collections import Counter
from io import StringIO
from unittest.mock import Mock

from numa import CLOCK, ROOT, Case, replay
from numa_owner_migration_packets import check_packets
from numa_protocol_audit import parse


class MigrationFaults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = Case("lu")
        path = ROOT / ".build/numa-owner-migration/migrate/MESI_Ex/lu/events.trace"
        cls.events, _ = parse(path, 0, 2**63, capture_putx=False)
        # Extract one real line with both an adoption and a later dirty
        # eviction, including Home packet dumps, independently of replay.
        for addr, rows in cls.events.items():
            actions = [r for r in rows if r[3] in ("Migrate", "RetryAdopt")]
            if (
                any(r[3] == "Adopted" for r in rows)
                and any(r[4] == "Owned>V" for r in rows)
                and any(r[3] == "RetryAdopt" for r in rows)
            ):
                break
        else:
            raise AssertionError("No adoption followed by dirty eviction")
        home = addr // cls.case.split
        cls.stats = {
            "owner_migration": 1,
            "migration_attempts": len(actions),
            "migration_cross_attempts": sum(
                int(r[5].partition(":")[2]) // 4 != home for r in actions
            ),
            "migration_accepted": sum(r[3] == "Adopted" for r in rows),
        }
        with path.open() as stream:
            cls.packets = "".join(
                text
                for text in stream
                if f", line {addr:#x}]" in text
                or (
                    text.startswith("VERSION ")
                    and int(text.split()[4], 16) & ~63 == addr
                )
            )
        stats = cls.wire(cls.packets)
        assert stats["migration_putx_verified"] > 0

    @classmethod
    def wire(cls, text):
        stream = Mock()
        stream.open.return_value = StringIO(text)
        return check_packets(stream, 0, 2**63, cls.stats)

    def packet_fault(self, pattern, edit):
        text, n = re.subn(pattern, edit, self.packets, count=1)
        self.assertEqual(n, 1)
        self.assertNotEqual(text, self.packets)
        with self.assertRaises(AssertionError):
            self.wire(text)

    def test_wire_wrong_response_bit(self):
        self.packet_fault(
            r"(\.responses: Enqueue .*?Type = WB_ACK .*?Dirty = )1",
            lambda m: m[1] + "0",
        )

    def test_wire_probe_cannot_carry_data(self):
        self.packet_fault(
            r"(\.probes: Enqueue .*?Type = Adopt .*?MessageSize = )Control",
            lambda m: m[1] + "Response_Data",
        )

    def test_wire_corrupt_last_dirty_eviction(self):
        # Flip one byte in the PUTX which will become the dirty LLC victim.
        tail = self.packets.split("Migrating>Owned", 1)[1]
        event = next(r for r in tail.splitlines() if "Owned>V " in r)
        owner = int(event.split("put=")[-1])
        packet = next(
            r
            for r in reversed(tail.split(event)[0].splitlines())
            if ".requests: Enqueue " in r
            and " Type = PUTX " in r
            and f" Requestor = L1Cache-{owner} " in r
            and " Dirty = 1 " in r
        )
        corrupted = re.sub(
            r"(DataBlk = \[ )(0x[0-9a-f]+)",
            lambda m: m[1] + hex(int(m[2], 16) ^ 1),
            packet,
        )
        self.assertNotEqual(packet, corrupted)
        with self.assertRaises(AssertionError):
            self.wire(self.packets.replace(packet, corrupted, 1))

    def check(self, rows):
        replay(
            self.case,
            self.home,
            rows,
            Counter(),
            local_c2c=True,
            owned=True,
            owner_migration=True,
        )

    def transaction(self, event, edge=None, remote=False):
        # Choose by protocol behavior. Require the intact line to pass first.
        for addr, rows in self.events.items():
            self.home = addr // self.case.split
            for i, (_, core, _, name, route, _) in enumerate(rows):
                if name != event or (edge and edge != route):
                    continue
                if remote and core // 4 == self.home:
                    continue
                self.check(rows)
                return list(rows), i
        self.fail(f"Missing {event} {edge or ''} coverage")

    def corrupt(self, rows, i, field, value):
        changed = list(rows[i])
        self.assertNotEqual(changed[field], value)
        changed[field] = value
        rows[i] = tuple(changed)
        with self.assertRaises(AssertionError):
            self.check(rows)

    def test_skip_first_candidate(self):
        rows, i = self.transaction("RetryAdopt")
        # A later rejection does not permit Home to predict a racing PUTX.
        j = next(k for k in reversed(range(i)) if rows[k][3] == "Migrate")
        old = rows[j][5].split(":")[0]
        alternate = rows[i][5].split(":")[1]
        self.corrupt(rows, j, 5, f"{old}:{alternate}")

    def test_other_holder_cannot_start_migration(self):
        rows, i = self.transaction("Migrate")
        old, target = rows[i][5][5:].split(":")
        self.corrupt(rows, i, 5, f"move={target}:{old}")

    def test_retiring_tbe_cannot_accept(self):
        rows, i = self.transaction("RejectAdopt")
        self.corrupt(rows, i, 3, "Adopt")

    def test_resident_cannot_claim_it_already_evicted(self):
        rows, i = self.transaction("Adopt", "S>S")
        self.corrupt(rows, i, 3, "RejectAdopt")

    def test_retry_rejected_target(self):
        rows, i = self.transaction("RetryAdopt")
        rejected = rows[i][5].removeprefix("retry=").split(":")[0]
        self.corrupt(rows, i, 5, f"retry={rejected}:{rejected}")

    def test_forged_final_rejection(self):
        rows, i = self.transaction("KeepOwner")
        self.corrupt(rows, i, 5, f"nack={int(rows[i][5][5:]) ^ 1}")

    def test_last_copy_cannot_be_discarded(self):
        rows, i = self.transaction("KeepOwner")
        j = next(k for k in range(i + 1, len(rows)) if rows[k][3] == "PutLast")
        self.assertEqual(rows[j][4], "Owned>V")
        self.corrupt(rows, j, 5, "put=" + rows[i][5][5:])

    def test_stalled_putx_cannot_retire(self):
        rows, i = self.transaction("PutShared", "Migrating>Migrating")
        j = next(k for k in reversed(range(i)) if rows[k][3] == "Migrate")
        self.corrupt(rows, i, 5, "put=" + rows[j][5][5:].split(":")[0])

    def test_old_owner_ack_must_wait(self):
        rows, i = self.transaction("Adopted")
        start = next(k for k in reversed(range(i)) if rows[k][3] == "Migrate")
        core = int(rows[start][5][5:].split(":")[0])
        j = next(k for k in range(i + 1, len(rows)) if rows[k][5] == f"stale={core}")
        k = next(
            k
            for k in range(j + 1, len(rows))
            if rows[k][1:4] == (core, "L1Cache", "WB_Ack")
        )
        self.corrupt(rows, k, 0, rows[i][0])

    def test_missing_acceptance(self):
        rows, i = self.transaction("Adopt")
        del rows[i]
        with self.assertRaises(AssertionError):
            self.check(rows)

    def test_duplicate_acceptance(self):
        rows, i = self.transaction("Adopt")
        rows.insert(i, rows[i])
        with self.assertRaises(AssertionError):
            self.check(rows)

    def test_probe_pays_cross_link_latency(self):
        rows, i = self.transaction("Adopt", remote=True)
        j = next(
            k for k in reversed(range(i)) if rows[k][3] in ("Migrate", "RetryAdopt")
        )
        self.corrupt(rows, i, 0, rows[j][0] + 8 * CLOCK)

    def test_response_pays_cross_link_latency(self):
        rows, i = self.transaction("Adopt", remote=True)
        j = next(k for k in range(i + 1, len(rows)) if rows[k][3] == "Adopted")
        self.corrupt(rows, j, 0, rows[i][0] + 8 * CLOCK)

    def test_unrelated_sharer_claims_success(self):
        rows, i = self.transaction("Adopted")
        self.corrupt(rows, i, 5, f"new={int(rows[i][5][4:]) ^ 1}")

    def test_no_memory_access_during_handoff(self):
        rows, i = self.transaction("Adopt")
        rows.insert(i, (rows[i][0], self.home, "Port", "WriteReq", "", ""))
        with self.assertRaises(AssertionError):
            self.check(rows)


if __name__ == "__main__":
    unittest.main()
