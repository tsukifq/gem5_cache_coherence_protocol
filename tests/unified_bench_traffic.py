"""Reconcile link transfers and memory requests independently of Ruby statistics."""

import gzip
from collections import Counter

from benchmarks import counters
from numa_compare import event, invalidations
from numa_lru_cxl import BASE, SIZE
from unified_bench_check import _pages

# SLICC counts every attempted transition, including a request parked
# behind another transaction. Only these source states consume the request.
SF_ADMIT = {
    "MemRd": ("I", "S"),
    "MemRdShared": ("S",),
    "MemWr": ("A",),
    "MemWrShared": ("A",),
    "MemClnShared": ("A",),
    "MemClnEvct": ("A", "S"),
    "MemInv": ("S",),
}


def _accepted(sf, op):
    return sum(sf(f"{state}.{op}") for state in SF_ADMIT[op])


def _settled(final, dma):
    """Check transaction balance after draining, never across an ROI cut."""

    def l2(key):
        return event(final, "L2Cache_Controller." + key)

    def sf(key):
        return event(final, "SnoopFilter_Controller." + key)

    def directory(key):
        return event(final, "Directory_Controller." + key)

    reads = final["system.mem_ctrls2.readReqs"]
    writes = final["system.mem_ctrls2.writeReqs"]
    requests = sum(
        final[f"system.mem_ctrls{i}.{op}Reqs"]
        for i in range(3)
        for op in ("read", "write")
    )
    assert requests == directory("MemoryRequest") + directory("LocalRequest")
    assert requests == directory("MemoryResponse") + directory("LocalResponse")
    assert directory("DeviceAccess") == dma["dma_count"]
    device_reads = sf("DevRdI.MemoryData") + sf("DevRdS.MemoryData")
    device_writes = sf("DevWr.MemoryAck")
    assert device_reads == dma["dma_backend_reads"]
    assert device_reads + sf("ForwardData") + device_writes == dma["dma_count"]
    assert (
        reads
        == sf("MemoryData")
        == (_accepted(sf, "MemRd") + _accepted(sf, "MemRdShared") + device_reads)
    )
    assert (
        writes
        == sf("MemoryAck")
        == (
            _accepted(sf, "MemWr")
            + _accepted(sf, "MemWrShared")
            + sf("BIRspData")
            + device_writes
        )
    )

    # An owner recall returns the line exactly once, after any parked
    # data has been released by the last outstanding reader.
    assert l2("BI") == sf("BIRspData") + sf("BIRspI") + sf("Retry")
    assert l2("O.BI") + l2("Grant.BI") == l2("RecallO.OwnerData")
    assert l2("Owned.BI") == l2("RecallOwned.OwnerData")
    assert l2("RecallOwned.ParkData") == l2("RecallPark.TailAck")
    assert l2("S.BI") + l2("GrantS.BI") + l2("SharedFwd.BI") == l2("RecallS.LastAck")
    assert sf("BIRspData") == l2("V.BI") + l2("RecallO.OwnerData") + l2(
        "RecallOwned.OwnerData"
    )
    assert sf("BIRspI") == l2("I.BI") + l2("VS.BI") + l2("RecallS.LastAck")
    assert sf("BIRspData") == sf("BI_WB.MemoryAck") + sf("BI_ReadWB.MemoryAck")
    assert sf("ForwardData") == sf("BI_ReadWB.MemoryAck")

    assert l2("Owned.Decide") == l2("Deciding.Migrate") + l2("Deciding.OwnerPut")
    assert l2("Fallback.OwnerPut") == l2("Migrating.FallCold") + l2(
        "Migrating.FallGone"
    )
    assert l2("OwnerWB.Cmp") == sum(
        l2(k + ".OwnerPut") for k in ("Owned", "Deciding", "Fallback")
    )
    assert l2("Migrate") == sum(
        l2("Migrating." + k) for k in ("Adopted", "KeepOwner", "FallCold", "FallGone")
    )
    assert l2("Migrate") + l2("RetryCold") + l2("RetryAdopt") == sum(
        event(final, "L1Cache_Controller." + k)
        for k in ("Adopt", "ColdAdopt", "RejectAdopt")
    )
    assert l2("Owned.ForwardShared") == l2("OwnedFwd.Installed")
    assert l2("S.ForwardShared") == l2("SharedFwd.Installed") + l2(
        "SharedFwdBI.Installed"
    )
    assert l2("ForwardShared") == event(final, "L1Cache_Controller.ReadShared")
    assert not l2("S.GetS")
    assert l2("Owned.GetX") == l2("OwnedX.LastOwnedAck")
    assert l2("Owned.OwnedHasCopy") == l2("OwnedUpgrade.LocalLastUpgrade")
    assert l2("S.GetX") == l2("Upgrade.LastAck") + l2("Upgrade.LocalLastUpgrade") + l2(
        "Upgrade.LastUpgrade"
    )
    # Each invalidated L1 contributes one response. In RecallPark the
    # owner's original packet replays, so count OwnerData but not ParkData.
    assert invalidations(final) == sum(
        l2(k)
        for k in (
            "S.GetX",
            "Upgrade.Ack",
            "Owned.GetX",
            "OwnedX.Ack",
            "Owned.OwnedHasCopy",
            "OwnedUpgrade.Ack",
            "RecallO.OwnerData",
            "RecallS.Ack",
            "RecallS.LastAck",
            "RecallOwned.OwnerData",
            "RecallOwned.Ack",
            "RecallPark.Ack",
            "RecallPark.TailAck",
        )
    )


