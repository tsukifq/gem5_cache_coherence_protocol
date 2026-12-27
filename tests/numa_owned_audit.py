"""Independently attribute physical DRAM requests and dirty-shared transfers."""

from collections import Counter

from numa_compare import CLOCK, SPLIT

FIELDS = """
downgrade_writes owner_writes victim_writes
cold_or_refill_reads writer_fill_reads remote_cold_or_refill_reads remote_writer_fill_reads
dirty_downgrades clean_downgrades owned_downgrades
owned_forwards owned_from_owner owned_cross owned_from_tbe
owned_upgrades owned_writer_misses owned_cross_writer_data owned_last_victim owned_evictions
owned_debt_start owned_debt_new owned_debt_retired owned_debt_end owned_debt_after_drain
"""

MIGRATION_FIELDS = """
migration_started migration_attempts migration_accepted migration_rejected
migration_kept migration_retries migration_cross_attempts migration_cross_owners
migration_s migration_ss migration_sm migration_s_il0
"""

LRU_FIELDS = "migration_cold migration_fallback"

DECISION_FIELDS = """
decision_count decision_migrate decision_history decision_fanout
decision_cycles decision_max decision_total_cycles decision_waits
decision_all decision_all_history decision_all_fanout
"""

PHASE_FIELDS = (
    "phase_first",
    "phase_second",
    "phase_later",
    "phase_max",
    "phase_first_wide",
)


class _Policy:
    """Reconstruct one bit per line independently of the Home's trace tag."""

    def __init__(self, latency, counts, lru_latency):
        self.latency = latency
        self.counts = counts
        self.lru_latency = lru_latency
        self.used = False
        self.pending = None

    def visit(self, tick, event, edge, tag, holders, owner, timed):
        if event == "Decide":
            assert edge == "Owned>Deciding" and self.pending is None
            readers = len(holders) - 1
            assert owner in holders and 1 <= readers <= 7
            assert tag == f"check={owner}:{int(self.used)}:{readers}"
            # Charge the decision on both paths. If both exclusion reasons
            # apply, attribute the writeback to the previous handoff.
            if self.used:
                reason = "history"
            elif readers > 2 and not self.lru_latency:
                reason = "fanout"
            else:
                reason = "migrate"
            self.pending = tick, timed, owner, frozenset(holders), reason
            self.counts["decision_all"] += 1
            self.counts["decision_count"] += timed
            self.counts["owned_evictions"] += timed
            return
        assert self.pending is not None
        admitted, charged, source, frozen, reason = self.pending
        assert owner == source and holders == frozen
        if edge == "Deciding>Deciding":
            assert not tag and event in (
                "GetS",
                "GetX",
                "PutLast",
                "PutShared",
                "PutStale",
            )
            self.counts["decision_waits"] += timed
            return
        elapsed, remainder = divmod(tick - admitted, CLOCK)
        assert not remainder and elapsed >= self.latency
        if reason == "migrate":
            assert event == "Migrate" and edge == "Deciding>Migrating"
        else:
            assert event == "OwnerPut" and edge == "Deciding>OwnerWB"
            assert tag == f"put={owner}"
            self.counts["decision_all_" + reason] += 1
        if charged:
            self.counts["decision_" + reason] += 1
            self.counts["decision_total_cycles"] += elapsed
            self.counts["decision_max"] = max(self.counts["decision_max"], elapsed)
        self.pending = None


