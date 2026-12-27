#!/usr/bin/env python3
"""Exercise compiled gem5 timing paths and check that expected states were visited."""

import argparse
import configparser
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GEM5 = ROOT / ".build/gem5"
EXE = GEM5 / "build/NULL_MESI_Ex/gem5.debug"
OUT = ROOT / ".build/regression"


def check_topology(output, mode):
    config = configparser.ConfigParser(interpolation=None)
    config.read(output / "config.ini")
    home = config["system.ruby.home"]
    backend = config["system.ruby.backend"]
    types = {config[s].get("type") for s in config.sections()}
    if home.getboolean("use_cxl") != (mode in ("cxl", "mixed")):
        raise AssertionError(f"Wrong memory mode in {output}")
    if mode == "mixed":
        if (backend["fromLocal"], backend["toLocal"]) != (
            home["toLocal"],
            home["fromLocal"],
        ) or len(
            {home[k] for k in ("toLocal", "fromLocal", "toBackend", "fromBackend")}
        ) != 4:
            raise AssertionError("Mixed mode needs separate local and CXL queues")
        if home.getint("local_latency") != 1 or any(
            config[home[key]].getint("max_dequeue_rate") != 0
            for key in ("toLocal", "fromLocal")
        ):
            raise AssertionError("Mixed DRAM path is rate limited")
    elif any(c.getint("cxl_base", 0) for c in (home, backend)):
        raise AssertionError("Unexpected address split in single-region mode")
    if mode == "local":
        if types.intersection(
            {"SnoopFilter_Controller", "DMA_Controller", "DMASequencer"}
        ):
            raise AssertionError("Local mode instantiated a CXL device controller")
        if (backend["fromClient"], backend["toClient"]) != (
            home["toBackend"],
            home["fromBackend"],
        ):
            raise AssertionError("Local home must be wired directly to the directory")
        if home.getint("backend_latency") != 1 or any(
            config[home[key]].getint("max_dequeue_rate") != 0
            for key in ("toBackend", "fromBackend")
        ):
            raise AssertionError("CXL link timing leaked into the local path")
    else:
        sf = config["system.ruby.sf"]
        if (sf["fromHost"], sf["toHost"], sf["toBackend"], sf["fromBackend"]) != (
            home["toBackend"],
            home["fromBackend"],
            backend["fromClient"],
            backend["toClient"],
        ):
            raise AssertionError("CXL accesses must pass through the snoop filter")
    return config


def controller_stats(output):
    stats = {}
    for line in (output / "stats.txt").read_text().splitlines():
        if line.startswith("system.ruby.") and "_Controller." in line:
            key, count, *_ = line.split()
            if count.isdigit():
                stats[key.removeprefix("system.ruby.").replace("_Controller", "")] = (
                    int(count)
                )
    return stats


def simulate(name, *args, mode="cxl", trace=False, ruby=False):
    output = OUT / name
    output.mkdir(exist_ok=True, parents=True)
    cmd = [EXE, "-d", output]
    if trace:
        cmd += ["--debug-flags=ProtocolTrace", "--debug-file=protocol.trace"]
    script = "ruby_random_test.py" if ruby else "mesi_ex.py"
    cmd += [GEM5 / "configs/example" / script, "--memory-mode", mode, *args]
    log = output / "run.log"
    with log.open("w") as stream:
        result = subprocess.run(
            cmd,
            stdout=stream,
            stderr=subprocess.STDOUT,
            cwd=GEM5,
            check=False,
            timeout=180,
        )
    text = log.read_text()
    success = "Ruby Tester completed" if ruby else "MESI_Ex test completed"
    if result.returncode or success not in text:
        raise RuntimeError(f"{name} failed, see {log}\n{text[-2000:]}")
    passed = re.search(r"MESI_Ex PASS: (\d+) operations", text)
    if not ruby and not passed:
        raise RuntimeError("Missing value-check completion")
    check_topology(output, mode)
    stats = controller_stats(output)
    if mode == "local":
        require(
            stats, "Directory.Ready.MemoryRequest", "Directory.Ready.MemoryResponse"
        )
        if any(
            stats.get(key, 0)
            for key in (
                "Directory.DeviceAccess",
                "L2Cache.BI",
                "L2Cache.Acquire.Cmp",
                "L2Cache.Promote.Cmp",
            )
        ):
            raise AssertionError(f"Unexpected CXL activity in {name}")
    print(name, passed.group(1) + " operations" if passed else success, flush=True)
    return output, stats


