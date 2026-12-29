"""Fast checks of the occupancy measurement and published data without gem5."""

import csv
import unittest

import ruby_diagnosis as diag
import ruby_diagnosis_report as report


class RubyDiagnosis(unittest.TestCase):
    def test_overlapping_aliases(self):
        # Two nested accesses to one line count twice for slots, once for lines.
        lane = [(4, 6, 7), (1, 9, 7), (5, 8, 8)]
        self.assertEqual(diag.integrate(lane, 3), (8, 13, 11, 1))

    def test_reuse_and_idle_time(self):
        lane = [(1, 3, 7), (3, 5, 8), (8, 10, 7)]
        self.assertEqual(diag.integrate(lane, 1), (9, 6, 6, 6))

    def test_impossible_occupancy(self):
        with self.assertRaises(AssertionError):
            diag.integrate([(1, 4, 7), (3, 5, 7)], 1)

    def test_published_results(self):
        path = report.RESULTS / "ruby-diagnosis.csv"
        table = report.load(path)
        with (report.RESULTS / "cz120-stream.csv").open() as stream:
            original = {r["kernel"]: r for r in csv.DictReader(stream)}
        self.assertEqual(set(original), set(report.KERNELS))
        with path.open() as stream:
            for r in csv.DictReader(stream):
                name, kernel = r["experiment"], r["kernel"]
                for k, v in diag.PRESETS[name]._asdict().items():
                    self.assertEqual(table[kernel, name][k], v)
                for k in ("checksum", "elf_sha256"):
                    self.assertEqual(r[k], original[kernel][k])
                if name == "base":
                    for k in r.keys() & original[kernel].keys():
                        self.assertEqual(r[k], original[kernel][k], (kernel, k))
                packets = float(r["mean_active_packets"])
                self.assertLessEqual(packets, int(r["per_core_ruby_limit"]))
                self.assertTrue(0 < float(r["mean_active_distinct_lines"]) <= packets)
                self.assertTrue(0 <= float(r["active_full_pct"]) <= 100)
                self.assertAlmostEqual(
                    float(r["useful_GBs"]), 3 * 2**20 / int(r["cycles"]), places=5
                )


if __name__ == "__main__":
    unittest.main()
