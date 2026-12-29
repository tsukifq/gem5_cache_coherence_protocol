"""Reconcile continuous device traffic and host traffic across ROI cuts."""

import gzip
from collections import Counter

from numa_compare import event, invalidations
from server_versions import CLOCK, CXL, LENGTH, POOL, _pages, cxl_window
from unified_bench_traffic import SF_ADMIT, _accepted, _settled

TO_HOST = {b"Data", b"Cmp", b"BISnpInv"}
WITH_DATA = {b"Data", b"MemWr", b"MemWrShared", b"BIRspData"}
READ = {b"MemRd", b"MemRdShared"}
WRITE = {b"MemWr", b"MemWrShared"}
HOST = {op.encode() for op in SF_ADMIT}
REPLIES = {b"BIRspData", b"BIRspI", b"Retry"}


def _trace(folder, job, working, start, end):
    total, roi = Counter(), Counter()
    _, _, flight, service = job.tuning
    off, count = job.span
    base, limit = cxl_window(job)
    assert 0 <= off <= off + 64 * count <= LENGTH and off % 64 == 0
    device = set(range(base + off, base + off + 64 * count, 64))
    if job.mode == "disjoint":
        assert device and device.isdisjoint(working) and max(device) < min(working)
    elif job.mode == "stream":
        assert device == {a for a in working if a >= CXL}
    else:
        assert not device
    # WIRE is recorded at enqueue. Busy time belongs to each direction
    # independently, including serialization that began before workbegin.
    finish = {"h2d": 0, "d2h": 0}
    last_enqueue = 0
    origin, host, snoop, recalled, grants = {}, {}, {}, {}, {}

    def windows(t):
        return (total, roi) if start < t <= end else (total,)

    with gzip.open(folder / "events.trace.gz", "rb") as trace:
        for row in trace:
            if row.startswith(b"LINK "):
                tick, src, vnet, size, peer = map(int, row.split()[1:])
                assert src in (0, 1) and vnet in (0, 1, 2) and size in (8, 72)
                assert peer in (0, 1) and (not peer or (vnet == 1 and size == 72))
                for c in windows(tick):
                    c["bytes", src] += size
                    c["messages", src] += 1
                    c["payload", src, vnet] += size == 72
                    c["cross_c2c"] += peer
            elif b"NUMA_ORIGIN " in row:
                t, pa, core = row.split()[-3:]
                addr = int(pa, 16)
                assert addr not in origin and addr % 64 == 0 and 0 <= int(core) < 8
                origin[addr] = int(t), int(core) // 4
            elif row.startswith(b"WIRE "):
                _, t, arrival, pa, op, flag = row.split()
                tick, at, addr = int(t), int(arrival), int(pa, 16)
                assert tick >= last_enqueue and tick % CLOCK == 0
                last_enqueue = tick
                assert CXL <= addr < limit and addr % 64 == 0
                data = op in WITH_DATA
                assert int(flag) == int(data)
                direction = "d2h" if op in TO_HOST else "h2d"
                queue = max(0, finish[direction] - tick - flight * CLOCK)
                assert (
                    at == tick + (flight + (service if data else 1)) * CLOCK + queue
                ), row
                finish[direction] = at
                for c in windows(tick):
                    c[op] += 1
                    c[direction, "data" if data else "control"] += 1
                    c[direction, "queued"] += queue > 0
                    c[direction, "queue"] += queue
                    c[direction, "max"] = max(c[direction, "max"], queue)

                if op in HOST:
                    assert addr not in host, row
                    if op in READ:
                        assert origin[addr][0] == tick
                    host[addr] = op, at, None
                elif op in (b"Data", b"Cmp"):
                    request, arrived, port = host.pop(addr)
                    assert arrived <= tick and (op == b"Data") == (request in READ)
                    if request in READ or request in WRITE:
                        assert port is not None and port < tick
                    else:
                        assert port is None
                elif op == b"BISnpInv":
                    assert addr in working and addr in device and addr not in snoop
                    assert addr not in recalled and addr not in grants
                    snoop[addr] = at
                else:
                    assert op in REPLIES and addr in snoop and snoop[addr] <= tick
                    del snoop[addr]
                    if op != b"Retry":
                        recalled[addr] = op, at, None
            elif b"DEV_" in row:
                op, t, pa = row.split()[-3:]
                tick, addr = int(t), int(pa, 16)
                assert addr in device and tick > start
                for c in windows(tick):
                    c[op] += 1
                if op == b"DEV_GRANT":
                    assert addr not in grants and addr not in snoop
                    forward = False
                    if addr in recalled:
                        reply, arrived, write = recalled.pop(addr)
                        assert arrived <= tick
                        if reply == b"BIRspData":
                            assert write is not None and write < tick
                            forward = job.forward
                    grants[addr] = tick, forward, None
                else:
                    grant, forward, port = grants.pop(addr)
                    if forward:
                        assert op == b"DEV_FORWARD" and grant <= tick and port is None
                    else:
                        assert (
                            op == b"DEV_REPLY"
                            and port is not None
                            and grant < port < tick
                        )
            elif row.startswith(b"PORT "):
                _, t, ctrl, pa, rd, sender = row.split()
                tick, ctrl, addr, read = int(t), int(ctrl), int(pa, 16), int(rd)
                assert read in (0, 1) and 0 <= addr < limit and addr % 64 == 0
                assert ctrl == int(sender) == (2 if addr >= CXL else addr // POOL)
                for c in windows(tick):
                    c["reads" if read else "writes", ctrl] += 1

                # A CPU request for the same line may already be queued.
                # Only a non-forwarded grant consumes a device memory read.
                if addr in grants:
                    grant, forward, port = grants[addr]
                    assert read and not forward and port is None and tick > grant
                    grants[addr] = grant, forward, tick
                    for c in windows(tick):
                        c["dma_backend_reads"] += 1
                    continue
                if addr in recalled:
                    reply, arrived, write = recalled[addr]
                    assert not read and reply == b"BIRspData" and write is None
                    assert arrived < tick
                    recalled[addr] = reply, arrived, tick
                elif ctrl == 2:
                    request, arrived, port = host[addr]
                    assert request in (READ if read else WRITE) and port is None
                    assert arrived < tick
                    host[addr] = request, arrived, tick

                if read:
                    issued, src = origin.pop(addr)
                    assert issued < tick
                    remote = src != min(1, ctrl)
                    for c in windows(tick):
                        c["cpu_reads"] += 1
                        c["remote_reads"] += remote
                        c["remote_cxl_reads" if ctrl == 2 else "remote_dram_reads"] += (
                            remote
                        )
                        if addr in working:
                            c["data_reads"] += 1
                            c["data_remote_reads"] += remote
                            c["data_cxl_reads"] += ctrl == 2
                elif addr in working:
                    for c in windows(tick):
                        c["data_writes"] += 1
    assert not origin and not host and not snoop and not recalled and not grants
    return total, roi


def _protocol(stats, c, settled):
    def l2(key):
        return event(stats, "L2Cache_Controller." + key)

    def sf(key):
        return event(stats, "SnoopFilter_Controller." + key)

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
            "BI",
        )
    }
    for key, states in (("PutLast", ("O", "S", "Owned")), ("Evict", ("V", "VS"))):
        admitted = sum(l2(state + "." + key) for state in states)
        result["home_" + key] = admitted
        result["home_" + key + "_stalls"] = l2(key) - admitted

    result["sf_host_stalls"] = 0
    for op in SF_ADMIT:
        admitted = _accepted(sf, op)
        assert admitted <= sf(op)
        result["sf_" + op] = admitted
        result["sf_host_stalls"] += sf(op) - admitted
        if settled:
            assert c[op.encode()] == admitted
    launches = sf("A.ReadRecall") + sf("A.DeviceRead")
    accepted = sum(
        sf(state + ".DeviceRead") for state in ("I", "S", "BI_Ready", "BI_ReadReady")
    )
    attempts = sum(
        sf(k) for k in ("DeviceRead", "ReadRecall", "YieldToDevice", "YieldToHost")
    )
    assert not sf("DeviceWrite")
    assert c[b"BISnpInv"] == launches
    assert c[b"DEV_GRANT"] == accepted
    assert c[b"DEV_REPLY"] == sf("DevRdI.MemoryData") + sf("DevRdS.MemoryData")
    assert c[b"DEV_FORWARD"] == sf("ForwardData")
    # WIRE timestamps refer to the sender. The receiving controller can
    # consume a reply in a later interval, or after the ROI has ended.
    assert c[b"Data"] == sf("RdA.MemoryData") + sf("RdS.MemoryData")
    assert c[b"Cmp"] == (
        sf("WrI.MemoryAck")
        + sf("WrS.MemoryAck")
        + result["sf_MemInv"]
        + result["sf_MemClnShared"]
        + result["sf_MemClnEvct"]
    )
    assert c[b"BIRspData"] == l2("V.BI") + l2("RecallO.OwnerData") + l2(
        "RecallOwned.OwnerData"
    )
    assert c[b"BIRspI"] == l2("I.BI") + l2("VS.BI") + l2("RecallS.LastAck")
    if settled:
        assert launches == l2("BI")
        for op in REPLIES:
            assert c[op] == sf(op.decode())
    result.update(
        sf_device_stalls=attempts - launches - accepted,
        sf_device_grants=accepted,
        sf_device_replies=c[b"DEV_REPLY"],
        bi_launch=launches,
        bi_count=sf("BIRspData") + sf("BIRspI"),
        bi_retry=sf("Retry"),
        bi_data=sf("BIRspData"),
        bi_clean=sf("BIRspI"),
        bi_owner=l2("O.BI") + l2("Grant.BI"),
        bi_owned=l2("Owned.BI"),
        bi_victim=l2("V.BI"),
        forwarded=c[b"DEV_FORWARD"],
        dma_backend_reads=c["dma_backend_reads"],
    )
    assert min(result.values()) >= 0
    for direction, buffer in (("h2d", "toBackend"), ("d2h", "fromBackend")):
        prefix = "wire_" + direction + "_"
        n = c[direction, "data"] + c[direction, "control"]
        if settled:
            assert n == stats.get(f"system.ruby.home1.{buffer}.m_msg_count", 0)
        for metric in ("data", "control", "queued"):
            result[prefix + metric] = c[direction, metric]
        cycles = c[direction, "queue"] / CLOCK
        result[prefix + "queue_cycles"] = cycles
        result[prefix + "mean_queue_cycles"] = round(cycles / n, 5) if n else 0
        result[prefix + "max_queue_cycles"] = c[direction, "max"] / CLOCK
    return result


