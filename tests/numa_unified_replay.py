"""Replay one CXL line at a time using transitions and the actual Ruby messages."""

from collections import defaultdict, deque
from dataclasses import dataclass

from numa import CLOCK
from numa_lru_cxl import BASE
from numa_owner_migration_packets import data

READS = {"RdA", "RdS", "DevRdI", "DevRdS"}
WRITES = {"WrI", "WrS", "BI_WB", "DevWr"}
REPLIES = {"Retry", "BIRspI", "BIRspData"}
HOLDS = {
    "Downgrade",
    "ShareData",
    "OwnedFwd",
    "OwnedX",
    "OwnedUpgrade",
    "Migrating",
    "Deciding",
    "Fallback",
    "GrantOwned",
}


@dataclass
class Wire:
    sent: int
    arrival: int
    kind: str
    offset: int
    length: int
    sender: int
    block: bytes


def messages(folder, case):
    queues = defaultdict(lambda: defaultdict(deque))
    with (folder / "queues.trace").open() as stream:
        for row in stream:
            fields = row.split()
            name = fields[1].split(".")[-1].rstrip(":")
            tick = int(fields[0][:-1])
            addr = int(fields[9][1:-1], 16)
            line = int(fields[11][:-1], 16)
            assert line == addr & ~63
            if line < BASE:
                assert name == "responses"
                continue
            arrival = int(fields[4][:-1])
            length = sender = 0
            if name == "deviceResponses":
                assert fields[17] == "SnoopFilter-0" and arrival == tick + CLOCK
            elif name == "responses":
                sender = int(fields[17].split("-")[-1])
                assert 0 <= sender < 8
            elif name in ("fromClient", "toClient"):
                length = int(fields[fields.index("Len") + 2])
                assert arrival == tick + CLOCK
            else:
                assert name in ("toBackend", "fromBackend")
                assert arrival == tick + case.latency * CLOCK
            packet = Wire(
                tick,
                arrival,
                fields[14],
                addr - line,
                length,
                sender,
                bytes.fromhex(data(row)),
            )
            queues[line][name].append(packet)
    return queues


class Backing:
    """Require one SF command, one Directory request, one port acceptance
    and a matching memory reply. Reconstruct the full backing store even
    for partial DMA writes so an incorrect subsequent fill is observable.
    """

    def __init__(self, q):
        self.q = q
        self.block = bytearray(64)
        self.active = None

    def start(self, tick, kind, source):
        assert self.active is None
        m = self.q["fromClient"].popleft()
        read = kind in READS
        assert m.sent == tick and m.kind == ("MEMORY_READ" if read else "MEMORY_WB")
        if not read:
            if kind == "DevWr":
                assert 0 < m.length <= 64 - m.offset
                part = slice(m.offset, m.offset + m.length)
                self.block[part] = m.block[part]
            else:
                assert m.length == m.offset == 0 and m.block == source.block
                self.block[:] = m.block
        self.active = tick, read, 0
        return m

    def accept(self, tick, event):
        sent, read, stage = self.active
        assert sent < tick
        assert (
            event
            == (
                "MemoryRequest",
                "ReadReq" if read else "WriteReq",
                "MemoryResponse",
                "MemoryData" if read else "MemoryAck",
            )[stage]
        )
        if stage == 2:
            m = self.q["toClient"].popleft()
            assert m.sent == tick and m.kind == ("MEMORY_READ" if read else "MEMORY_WB")
            if read:
                assert m.block == self.block, (tick, m.block.hex(), self.block.hex())
        self.active = (tick, read, stage + 1) if stage < 3 else None


