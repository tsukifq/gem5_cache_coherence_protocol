"""Correlate Radix scatter store completions with remote private cache evictions."""

import configparser
import re
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from numa_compare import CASES, CLOCK, SPLIT, placement


def _linear(addr):
    return (addr >> 6) & 31


def _xor(addr):
    return _linear(addr) ^ ((addr >> 11) & 31)


def _index(folder):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(folder / "config.ini")
    assert cfg["system"].getint("cache_line_size") == 64
    modes = set()
    for core in range(8):
        cache = cfg[cfg[f"system.ruby.l1_cntrl{core}"]["cache"]]
        assert cache.getint("size") == 8192 and cache.getint("assoc") == 4
        assert cache.getint("start_index_bit") == 6
        modes.add(cache.getboolean("xor_index", fallback=False))
    assert len(modes) == 1
    return _xor if modes.pop() else _linear


@dataclass
class _Store:
    pos: int
    tick: int
    addr: int
    after: str
    evict: int = 0
    put: int = 0
    ack: int = 0
    request: int = 0
    grant: int = 0
    received: int = 0
    put_packet: str = ""
    data_packet: str = ""

    def verify(self, tick, before):
        assert self.tick < self.evict < self.put < self.ack <= self.request
        assert self.request < self.grant < self.received < tick
        assert len(before) == 128 and self.after == before

    def verify_packets(self, core):
        # Only the two socket links' request queues and the Home grant queues
        # are traced. The returning packet is matched to actual L1 reception
        # in verify(), not counted merely because the Home queued it.
        put, data = self.put_packet, self.data_packet
        assert put and data
        assert self.evict < int(put.split(":", 1)[0]) < self.put
        assert int(data.split(":", 1)[0]) == self.grant
        assert f"network.int_links{40 + core // 4}.buffers0:" in put
        home = self.addr // SPLIT
        assert f"home{home}.grants:" in data and f"Sender = L2Cache-{home} " in data
        assert "MessageSize = Writeback_Data " in put
        assert "MessageSize = Response_Data " in data
        # In MESI_Ex the second NetDest group is L1Cache.
        assert list(map(int, data.split(" - ")[1].split())) == [
            int(i == core) for i in range(8)
        ]
        for packet in (put, data):
            assert " Dirty = 1 " in packet
            raw = packet.split(" DataBlk = [ ")[1].split(" ]")[0].split()
            assert bytes(int(b, 16) for b in raw).hex() == self.after


def _packet(row, stores, victims):
    if "network.int_links" in row and " Type = PUTX " in row:
        line = int(row.split(", line ")[1].split("]")[0], 16)
        core = int(row.split("Requestor = L1Cache-")[1].split()[0])
        previous = stores.get((core, line))
        if previous is not None:
            previous.put_packet = row
        return "PUTX"
    elif ".grants:" in row and " Type = DATA " in row:
        line = int(row.split(", line ")[1].split("]")[0], 16)
        if line in victims:
            victims[line][1].data_packet = row
        return "DATA"


def _observe(row, stores, victims):
    parts = row.split()
    if not parts[0].isdigit() or parts[2] not in ("L1Cache", "L2Cache"):
        return
    t, c, machine, event, edge, _, _, a, *tags = parts
    tick, node, line = int(t), int(c), int(a[:-1], 16)
    if machine == "L1Cache":
        previous = stores.get((node, line))
        if previous is None:
            return
        if event == "L1_Replacement" and edge == "MM>M_I":
            previous.evict = tick
        elif event == "WB_Ack" and edge == "M_I>I":
            previous.ack = tick
        elif event == "Store" and edge == "I>IM":
            previous.request = tick
        elif event == "Data_all_Acks" and edge == "IM>M":
            previous.received = tick
        return event

    # Only the very next transition out of V can supply this victim.
    assert node == line // SPLIT
    if edge == "O>V":
        assert event == "PutLast" and tags[0].startswith("put=")
        sender = int(tags[0][4:])
        previous = stores.get((sender, line))
        if previous is not None:
            previous.put = tick
            victims[line] = sender, previous
    elif edge.startswith("V>") and edge != "V>V" and line in victims:
        sender, previous = victims.pop(line)
        if edge == "V>Grant" and event == "GetX" and tags[0] == f"req={sender}":
            previous.grant = tick
    return event


