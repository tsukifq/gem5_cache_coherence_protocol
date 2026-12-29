"""Check the CXL sideband burst against the O3 benchmark's ROI and Ruby trace."""

import gzip
import re
from collections import Counter, defaultdict
from statistics import mean

from cxl_multi import peak

CLOCK = 1000
LINES = 256
DEPTH = 8
LINK = 20 * CLOCK
WINDOW = 8000 * CLOCK
CXL = 128 << 20
MODES = ("clean", "idle", "dma", "bi", "read")


def packets(log, mode, start, end):
    """Match every issued packet to its own callback, including out-of-order data."""
    assert mode in MODES and start < end
    launch = "idle" if mode == "clean" else mode
    read = launch == "read"
    guest = "idle" if read else launch
    marker = "PLACEMENT ONLY" if mode == "clean" else f"SIDEBAND mode={guest} errors=0"
    assert re.findall(r"^(?:SIDEBAND .*|PLACEMENT ONLY)$", log, re.MULTILINE) == [
        marker
    ]
    assert re.findall(r"CXL bench start mode=(\w+) tick=(\d+)", log) == [
        (launch, str(start))
    ]
    count = 0 if launch == "idle" else LINES
    batches = re.findall(r"CXL batch id=(\d+) tick=(\d+) lanes=(\d+)", log)
    assert batches == ([("1", str(start), str(count))] if count else [])
    base = CXL + (0x28000 if mode == "dma" else 0x20000)
    active, issued, returned = {}, {}, {}
    last = start
    overtakes = 0
    for op, text in re.findall(r"CXL (issued|returned|blocked) (.*)", log):
        f = {k: int(v, 0) for k, v in (item.split("=") for item in text.split())}
        i, t = f["index"], f["tick"]
        line = base + i * 64
        assert 0 <= i < count and f["id"] == 1
        assert last <= t and start < t < min(start + WINDOW, end)
        assert f["PA"] == line + (0 if read else 4)
        last = t
        if op == "issued":
            # The 64 sequencer credits exceed the eight-packet device window.
            assert len(active) < DEPTH and i == len(issued)
            assert (f["ready"], f["size"], f["read"]) == (
                start,
                8 if read else 4,
                int(read),
            )
            active[line] = issued[line] = t
        else:
            assert op == "returned" and line in active
            sent = active.pop(line)
            assert (
                sent < t
                and f["value"] == (0xABCDEF1200000000 if read else 0x12340000) + i
            )
            returned[line] = t
            overtakes += any(older < sent for older in active.values())
    assert not active and len(issued) == len(returned) == count
    complete = re.findall(r"CXL bench complete mode=(\w+) tick=(\d+) count=(\d+)", log)
    assert complete == ([(launch, str(last), str(count))] if count else [])
    return issued, returned, overtakes


def events(path, start, end, issued):
    """Only the initial 8,000 cycles have ProtocolTrace. Every callback must fit."""
    deadline = min(start + WINDOW, end)
    rows = defaultdict(list)
    nodes = {"DMA": 0, "Directory": 2, "SnoopFilter": 0, "L2Cache": 1}
    with gzip.open(path, "rt") as trace:
        for row in trace:
            if row.startswith("PORT "):
                _, ts, node, addr, rd, sender = row.split()
                t, pa = int(ts), int(addr, 16)
                if t >= deadline:
                    break
                line = pa & ~63
                if t >= start and line in issued:
                    assert node == sender == "2" and rd in ("0", "1")
                    rows[line].append((t, "PORT", int(rd), pa - line))
            elif ", line " in row:
                f = row.split()
                if len(f) < 8 or f[2] not in nodes or not f[0].isdigit():
                    continue
                t, m, event, edge, line = (
                    int(f[0]),
                    f[2],
                    f[3],
                    f[4],
                    int(f[7][:-1], 16),
                )
                if t < start or t >= deadline:
                    continue
                if m == "DMA" or event in (
                    "BI",
                    "HoldBI",
                    "DeviceAccess",
                    "BIRspData",
                    "BIRspI",
                    "Retry",
                    "ForwardData",
                ):
                    assert line in issued, row
                if line in issued:
                    assert int(f[1]) == nodes[m], row
                    rows[line].append((t, m, event, edge))
    assert rows.keys() == issued.keys()
    return rows