def _links(stats, c):
    putx = responses = writebacks = 0
    for i in (0, 1):
        prefix = f"system.ruby.network.int_links{20 * i}.dst_node.throttle00."
        assert c["messages", i] == stats[prefix + "total_msg_count"]
        assert c["bytes", i] == stats[prefix + "total_msg_bytes"]
        assert (
            c["bytes", i]
            == 8 * c["messages", i] + stats[prefix + "total_data_msg_bytes"]
        )
        put = stats.get(prefix + "msg_count.Writeback_Data::0", 0)
        wb = stats.get(prefix + "msg_count.Writeback_Data::1", 0)
        data = stats.get(prefix + "msg_count.Response_Data::1", 0)
        assert c["payload", i, 0] == put and c["payload", i, 1] == wb + data
        assert not c["payload", i, 2]
        putx += put
        writebacks += wb
        responses += data
    assert c["cross_c2c"] <= responses
    return {
        "link_bytes": c["bytes", 0] + c["bytes", 1],
        "link_messages": c["messages", 0] + c["messages", 1],
        "cross_c2c": c["cross_c2c"],
        "cross_putx": putx,
        "cross_wb_responses": writebacks,
        "cross_data_responses": responses,
        "inv": invalidations(stats),
    }


def _memory(stats, c, settled, profiled=False):
    result = {
        key: c[key]
        for key in (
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
    assert c["cpu_reads"] + c["dma_backend_reads"] == sum(
        c["reads", i] for i in range(3)
    )
    for i, name in enumerate(("dram0", "dram1", "cxl")):
        prefix = f"system.mem_ctrls{i}."
        for op, unit in (("read", "Read"), ("write", "Written")):
            requests = c[op + "s", i]
            issued = stats[prefix + op + "Reqs"]
            assert 0 <= issued == stats[prefix + op + "Bursts"]
            # PORT counts admissions, not downstream MemCtrl sends. For a
            # queued CXL device, profile_queue checks sends in the ROI and
            # we require all admissions to balance once both sides settle.
            if settled or i != 2 or not profiled:
                assert requests == issued
            result[f"{name}_{op}s"] = requests
            bursts = stats[prefix + "dram." + op + "Bursts"]
            assert bursts * 64 == stats[prefix + "dram.dramBytes" + unit]
            result[f"{name}_{op}_bursts"] = bursts
        hits = stats.get(prefix + "servicedByWrQ", 0)
        merged = stats.get(prefix + "mergedWrBursts", 0)
        assert 0 <= hits <= stats[prefix + "readReqs"]
        assert 0 <= merged <= stats[prefix + "writeReqs"]
        result[name + "_wrq_hits"] = hits
        result[name + "_merged_writes"] = merged
        if settled:
            assert c["reads", i] == result[name + "_read_bursts"] + hits
            # Accepted writebacks can remain in the DRAM controller below
            # its write-drain threshold even after Ruby has gone idle.
            pending = c["writes", i] - result[name + "_write_bursts"] - merged
            dual = i == 2 and "cxl.folded" in stats
            assert 0 <= pending <= (256 if dual else 64)
            if dual:
                ch = "system.cxl_channel1."
                second = (
                    stats[ch + "writeReqs"]
                    - stats[ch + "dram.writeBursts"]
                    - stats.get(ch + "mergedWrBursts", 0)
                )
                assert 0 <= second <= 128 and 0 <= pending - second <= 128
            result[name + "_pending_write_bursts"] = pending
    return result


def traffic(folder, job, start, end, stats, final, dma):
    """Count each event in its own window and balance the complete run."""
    if not __debug__:
        raise RuntimeError("Run traffic verification without -O")
    log = (folder / "run.log").read_text()
    base, _ = cxl_window(job)
    pages, lo, hi = _pages(
        log, job.case, job.spec[0], job.pool, job.spec[1], base - CXL
    )
    working = {pages[va & ~4095] + va % 4096 for va in range(lo, hi, 64)}
    assert len(working) == (hi - lo) // 64
    total, roi = _trace(folder, job, working, start, end)
    n = dma["dma_count"]
    assert (
        n
        == event(final, "DMA_Controller.ReadRequest")
        == event(final, "DMA_Controller.Data")
    )
    assert not event(final, "DMA_Controller.WriteRequest") and not event(
        final, "DMA_Controller.Ack"
    )
    # A stream starts with an empty DMA controller. A cut can leave a
    # callback in the port queue even after Ruby has delivered the data.
    assert (
        dma.get("dma_returned_roi", 0)
        <= event(stats, "DMA_Controller.Data")
        <= roi[b"DEV_REPLY"] + roi[b"DEV_FORWARD"]
        <= roi[b"DEV_GRANT"]
        <= event(stats, "Directory_Controller.DeviceAccess")
        <= event(stats, "DMA_Controller.ReadRequest")
        <= n
    )
    assert n == total[b"DEV_GRANT"] == total[b"DEV_REPLY"] + total[b"DEV_FORWARD"]
    assert n == total["dma_backend_reads"] + total[b"DEV_FORWARD"]
    assert total[b"DEV_FORWARD"] == (total[b"BIRspData"] if job.forward else 0)
    _settled(final, {"dma_count": n, "dma_backend_reads": total["dma_backend_reads"]})
    result = {}
    for c, snapshot, settled in ((roi, stats, False), (total, final, True)):
        row = _protocol(snapshot, c, settled)
        row.update(_links(snapshot, c))
        row.update(
            _memory(snapshot, c, settled, getattr(job, "profile", None) is not None)
        )
        suffix = "_total" if settled else ""
        result.update({key + suffix: value for key, value in row.items()})
    return result
