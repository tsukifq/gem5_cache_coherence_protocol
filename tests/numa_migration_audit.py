"""Match cross-socket PUTX to Home dispositions and exclusive victim returns."""

from collections import Counter

from numa_compare import CLOCK, SPLIT


def _line(rows, home, start, end, array, counts, reuse, trips):
    # The L1 eviction TBE cannot retire or be reused before its WB_Ack.
    # Multiple distinct private sharers can have PUTX in flight for this PA.
    pending = {}
    victim = returning = None
    installed_after = None
    # Track reads through acceptance, including requests crossing either
    # marker. A GetX missing at the writer can read after the last InvAck.
    request = reading = writing = None
    absence = "first"
    last_tick = 0
    for tick, core, machine, event, edge, tag in rows:
        assert last_tick <= tick
        last_tick = tick
        if machine == "Port" and event == "ReadReq":
            assert reading and core == home
            if start < tick <= end and request // 4 != home:
                counts["remote_" + reading] += 1
                counts["array_remote_" + reading] += array
            reading = None
            continue
        if machine == "Port" and event == "WriteReq":
            assert writing and core == home
            if start < tick <= end:
                counts[writing] += 1
                counts["array_" + writing] += array
            writing = None
            continue
        if machine == "Wire":
            assert event == "PUTX" and tag in (0, 1) and core not in pending
            assert 0 <= core < 8 and core // 4 != home
            pending[core] = tick, tag, None
            if start < tick <= end:
                counts["cross_putx"] += 1
                counts["dirty_flag" if tag else "clean_flag"] += 1
            continue

        if machine == "L1Cache":
            if (
                start < tick <= end
                and event == "L1_Replacement"
                and edge.endswith(">M_I")
            ):
                counts["private_put_starts"] += 1
                counts["private_mm_put_starts"] += edge == "MM>M_I"
            if event == "WB_Ack" and core // 4 != home:
                sent, _, disposition = pending.pop(core)
                assert tick > sent
                if disposition is None:
                    # PutStale does not remove a holder or emit a put= tag.
                    assert edge == "SINK_WB_ACK>I"
                    counts["put_stale"] += start < sent <= end
            if returning and event in ("Data_Exclusive", "Data_all_Acks"):
                sender, sent, hit, write = returning
                assert core == sender and tick > hit
                assert event == ("Data_all_Acks" if write else "Data_Exclusive")
                if tick <= end:
                    counts["roundtrip_complete"] += 1
                    counts["roundtrip_getx"] += write
                    counts["array_roundtrip"] += array
                    trips.append(tick - sent)
                returning = None
                installed_after = tick
            continue

        if machine != "L2Cache":
            continue
        assert core == home
        if event == "OwnerData" or edge in ("V>Retire", "VS>Retire"):
            assert writing is None
            writing = "downgrade_writes" if event == "OwnerData" else "victim_writes"
        if edge in ("V>Retire", "VS>Retire", "V>I", "VS>I"):
            assert absence is None and event in ("Evict", "CleanEvict")
            absence = "after_v" if edge.startswith("V>") else "after_vs"
        if tag.startswith("req="):
            request = int(tag[4:])
        if edge in ("I>Fill", "Upgrade>Fill", "S>SharedFill"):
            assert reading is None and request is not None
            assert (edge == "I>Fill") == bool(absence) and edge != "S>SharedFill"
            reading = absence or "writer_fill"
            absence = None
        if start < tick <= end and tag.startswith("req="):
            remote = request // 4 != home
            counts["home_requests"] += 1
            counts["remote_home_requests"] += remote
            counts["array_home_requests"] += array
            counts["array_v_hits"] += array and edge == "V>Grant"
            counts["array_remote_v_hits"] += array and remote and edge == "V>Grant"
            counts["array_upgrades"] += array and edge == "S>Upgrade"
            if edge.startswith(("V>", "VS>")):
                counts["victim_hits"] += 1
                counts["remote_victim_hits"] += remote
                counts["remote_v_hits"] += remote and edge == "V>Grant"
        if event == "Installed" and installed_after is not None:
            assert edge == "Grant>O" and tick > installed_after
            counts["roundtrip_installed"] += tick <= end
            installed_after = None
        if tag.startswith("put="):
            sender = int(tag[4:])
            if sender // 4 == home:
                continue
            sent, dirty, outcome = pending[sender]
            assert sent < tick and outcome is None
            pending[sender] = sent, dirty, edge
            if not start < sent <= end:
                continue
            if edge == "O>V":
                assert event == "PutLast"
                counts["last_owner_dirty" if dirty else "last_owner_clean"] += 1
                if dirty:
                    counts["array_dirty_put"] += array
                    if tick <= end:
                        assert victim is None
                        counts["owner_accepted_in_roi"] += 1
                        victim = sender, sent, tick
            elif edge == "S>VS":
                assert event == "PutLast"
                counts["last_shared"] += 1
            else:
                assert edge == "S>S" and event == "PutShared"
                counts["other_sharers"] += 1

        # A V self-loop, including a stale PUTX, does not consume the line.
        if victim is None or not edge.startswith("V>") or edge == "V>V":
            continue
        sender, sent, accepted = victim
        victim = None
        if tick > end:
            continue
        if edge == "V>Retire":
            assert event == "Evict"
            counts["dirty_evicted"] += 1
            continue
        assert edge == "V>Grant" and event in ("GetS", "GetX")
        assert tag.startswith("req=") and tick >= accepted
        requester = int(tag[4:])
        counts["dirty_victim_reused"] += 1
        if requester != sender:
            counts["dirty_other_core"] += 1
            key = (
                "dirty_other_home_socket"
                if requester // 4 == home
                else "dirty_other_same_socket"
            )
            counts[key] += 1
            continue
        assert returning is None and installed_after is None
        write = event == "GetX"
        counts["dirty_same_core"] += 1
        counts["dirty_same_core_getx"] += write
        counts["array_same_core"] += array
        reuse.append(tick - accepted)
        returning = sender, sent, tick, write
    # Inputs include the post-ROI drain. A resident victim may remain forever.
    assert not pending and returning is None and installed_after is None
    assert reading is None and writing is None