def require(stats, *keys):
    missing = [k for k in keys if stats.get(k, 0) < 1]
    if missing:
        raise AssertionError(f"Missing protocol coverage {missing}")


def cold_cycles(folder):
    trace = (folder / "protocol.trace").read_text()
    return int(re.search(r"Seq\s+Done.*?\s(\d+) cycles", trace).group(1))


def hierarchy(mode):
    # Changing link parameters must have no effect on local memory.
    extra = ("--cxl-latency=173", "--cxl-rate=9") if mode == "local" else ()
    output, stats = simulate(
        f"{mode}-hierarchy",
        "-n",
        "1",
        "--access-trace",
        ROOT / "tests/hierarchy.trace",
        *extra,
        mode=mode,
        trace=True,
    )
    return check_hierarchy(output, stats, local_fetches=12 if mode == "local" else None)


def large_local_hierarchy():
    # 4 KiB is one L0 set stride. 128 KiB aliases all three set indices.
    # Eight conflicting lines displace the target from each private level.
    # A further 28 lines exceed the combined L1 and LLC associativity.
    target = 0x1000
    addresses = [target, target]
    addresses.extend(target + i * 4096 for i in range(1, 9))
    addresses.append(target)
    addresses.extend(target + i * 131072 for i in range(1, 9))
    addresses.append(target)
    addresses.extend(target + i * 131072 for i in range(9, 37))
    addresses.append(target)
    path = OUT / "local-large.trace"
    with path.open("w") as stream:
        for i, address in enumerate(addresses):
            kind = "W" if i == 0 else "R"
            data = "d4c3b2a1cafebabe" if address == target else "00"
            print(i, "h0", kind, hex(address), data, file=stream)
    output, stats = simulate(
        "local-large",
        "-n",
        "1",
        "--access-trace",
        path,
        "--mem-type=DDR3_1600_8x8",
        "--mem-size=8MiB",
        "--l0i_size=32KiB",
        "--l0i_assoc=8",
        "--l0d_size=32KiB",
        "--l0d_assoc=8",
        "--l1d_size=256KiB",
        "--l1d_assoc=8",
        "--l2_size=2MiB",
        "--l2_assoc=16",
        mode="local",
        trace=True,
    )
    check_hierarchy(output, stats, local_fetches=len(set(addresses)) + 1)


def check_hierarchy(output, stats, local_fetches):
    require(
        stats,
        "L0Cache.M.Load",
        "L1Cache.MM.Load",
        "L2Cache.O.PutLast",
        "L2Cache.V.GetS",
        "L2Cache.V.Evict",
        "L2Cache.Retire.Cmp",
    )
    # A hit in V must move the line back up without another memory access.
    # The same bytes must then survive dirty eviction and a cold refill.
    lines = (output / "protocol.trace").read_text().splitlines()
    target = [line.split() for line in lines if "[0x1000, line 0x1000]" in line]
    events = [(t[2], t[3], t[4]) for t in target if t[2] in ("Directory", "L2Cache")]
    requests = [i for i, t in enumerate(events) if t[1] == "MemoryRequest"]
    hit = events.index(("L2Cache", "GetS", "V>Grant"))
    evict = events.index(("L2Cache", "Evict", "V>Retire"))
    refill = events.index(("L2Cache", "GetS", "I>Fill"))
    if (
        len(requests) != 3
        or not requests[0] < hit < evict < requests[1] < refill < requests[2]
    ):
        raise AssertionError(f"Unexpected memory traffic for 0x1000: {events}")
    cycles = [int(t[-2]) for t in target if t[2:4] == ["Seq", "Done"]]
    if (
        len(cycles) != 5
        or cycles[1:4] != [1, 5, 25]
        or min(cycles[0], cycles[4]) <= cycles[3]
    ):
        raise AssertionError(f"Unexpected cache access latencies: {cycles}")
    if local_fetches is not None:
        require(stats, "L2Cache.V.CleanEvict")
        if (
            stats["L2Cache.Cmp"] != 1
            or stats["L2Cache.Data"] != local_fetches
            or stats["Directory.Ready.MemoryRequest"] != local_fetches + 1
        ):
            raise AssertionError(
                f"Expected {local_fetches} fetches and exactly one dirty writeback"
            )
    print(f"{output.name} cold / L0 / L1 / L2 / refill cycles = {cycles}", flush=True)
    return cycles


