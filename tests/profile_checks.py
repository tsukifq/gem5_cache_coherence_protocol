"""Negative tests for the device schema and cross-run consistency checks."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import profile_queue
import server_device
from benchmarks import ROOT

sys.path.insert(0, str(ROOT / "configs/example"))
from cxl_profile import Profile, load_profile


def self_test():
    if not __debug__:
        raise RuntimeError("Validation requires Python assertions")
    invalid = [
        "[]",
        "{}",
        '{"schema_version":1,"schema_version":1}',
        '{"schema_version":1,"policy":"batch","policy":"fcfs"}',
        '{"schema_version":1,"read_bandwidth_gbs":NaN}',
    ]
    invalid.extend(
        json.dumps({"schema_version": 1, **overrides})
        for overrides in (
            {"schema_version": True},
            {"schema_version": 2},
            {"read_bandwidth_gbps": 10},
            {"capacity_mib": 3},
            {"capacity_mib": 65537},
            {"capacity_mib": 4, "window_offset_mib": 1},
            {"window_offset_mib": -1},
            {"link_latency_ns": 0},
            {"link_service_ns": 0},
            {"read_delay_ns": 0.5},
            {"write_delay_ns": -1},
            {"read_bandwidth_gbs": 0},
            {"write_bandwidth_gbs": True},
            {"write_bandwidth_gbs": 65},
            {"max_outstanding": 0},
            {"read_queue_depth": 0},
            {"write_queue_depth": -1},
            {"ingress_depth": 0},
            {"policy": "frfcfs"},
            {"batch_size": 0},
            {"turnaround_ns": -2},
            {"dma_depth": 17},
            {"dma_credits": 0},
            {"issue_gap_ns": 0},
            {"dma_timeout_ns": -1},
            {"media": "ddr4"},
            {"curve_limit_mbps": 32470},
            {"media": "dual_ddr4_3200", "curve_linear_ps": 1},
            {"media": "dual_ddr4_3200", "curve_limit_mbps": 64001},
            {"media": "dual_ddr4_3200", "curve_knee_ps": -1},
            {"media": "dual_ddr4_3200", "curve_write_ps": 1.5},
            {"host_frontend_ns": 0},
            {"socket_latency_ns": False},
        )
    )
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "device.json"
        for contents in invalid:
            path.write_text(contents)
            try:
                load_profile(path)
            except ValueError:
                continue
            raise AssertionError(f"Unexpectedly accepted {contents}")
        path.write_text('{"schema_version":1}')
        assert load_profile(path) == Profile()
        assert not Profile().dual and not Profile().curve_limit_mbps
        Profile(
            media="dual_ddr4_3200", curve_limit_mbps=32470, curve_linear_ps=2676
        ).save(path)
        assert load_profile(path).dual and load_profile(path).curve_linear_ps == 2676
        p = Profile(
            capacity_mib=5,
            window_offset_mib=1,
            read_bandwidth_gbs=12.5,
            write_bandwidth_gbs=12,
            dma_credits=1,
            dma_depth=16,
        )
        p.save(path)
        assert p == load_profile(path) and p.capacity_bytes - p.cxl_offset == 4 << 20
        assert p.read_service_ticks == 5120 and p.write_service_ticks == 5334
    print("Device schema rejected", len(invalid), "malformed profiles")
    profile_queue._self_test()
    server_device._self_test()


def crosscheck(rows, media, directed, sweep):
    # Match the read/write order across devices, not just the mixture.
    by_mix = {}
    for r in media:
        key = (r["requests"], r["read_pct"])
        assert by_mix.setdefault(key, r["sequence_sha256"]) == r["sequence_sha256"]
    assert len(by_mix) == 3 and len({r["elf_sha256"] for r in directed}) == 1
    if not sweep:
        return
    probes = {(r["group"], r["probe"]): r for r in rows if r.get("probe")}
    for label in ("sweep/boundary", "sweep/tail"):
        assert probes[label, "lines"]["port_cold_lines"] == 65536
    for mode in ("store", "mixed"):
        slots = probes["sweep/slots", mode]
        assert slots["q_peak"] == 4 and slots["q_reject"] > 0
        queues = probes["sweep/queues", mode]
        assert queues["q_read_peak"] == queues["q_write_peak"] == 1
        assert all(
            probes["sweep/" + k, mode]["q_switches"] > 0 for k in ("fcfs", "turn")
        )
    apps = [r for r in rows if r["group"] == "sweep/policies"]
    assert len(apps) == 5 and sum(r["xor"] for r in apps) == 1
    assert all((r["policy"] != "owned") == bool(r["home_Adopted_total"]) for r in apps)
    [one] = [r for r in rows if r["group"] == "sweep/one"]
    [throttle] = [r for r in rows if r["group"] == "sweep/throttle"]
    assert one["q_peak"] == 1 and one["q_reject"] > 0
    assert throttle["dma_blocked"] > 0 and throttle["q_reject"] > 0


if __name__ == "__main__":
    self_test()