# Classify the source independently of the reply that reaches the SF.
# The value is the required reply and the counter for its source.
RECALLS = {
    "V>I": ("BIRspData", "bi_victim"),
    "O>RecallO": ("BIRspData", "bi_owner"),
    "Grant>GrantBI": ("BIRspData", "bi_owner"),
    "Owned>RecallOwned": ("BIRspData", "bi_owned"),
    "I>I": ("BIRspI", "bi_absent"),
    "VS>I": ("BIRspI", "bi_clean_victim"),
    "S>RecallS": ("BIRspI", "bi_shared"),
    "GrantS>GrantSBI": ("BIRspI", "bi_shared"),
    "SharedFwd>SharedFwdBI": ("BIRspI", "bi_shared"),
}
RETRY_STATES = {
    "Fill",
    "SharedFill",
    "Promote",
    "Retire",
    "Downgrade",
    "ShareWB",
    "ShareData",
    "ShareCommit",
    "Acquire",
    "Upgrade",
    "OwnerWB",
}
HOLD_STATES = {
    "Downgrade",
    "ShareData",
    "GrantOwned",
    "OwnedFwd",
    "OwnedUpgrade",
    "OwnedX",
    "Deciding",
    "Migrating",
    "Fallback",
}
HOME_EDGES = {
    ("Installed", "GrantBI>RecallO"),
    ("Installed", "GrantSBI>RecallS"),
    ("Installed", "SharedFwdBI>RecallS"),
    ("OwnerData", "RecallO>I"),
    ("OwnerData", "RecallOwned>I"),
    ("ParkData", "RecallOwned>RecallPark"),
    ("TailAck", "RecallPark>RecallOwned"),
    ("LastAck", "RecallS>I"),
}


def home_reply(rows, i, counts):
    """Find the exact Home transition that releases a reply onto the link."""
    t, _, _, source = rows[i]
    before, state = source.split(">")
    if source not in RECALLS:
        assert before == state and state in RETRY_STATES, source
        return t, "Retry"
    reply, kind = RECALLS[source]
    counts[kind] += 1
    counts["bi_grant"] += int(source == "Grant>GrantBI")
    if state == "I":
        return t, reply
    for at, node, event, edge in rows[i + 1 :]:
        if node != "L2Cache":
            continue
        prev, after = edge.split(">")
        assert state == prev and at >= t
        if prev == after:
            # Intermediate reader ACKs and blocked host requests.
            if event == "Ack":
                assert state in ("RecallS", "RecallOwned", "RecallPark")
            else:
                assert event in ("GetS", "GetX", "PutLast", "PutShared", "PutStale")
            continue
        assert (event, edge) in HOME_EDGES, (source, event, edge)
        state = after
        if state == "I":
            assert at > t
            return at, reply
    raise AssertionError(f"Missing recall completion for {source}")


