"""Replay scalar O3 data packets and coherent reads of the server work set."""

import gzip
import re
import struct
from collections import Counter
from functools import lru_cache
from pathlib import Path

VA = 0x40000000
LENGTH = 4 << 20
POOL = 64 << 20
CXL = 2 * POOL
CLOCK = 1000
MASK = (1 << 64) - 1


def cxl_window(job):
    """Return the server window base and exclusive end of the physical pool."""
    profile = getattr(job, "profile", None)
    capacity = POOL if profile is None else profile.capacity_bytes
    offset = 0 if profile is None else profile.cxl_offset
    assert capacity % 4096 == offset % 4096 == 0
    assert 0 <= offset <= capacity - LENGTH and CXL + capacity <= 1 << 48
    return CXL + offset, CXL + capacity


def _pages(log, case, size, placement, rounds=1, cxl_offset=0):
    assert placement in ("dram", "dram1", "split", "cxl")
    assert size > 0 and rounds > 0
    assert cxl_offset >= 0 and cxl_offset % 4096 == 0
    length = {
        "blackscholes": 28 * ((size + 31) & ~31),
        "lu": 8 * size * ((size + 7) & ~7) * rounds,
        "jacobi": 8 * size * ((size + 15) & ~15),
        "radix": 4 * size * (rounds + 1) + 8 * 64,
    }[case]
    assert length <= LENGTH and length % 128 == 0
    lo = VA + (LENGTH - length) // 2
    assert re.findall(r"^ARENA base=(\w+) bytes=(\d+)$", log, re.MULTILINE) == [
        (hex(lo), str(length))
    ]
    entries = [
        (int(v, 16), int(p, 16))
        for v, p in re.findall(r"TIER page VA=(\w+) PA=(\w+)", log)
    ]
    assert len(entries) == len({p for v, p in entries}) == LENGTH // 4096
    first = entries[0][1]
    if placement in ("dram", "split"):
        assert first % LENGTH == 0 and 0 < first < POOL - LENGTH
    for i, (va, pa) in enumerate(entries):
        off = 4096 * i
        assert va == VA + off
        if placement == "cxl" or (placement == "split" and off >= LENGTH // 2):
            base = CXL + cxl_offset
        elif placement == "dram1" or off >= LENGTH // 2:
            base = POOL
        else:
            base = first
        assert pa == base + off, (placement, hex(va), hex(pa))
    return dict(entries), lo, lo + length


@lru_cache(maxsize=1)
def _options():
    data = Path(__file__).resolve().parents[1] / ".build/parsec/optionData.txt"
    samples = []
    for line in data.read_text().splitlines():
        if line.startswith("{"):
            c = line[1 : line.index("}")].split(",")
            assert c[6].strip() in ('"C"', '"P"')
            fields = [float(c[i]) for i in (0, 1, 2, 4, 5)]
            samples.append((*fields, int(c[6].strip() == '"P"'), float(c[8])))
    assert len(samples) == 1000
    return samples


def _blackscholes(n, rounds, initial, final):
    # PARSEC supplies a separate DerivaGem reference for each sample.
    samples = _options()
    stride = (n + 31) & ~31
    checksum = 0
    for i in range(n):
        sample = samples[i % len(samples)]
        for col in range(5):
            struct.pack_into("<f", initial, 4 * (col * stride + i), sample[col])
        struct.pack_into("<I", initial, 4 * (6 * stride + i), sample[5])
        off = 4 * (5 * stride + i)
        struct.pack_into("<f", initial, off, float("nan"))
        (price,) = struct.unpack_from("<f", final, off)
        assert abs(price - sample[6]) < 1e-4, (i, price, sample[6])
        (bits,) = struct.unpack_from("<I", final, off)
        if i >= len(samples):
            assert bits == struct.unpack_from("<I", final, off - 4 * len(samples))[0]
        checksum = (31 * checksum + bits) & MASK
    # Every input, option type and padding byte must be unchanged.
    lo = 5 * stride * 4
    assert initial[:lo] == final[:lo] and initial[lo + 4 * n :] == final[lo + 4 * n :]
    return checksum


def _lu(n, rounds, initial, final):
    # The guest constructs A = LU with exact binary64 entries. Verify the
    # closed-form factors independently of its parallel elimination order.
    stride = (n + 7) & ~7
    checksum = 0
    expected = bytearray(len(initial))
    for r in range(rounds):
        for i in range(n):
            for j in range(n):
                k = min(i, j)
                a, b = 1 + (i + r) % 7, 1 + (j + r) % 7
                edge = (a if i > j else b) * (-1 if (k + r) % 2 else 1)
                if i == j:
                    edge = 16384
                off = 8 * ((r * n + i) * stride + j)
                struct.pack_into("<d", initial, off, edge + k * a * b / 16384)
                struct.pack_into("<d", expected, off, edge / 16384 if i > j else edge)
                (bits,) = struct.unpack_from("<Q", expected, off)
                checksum = (31 * checksum + (bits ^ (bits >> 32))) & MASK
    assert final == expected
    return checksum


def _jacobi(n, rounds, initial, final):
    stride = (n + 15) & ~15
    plane = n * stride
    a = [0] * plane
    for y in range(n):
        for x in range(n):
            a[y * stride + x] = (
                65535
                if x in (0, n - 1) or y in (0, n - 1)
                else (2897 * y + 1021 * x + 73 * x * y) & 65535
            )
    initial[:] = struct.pack(f"<{plane}I", *a) * 2
    b = a.copy()
    for _ in range(rounds):
        for y in range(1, n - 1):
            for i in range(y * stride + 1, y * stride + n - 1):
                b[i] = (a[i - stride] + a[i - 1] + a[i] + a[i + 1] + a[i + stride]) // 5
        a, b = b, a
    order = (b, a) if rounds % 2 else (a, b)
    assert final == b"".join(struct.pack(f"<{plane}I", *p) for p in order)
    return sum((y * n + x + 1) * a[y * stride + x] for y in range(n) for x in range(n))


def _radix(n, rounds, initial, final):
    assert n % 16 == 0
    expected = bytearray(len(initial))
    checksum = 0
    for batch in range(rounds):
        keys = [((i * 0x9E3779B1) & 0xFFFFFFFF) ^ batch for i in range(n)]
        struct.pack_into(f"<{n}I", initial, 4 * n * batch, *keys)
        ordered = sorted(keys)
        struct.pack_into(f"<{n}I", expected, 4 * n * batch, *ordered)
        checksum += sum(i * v for i, v in enumerate(ordered, 1))
    # Scratch retains the last batch after seven stable four-bit passes.
    scratch = sorted(keys, key=lambda key: key & 0x0FFFFFFF)
    struct.pack_into(f"<{n}I", expected, 4 * n * rounds, *scratch)
    hist = 4 * n * (rounds + 1)
    # Each final cursor is one past this worker's portion of its bucket.
    offset = 0
    for digit in range(16):
        for core in range(8):
            chunk = scratch[n * core // 8 : n * (core + 1) // 8]
            offset += sum(key >> 28 == digit for key in chunk)
            struct.pack_into("<I", expected, hist + 64 * core + 4 * digit, offset)
    assert offset == n and final == expected
    return checksum


def _answer(case, size, rounds, before, after):
    initial = bytearray(len(before))
    serial = {
        "blackscholes": _blackscholes,
        "lu": _lu,
        "jacobi": _jacobi,
        "radix": _radix,
    }[case]
    checksum = serial(size, rounds, initial, after)
    assert initial == before, (case, "initial array mismatch")
    return str(checksum & MASK)


def _verified(case, size, rounds, seen):
    """Every output byte must be read again by the guest after workend."""
    if case == "blackscholes":
        start = 20 * ((size + 31) & ~31)
        assert all(seen[start : start + 4 * size])
    elif case == "radix":
        assert all(seen[: 4 * size * rounds])
    elif case == "lu":
        stride = 8 * ((size + 7) & ~7)
        for row in range(size * rounds):
            off = row * stride
            assert all(seen[off : off + 8 * size])
    else:
        assert case == "jacobi"
        stride = 4 * ((size + 15) & ~15)
        for row in range(size):
            off = ((rounds & 1) * size + row) * stride
            assert all(seen[off : off + 4 * size])


class _Reads:
    """Join repeated device reads by line and by transaction order on that line."""

    def __init__(self, by_address, pages, lo, hi, start, end, cxl_offset=0):
        self.requests = by_address
        self.base = CXL + cxl_offset
        self.position = Counter()
        self.active = {}
        self.overlap_pos = Counter()
        self.overlaps = set()
        self.overlap_lines = set()
        self.updated = set()
        self.changed = set()
        self.previous = {}
        self.checked = self.forwarded = self.updates = self.changes = self.revisions = 0
        indices = set()
        for pa, reads in by_address.items():
            va = VA + pa - self.base
            assert reads and not pa % 64 and VA <= va < VA + LENGTH
            assert pages[va & ~4095] + va % 4096 == pa
            last = start
            for index, issued, returned, value in reads:
                assert index not in indices and last < issued <= end
                assert issued < returned and 0 <= value <= MASK
                indices.add(index)
                last = returned
        assert indices == set(range(len(indices)))

    def cpu(self, line, done, write):
        if write:
            assert line not in self.active, (
                "store during granted DMA read",
                line,
                done,
            )
            self.updated.add(line)
        # Count a transaction at most once, even if it overlaps many CPU
        # accesses. Include the gap between the SF reply and DMA callback.
        entries = self.requests[line]
        i = self.overlap_pos[line]
        while i < len(entries) and entries[i][2] < done:
            i += 1
        self.overlap_pos[line] = i
        if i < len(entries) and entries[i][1] <= done:
            self.overlaps.add(entries[i][0])
            self.overlap_lines.add(line)

    def observe(self, event, t, line, image, initial, lo):
        assert line in self.requests
        i = self.position[line]
        assert i < len(self.requests[line])
        index, issued, returned, value = self.requests[line][i]
        assert issued < t < returned
        if event == b"DEV_GRANT":
            assert line not in self.active
            off = line - self.base
            (word,) = struct.unpack_from("<Q", image, off)
            assert value == word, (index, t, hex(line), hex(value), hex(word))
            self.active[line] = t
            self.updates += line in self.updated
            # The disjoint stream reads the separate zero-filled area.
            if VA + off < lo:
                assert word == 0 and line not in self.updated
            elif word != struct.unpack_from("<Q", initial, off - (lo - VA))[0]:
                self.changes += 1
                self.changed.add(line)
            if line in self.previous and self.previous[line] != word:
                self.revisions += 1
            self.previous[line] = word
        else:
            assert event in (b"DEV_REPLY", b"DEV_FORWARD") and line in self.active
            grant = self.active.pop(line)
            # Forwarding may consume the parked data in the grant cycle.
            assert grant < t or (event == b"DEV_FORWARD" and grant == t)
            self.position[line] += 1
            self.checked += 1
            self.forwarded += event == b"DEV_FORWARD"

    def result(self):
        assert not self.active
        assert all(self.position[pa] == len(v) for pa, v in self.requests.items())
        return {
            "device_checked": self.checked,
            "device_forwarded": self.forwarded,
            "device_updated_reads": self.updates,
            "device_changed_reads": self.changes,
            "device_changed_lines": len(self.changed),
            "device_revised_reads": self.revisions,
            "device_overlap_reads": len(self.overlaps),
            "device_overlap_lines": len(self.overlap_lines),
        }


def _replay(stream, pages, lo, hi, start, end, by_address, cxl_offset=0):
    reads = _Reads(by_address, pages, lo, hi, start, end, cxl_offset)
    image = bytearray(LENGTH)
    verified = bytearray(hi - lo)
    before = None
    last = clones = versions = 0
    payload_written = 0
    cores = [f"core{i}" for i in range(8)]
    scopes = [
        "all",
        "local",
        "remote",
        "dram",
        "cxl",
        "dram_local",
        "dram_remote",
        "cxl_local",
        "cxl_remote",
        *cores,
    ]
    counts = {name: [0, 0, 0, 0] for name in scopes}
    touched = set()
    for row in stream:
        if row.startswith(b"ARENA "):
            _, done, issued, core, v, p, n, op, payload = row.split()
            done, issued, core = int(done), int(issued), int(core)
            va, pa, n, value = int(v, 16), int(p, 16), int(n), int(payload, 16)
            assert 0 <= core < 8 and last <= done and 0 <= issued <= done
            assert (done - issued) % CLOCK == 0
            assert VA <= va < VA + LENGTH and pa == pages[va & ~4095] + va % 4096
            assert 0 < n <= 8 and pa % 64 + n <= 64 and 0 <= value < (1 << (8 * n))
            # All four kernels put synchronization words outside the arena.
            assert op in (b"0", b"1")
            write = op == b"1"
            if before is None and done > start:
                before = image[lo - VA : hi - VA]
            last = done
            versions += 1
            off = va - VA
            raw = value.to_bytes(n, "little")
            line = pa & ~63
            if by_address and done > start and line in by_address:
                reads.cpu(line, done, write)
            if write:
                assert lo <= va and va + n <= hi and done <= end
                image[off : off + n] = raw
            else:
                assert image[off : off + n] == raw, (done, core, hex(va), hex(value))
                if core == 0 and issued > end and lo <= va and va + n <= hi:
                    verified[va - lo : va - lo + n] = b"\1" * n
            if issued < start or done > end or not lo <= va < hi:
                continue
            assert va + n <= hi
            if write and va < hi - 512:
                payload_written += n
            touched.add(va & ~63)
            # Home distance is an address classification. A packet can
            # finish in a private cache without crossing the socket link.
            local = core // 4 == min(pa // POOL, 1)
            path = "local" if local else "remote"
            pool = "cxl" if pa >= CXL else "dram"
            latency = (done - issued) // CLOCK
            i = 2 if write else 0
            for key in ("all", path, pool, pool + "_" + path, cores[core]):
                bucket = counts[key]
                bucket[i] += 1
                bucket[i + 1] += latency
        elif b"DEV_" in row:
            event, tick, addr = row.split()[-3:]
            tick = int(tick)
            assert tick >= last and tick > start
            if before is None:
                before = image[lo - VA : hi - VA]
            reads.observe(event, tick, int(addr, 16), image, before, lo)
            last = tick
        elif b"Calling clone(" in row:
            clones += 1
    assert clones == 7 and before is not None
    assert all(counts[name][0] and counts[name][2] for name in cores)
    result = reads.result()
    result.update(
        array_lines=(hi - lo) // 64,
        array_touched_lines=len(touched),
        array_bytes=hi - lo,
        array_packets=counts["all"][0] + counts["all"][2],
        array_remote_packets=counts["remote"][0] + counts["remote"][2],
        array_versions=versions,
        stores_before_last_512B=payload_written,
    )
    fields = ("loads", "load_cycles", "stores", "store_cycles")
    for name, values in counts.items():
        result.update({f"array_{name}_{k}": v for k, v in zip(fields, values)})
    return result, before, image[lo - VA : hi - VA], verified


def check(folder, case, size, rounds, placement, start, end, by_address, cxl_offset=0):
    """Validate the full trace. Report CPU costs only for complete ROI packets."""
    if not __debug__:
        raise RuntimeError("Run verification without -O")
    log = (folder / "run.log").read_text()
    assert end > start and (end - start) % CLOCK == 0
    assert re.findall(r"^ROI .*$", log, re.MULTILINE) == [
        f"ROI start={start} end={end} ticks={end - start}"
    ]
    assert log.splitlines().count("PLACEMENT ONLY") == 1
    pages, lo, hi = _pages(log, case, size, placement, rounds, cxl_offset)
    with gzip.open(folder / "events.trace.gz", "rb") as trace:
        result, before, final, verified = _replay(
            trace, pages, lo, hi, start, end, by_address, cxl_offset
        )
    _verified(case, size, rounds, verified)
    # Count algorithm work independently of the final checksum. Radix
    # keeps its frequently updated per-core histograms in the last 512 B.
    scattered = result.pop("stores_before_last_512B")
    if case == "radix":
        assert scattered == 8 * size * rounds * 4
    else:
        expected = {
            "blackscholes": size,
            "lu": size * (size - 1) * (size + 1) // 3,
            "jacobi": (size - 2) ** 2,
        }
        assert result["array_all_stores"] == expected[case] * rounds
    assert bool(result["array_cxl_loads"]) == (placement in ("cxl", "split"))
    assert bool(result["array_dram_loads"]) == (placement != "cxl")
    checksum = _answer(case, size, rounds, before, final)
    assert re.findall(r"^RESULT .*$", log, re.MULTILINE) == [
        f"RESULT {case} checksum={checksum} errors=0"
    ]
    result["checksum"] = checksum
    return result