def _checked_counters(stats, final, dma):
    _settled(final, dma)

    def sf(key):
        return event(stats, "SnoopFilter_Controller." + key)

    def l2(key):
        return event(stats, "L2Cache_Controller." + key)

    result = {
        "home_" + key: l2(key)
        for key in (
            "DirtyOwner",
            "CleanRelease",
            "OwnerPut",
            "Decide",
            "Migrate",
            "Adopted",
            "KeepOwner",
            "RetryAdopt",
            "RetryCold",
            "FallCold",
            "FallGone",
            "ForwardShared",
            "HoldBI",
        )
    }
    for key, states in (("PutLast", ("O", "S", "Owned")), ("Evict", ("V", "VS"))):
        admitted = sum(l2(state + "." + key) for state in states)
        result["home_" + key] = admitted
        result["home_" + key + "_stalls"] = l2(key) - admitted
    result["sf_host_stalls"] = 0
    for key in SF_ADMIT:
        admitted = _accepted(sf, key)
        assert admitted <= sf(key)
        result["sf_" + key] = admitted
        result["sf_host_stalls"] += sf(key) - admitted

    # The benchmark device runs entirely inside the ROI. A BI launch
    # parks its initiator until the reply, including on a Retry. Exclude
    # these mandatory waits from the count of contention stalls.
    launches = (
        sf("A.ReadRecall")
        + sf("A.DeviceRead")
        + sf("A.DeviceWrite")
        + sf("S.DeviceWrite")
    )
    assert launches == l2("BI") == sf("BIRspData") + sf("BIRspI") + sf("Retry")
    accepted = sum(
        sf(k)
        for k in (
            "I.DeviceRead",
            "S.DeviceRead",
            "BI_Ready.DeviceRead",
            "BI_ReadReady.DeviceRead",
            "I.DeviceWrite",
            "BI_Ready.DeviceWrite",
        )
    )
    assert accepted == dma["dma_count"]
    attempts = sum(
        sf(k)
        for k in (
            "DeviceRead",
            "DeviceWrite",
            "ReadRecall",
            "YieldToDevice",
            "YieldToHost",
        )
    )
    result["sf_device_stalls"] = attempts - accepted - launches
    assert min(result.values()) >= 0
    return result


