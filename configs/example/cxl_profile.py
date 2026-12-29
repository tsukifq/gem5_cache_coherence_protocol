"""One strict CXL.mem device description for the O3 and media test benches."""

import json
import math
from dataclasses import asdict, dataclass, fields
from decimal import ROUND_CEILING, Decimal
from pathlib import Path


def _unique(items):
    out = {}
    for name, value in items:
        if name in out:
            raise ValueError(f"Duplicate device key {name!r}")
        out[name] = value
    return out


def _service(rate):
    # Decimal GB/s, one 64-byte media transfer. Round towards a slower
    # rate if the requested period is not representable in picoseconds.
    return int(
        (Decimal(64000) / Decimal(str(rate))).to_integral_value(rounding=ROUND_CEILING)
    )


@dataclass(frozen=True)
class Profile:
    schema_version: int = 1
    capacity_mib: int = 64
    window_offset_mib: int = 0
    link_latency_ns: int = 73
    link_service_ns: int = 4
    read_delay_ns: int = 0
    write_delay_ns: int = 0
    read_bandwidth_gbs: float = 12
    write_bandwidth_gbs: float = 8
    max_outstanding: int = 64
    read_queue_depth: int = 16
    write_queue_depth: int = 16
    ingress_depth: int = 8
    policy: str = "batch"
    batch_size: int = 8
    turnaround_ns: int = 2
    dma_depth: int = 8
    dma_credits: int = 64
    issue_gap_ns: int = 64
    dma_timeout_ns: int = 10000

    def __post_init__(self):
        bounds = {
            "schema_version": (1, 1),
            # Home and SF use full maps. DirectoryMemory initializes
            # entries with a signed int in v23.1.
            "capacity_mib": (4, 65536),
            "window_offset_mib": (0, 65532),
            "link_latency_ns": (1, 10000),
            "link_service_ns": (1, 10000),
            "read_delay_ns": (0, 10000),
            "write_delay_ns": (0, 10000),
            "max_outstanding": (1, 65536),
            "read_queue_depth": (1, 65536),
            "write_queue_depth": (1, 65536),
            "ingress_depth": (1, 65536),
            "batch_size": (1, 65536),
            "turnaround_ns": (0, 10000),
            "dma_depth": (1, 16),
            "dma_credits": (1, 64),
            "issue_gap_ns": (1, 1000000),
            "dma_timeout_ns": (1, 1000000),
        }
        for k, (lo, hi) in bounds.items():
            value = getattr(self, k)
            if type(value) is not int or not lo <= value <= hi:
                raise ValueError(f"{k} must be an integer in [{lo}, {hi}]")
        for k in ("read_bandwidth_gbs", "write_bandwidth_gbs"):
            v = getattr(self, k)
            if (
                type(v) not in (int, float)
                or not 0.01 <= v <= 64
                or not math.isfinite(v)
            ):
                raise ValueError(f"{k} must be in [0.01, 64] decimal GB/s")
        if self.policy not in ("fcfs", "batch"):
            raise ValueError("policy must be fcfs or batch")
        if self.window_offset_mib + 4 > self.capacity_mib:
            raise ValueError("The mapped 4 MiB arena extends beyond device capacity")

    @property
    def read_service_ticks(self):
        return _service(self.read_bandwidth_gbs)

    @property
    def write_service_ticks(self):
        return _service(self.write_bandwidth_gbs)

    @property
    def capacity_bytes(self):
        return self.capacity_mib << 20

    @property
    def cxl_offset(self):
        return self.window_offset_mib << 20

    @property
    def settle_ticks(self):
        return max(10000, self.dma_timeout_ns) * 1000

    def save(self, path):
        Path(path).write_text(json.dumps(asdict(self), indent=2, sort_keys=True) + "\n")


def load_profile(path):
    raw = json.loads(Path(path).read_text(), object_pairs_hook=_unique)
    if not isinstance(raw, dict) or "schema_version" not in raw:
        raise ValueError("A device profile must be an object with schema_version")
    unknown = set(raw) - {f.name for f in fields(Profile)}
    if unknown:
        raise ValueError(f"Unknown device options: {sorted(unknown)}")
    return Profile(**raw)


def make_controller(profile):
    from m5.objects import CXLController

    return CXLController(
        read_queue_depth=profile.read_queue_depth,
        write_queue_depth=profile.write_queue_depth,
        max_outstanding=profile.max_outstanding,
        policy=profile.policy,
        batch_size=profile.batch_size,
        read_service=f"{profile.read_service_ticks}ps",
        write_service=f"{profile.write_service_ticks}ps",
        turnaround=f"{profile.turnaround_ns}ns",
        read_delay=profile.read_delay_ns,
        write_delay=profile.write_delay_ns,
    )