def local_tests():
    # The default path must not create a DMA port for a trace containing dev.
    rejected = subprocess.run(
        [
            EXE,
            "-d",
            OUT / "local-invalid",
            GEM5 / "configs/example/mesi_ex.py",
            "--access-trace",
            ROOT / "tests/partial.trace",
        ],
        cwd=GEM5,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if (
        rejected.returncode == 0
        or "dev accesses require --memory-mode cxl" not in rejected.stderr
    ):
        raise AssertionError(
            f"Expected local mode to reject device traffic: {rejected.stderr}"
        )
    cycles = hierarchy("local")
    large_local_hierarchy()
    _, stats = simulate("local-sharing", mode="local", trace=True)
    require(
        stats,
        "L2Cache.O.GetS",
        "L2Cache.O.GetX",
        "L2Cache.S.GetX",
        "L2Cache.Upgrade.LocalLastUpgrade",
        "L2Cache.CleanOwner",
        "L2Cache.OwnerData",
    )
    _, stats = simulate(
        "local-random",
        "-n",
        "8",
        "--rounds=2000",
        "--seed=937",
        "--randomize",
        mode="local",
    )
    require(
        stats,
        "L2Cache.VS.LocalHit",
        "L2Cache.VS.CleanEvict",
        "L2Cache.S.PutShared",
        "L2Cache.S.PutLast",
        "L2Cache.S.LocalGetXAlone",
        "L2Cache.Upgrade.Ack",
    )
    simulate(
        "local-dram",
        "-n",
        "8",
        "--rounds=1000",
        "--seed=66",
        "--mem-type=DDR3_1600_8x8",
        "--randomize",
        mode="local",
    )
    return cycles


def cxl_tests():
    cycles = hierarchy("cxl")
    baseline, stats = simulate("directed", "--cxl-latency=20", trace=True)
    require(
        stats,
        "L2Cache.O.GetS",
        "L2Cache.O.GetX",
        "L2Cache.S.GetX",
        "L2Cache.V.GetS",
        "L2Cache.V.Evict",
        "L2Cache.V.BI",
        "L2Cache.RecallS.Ack",
        "L2Cache.RecallS.LastAck",
        "SnoopFilter.A.MemWr",
        "SnoopFilter.A.MemClnEvct",
        "SnoopFilter.S.MemInv",
        "SnoopFilter.S.DeviceRead",
        "SnoopFilter.S.DeviceWrite",
        "SnoopFilter.A.DeviceRead",
        "SnoopFilter.A.DeviceWrite",
        "SnoopFilter.BI_S.BIRspI",
        "SnoopFilter.BI_A.BIRspData",
        "SnoopFilter.BI_WB.MemoryAck",
    )
    short, _ = simulate("short-link", "--cxl-latency=5", trace=True)
    slow, fast = cold_cycles(baseline), cold_cycles(short)
    if slow - fast != 2 * (20 - 5):
        raise AssertionError(f"Cold miss changed from {fast} to {slow} cycles")
    print(f"Cold miss at 5 and 20 cycles one-way: {fast} and {slow} cycles", flush=True)
    simulate("partial", "--access-trace", ROOT / "tests/partial.trace", trace=True)
    _, raced = simulate("crossed", "-n", "4", "--rounds=100", "--seed=42", trace=True)
    require(
        raced,
        "SnoopFilter.Retry",
        "SnoopFilter.YieldToHost",
        "SnoopFilter.BI_Ready.DeviceRead",
        "SnoopFilter.BI_Ready.DeviceWrite",
        "L2Cache.GrantBI.Installed",
        "L2Cache.GrantSBI.Installed",
        "L2Cache.Promote.Cmp",
        "L2Cache.S.PutShared",
        "L2Cache.S.PutLast",
    )
    _, hot = simulate(
        "cxl-bi-hot",
        "-n",
        "8",
        "--access-trace",
        ROOT / "tests/cxl/bi_contention.trace",
        "--cxl-latency=1",
        trace=True,
    )
    require(hot, "L2Cache.GrantBI.Installed")
    if (
        hot.get("SnoopFilter.Retry", 0)
        or hot.get("SnoopFilter.BI_Ready.DeviceWrite") != 1
        or hot.get("SnoopFilter.BI_Ready.DeviceRead") != 1
        or hot.get("SnoopFilter.BI_WB.MemoryAck") != 2
    ):
        raise AssertionError("Expected one committed recall per hot-line access")
    for workload, latency in (("bi_forward", 20), ("bi_forward_races", 1)):
        _, shared = simulate(
            f"cxl-{workload}",
            "-n",
            "8",
            "--shared-c2c",
            f"--cxl-latency={latency}",
            "--access-trace",
            ROOT / f"tests/cxl/{workload}.trace",
            trace=True,
        )
        require(shared, "L2Cache.SharedFwd.BI", "SnoopFilter.BI_S.BIRspI")
        installed = shared.get("L2Cache.SharedFwdBI.Installed", 0)
        if (
            installed != shared["L2Cache.SharedFwd.BI"]
            or shared.get("SnoopFilter.MemRdShared", 0)
            or shared.get("L2Cache.S.GetS", 0)
        ):
            raise AssertionError(f"Lost BI or redundant memory read in {workload}")
        if workload == "bi_forward":
            if (
                installed != 1
                or shared.get("L2Cache.RecallS.Ack") != 2
                or shared.get("L2Cache.RecallS.LastAck") != 1
            ):
                raise AssertionError("BI must invalidate all three sharers")
        else:
            require(
                shared, "L1Cache.SM.ReadShared::total", "L1Cache.M_I.ReadShared::total"
            )
    simulate(
        "random",
        "-n",
        "8",
        "--rounds=1000",
        "--seed=937",
        "--randomize",
        "--cxl-latency=1",
    )
    simulate(
        "dram",
        "-n",
        "4",
        "--rounds=200",
        "--seed=66",
        "--mem-type=DDR3_1600_8x8",
        "--randomize",
    )
    return cycles


def ruby_test(mode):
    simulate(
        f"{mode}-ruby",
        "-n",
        "8",
        "--maxloads=10000",
        "--mem-size=4MiB",
        "--mem-type=SimpleMemory",
        "--ruby-clock=1GHz",
        "--abs-max-tick=8000000",
        mode=mode,
        ruby=True,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--memory-mode", choices=("local", "cxl", "both"), default="both"
    )
    args = parser.parse_args()
    if not EXE.exists():
        raise SystemExit("Run ./tools/build first")
    if args.memory_mode in ("local", "both"):
        local = local_tests()
        ruby_test("local")
    if args.memory_mode in ("cxl", "both"):
        cxl = cxl_tests()
        ruby_test("cxl")
    if args.memory_mode == "both" and (
        cxl[0] - local[0] != 40 or cxl[1:4] != local[1:4]
    ):
        raise AssertionError(f"Unexpected mode dependency: local {local}, CXL {cxl}")
    print(f"MESI_Ex regressions passed ({args.memory_mode}).")


if __name__ == "__main__":
    main()