def replay(rows, sent, returned, read, forward, counts, intervals):
    """Track one DMA through SF permission, optional recall, ACK and delivery."""
    dma = [(t, e, s) for t, m, e, s in rows if m == "DMA"]
    assert len(dma) == 2
    assert dma[0] == (
        sent + CLOCK,
        "ReadRequest" if read else "WriteRequest",
        "READY>BUSY_RD" if read else "READY>BUSY_WR",
    )
    assert dma[1][1:] == (
        ("Data", "BUSY_RD>READY") if read else ("Ack", "BUSY_WR>READY")
    )
    assert 0 < returned - dma[1][0] <= DEPTH
    [access] = [t for t, m, e, _ in rows if m == "Directory" and e == "DeviceAccess"]
    assert dma[0][0] < access < dma[1][0]
    state = home = launch = response = complete = None
    memory = None
    recalled = retry = held = False
    for i, (t, m, e, s) in enumerate(rows):
        if m == "L2Cache":
            before, after = s.split(">")
            assert home is None or before == home
            home = after
            if e not in ("BI", "HoldBI"):
                continue
            assert launch and response is None and t >= launch + LINK
            if e == "HoldBI":
                assert not held and before == after and before in HOLD_STATES
                held = True
            else:
                response = home_reply(rows, i, counts)
                held = False
        elif m == "SnoopFilter":
            before, after = s.split(">")
            assert state is None or before == state
            state = after
            if before == after:
                assert e not in (
                    "ReadRecall",
                    "BIRspI",
                    "BIRspData",
                    "Retry",
                    "ForwardData",
                )
                continue
            if retry:
                # A Retry reserves the line for the crossed host transaction.
                assert before in ("A", "S") and e in (
                    "MemRd",
                    "MemRdShared",
                    "MemInv",
                    "MemWr",
                    "MemWrShared",
                    "MemClnShared",
                    "MemClnEvct",
                )
                retry = False
            if after in ("BI_A", "BI_Read", "BI_S"):
                assert not (launch or recalled or complete) and access < t
                assert before == "A" or (not read and before == "S")
                assert e == (
                    "ReadRecall" if forward else "DeviceRead" if read else "DeviceWrite"
                )
                assert after == (
                    "BI_Read" if forward else "BI_A" if before == "A" else "BI_S"
                )
                launch = t
            if e in ("BIRspI", "BIRspData", "Retry"):
                assert response and t >= response[0] + LINK and e == response[1]
                counts[e] += 1
                intervals.append((launch, t))
                launch = response = None
                recalled = e != "Retry"
                if e == "BIRspData":
                    assert before in ("BI_A", "BI_Read")
                    assert after == ("BI_ReadWB" if forward else "BI_WB")
                elif e == "BIRspI":
                    assert after == "BI_Ready"
                else:
                    assert s in ("BI_A>A", "BI_Read>A", "BI_S>S")
                    retry = True
            if after in ("BI_WB", "BI_ReadWB", "DevRdI", "DevRdS", "DevWr"):
                assert memory is None and not complete and not launch and t > access
                if after.startswith("Dev"):
                    assert read == (after != "DevWr")
                    assert e == ("DeviceRead" if read else "DeviceWrite")
                    assert (before == "S" and after == "DevRdS") or (
                        before in ("I", "BI_Ready") and after in ("DevRdI", "DevWr")
                    )
                    assert recalled == (before == "BI_Ready")
                else:
                    assert e == "BIRspData"
                memory = (t, after)
            if before in ("BI_WB", "BI_ReadWB", "DevRdI", "DevRdS", "DevWr"):
                begin, kind = memory
                memory = None
                assert kind == before
                load = kind in ("DevRdI", "DevRdS")
                assert e == ("MemoryData" if load else "MemoryAck")
                path = [
                    (at, node, op, x)
                    for at, node, op, x in rows
                    if begin < at < t and node in ("Directory", "PORT")
                ]
                assert len(path) == 3
                request, port, reply = path
                assert request[1:3] == ("Directory", "MemoryRequest")
                assert port[1:] == ("PORT", int(load), 4 if kind == "DevWr" else 0)
                assert reply[1:3] == ("Directory", "MemoryResponse")
                assert request[0] < port[0] < reply[0]
                if kind.startswith("Dev"):
                    assert after == ("S" if kind == "DevRdS" else "I")
                    counts["dma_backend_reads"] += int(load)
                    complete = t
                else:
                    assert after == ("BI_ReadReady" if forward else "BI_Ready")
            if after == "BI_Forward":
                assert e == "DeviceRead" and before == "BI_ReadReady"
            if e == "ForwardData":
                assert (
                    forward
                    and recalled
                    and memory is complete is None
                    and s == "BI_Forward>I"
                )
                counts["forwarded"] += 1
                complete = t
    assert not held and not retry
    assert launch is response is memory is None and complete and complete < dma[1][0]
    return dma[1][0]


