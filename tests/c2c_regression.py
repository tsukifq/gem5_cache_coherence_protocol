"""End-to-end checks for direct S + GetS delivery and racing upgrades."""

import subprocess
from collections import Counter

from benchmarks import BIN, ENTRY, counters
from regression import GEM5, ROOT, check_topology

OUT = ROOT / ".build/comparison/MESI_Ex_C2C"


def check_forwarding(out):
    # For a given address the home serializes requests from ForwardShared
    # through Installed. Allow unrelated lines and stalled requests to interleave.
    pending = {}
    donors = Counter()
    with (out / "cpu.trace").open() as trace:
        for line in trace:
            fields = line.split()
            if len(fields) < 8:
                continue
            _, cpu, machine, event, transition = fields[:5]
            addr = fields[7].rstrip("]")
            if (machine, event) == ("L2Cache", "ForwardShared"):
                if addr in pending or transition != "S>SharedFwd":
                    raise AssertionError(line)
                pending[addr] = []
            elif (machine, event) == ("L1Cache", "ReadShared"):
                before, after = transition.split(">")
                if pending.get(addr) != [] or before != after:
                    raise AssertionError(line)
                pending[addr].append(cpu)
                donors[before] += 1
            elif addr in pending and (machine, event) == ("L1Cache", "DataS_fromL1"):
                if (
                    len(pending[addr]) != 1
                    or cpu in pending[addr]
                    or transition != "IS>S"
                ):
                    raise AssertionError(line)
                pending[addr].append(cpu)
            elif addr in pending and machine == "Directory":
                raise AssertionError(f"Memory activity during shared forward: {line}")
            elif (machine, event, transition) == (
                "L2Cache",
                "Installed",
                "SharedFwd>S",
            ) and len(pending.pop(addr, [])) != 2:
                raise AssertionError(f"Missing donor or recipient: {line}")
    stats = counters((out / "stats.txt").read_text())
    count = sum(donors.values())
    if (
        pending
        or not count
        or count != stats["system.ruby.L2Cache_Controller.S.ForwardShared"]
        or count != stats["system.ruby.L1Cache_Controller.ReadShared::total"]
        or count != stats["system.ruby.L2Cache_Controller.SharedFwd.Installed"]
        or stats.get("system.ruby.L2Cache_Controller.S.GetS", 0)
    ):
        raise AssertionError(f"Unmatched or bypassed C2C delivery in {out}")
    print(f"{out.name}: {count} verified forwards, donor states {dict(donors)}")
    return donors


def directed(analyze_only=False):
    if not analyze_only:
        subprocess.run([ROOT / "tools/build-workload", "c2c"], check=True)
    # A full-line O3 handoff test plus the existing checked byte tester
    # with small caches and randomized Ruby queue latencies.
    cases = {
        "directed-4": [
            ENTRY,
            "--binary",
            ROOT / ".build/c2c-rv64",
            "-n",
            "4",
            "--rounds",
            "64",
            "--cpu-type",
            "RiscvO3CPU",
            "--mem-type",
            "DDR3_1600_8x8",
        ],
        "race-8": [
            GEM5 / "configs/example/mesi_ex.py",
            "--memory-mode",
            "local",
            "-n",
            "8",
            "--rounds",
            "1000",
            "--seed",
            "42",
            "--randomize",
        ],
    }
    donors = Counter()
    for name, args in cases.items():
        out = OUT / name
        log = out / "run.log"
        o3 = name == "directed-4"
        if not analyze_only:
            out.mkdir(exist_ok=True, parents=True)
            flags = "SyscallBase,ProtocolTrace" if o3 else "ProtocolTrace"
            with log.open("w") as f:
                subprocess.run(
                    [
                        BIN,
                        "-d",
                        out,
                        f"--debug-flags={flags}",
                        "--debug-file=cpu.trace",
                        *args,
                        "--shared-c2c",
                    ],
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    timeout=600,
                    check=True,
                )
        text = log.read_text()
        cfg = check_topology(out, "local")
        if not cfg["system.ruby.home"].getboolean("shared_c2c"):
            raise AssertionError(f"Missing C2C in {out}")
        if o3:
            if (
                "C2C PASS threads=4 rounds=64 generations=128 line_checks=384 errors=0"
                not in text
                or "exiting with last active thread context (code 0)" not in text
                or "MESI_Ex local, 4 RiscvO3CPU cores, DDR3_1600_8x8" not in text
                or (out / "cpu.trace").read_text().count("Calling clone(") != 3
            ):
                raise AssertionError(f"Full-line check failed: {log}")
        elif (
            "MESI_Ex PASS: 8169 operations with checked reads" not in text
            or "MESI_Ex test completed" not in text
        ):
            raise AssertionError(f"Randomized access check failed: {log}")
        donors.update(check_forwarding(out))
    if not donors["SM"] or not donors["M_I"]:
        raise AssertionError(f"Missing pending upgrade or eviction coverage: {donors}")


if __name__ == "__main__":
    directed()
