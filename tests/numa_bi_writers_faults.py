#!/usr/bin/env python3
"""Replay single-event faults against the recorded BI/host race checks."""

import re
from collections import Counter
from copy import deepcopy

from numa_bi_writers import CASES, OUT, check_line, device, trace


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    detected = Counter()
    for case in CASES:
        log = (OUT / f"{case.name}.log").read_text()
        sc = {
            int(k): int(v) for k, v in re.findall(r"WRITERS seq=(\d+) sc=([01])", log)
        }
        issued, returned = device(case, log)
        for key, clean in trace(OUT / case.name / "raw.trace").items():
            args = (issued[key], returned[key], sc[key[0]])
            status = check_line(case, *key, clean, *args)

            def reject(name, bad, case=case, key=key, args=args):
                try:
                    check_line(case, *key, bad, *args)
                except (AssertionError, ValueError):
                    detected[name] += 1
                else:
                    raise AssertionError((case.name, key, name))

            if not detected["owner"]:
                bad = deepcopy(clean)
                bad["home1.responses", "DATA"][0].sender ^= 1
                reject("owner", bad)
            if not detected["stale"]:
                bad = deepcopy(clean)
                reply = bad["home1.toBackend", "BIRspData"][0]
                reply.data = reply.data[:24] + bytes(8) + reply.data[32:]
                reject("stale", bad)
            if not detected["patch"]:
                bad = deepcopy(clean)
                bad["backend2.fromClient", "MEMORY_WB"][1].length = 8
                reject("patch", bad)
            if status["early_data"] and not detected["ack"]:
                bad = deepcopy(clean)
                bad["L2Cache"] = [e for e in bad["L2Cache"] if e.kind != "TailAck"]
                reject("ack", bad)
            if status["sc_lost_inflight"] and not detected["SC"]:
                bad = deepcopy(clean)
                [failed] = [e for e in bad["Seq"] if e.kind == "SC_Failed"]
                failed.kind = "Done"
                reject("SC", bad)
            if status["hold"] == "OwnedUpgrade" and not detected["sharer"]:
                bad = deepcopy(clean)
                [last] = [
                    e
                    for e in bad["L2Cache"]
                    if e.kind == "LocalLastUpgrade" and e.tick <= status["bi"]
                ]
                last.detail = f"ack={key[1]}"
                reject("sharer", bad)
    assert set(detected) == {"owner", "stale", "patch", "ack", "SC", "sharer"}
    print(f"Rejected all {len(detected)} BI writer trace mutations")


if __name__ == "__main__":
    main()