def audit(records, start, end, workspace):
    """Inspect complete parse(..., capture_putx=True) records for dual DRAM.

    Select packets by actual Wire tick in (start, end]. Classify their final
    disposition even if the ACK is after the ROI. Only an O>V accepted by end
    can enter the reuse cohort. A same-core V>Grant by end counts as a demand,
    and actual L1 data reception by end certifies both 72-byte crossings.
    Latencies are nearest-rank percentiles in cycles, zero for empty samples.
    """
    assert start < end
    counts = Counter()
    reuse, trips = [], []
    for addr, rows in records.items():
        assert addr % 64 == 0 and addr // SPLIT in (0, 1)
        try:
            _line(
                rows, addr // SPLIT, start, end, addr in workspace, counts, reuse, trips
            )
        except (AssertionError, KeyError) as exc:
            raise AssertionError(f"PUTX audit failed at PA {addr:#x}") from exc

    fields = (
        "downgrade_writes victim_writes array_downgrade_writes array_victim_writes "
        "remote_first remote_after_v remote_after_vs remote_writer_fill "
        "array_remote_first array_remote_after_v array_remote_after_vs array_remote_writer_fill "
        "private_put_starts private_mm_put_starts home_requests remote_home_requests "
        "victim_hits remote_victim_hits remote_v_hits "
        "array_home_requests array_v_hits array_remote_v_hits array_upgrades "
        "cross_putx dirty_flag clean_flag last_owner_dirty last_owner_clean "
        "last_shared other_sharers put_stale owner_accepted_in_roi dirty_evicted "
        "dirty_victim_reused dirty_other_core dirty_other_same_socket "
        "dirty_other_home_socket dirty_same_core dirty_same_core_getx "
        "roundtrip_complete roundtrip_getx roundtrip_installed "
        "array_dirty_put array_same_core array_roundtrip"
    )
    result = {field: counts[field] for field in fields.split()}
    assert counts["cross_putx"] == counts["dirty_flag"] + counts["clean_flag"]
    assert counts["cross_putx"] == sum(
        counts[k]
        for k in (
            "last_owner_dirty",
            "last_owner_clean",
            "last_shared",
            "other_sharers",
            "put_stale",
        )
    )
    assert (
        counts["dirty_victim_reused"]
        == counts["dirty_same_core"] + counts["dirty_other_core"]
    )
    assert (
        counts["roundtrip_installed"]
        <= len(trips)
        <= len(reuse)
        <= counts["owner_accepted_in_roi"]
    )
    result["dirty_pending"] = (
        counts["owner_accepted_in_roi"]
        - counts["dirty_victim_reused"]
        - counts["dirty_evicted"]
    )
    assert result["dirty_pending"] >= 0
    assert (
        counts["dirty_same_core"]
        <= counts["remote_v_hits"]
        <= counts["remote_victim_hits"]
        <= counts["remote_home_requests"]
    )
    result["roundtrip_bytes"] = 144 * len(trips)
    for name, values in (("reuse", reuse), ("roundtrip", trips)):
        values.sort()
        assert all(v % CLOCK == 0 for v in values)
        for p in (50, 95):
            rank = (p * len(values) + 99) // 100
            result[f"{name}_p{p}_cycles"] = values[rank - 1] // CLOCK if rank else 0
    return result
