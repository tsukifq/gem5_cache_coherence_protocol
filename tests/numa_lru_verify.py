"""Reconstruct the eight private L1 replacement orders from protocol actions."""

import configparser


class PrivateLRU:
    """Keep only resident physical lines, their last touch tick and way.

    Use the real order of same-tick transitions. Allocation takes the
    lowest free way. Ruby's LRURP breaks equal-time victim ties by the
    first physical way, independently of the ordering of addresses.
    """

    def __init__(self, path, *, delay=2, ignore_veto=False):
        config = configparser.ConfigParser(interpolation=None)
        config.read(path.with_name("config.ini"))
        assert config["system"].getint("cache_line_size") == 64
        assert delay > 0
        self.ignore_veto = ignore_veto
        for i in range(2):
            assert config[f"system.ruby.home{i}"].getboolean("lru_owner_migration")
        geometries = set()
        for core in range(8):
            ctrl = config[f"system.ruby.l1_cntrl{core}"]
            cache = config[ctrl["cache"]]
            assert config[cache["replacement_policy"]]["type"] == "LRURP"
            assert cache.getint("start_index_bit") == 6
            assert ctrl.getint("l1_response_latency") == 2
            assert ctrl.getint("lru_latency") == delay
            assert ctrl.getboolean("lru_owner_migration") == (not ignore_veto)
            ways = cache.getint("assoc")
            sets, remainder = divmod(cache.getint("size"), ways * 64)
            assert ways == 4 and remainder == 0
            geometries.add((sets, cache.getboolean("xor_index", fallback=False)))
        (geometry,) = geometries
        self.num_sets, self.xor = geometry
        self.bits = self.num_sets.bit_length() - 1
        assert self.num_sets == 1 << self.bits
        self.arrays = [[{} for _ in range(self.num_sets)] for _ in range(8)]
        self.victims = 0

    def visit(self, row):
        """Read every L1 transition. Return the independent probe assessment."""
        t, c, machine, event, edge, _, _, a, *_ = row.split()
        tick, core, line = int(t), int(c), int(a[:-1], 16)
        assert line % 64 == 0 and machine == "L1Cache"
        ix = line >> 6
        if self.xor:
            ix ^= ix >> self.bits
        bucket = self.arrays[core][ix & (self.num_sets - 1)]
        before, after = edge.split(">")
        assert (line in bucket) == (before not in ("I", "M_I", "SINK_WB_ACK")), row
        if event in ("L0_Invalidate_Own", "L1_Replacement"):
            assert len(bucket) == 4 and min(bucket, key=bucket.get) == line, row
            self.victims += after == "M_I"
        if before == "I" and after in ("IS", "IM"):
            occupied = {way for _, way in bucket.values()}
            way = next(i for i in range(4) if i not in occupied)
            bucket[line] = tick, way
        elif after in ("I", "M_I") and line in bucket:
            # Data can stay in a TBE after the tag has been released.
            del bucket[line]
        elif event in (
            "Load",
            "Store",
            "Ack_all",
            "Data_all_Acks",
            "DataS_fromL1",
            "Data_Exclusive",
        ) and after in ("S", "E", "M"):
            # Only transfers back to L0 call setMRU. Neither a local L0
            # hit nor a peer read touches the private L1 replacement state.
            bucket[line] = tick, bucket[line][1]
        elif event in ("Adopt", "ColdAdopt", "RejectAdopt"):
            assert before == after
            rank = None
            expected = "RejectAdopt"
            if line in bucket:
                assert before in ("S", "SS", "SM", "S_IL0")
                rank = sum(value > bucket[line] for value in bucket.values())
                # With a spare way, even the oldest resident is not next
                # for eviction. A full set needs all three ways newer.
                expected = (
                    "ColdAdopt" if rank == 3 and not self.ignore_veto else "Adopt"
                )
            assert event == expected, (row, expected, bucket)
            return tick, core, line, expected, rank
        return None
