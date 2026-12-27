"""Inject one transition fault at a time into the linear LU LRU run."""

import configparser
import unittest
from collections import Counter

from numa import CLOCK, ROOT, Case, replay
from numa_owned_audit import audit
from numa_protocol_audit import parse


class LruFaults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = ROOT / ".build/numa-lru/lru/MESI_Ex/lu"
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(folder / "config.ini")
        cls.case = Case("lu")
        cls.settings = {
            "owner_migration": True,
            "decision_latency": cfg["system.ruby.home0"].getint(
                "owner_decision_latency"
            ),
            "lru_latency": cfg["system.ruby.l1_cntrl0"].getint("lru_latency"),
        }
        assert cls.settings["lru_latency"] > 0
        cls.lines, _ = parse(folder / "events.trace", 0, 2**63, capture_putx=False)

    def directory(self, rows):
        replay(
            self.case,
            self.addr // self.case.split,
            rows,
            Counter(),
            local_c2c=True,
            owned=True,
            **self.settings,
        )

    def responsibility(self, rows):
        return audit(
            {self.addr: rows},
            0,
            2**63,
            phases=True,
            release_delays=True,
            **self.settings,
        )

    def find(self, event, *, edge=None, pred=None):
        for addr, rows in self.lines.items():
            for i, row in enumerate(rows):
                if row[3] != event or (edge and edge != row[4]):
                    continue
                if pred and not pred(rows, i):
                    continue
                # Do not let an already invalid trace masquerade as detection.
                self.addr, self.rows, self.i = addr, list(rows), i
                self.directory(rows)
                self.responsibility(rows)
                return row
        self.fail(f"Required LU transition not exercised: {event} {edge}")

    def reject(self, replacement):
        self.assertNotEqual(replacement, self.rows[self.i])

        def prefix():
            yield from self.rows[: self.i]
            yield replacement
            # A later state mismatch or missing terminal ACK cannot count as
            # detecting the fault at the affected step.
            raise RuntimeError("Fault passed the affected transition")

        for check in (self.directory, self.responsibility):
            with self.subTest(check=check.__name__), self.assertRaises(AssertionError):
                check(prefix())

    def test_resident_cannot_be_retired_as_absent(self):
        row = self.find("ColdAdopt")
        self.reject((*row[:3], "RejectAdopt", *row[4:]))

    def test_absent_cannot_report_resident_veto(self):
        row = self.find("RejectAdopt")
        self.reject((*row[:3], "ColdAdopt", *row[4:]))

    def test_cold_is_not_acceptance(self):
        row = self.find("RetryCold")
        old = row[5].partition("=")[2].partition(":")[0]
        self.reject((*row[:3], "Adopted", "Migrating>Owned", f"new={old}"))

    def test_cold_cannot_remove_reader(self):
        row = self.find("RetryCold")
        self.reject((*row[:3], "RetryAdopt", row[4], row[5].replace("cold", "retry")))

    def test_cold_reader_not_selected_twice(self):
        row = self.find("RetryCold")
        prior = row[5].split(":")[0]
        self.reject((*row[:5], f"{prior}:{prior.split('=')[1]}"))

    def test_first_veto_with_alternative_cannot_give_up(self):
        row = self.find("RetryCold")
        self.reject((*row[:3], "FallCold", "Migrating>Fallback", row[5].split(":")[0]))

    def test_second_veto_cannot_probe_a_third_reader(self):
        def third_reader(rows, i):
            # Require a real, otherwise eligible third target in the
            # directory. A bad destination must not hide a missing veto cap.
            start = max(j for j in range(i) if rows[j][3] == "Decide")
            readers = int(rows[start][5].split(":")[-1])
            states = {
                core: edge.split(">")[1]
                for _, core, machine, _, edge, _ in rows[:i]
                if machine == "L1Cache"
            }
            resident = {c for c, s in states.items() if s in ("S", "SS", "SM", "S_IL0")}
            cold = {r[1] for r in rows[start:i] if r[3] == "ColdAdopt"}
            if readers == len(resident) > 2 and len(cold) == 2:
                home = rows[i][1]
                return min(resident - cold, key=lambda c: (c // 4 != home, c))
            return None

        row = self.find("FallCold", pred=lambda a, i: third_reader(a, i) is not None)
        target = third_reader(self.rows, self.i)
        self.reject(
            (*row[:3], "RetryCold", "Migrating>Migrating", f"{row[5]}:{target}")
        )

    def test_gone_after_veto_cannot_drop_reader(self):
        row = self.find("FallGone")
        self.reject((*row[:3], "KeepOwner", "Migrating>Owned", row[5]))

    def test_gone_after_veto_cannot_retry_the_cold_reader(self):
        row = self.find("FallGone")
        prior = next(r[1] for r in reversed(self.rows[: self.i]) if r[3] == "ColdAdopt")
        tag = row[5].replace("nack", "retry") + f":{prior}"
        self.reject((*row[:3], "RetryAdopt", "Migrating>Migrating", tag))

    def test_only_gone_readers_cannot_fall_back(self):
        row = self.find("KeepOwner")
        self.reject((*row[:3], "FallGone", "Migrating>Fallback", row[5]))

    def test_veto_does_not_grant_last_victim_path(self):
        row = self.find("FallCold")
        self.reject(
            (*row[:3], "KeepOwner", "Migrating>Owned", row[5].replace("cold", "nack"))
        )

    def test_fallback_must_write_original_putx(self):
        row = self.find("OwnerPut", edge="Fallback>OwnerWB")
        sender = int(row[5].split("=")[1])
        self.reject((*row[:5], f"put={sender ^ 1}"))

    def test_fallback_cannot_restart_policy(self):
        row = self.find("OwnerPut", edge="Fallback>OwnerWB")
        tag = next(r[5] for r in reversed(self.rows[: self.i]) if r[3] == "Decide")
        self.reject((*row[:3], "Decide", "Fallback>Deciding", tag))

    def test_wide_first_eviction_cannot_skip_lru_probe(self):
        def wide(rows, i):
            decision = next(r for r in reversed(rows[:i]) if r[3] == "Decide")
            return int(decision[5].split(":")[-1]) > 2

        row = self.find("Migrate", pred=wide)
        old = row[5].partition("=")[2].partition(":")[0]
        self.reject((*row[:3], "OwnerPut", "Deciding>OwnerWB", f"put={old}"))

    def test_response_must_pay_private_latency(self):
        for event, private in (
            ("Adopted", "Adopt"),
            ("RetryCold", "ColdAdopt"),
            ("FallCold", "ColdAdopt"),
            ("FallGone", "RejectAdopt"),
            ("KeepOwner", "RejectAdopt"),
            ("RetryAdopt", "RejectAdopt"),
        ):
            with self.subTest(event=event):
                row = self.find(event)
                sent, core, *_ = next(
                    r for r in reversed(self.rows[: self.i]) if r[3] == private
                )
                cross = core // 4 != row[1]
                network = 8 + (self.case.link + 1 if cross else 0)
                elapsed = network + self.settings["lru_latency"] - 1
                self.assertLessEqual(self.rows[self.i - 1][0], sent + elapsed * CLOCK)
                self.reject((sent + elapsed * CLOCK, *row[1:]))


if __name__ == "__main__":
    unittest.main()