def inspect_radix(folder):
    """Count same-core, same-digit-pass remote line reuses in the two output arrays.

    Conflict counts replay the *same* measured ST completion order with two
    index functions. Four distinct intervening destinations in the same set
    indicate pressure, not a simulated miss. Only roundtrips require observed
    eviction, Home victim return and identical 64-byte data before the next ST.
    """
    folder = Path(folder)
    active = _index(folder)
    log = (folder / "run.log").read_text()
    # Older donor-only runs lack queue tracing. Migration runs must prove
    # both full dirty packets in addition to CPU and protocol observations.
    packets = "RubyQueue" in log
    pages, _ = placement(log, "radix")
    base = int(re.search(r"ARENA base=(\w+)", log)[1], 16)
    start, end = map(int, re.search(r"ROI start=(\d+) end=(\d+)", log).groups())
    size, batches = CASES["radix"]
    assert size == 8192 and batches == 1
    per_pass = size // 8
    sequences = [[] for _ in range(8)]
    destinations = [set() for _ in range(8)]
    stores, victims = {}, {}
    seen = set()
    remote = reuses = linear = hashed = trips = conflicts = 0
    example = ""
    with (folder / "events.trace").open() as stream:
        for row in stream:
            if not row.startswith("VERSION "):
                if "Enqueue arrival_time:" in row:
                    assert packets
                    seen.add(_packet(row, stores, victims))
                elif ", line " in row and "system.ruby." not in row:
                    seen.add(_observe(row, stores, victims))
                continue
            _, t, c, v, a, n, op, ok, amo, before, _, after = row.split()
            tick, va = int(t), int(v, 16)
            if (
                op != "ST"
                or not start < tick <= end
                or not base <= va < base + size * 8
            ):
                continue
            core, addr = int(c), int(a, 16)
            assert (n, ok, amo) == ("4", "1", "0") and va % 4 == 0
            assert addr == pages[va & ~4095] + va % 4096
            seq = sequences[core]
            pos = len(seq)
            digit = pos // per_pass
            # Pass zero writes scratch. Subsequent passes alternate with keys.
            assert (va < base + size * 4) == bool(digit % 2)
            destinations[digit].add(va)
            line = addr & ~63
            seq.append(line)
            if line // SPLIT == core // 4:
                continue
            remote += 1
            previous = stores.get((core, line))
            stores[core, line] = _Store(pos, tick, addr, after)
            if previous is None or previous.pos // per_pass != digit:
                continue
            reuses += 1
            others = set(seq[previous.pos + 1 : pos])
            assert line not in others
            plain = sum(_linear(other) == _linear(line) for other in others) >= 4
            folded = sum(_xor(other) == _xor(line) for other in others) >= 4
            linear += plain
            hashed += folded
            if previous.grant:
                previous.verify(tick, before)
                if packets:
                    previous.verify_packets(core)
                trips += 1
                conflicts += folded if active is _xor else plain
                if not example or (not example.startswith("core=0 ") and core == 0):
                    example = (
                        f"core={core} pass={digit} set={active(line)} "
                        f"ST={previous.addr:#x}@{previous.tick // CLOCK} "
                        f"evict={previous.evict // CLOCK} put={previous.put // CLOCK} "
                        f"ack={previous.ack // CLOCK} request={previous.request // CLOCK} "
                        f"grant={previous.grant // CLOCK} data={previous.received // CLOCK} "
                        f"ST={addr:#x}@{tick // CLOCK}"
                    )

    # Missing protocol or packet logs must not look like zero migrations.
    assert {"L1_Replacement", "WB_Ack", "Data_all_Acks", "PutLast", "GetX"} <= seen
    assert not packets or {"PUTX", "DATA"} <= seen
    assert all(len(seq) == 8 * per_pass for seq in sequences)
    assert all(len(words) == size for words in destinations)
    # O3 can finish a second store to a hot line before all first stores
    # complete. Count distinct lines and independently check the 16 bucket
    # starts via their VA->PA mappings; do not assume contiguous physical pages.
    first = set(islice(dict.fromkeys(sequences[0][:per_pass]), 16))
    scratch = base + size * 4
    starts = range(scratch, scratch + size * 4, size * 4 // 16)
    assert first == {pages[va & ~4095] + va % 4096 for va in starts}
    return {
        "radix_remote_stores": remote,
        "radix_remote_reuses": reuses,
        "radix_linear_conflicts": linear,
        "radix_xor_conflicts": hashed,
        "radix_active_conflicts": hashed if active is _xor else linear,
        "radix_roundtrips": trips,
        "radix_packet_roundtrips": trips if packets else 0,
        "radix_conflict_roundtrips": conflicts,
        "radix_first16_linear_sets": len({_linear(a) for a in first}),
        "radix_first16_xor_sets": len({_xor(a) for a in first}),
        "radix_first16_active_sets": len({active(a) for a in first}),
        "radix_bucket_sets": " ".join(
            str(active(pages[va & ~4095] + va % 4096)) for va in starts
        ),
        "radix_first128_active_sets": len({active(a) for a in sequences[0][:128]}),
        "radix_example": example,
    }