class _Adoption:
    """Follow the initial offer and all retries as one timed transaction.

    The full replay separately matches each stalled PUTX to its TBE and WB_Ack.
    """

    def __init__(self, home, link, counts, policy):
        self.home = home
        self.link = link
        self.counts = counts
        self.policy = policy
        self.target = self.reply = None
        self.lookup = policy.lru_latency if policy else 0
        self.cold = set()
        self.fallback = None

    def minimum(self, core):
        return (8 + (self.link + 1 if core // 4 != self.home else 0)) * CLOCK

    def issue(self, holders, owner, tick):
        candidates = holders - {owner} - self.cold
        assert candidates and self.reply is None
        # Choose from the full map, never peek at which L1s are replacing.
        nearby = [c for c in candidates if c // 4 == self.home]
        self.target = min(nearby or candidates)
        self.sent = tick
        if self.timed:
            self.counts["migration_attempts"] += 1
            self.counts["migration_cross_attempts"] += self.target // 4 != self.home

    def private(self, tick, core, event, edge):
        assert core == self.target and self.reply is None
        assert tick - self.sent >= self.minimum(core)
        before, after = edge.split(">")
        assert before == after
        if event in ("Adopt", "ColdAdopt"):
            assert event == "Adopt" or self.lookup
            assert before in ("S", "SS", "SM", "S_IL0")
            if self.timed and event == "Adopt":
                self.counts["migration_" + before.lower()] += 1
        else:
            assert event == "RejectAdopt"
            assert before in ("M_I", "SINK_WB_ACK")
        self.reply = tick, event
        if self.timed:
            self.counts["migration_probe_ticks"] += tick - self.sent

    def directory(self, tick, event, edge, tag, holders, owner, timed):
        assert owner in holders
        if self.fallback:
            original, readers = self.fallback
            assert owner == original and holders - {owner} == readers
            if event == "OwnerPut":
                assert tag == f"put={owner}" and edge == "Fallback>OwnerWB"
                self.fallback = None
            else:
                assert edge == "Fallback>Fallback" and not tag
                assert event in ("GetS", "GetX", "PutLast", "PutShared", "PutStale")
            return owner
        if event == "Migrate":
            assert self.target is None and not self.cold
            if self.policy:
                assert edge == "Deciding>Migrating" and not self.policy.used
            else:
                assert edge == "Owned>Migrating"
                self.counts["owned_evictions"] += timed
            self.start = tick
            self.timed = timed
            self.counts["migration_started"] += timed
            self.issue(holders, owner, tick)
            assert tag == f"move={owner}:{self.target}"
            return owner
        if event not in (
            "Adopted",
            "RetryAdopt",
            "KeepOwner",
            "RetryCold",
            "FallCold",
            "FallGone",
        ):
            # Same-line requests can only wait until a terminal response.
            assert edge == "Migrating>Migrating" and not tag
            assert event in ("GetS", "GetX", "PutLast", "PutShared", "PutStale")
            return owner
        target = self.target
        assert self.reply and target in holders - self.cold
        assert self.cold <= holders - {owner}
        responded, kind = self.reply
        self.reply = None
        assert tick - responded >= self.minimum(target) + self.lookup * CLOCK
        if self.timed:
            self.counts["migration_response_ticks"] += tick - responded
        if kind == "Adopt":
            assert event == "Adopted" and tag == f"new={target}"
            if self.policy:
                assert not self.policy.used
                self.policy.used = True
            holders.remove(owner)
            if self.timed:
                self.counts["migration_accepted"] += 1
                self.counts["migration_cross_owners"] += owner // 4 != target // 4
            owner = target
        else:
            # A racing PUTX loses directory membership. A cold reader still
            # has a usable copy and must see later invalidations and reads.
            if kind == "RejectAdopt":
                holders.remove(target)
                self.counts["migration_rejected"] += self.timed
                retry, prefix = "RetryAdopt", "retry"
            else:
                assert kind == "ColdAdopt" and self.lookup
                self.cold.add(target)
                self.counts["migration_cold"] += self.timed
                retry, prefix = "RetryCold", "cold"
            if holders - {owner} - self.cold and len(self.cold) < 2:
                assert event == retry and edge == "Migrating>Migrating"
                self.counts["migration_retries"] += self.timed
                self.issue(holders, owner, tick)
                assert tag == f"{prefix}={target}:{self.target}"
                return owner
            if self.cold:
                if kind == "ColdAdopt":
                    assert event == "FallCold" and tag == f"cold={target}"
                else:
                    assert event == "FallGone" and tag == f"nack={target}"
                self.fallback = owner, holders - {owner}
                self.counts["migration_fallback"] += self.timed
            else:
                assert event == "KeepOwner" and tag == f"nack={target}"
                self.counts["migration_kept"] += self.timed
        assert edge == ("Migrating>Fallback" if self.fallback else "Migrating>Owned")
        self.target = None
        self.cold.clear()
        if self.timed:
            self.counts["migration_ticks"] += tick - self.start
        return owner


def _line(
    events,
    home,
    start,
    end,
    link,
    counts,
    owner_migration,
    decision_latency,
    lru_latency,
):
    policy = (
        _Policy(decision_latency, counts, lru_latency) if decision_latency else None
    )
    migration = _Adoption(home, link, counts, policy) if owner_migration else None
    holders, acks = set(), set()
    state = "I"
    owner = downgrade = requester = transfer = pending = None
    depth = None
    memory = None
    issued = 0
    # An explicit obligation starts at DirtyOwner. An upgrade or LLC victim
    # changes where the data reside, but cannot make backing memory current.
    debt = False
    last = -1
    for tick, core, machine, event, edge, tag in events:
        assert tick >= last
        last = tick
        timed = start < tick <= end
        if machine == "Port":
            assert core == home and memory
            reason, origin, sent, accepted = memory
            assert accepted is None and sent < tick
            read = reason.endswith("_reads")
            assert event == ("ReadReq" if read else "WriteReq")
            if read:
                assert not debt and owner is None and origin is not None
            if timed:
                counts[reason] += 1
                if read and origin // 4 != home:
                    counts["remote_" + reason] += 1
            memory = reason, origin, sent, tick
            continue
        if machine == "L1Cache":
            if event in ("Adopt", "RejectAdopt", "ColdAdopt"):
                assert migration
                migration.private(tick, core, event, edge)
            if event == "ReadShared" or (
                event == "Fwd_GETX"
                and owner is not None
                and edge
                not in ("S_IL0>S_IL0", "E_IL0>E_IL0", "M_IL0>M_IL0", "MM_IL0>MM_IL0")
            ):
                assert pending and transfer is None and requester is not None
                source, sent, kind = pending
                assert core == source and event == kind and not acks
                assert (
                    tick - sent >= (8 + (link + 1 if home != core // 4 else 0)) * CLOCK
                )
                pending = None
                transfer = core, tick
                if event == "ReadShared":
                    before, after = edge.split(">")
                    assert before == after and state in ("OwnedFwd", "SharedFwd")
                else:
                    assert owner == core and state == "Grant"
                    if start < issued <= end:
                        counts["owned_cross_writer_data"] += core // 4 != requester // 4
                if state == "OwnedFwd" and start < issued <= end:
                    counts["owned_forwards"] += 1
                    counts["owned_from_owner"] += core == owner
                    counts["owned_cross"] += core // 4 != requester // 4
                    counts["owned_from_tbe"] += before in ("M_I", "SINK_WB_ACK")
                    counts["probe_ticks"] += tick - issued
            elif event in ("DataS_fromL1", "Data_all_Acks") and transfer:
                assert core == requester and (event == "Data_all_Acks") == (
                    state == "Grant"
                )
                donor, sent = transfer
                cross = donor // 4 != core // 4
                assert tick - sent >= (8 + (link + 1 if cross else 0)) * CLOCK
                if state == "OwnedFwd" and start < issued <= end:
                    counts["data_ticks"] += tick - sent
                transfer = None
            continue
        if machine != "L2Cache":
            continue
        assert core == home
        before, after = edge.split(">")
        assert before == state
        state = after
        if "Deciding" in (before, after):
            assert policy and debt and not acks and memory is None
            assert requester is None and transfer is None and pending is None
            policy.visit(tick, event, edge, tag, holders, owner, timed)
        else:
            assert event != "Decide"
            if policy:
                assert event != "Migrate" and (
                    event != "OwnerPut" or before == "Fallback"
                )
        if before in ("Migrating", "Fallback") or state in ("Migrating", "Fallback"):
            assert migration and debt and not acks and memory is None
            assert requester is None and transfer is None and pending is None
            owner = migration.directory(tick, event, edge, tag, holders, owner, timed)
            if event == "Adopted":
                # Count completions, including phase history before workbegin.
                # The accepted transition has just removed the old owner.
                assert depth is not None
                depth += 1
                if timed:
                    if depth == 1:
                        counts["phase_first"] += 1
                        counts["phase_first_wide"] += len(holders) > 2
                    elif depth == 2:
                        counts["phase_second"] += 1
                    else:
                        counts["phase_later"] += 1
                    counts["phase_max"] = max(counts["phase_max"], depth)
        elif migration and not policy:
            assert event != "OwnerPut" and state != "OwnerWB"
        if tag.startswith("req="):
            assert requester is None and not acks and memory is None
            requester, issued = int(tag[4:]), tick
            assert 0 <= requester < 8
            if edge == "O>Downgrade":
                (downgrade,) = holders
                assert requester != downgrade
            if state in ("OwnedFwd", "SharedFwd"):
                assert event == "ForwardShared" and holders and requester not in holders
                near = [h for h in holders if h // 4 == requester // 4]
                pending = min(near or holders), tick, "ReadShared"
            if before == "Owned":
                assert owner in holders and debt
                if state != "OwnedFwd":
                    upgrade = requester in holders
                    if len(holders) == 1:
                        assert state == "Grant"
                        assert event == ("LocalGetXAlone" if upgrade else "OwnedAlone")
                        if not upgrade:
                            pending = owner, tick, "Fwd_GETX"
                    elif upgrade:
                        assert event == "OwnedHasCopy" and state == "OwnedUpgrade"
                    else:
                        assert event == "GetX" and state == "OwnedX"
                    # A missing writer gets the owner's bytes after the other
                    # sharers are invalidated. Never include the owner in
                    # that multicast, or the writer in its own upgrade.
                    acks = holders - {requester if upgrade else owner}
                    counts["owned_upgrades" if upgrade else "owned_writer_misses"] += (
                        timed
                    )
        if tag.startswith("ack=") and before in ("OwnedUpgrade", "OwnedX"):
            acks.remove(int(tag[4:]))
            if acks:
                assert event == "Ack" and state == before
            else:
                assert event == (
                    "LastOwnedAck" if before == "OwnedX" else "LocalLastUpgrade"
                )
                assert state == "Grant"
                if before == "OwnedX":
                    pending = owner, tick, "Fwd_GETX"
        if tag.startswith("put="):
            sender = int(tag[4:])
            holders.remove(sender)
            if before in ("Deciding", "Fallback"):
                assert policy and sender == owner and holders
                owner = None
            elif before == "Owned":
                if sender == owner:
                    if holders:
                        assert edge == "Owned>OwnerWB" and event == "OwnerPut"
                        counts["owned_evictions"] += timed
                    else:
                        assert edge == "Owned>V" and event == "PutLast"
                        counts["owned_last_victim"] += timed
                    owner = None
                else:
                    assert state == "Owned" and event == "PutShared"
        if event in ("DirtyOwner", "CleanAck", "CleanOwner", "OwnerData"):
            assert downgrade is not None and before in ("Downgrade", "ShareData")
            if event in ("DirtyOwner", "CleanAck"):
                assert tag == f"owner={downgrade}"
            if event == "DirtyOwner":
                assert state == ("GrantOwned" if before == "Downgrade" else "Owned")
                assert owner is None
                owner = downgrade
                depth = 0
                if policy:
                    policy.used = False
                if not debt:
                    counts["owned_debt_new"] += timed
                    counts["owned_debt_start"] += tick <= start
                    counts["owned_debt_end"] += tick <= end
                    debt = True
            else:
                assert not debt
            if start < issued <= end:
                dirty = event in ("DirtyOwner", "OwnerData")
                counts["dirty_downgrades" if dirty else "clean_downgrades"] += 1
                counts["owned_downgrades"] += event == "DirtyOwner"
            downgrade = None
        if event == "Installed":
            assert (
                requester is not None
                and not acks
                and transfer is None
                and pending is None
            )
            if before == "Grant":
                holders = {requester}
                owner = None
            else:
                assert requester not in holders
                holders.add(requester)
            requester = None
        # Bind causes at the Home, attribute requests only at the physical
        # port, and consume exactly one completion even across ROI markers.
        reason = None
        if state == "Fill" and before != state:
            assert not debt and owner is None
            assert before in ("I", "Upgrade")
            reason = (
                "writer_fill_reads" if before == "Upgrade" else "cold_or_refill_reads"
            )
        elif event == "OwnerData":
            reason = "downgrade_writes"
        elif edge in ("Owned>OwnerWB", "Deciding>OwnerWB", "Fallback>OwnerWB"):
            reason = "owner_writes"
        elif edge in ("V>Retire", "VS>Retire"):
            reason = "victim_writes"
        if reason:
            assert memory is None
            memory = reason, requester, tick, None
        if event in ("Cmp", "Data"):
            assert memory
            reason, _, _, accepted = memory
            assert accepted is not None and accepted < tick
            assert (event == "Data") == reason.endswith("_reads")
            if debt:
                assert reason in ("owner_writes", "victim_writes")
                counts["owned_debt_retired"] += timed
                counts["owned_debt_start"] -= tick <= start
                counts["owned_debt_end"] -= tick <= end
                debt = False
            memory = None
        if state in ("I", "V", "VS", "O", "S", "Owned"):
            assert memory is None and requester is None and downgrade is None
            assert bool(holders) == (state in ("O", "S", "Owned"))
            assert state != "O" or len(holders) == 1
            assert (owner is not None) == (state == "Owned")
            assert owner is None or (owner in holders and debt)
            assert not debt or state in ("O", "V", "Owned")
    assert state in ("I", "V", "VS", "O", "S", "Owned")
    assert memory is None and transfer is None and pending is None and not acks
    if migration:
        assert migration.target is None and migration.reply is None
        assert migration.fallback is None and not migration.cold
    assert not policy or policy.pending is None
    counts["owned_debt_after_drain"] += debt


def _release_delays(events, start, end, counts, decision_latency):
    """Time old-owner TBE retention from private PUTX to actual WB_Ack.

    Select using Home admission in both modes. New owners can start another
    eviction before the first WB_Ack gets home, so track each core separately.
    """
    private, pending = {}, {}
    admissions = ("Decide",) if decision_latency else ("OwnerPut", "Migrate")
    for tick, core, machine, event, edge, tag in events:
        if machine == "L1Cache":
            if event == "L1_Replacement" and edge in ("SS>M_I", "MM>M_I", "EE>M_I"):
                assert core not in private
                private[core] = tick
            elif event == "WB_Ack":
                issued = private.pop(core)
                if core in pending:
                    admitted = pending.pop(core)
                    assert issued < admitted < tick
                    counts["release_samples"] += 1
                    counts["release_ticks"] += tick - issued
                    counts["release_max"] = max(counts["release_max"], tick - issued)
                    counts["ack_ticks"] += tick - admitted
        elif machine == "L2Cache" and event in admissions and start < tick <= end:
            owner = int(tag.partition("=")[2].partition(":")[0])
            assert owner in private and owner not in pending
            pending[owner] = tick
    assert not private and not pending


def audit(
    records,
    start,
    end,
    *,
    link=20,
    owner_migration=False,
    release_delays=False,
    decision_latency=0,
    lru_latency=0,
    phases=False,
):
    """Check complete dual-DRAM traces with same-socket donor selection.

    Read/write attribution uses port acceptance in (start, end]. Forward,
    downgrade and migration populations use their own start at Home.
    Selective decisions and TBE intervals use Decide, migrations use
    Migrate even if the evaluation crosses an ROI boundary. Each cohort
    follows responses through drain, including any negotiation retries.
    A cold or absent candidate pays the same private lookup delay as a
    successful one. Migration ends with the Home response. Any fallback
    writeback is separately counted on MemCtrl acceptance.
    Phase bins instead use the completion tick of each successful Adopted
    and restart at DirtyOwner, independently of outstanding writeback debt.
    Debt counts only obligations observed through explicit DirtyOwner.
    """
    assert start < end and link >= 1
    assert decision_latency == 0 or (owner_migration and decision_latency > 0)
    assert lru_latency == 0 or (decision_latency and lru_latency > 0)
    counts = Counter()
    for addr, events in records.items():
        assert addr % 64 == 0 and addr // SPLIT in (0, 1)
        try:
            _line(
                events,
                addr // SPLIT,
                start,
                end,
                link,
                counts,
                owner_migration,
                decision_latency,
                lru_latency,
            )
            if release_delays:
                _release_delays(events, start, end, counts, decision_latency)
        except (AssertionError, KeyError, ValueError) as exc:
            raise AssertionError(f"Owned audit failed at PA {addr:#x}") from exc
    assert counts["owned_debt_start"] + counts["owned_debt_new"] == (
        counts["owned_debt_end"] + counts["owned_debt_retired"]
    )
    result = {name: counts[name] for name in FIELDS.split()}
    if phases:
        assert not decision_latency or counts["phase_max"] <= 1
        result.update({name: counts[name] for name in PHASE_FIELDS})
    if decision_latency:
        decisions = counts["decision_count"]
        assert decisions == counts["owned_evictions"]
        assert decisions == sum(
            counts[k]
            for k in ("decision_migrate", "decision_history", "decision_fanout")
        )
        counts["decision_cycles"] = (
            round(counts["decision_total_cycles"] / decisions, 3) if decisions else 0
        )
        result.update({name: counts[name] for name in DECISION_FIELDS.split()})
    if release_delays:
        n = counts["release_samples"]
        assert n == counts["owned_evictions"]
        result.update(
            owner_tbe_cycles=round(counts["release_ticks"] / (CLOCK * n), 3)
            if n
            else "",
            owner_tbe_max=counts["release_max"] // CLOCK if n else "",
            owner_ack_cycles=round(counts["ack_ticks"] / (CLOCK * n), 3) if n else "",
        )
    if owner_migration:
        result.update({name: counts[name] for name in MIGRATION_FIELDS.split()})
        if lru_latency:
            result.update({name: counts[name] for name in LRU_FIELDS.split()})
        started = counts["migration_started"]
        attempts = counts["migration_attempts"]
        assert started == (
            counts["migration_accepted"]
            + counts["migration_kept"]
            + counts["migration_fallback"]
        )
        assert attempts == started + counts["migration_retries"]
        assert attempts == (
            counts["migration_accepted"]
            + counts["migration_rejected"]
            + counts["migration_cold"]
        )
        assert counts["migration_accepted"] == sum(
            counts["migration_" + s] for s in ("s", "ss", "sm", "s_il0")
        )
        assert counts["migration_ticks"] == (
            counts["migration_probe_ticks"] + counts["migration_response_ticks"]
        )
        for name, size in (
            ("migration", started),
            ("migration_probe", attempts),
            ("migration_response", attempts),
        ):
            result[name + "_cycles"] = (
                round(counts[name + "_ticks"] / (CLOCK * size), 3) if size else ""
            )
    n = counts["owned_forwards"]
    for name, ticks in (
        ("probe", counts["probe_ticks"]),
        ("data", counts["data_ticks"]),
        ("response", counts["probe_ticks"] + counts["data_ticks"]),
    ):
        result[f"owned_{name}_cycles"] = round(ticks / (CLOCK * n), 3) if n else ""
    return result
