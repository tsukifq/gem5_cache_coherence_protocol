"""Check adoption packet contents and follow the next use of each accepted copy."""

from collections import Counter

from numa_compare import CLOCK, SPLIT
from numa_lru_verify import PrivateLRU

DISPOSITIONS = (
    "migration_to_writer",
    "migration_to_victim",
    "migration_again",
    "migration_resident",
)
FIELDS = (
    *DISPOSITIONS,
    "migration_putx_verified",
    "migration_arena_verified",
    "migration_all_attempts",
    "migration_all_accepts",
    "migration_all_nacks",
    "migration_all_cross",
    "migration_waits",
    "migration_wait_gets",
    "migration_wait_getx",
    "migration_wait_put",
)
LRU_FIELDS = (
    "lru_victims_verified",
    "lru_all_cold",
    "lru_all_fallback",
    "lru_all_delayed",
    "lru_rank0",
    "lru_rank1",
    "lru_rank2",
    "lru_rank3",
)


def address(row):
    return int(row.partition(", line ")[2].partition("]")[0], 16)


def dest(row, group, n):
    masks = row.partition("Destination = [NetDest (")[2].partition(")")[2]
    bits = masks.partition("]")[0].split("-")[group].split()
    assert len(bits) == n and bits.count("1") == 1 and bits.count("0") == n - 1
    return bits.index("1")


def data(row):
    raw = row.partition(" DataBlk = [ ")[2].partition(" ]")[0]
    payload = bytes(int(x, 16) for x in raw.split()).hex()
    assert len(payload) == 128
    return payload


def reply_kind(text):
    assert " MessageSize = Response_Control " in text
    dirty = int(text.partition(" Dirty = ")[2].split()[0])
    cold = int(text.partition(" AckCount = ")[2].split()[0])
    assert (dirty, cold) in ((0, 0), (1, 0), (0, 1))
    if dirty:
        return "Adopt"
    return "ColdAdopt" if cold else "RejectAdopt"