class Directory:
    """Independent full map of holders including pending clean evictions."""

    def __init__(self, case, q, counts):
        self.case = case
        self.q = q
        self.counts = counts
        self.holders = set()
        self.owner = self.request = self.move = self.probe = self.decision = None
        self.parked = None
        self.history = []

    def response(self, tick, core, kind):
        m = self.q["responses"].popleft()
        assert m.arrival <= tick and m.sender == core and m.kind == kind, (
            tick,
            m,
            core,
            kind,
        )
        return m

    def sample(self, tick, core, event, rank):
        assert self.move and self.probe is None and event == "Adopt"
        start, target = self.move
        assert core == target and tick >= start + (8 + 21 * (core < 4)) * CLOCK
        self.probe = tick, rank

    def visit(self, tick, event, before, after, tag, sf):
        def value(key):
            assert tag.startswith(key + "=")
            return int(tag.split("=")[1])

        if event in ("GetS", "GetX", "ForwardShared", "OwnedHasCopy") and tag:
            self.request = value("req")
        if event == "Installed":
            assert self.request is not None
            if before in ("Grant", "GrantBI"):
                self.holders = {self.request}
                self.owner = None
            else:
                self.holders.add(self.request)
            self.request = None
        if event == "CleanRelease" or event == "DirtyOwner":
            previous = value("owner")
            assert (
                previous in self.holders
                and len(self.holders) == (2 if before == "ShareData" else 1)
                and sf in ("A", "BI_A")
            ), (tick, before, sf, self.holders)
            self.response(tick, previous, "ACK")
            if event == "DirtyOwner":
                self.owner = previous
                self.history.append({"dirty_tick": tick, "old_owner": previous})
            else:
                self.owner = None
        if event in ("PutLast", "PutShared", "OwnerPut") and tag:
            core = value("put")
            self.holders.remove(core)
            if event == "OwnerPut":
                assert core == self.owner
                self.owner = None
                self.history[-1].update(owner_put_tick=tick)
        if event == "Decide":
            assert self.case.decision and self.decision is None
            assert tag == f"check={self.owner}:0:{len(self.holders) - 1}"
            self.decision = tick
            self.history[-1].update(decide_tick=tick)
        if event == "Migrate":
            assert self.case.migration and self.move is None
            if self.case.decision:
                assert tick - self.decision >= self.case.decision * CLOCK
                self.decision = None
            candidates = self.holders - {self.owner}
            target = min([c for c in candidates if c >= 4] or candidates)
            assert tag == f"move={self.owner}:{target}"
            self.move = tick, target
            self.history[-1].update(migrate_tick=tick)
        if event == "Adopted":
            _, target = self.move
            probe, rank = self.probe
            assert target == value("new") and self.owner in self.holders
            assert tick - probe >= (8 + 21 * (target < 4) + self.case.lookup) * CLOCK
            self.response(tick, target, "WB_ACK")
            self.holders.remove(self.owner)
            self.owner = target
            self.probe = self.move = None
            self.history[-1].update(
                probe_tick=probe, lru_rank=rank, adopt_tick=tick, new_owner=target
            )
        if after == "Owned":
            assert self.owner in self.holders and sf in ("A", "BI_A")
        if after == "RecallOwned" and event == "BI":
            assert (
                sf == "BI_A"
                and value("owner") == self.owner
                and self.owner in self.holders
            )
        if event == "ParkData":
            assert self.parked is None and len(self.holders) > 1
            self.parked = self.response(tick, self.owner, "DATA")
        if event in (
            "Ack",
            "TailAck",
            "LastAck",
            "LastUpgrade",
            "LastOwnedAck",
            "LocalLastUpgrade",
        ):
            core = value("ack")
            if before.startswith("Recall"):
                assert core != self.owner
            self.holders.remove(core)
            self.response(tick, core, "ACK")
            if event == "TailAck":
                assert self.parked and self.holders == {self.owner}
            if event == "LastAck":
                assert not self.holders
        if event == "OwnerData":
            core = value("ack")
            assert self.holders == {core} and after == "I"
            if before == "RecallOwned":
                assert core == self.owner
            data_packet = self.parked or self.response(tick, core, "DATA")
            assert data_packet.sender == core
            reply = self.q["toBackend"][0]
            assert (
                reply.kind == "BIRspData"
                and reply.sent == tick
                and reply.block == data_packet.block
            )
            self.parked = self.owner = None
            self.holders.clear()
        if after == "I":
            assert not self.holders
        self.counts[event] += 1