def audit_device(folder, mode, start, end, stats, forward):
    assert not forward or mode == "read"
    issued, returned, overtakes = packets(
        (folder / "run.log").read_text(), mode, start, end
    )
    trace = events(folder / "events.trace.gz", start, end, issued)
    counts = Counter()
    intervals = []
    read = mode == "read"
    previous = 0
    # PacketQueue serializes simultaneous callbacks at one per tick.
    # Walk in observed callback order, independent of issue order.
    for line, at in returned.items():
        try:
            tick = replay(
                trace[line], issued[line], at, read, forward, counts, intervals
            )
            previous = max(previous, tick) + 1
            assert at == previous
        except (AssertionError, ValueError, TypeError) as exc:
            raise AssertionError(
                f"Bad sideband transaction at {line:#x} in {folder}: {trace[line]}"
            ) from exc

    def check(ctrl, event, value):
        name = f"system.ruby.{ctrl}_Controller.{event}"
        assert stats.get(name + "::total", stats.get(name, 0)) == value, (
            folder,
            name,
            value,
        )

    n = len(issued)
    for event in ("ReadRequest", "Data", "WriteRequest", "Ack"):
        check("DMA", event, n if read == (event in ("ReadRequest", "Data")) else 0)
    check("Directory", "DeviceAccess", n)
    for event in ("BIRspData", "BIRspI", "Retry"):
        check("SnoopFilter", event, counts[event])
    check("SnoopFilter", "BI_WB.MemoryAck", 0 if forward else counts["BIRspData"])
    check("SnoopFilter", "BI_ReadWB.MemoryAck", counts["forwarded"])
    check("L2Cache", "BI", len(intervals))
    # Unlike shared application lines, these disjoint sideband lines
    # have a single writer before the ROI and no subsequent CPU reads.
    assert not counts["bi_owned"]
    assert counts["BIRspData"] == counts["bi_owner"] + counts["bi_victim"]
    check("L2Cache", "O.BI", counts["bi_owner"] - counts["bi_grant"])
    check("L2Cache", "Grant.BI", counts["bi_grant"])
    check("L2Cache", "V.BI", counts["bi_victim"])
    check("SnoopFilter", "ForwardData", counts["forwarded"])
    check("SnoopFilter", "DevWr.MemoryAck", 0 if read else n)
    bi = counts["BIRspData"] + counts["BIRspI"]
    assert (bi > 0) == (mode in ("read", "bi"))
    assert counts["forwarded"] == (counts["BIRspData"] if forward else 0)
    assert counts["forwarded"] + counts["dma_backend_reads"] == (n if read else 0)
    latencies = sorted((returned[a] - t) / CLOCK for a, t in issued.items())
    return {
        "dma_count": n,
        "dma_peak": peak((t, returned[a]) for a, t in issued.items()),
        "burst_cycles": round(
            (max(returned.values(), default=start) - start) / CLOCK, 3
        ),
        "dma_mean_cycles": round(mean(latencies), 3) if n else 0,
        "dma_p95_cycles": latencies[(95 * n - 1) // 100] if n else 0,
        "dma_max_cycles": latencies[-1] if n else 0,
        "dma_overtakes": overtakes,
        "bi_count": bi,
        "bi_peak": peak(intervals),
        "bi_owner": counts["bi_owner"],
        "bi_victim": counts["bi_victim"],
        "bi_data": counts["BIRspData"],
        "bi_clean": counts["BIRspI"],
        "bi_retry": counts["Retry"],
        "forwarded": counts["forwarded"],
        "dma_backend_reads": counts["dma_backend_reads"],
    }
