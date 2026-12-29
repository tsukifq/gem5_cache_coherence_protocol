"""Run and audit one RV64 workload with a CXL.mem device profile."""

import argparse
import subprocess
from pathlib import Path

import profile_suite as t
from profile_suite import load_profile, s


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    t.configure()
    p = argparse.ArgumentParser(prog="tools/cxl-device run", description=__doc__)
    p.add_argument("--device-profile", required=True, type=Path)
    p.add_argument("--benchmark", choices=s.CASES, default="blackscholes")
    p.add_argument(
        "--placement", choices=("dram", "dram1", "split", "cxl"), default="cxl"
    )
    p.add_argument(
        "--activity", choices=("clean", "stream", "disjoint"), default="stream"
    )
    p.add_argument("--policy", choices=s.POLICIES, default="owned")
    p.add_argument("--xor", action="store_true")
    p.add_argument("--bi-read-forward", action="store_true")
    p.add_argument("--large", action="store_true")
    p.add_argument("--compact", action="store_true")
    p.add_argument(
        "--analyze-only",
        action="store_true",
        help="Recheck the existing logs, traces and guest hashes without launching gem5",
    )
    a = p.parse_args()
    if a.device_profile.stem in (".", "..", ""):
        p.error("Use a named device profile")
    if (
        a.activity == "stream"
        and a.placement not in ("cxl", "split")
        or a.activity == "disjoint"
        and a.placement != "cxl"
        or a.bi_read_forward
        and a.activity != "stream"
    ):
        p.error(
            "Use clean for DRAM, stream for shared CXL, disjoint for all-CXL controls. Forwarding needs stream."
        )
    try:
        profile = load_profile(a.device_profile)
    except (ValueError, OSError) as error:
        p.error(str(error))
    size, rounds = s.LARGE[a.benchmark] if a.large else (0, 0)
    job = s.Run(
        a.benchmark,
        a.placement,
        a.activity,
        policy=a.policy,
        xor=a.xor,
        forward=a.bi_read_forward,
        n=size,
        passes=rounds,
        compact=a.compact,
        group="single/" + a.device_profile.stem,
        profile=profile,
    )
    if not a.analyze_only:
        subprocess.run(
            [s.ROOT / "tools/build-workload", "server-" + a.benchmark], check=True
        )
        s.run(job)
    r = t.verify(job)
    report = job.folder / "result.csv"
    t.write(report, [r])
    print(
        f"PASS {job.name} cycles={r['cycles']} IPC/core={r['ipc_per_core']} "
        f"DMA={r['dma_count']} BI={r['bi_count']} admission_retries={r['q_reject']} "
        f"peak={r['q_peak']} checksum={r['checksum']}"
    )
    print("Full metrics:", report)


if __name__ == "__main__":
    main()