def _trace(folder, working, start, end):
    total = Counter()
    roi = Counter()
    origin = {}
    dma_reads = {}
    with gzip.open(folder / "events.trace.gz", "rb") as trace:
        for row in trace:
            if row.startswith(b"LINK "):
                tick, src, vnet, size, peer = map(int, row.split()[1:])
                assert src in (0, 1) and vnet in (0, 1, 2) and size in (8, 72)
                assert peer in (0, 1) and (not peer or (vnet == 1 and size == 72))
                # Both snapshots follow Ruby events at the marker tick.
                for c in (total, roi) if start < tick <= end else (total,):
                    c["bytes", src] += size
                    c["messages", src] += 1
                    c["link_data"] += size == 72
                    c["c2c"] += peer
            elif b"NUMA_ORIGIN " in row:
                t, pa, core = row.split()[-3:]
                addr = int(pa, 16)
                assert addr not in origin and addr % 64 == 0 and 0 <= int(core) < 8
                origin[addr] = (int(t), int(core) // 4)
            elif b" SnoopFilter " in row and b"DeviceRead" in row:
                # The Home may already have queued a host read of this line.
                # While the SF holds DevRdI/S the next accepted backend read
                # belongs to DMA. Leave any concurrent host origin pending.
                f = row.split()
                if f[4] in (b"I>DevRdI", b"BI_Ready>DevRdI", b"S>DevRdS"):
                    addr = int(f[7][:-1], 16)
                    assert addr >= BASE and addr not in dma_reads
                    dma_reads[addr] = int(f[0])
            elif row.startswith(b"PORT "):
                _, tick, ctrl, pa, rd, sender = row.split()
                tick, ctrl, addr, read = int(tick), int(ctrl), int(pa, 16), int(rd)
                assert read in (0, 1) and 0 <= ctrl == int(sender) == addr // SIZE < 3
                assert addr % 64 == 0 or (ctrl == 2 and not read and addr % 64 == 4)
                active = start < tick <= end
                op = "reads" if read else "writes"
                total[op, ctrl] += 1
                if active:
                    roi[op, ctrl] += 1
                if read and addr in dma_reads:
                    issued = dma_reads.pop(addr)
                    assert start < issued < tick <= end
                    roi["device_reads"] += 1
                elif read:
                    issued, src = origin.pop(addr)
                    assert issued < tick
                    if not active:
                        continue
                    # CXL is attached to socket 1. Measure remoteness at
                    # port acceptance, even if the CPU issued before the ROI.
                    remote = src != min(1, ctrl)
                    roi["cpu_reads"] += 1
                    roi["remote_reads"] += remote
                    key = "remote_cxl_reads" if ctrl == 2 else "remote_dram_reads"
                    roi[key] += remote
                    if addr in working:
                        roi["data_reads"] += 1
                        roi["data_remote_reads"] += remote
                        roi["data_cxl_reads"] += ctrl == 2
                elif active and addr in working:
                    roi["data_writes"] += 1
    assert not origin and not dma_reads
    return total, roi


def traffic(folder, job, start, end, stats, dma):
    log = (folder / "run.log").read_text()
    pages, lo, hi = _pages(log, job.case, job.placement)
    working = {pages[va & ~4095] + va % 4096 for va in range(lo, hi, 64)}
    assert len(working) == (hi - lo) // 64
    total, roi = _trace(folder, working, start, end)
    assert roi["device_reads"] == dma["dma_backend_reads"]
    final = counters(
        (folder / "stats.txt").read_text().split("End Simulation Statistics")[-2]
    )

    def net(i):
        return f"system.ruby.network.int_links{20 * i}.dst_node.throttle00."

    def crossing(msg):
        return sum(stats.get(net(i) + "msg_count." + msg, 0) for i in (0, 1))

    for c, s in ((total, final), (roi, stats)):
        for i in (0, 1, 2):
            for op in ("read", "write"):
                expected = s[f"system.mem_ctrls{i}.{op}Reqs"]
                assert c[op + "s", i] == expected, (job, i, op, c, expected)
        for i in (0, 1):
            assert c["bytes", i] == s[net(i) + "total_msg_bytes"]
            assert c["messages", i] == s[net(i) + "total_msg_count"]
            payload = s[net(i) + "total_data_msg_bytes"]
            assert c["bytes", i] == 8 * c["messages", i] + payload
    # Requests carry PUTX, while recalled private owners can return
    # Writeback_Data on the response vnet. Keep the counts separate.
    assert roi["link_data"] == (
        crossing("Writeback_Data::0")
        + crossing("Writeback_Data::1")
        + crossing("Response_Data::1")
    )
    assert roi["c2c"] <= crossing("Response_Data::1")
    result = {
        k: roi[k]
        for k in (
            "remote_reads",
            "cpu_reads",
            "remote_dram_reads",
            "remote_cxl_reads",
            "data_reads",
            "data_remote_reads",
            "data_cxl_reads",
            "data_writes",
        )
    }
    result.update(
        link_bytes=roi["bytes", 0] + roi["bytes", 1],
        link_messages=roi["messages", 0] + roi["messages", 1],
        cross_c2c=roi["c2c"],
        cross_putx=crossing("Writeback_Data::0"),
        cross_wb_responses=crossing("Writeback_Data::1"),
        inv=invalidations(stats),
    )
    for i, name in enumerate(("dram0", "dram1", "cxl")):
        prefix = f"system.mem_ctrls{i}."
        for op, unit in (("read", "Read"), ("write", "Written")):
            result[f"{name}_{op}s"] = roi[op + "s", i]
            bursts = stats[prefix + "dram." + op + "Bursts"]
            assert bursts * 64 == stats[prefix + "dram.dramBytes" + unit]
            result[f"{name}_{op}_bursts"] = bursts
        result[f"{name}_wrq_hits"] = stats.get(prefix + "servicedByWrQ", 0)
    result.update(_checked_counters(stats, final, dma))
    return result