def check_packets(path, start, end, row):
    """Match Home queue traffic to the serialized decisions.

    Track the actual old PUTX bytes until a writer is authorized or the last
    copy leaves. Count the next disposition for each timed *acceptance* by
    following it through guest validation and the final settling interval.
    No assumption about a cold cache or an empty write queue at workend.
    """
    latency = row.get("decision_latency", 0)
    delay = row.get("lru_latency", 0)
    ignore_veto = row.get("ignore_veto", 0)
    assert ignore_veto in (0, 1) and (not ignore_veto or delay > 0)
    assert not delay or (delay > 0 and latency > 0)
    fields = FIELDS + (("migration_to_writeback",) if "decision_latency" in row else ())
    if "lru_latency" in row:
        fields += LRU_FIELDS
    if not row["owner_migration"]:
        assert not latency
        return dict.fromkeys(fields, 0)
    puts, probes, replies, active = {}, {}, {}, {}
    current, owners = {}, {}
    decisions, backend = {}, {}
    lru = PrivateLRU(path, delay=delay, ignore_veto=ignore_veto) if delay else None
    queued, sent_by_l1, cold, fallback = {}, {}, {}, {}
    head = recycled = None
    counts = Counter()

    def finish(line, reason):
        _, _, timed = owners.pop(line)
        counts[reason] += timed

    with path.open() as stream:
        for text in stream:
            if text.startswith("VERSION "):
                _, _, _, _, addr, _, op, _, _, _, _, after = text.split()
                line = int(addr, 16) & ~63
                if op == "ST":
                    assert (
                        line not in owners
                        and line not in active
                        and line not in decisions
                        and line not in fallback
                    )
                current[line] = after
                continue
            if lru and " L1Cache " in text and ", line " in text:
                probe = lru.visit(text)
                if probe:
                    tick, core, line, expected, rank = probe
                    assert core == active[line][1] and line not in sent_by_l1
                    assert line not in cold or core != cold[line]
                    # An answer must be physically enqueued by the L1 in
                    # exactly the transition that sampled the replacement set.
                    issued, sender, contents = queued.pop(line)
                    assert (issued, sender) == (tick, core)
                    assert reply_kind(contents) == expected
                    sent_by_l1[line] = contents
                    if rank is not None and active[line][3]:
                        counts[f"lru_rank{rank}"] += 1
                continue
            if (
                lru
                and ".responseToL2: Enqueue arrival_time:" in text
                and " Type = WB_ACK " in text
            ):
                line = address(text)
                sender = int(text.partition("Sender = L1Cache-")[2].split()[0])
                assert f".l1_cntrl{sender}.responseToL2:" in text
                assert line not in queued and sender == active[line][1]
                issued = int(text.partition(":")[0])
                ready = int(text.partition("arrival_time: ")[2].partition(",")[0])
                assert ready - issued == (2 + delay) * CLOCK
                queued[line] = issued, sender, text.partition("Message: ")[2]
                counts["lru_all_delayed"] += 1
                continue
            # RubyQueue prints a peek at the input packet on each visit.
            # Match both visits and the physical recycle, not just the
            # directory's event label or a derived latency counter.
            if latency and ".requests: Message: " in text:
                head = text
                continue
            if latency and ".requests: Recycling." in text:
                assert recycled is None
                recycled = text.strip()
                continue
            if "Enqueue arrival_time:" in text and "system.ruby.home" in text:
                if ".requests:" in text and " Type = PUTX " in text:
                    sender = int(text.partition("Requestor = L1Cache-")[2].split()[0])
                    key = address(text), sender
                    assert key not in puts and " MessageSize = Writeback_Data " in text
                    puts[key] = text
                elif latency and ".toBackend:" in text:
                    line = address(text)
                    if line in decisions or line in fallback:
                        assert line not in backend and " Type = MEMORY_WB " in text
                        assert " MessageSize = Writeback_Data " in text
                        backend[line] = int(text.partition(":")[0]), data(text)
                elif ".probes:" in text and " Type = Adopt " in text:
                    line = address(text)
                    assert line not in probes and " MessageSize = Control " in text
                    home = line // SPLIT
                    assert f".home{home}.probes:" in text
                    assert f" Requestor = L2Cache-{home} " in text
                    probes[line] = int(text.partition(":")[0]), dest(text, 1, 8)
                elif ".responses:" in text and " Type = WB_ACK " in text:
                    line = address(text)
                    assert line not in replies and line in active
                    assert f".home{line // SPLIT}.responses:" in text
                    kind = reply_kind(text)
                    assert dest(text, 2, 2) == line // SPLIT
                    sender = int(text.partition("Sender = L1Cache-")[2].split()[0])
                    assert sender == active[line][1]
                    if lru:
                        assert sent_by_l1.pop(line) == text.partition("Message: ")[2]
                    else:
                        assert kind != "ColdAdopt"
                    replies[line] = int(text.partition(":")[0]), kind
                continue
            if " L2Cache " not in text or ", line " not in text:
                continue
            t, _, _, event, edge, _, _, addr, *tags = text.split()
            tick, line = int(t), int(addr[:-1], 16)
            tag = tags[0] if tags else ""
            timed = start < tick <= end
            if latency and event in ("Decide", "Migrate", "OwnerPut"):
                home_queue = f"{tick}: system.ruby.home{line // SPLIT}.requests:"
                sender = int(tag.partition("=")[2].partition(":")[0])
                packet = puts[line, sender].partition("Message: ")[2]
                assert packet and head == f"{home_queue} Message: {packet}"
            if event == "Decide":
                assert latency and line not in decisions and line not in active
                assert recycled == f"{home_queue} Recycling."
                recycled = None
                owner, used, readers = map(int, tag.partition("check=")[2].split(":"))
                assert used == int(line in owners) and 1 <= readers <= 7
                old_put = puts[line, owner]
                assert " Dirty = 1 " in old_put
                decisions[line] = (
                    tick,
                    owner,
                    data(old_put),
                    not used and (bool(lru) or readers <= 2),
                )
                counts["decisions"] += 1
            if edge == "Fallback>OwnerWB":
                assert lru and event == "OwnerPut" and line not in decisions
                source, original, failed = fallback.pop(line)
                assert failed <= tick and tag == f"put={source}"
                assert data(puts[line, source]) == original
                assert backend.pop(line) == (tick, original)
                counts["lru_all_fallback"] += 1
            elif latency and event in ("Migrate", "OwnerPut"):
                since, source, original, eligible = decisions.pop(line)
                assert tick - since >= CLOCK * latency and eligible == (
                    event == "Migrate"
                )
                assert int(tag.partition("=")[2].partition(":")[0]) == source
                # The original PUTX remains in the same Home request queue.
                # A bypass writes that payload, an offer must send no write.
                assert data(puts[line, source]) == original
                if eligible:
                    assert line not in backend
                else:
                    assert backend.pop(line) == (tick, original)
                    counts["history" if line in owners else "fanout"] += 1
            if event in (
                "Adopted",
                "RetryAdopt",
                "KeepOwner",
                "RetryCold",
                "FallCold",
                "FallGone",
            ):
                owner, candidate, payload, admitted = active.pop(line)
                received, kind = replies.pop(line)
                assert received < tick and (kind == "Adopt") == (event == "Adopted")
                assert (kind == "ColdAdopt") == (event in ("RetryCold", "FallCold"))
                if kind == "Adopt":
                    assert tag == f"new={candidate}"
                    counts["migration_all_accepts"] += 1
                    if line in owners:
                        finish(line, "migration_again")
                    owners[line] = candidate, payload, admitted
                elif kind == "ColdAdopt":
                    assert lru and candidate != cold.get(line)
                    assert int(tag.partition("cold=")[2].partition(":")[0]) == candidate
                    counts["lru_all_cold"] += 1
                    counts["cold"] += admitted
                    if event == "RetryCold":
                        assert line not in cold
                        cold[line] = candidate
                else:
                    counts["migration_all_nacks"] += 1
                    assert int(tag.partition("=")[2].partition(":")[0]) == candidate
                if event in ("FallCold", "FallGone"):
                    assert lru and line not in fallback and edge == "Migrating>Fallback"
                    assert event == "FallCold" or line in cold
                    fallback[line] = owner, payload, tick
                    counts["fallback"] += admitted
                if event not in ("RetryCold", "RetryAdopt"):
                    assert event != "KeepOwner" or line not in cold
                    cold.pop(line, None)
            if event in ("Migrate", "OwnerPut") or edge == "Owned>V":
                owner = int(tag.partition("=")[2].partition(":")[0])
                msg = puts[line, owner]
                assert " Dirty = 1 " in msg
                payload = data(msg)
                if line in owners:
                    assert owners[line][:2] == (owner, payload)
                    counts["migration_putx_verified"] += 1
                    if edge == "Owned>V":
                        finish(line, "migration_to_victim")
                    elif event == "OwnerPut":
                        assert latency
                        finish(line, "migration_to_writeback")
                if event == "Migrate" and line in current:
                    assert payload == current[line]
                    counts["migration_arena_verified"] += 1
                if event == "OwnerPut" and line in current:
                    assert payload == current[line]
                admitted = timed
            if event in ("Migrate", "RetryAdopt", "RetryCold"):
                sent, target = probes.pop(line)
                assert sent == tick and target == int(tag.partition(":")[2])
                assert line not in active and owner != target
                assert target != cold.get(line)
                active[line] = owner, target, payload, admitted
                counts["migration_all_attempts"] += 1
                counts["migration_all_cross"] += target // 4 != line // SPLIT
                if admitted:
                    counts["attempts"] += 1
                    counts["cross"] += target // 4 != line // SPLIT
            elif edge == "Migrating>Migrating" and timed:
                # Queue stall events, not distinct requests.
                counts["migration_waits"] += 1
                counts[
                    "migration_wait_"
                    + (event.lower() if event in ("GetS", "GetX") else "put")
                ] += 1
            if tag.startswith(("put=", "stale=")):
                puts.pop((line, int(tag.partition("=")[2])))
            if line in owners and edge in (
                "Owned>Grant",
                "Owned>OwnedX",
                "Owned>OwnedUpgrade",
            ):
                finish(line, "migration_to_writer")

    assert not (puts or probes or replies or active or decisions or backend or recycled)
    assert not (queued or sent_by_l1 or cold or fallback)
    for line in list(owners):
        finish(line, "migration_resident")
    assert counts["attempts"] == row["migration_attempts"]
    assert counts["cross"] == row["migration_cross_attempts"]
    assert (
        counts["migration_all_attempts"]
        == counts["migration_all_accepts"]
        + counts["migration_all_nacks"]
        + counts["lru_all_cold"]
    )
    if lru:
        assert counts["lru_all_delayed"] == counts["migration_all_attempts"]
        assert counts["cold"] == row["migration_cold"]
        assert counts["fallback"] == row["migration_fallback"]
        if ignore_veto:
            # Same round-trip charge as LRU; a resident line must accept
            # even when it ranks last. Include non-ROI replies as well.
            assert counts["lru_all_cold"] == counts["lru_all_fallback"] == 0
        else:
            assert counts["cold"] == counts["lru_rank3"]
        assert (
            sum(counts[f"lru_rank{i}"] for i in range(4))
            == row["migration_accepted"] + counts["cold"]
        )
        counts["lru_victims_verified"] = lru.victims
    if latency:
        assert counts["decisions"] == row["decision_all"]
        assert counts["history"] == row["decision_all_history"]
        assert counts["fanout"] == row["decision_all_fanout"]
        assert not counts["migration_again"]
    assert (
        row["migration_accepted"]
        == sum(counts[k] for k in DISPOSITIONS) + counts["migration_to_writeback"]
    )
    return {key: counts[key] for key in fields}