def replay_line(addr, events, q, case, issued, rank, counts, intervals, details):
    from cxl_mixed import stable

    state = {}
    home = Directory(case, q, counts)
    mem = Backing(q)
    dma = bi = prior = None
    hold = grant = retry = access = 0
    last_dirty = None
    private = set()

    def consume(name, tick, kind):
        # Link ingress is unordered. A BI response may pass the exact
        # host request which was parked while waiting for the BI.
        m = next(m for m in q[name] if m.kind == kind)
        q[name].remove(m)
        assert m.kind == kind and m.arrival <= tick, (m, tick, kind)
        return m

    for tick, core, m, e, edge, tag in events:
        if m in ("Directory", "Port"):
            if e == "DeviceAccess":
                assert dma and not access
                access = tick
            else:
                mem.accept(tick, e)
            continue
        if m in ("DMA", "SnoopFilter"):
            assert core == 0
        before, after = edge.split(">")
        key = (m, 0 if m == "L2Cache" else core)
        assert state.get(key, "READY" if m == "DMA" else "I") == before, (
            tick,
            key,
            edge,
        )
        state[key] = after
        if m == "L0Cache":
            private.discard(core)
            if after in ("S", "SM", "M", "E"):
                private.add(core)
            if after in ("M", "E"):
                assert private == {core}
        elif m == "L1Cache":
            if e in ("Adopt", "ColdAdopt", "RejectAdopt"):
                home.sample(tick, core, e, rank.get((addr, tick)))
        elif m == "DMA":
            if before == "READY":
                assert not dma and not bi and not access and not grant
                p = issued[addr, tick]
                dma = {"begin": tick, "read": e == "ReadRequest", "retries": 0}
            else:
                assert access and grant and not retry and not bi and dma["done"] < tick
                assert (
                    dma["read"] == (e == "Data")
                    and tick - dma["begin"] < case.dma_timeout_ns * CLOCK
                )
                if p and not case.legacy:
                    assert prior != p.seq
                    prior = p.seq
                    details[p.seq, p.index] = dma
                counts["dma"] += 1
                dma = None
                grant = access = 0
        elif m == "L2Cache":
            if e in ("HoldBI", "BI"):
                assert bi
                if not hold:
                    msg = consume("fromBackend", tick, "BISnpInv")
                    assert msg.sent == bi
                    dma.update(arrival=tick, arrival_state=before)
                if e == "HoldBI":
                    assert not hold and before == after and before in HOLDS
                    hold = tick
                    counts["held_" + before] += 1
                else:
                    assert not hold or tick >= hold
                    hold = 0
                    dma.update(bi_tick=tick, bi_state=before)
                    if before == "Owned":
                        dma.update(recall_owner=int(tag.split("=")[1]))
            elif e in ("Cmp", "Data"):
                assert consume("fromBackend", tick, e).kind == e
            home.visit(tick, e, before, after, tag, state.get(("SnoopFilter", 0), "I"))
        else:
            assert m == "SnoopFilter"
            if e in ("MemWrShared", "MemClnShared"):
                counts[e] += 1
            if before == after:
                continue
            source = None
            if e in REPLIES or e.startswith("Mem") and not e.startswith("Memory"):
                source = consume("toBackend", tick, e)
                if e in ("MemWr", "MemWrShared", "BIRspData"):
                    last_dirty = source
                if e == "MemClnShared":
                    assert edge == "A>S"
                if e == "MemWrShared":
                    assert edge == "A>WrS"
                if retry:
                    assert e not in REPLIES
                    retry = 0
            if e in REPLIES:
                assert bi and not hold and dma["bi_tick"] <= source.sent
                intervals.append((bi, tick))
                bi = None
                if e == "Retry":
                    assert not retry and edge in ("BI_S>S", "BI_A>A")
                    retry = tick
                    dma["retries"] += 1
                else:
                    assert not private and not home.holders
                    assert state["L2Cache", 0] in ("I", "Fill")
                    assert (e == "BIRspData") == (after == "BI_WB")
                    dma.update(reply=e, reply_tick=source.sent, sf_reply_tick=tick)
                counts[e] += 1
            if after in ("BI_A", "BI_S"):
                assert dma and not bi and access < tick and not retry and not grant
                assert "reply" not in dma and (not dma["read"] or before == "A")
                assert (e == "DeviceRead") == dma["read"]
                bi = tick
                dma.update(bi_sent=tick)
            if after in ("DevRdI", "DevRdS", "DevWr"):
                assert dma and not bi and access and not retry and not grant
                assert dma["read"] == (e == "DeviceRead") == (after != "DevWr")
                assert before in ("I", "S", "BI_Ready") and ("reply" in dma) == (
                    before == "BI_Ready"
                )
                if not dma["read"]:
                    assert not private
                grant = tick
                dma.update(grant=tick)
                if p and not case.legacy:
                    assert len(home.history) == p.seq
                    dma.update(home.history[-1])
                    assert dma["dirty_tick"] < last_dirty.sent < grant
                    dma.update(full_line=last_dirty.block, writeback=last_dirty.kind)
            if after in READS | WRITES:
                packet = mem.start(tick, after, source)
                if after == "DevWr" and p:
                    assert packet.length == packet.offset == 4
                    if not case.legacy:
                        assert (
                            int.from_bytes(packet.block[4:8], "little")
                            == 0x66000000 + 16 * p.seq + p.index
                        )
            if e in ("MemoryData", "MemoryAck"):
                mem.accept(tick, e)
                if before in ("DevRdI", "DevRdS", "DevWr"):
                    assert grant and "done" not in dma
                    reply = q["deviceResponses"].popleft()
                    assert reply.sent == tick and reply.kind == (
                        "DATA" if dma["read"] else "ACK"
                    )
                    if dma["read"]:
                        assert reply.block == mem.block
                    dma.update(done=tick, backing=bytes(mem.block))
                elif before == "BI_WB":
                    assert after == "BI_Ready" and dma["reply"] == "BIRspData"
                    dma.update(wb_done=tick)
                elif before in ("RdA", "RdS"):
                    msg = q["fromBackend"][0]
                    assert (
                        msg.kind == "Data"
                        and msg.sent == tick
                        and msg.block == mem.block
                    )
    assert not any(
        (
            mem.active,
            hold,
            dma,
            bi,
            grant,
            retry,
            access,
            home.move,
            home.parked,
            home.decision,
        )
    )
    assert not any(q.values()), [(k, len(v)) for k, v in q.items()]
    # The pre-Existing checker knows only clean S. At quiescence, Owned
    # needs SF A with one designated member and ordinary read-only copies.
    if state.get(("L2Cache", 0)) == "Owned":
        assert home.owner in home.holders and state["SnoopFilter", 0] == "A"
        state["L2Cache", 0] = "S"
        state["SnoopFilter", 0] = "S"
    assert home.holders == {
        c for c in range(8) if state.get(("L1Cache", c), "I") != "I"
    }
    stable({addr: state}, BASE, 8)
