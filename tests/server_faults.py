"""Negative tests on copies of real cold-probe and application events."""

import gzip
import io
import re
from unittest.mock import patch

from server import calibration, matrix
from server_config import stats_for
from server_device import audit
from server_probe import probe
from server_traffic import traffic
from server_versions import check


def reject(description, action):
    try:
        action()
    except AssertionError:
        print("Rejected", description)
        return
    raise AssertionError(f"Accepted {description}")


def trace(job):
    with gzip.open(job.folder / "events.trace.gz", "rb") as stream:
        return stream.read()


def inject(action, data, pattern, field, replace):
    match = re.search(pattern, data, re.MULTILINE)
    assert match
    tokens = match.group().split()
    tokens[field] = replace(tokens)
    corrupt = data[: match.start()] + b" ".join(tokens) + data[match.end() :]
    assert corrupt != data
    with patch("gzip.open", return_value=io.BytesIO(corrupt)):
        reject((pattern, field), action)


def main():
    if not __debug__:
        raise SystemExit("Run verification without -O")
    cold = next(j for j in calibration() if j.pool == "cxl" and j.passes == 3)
    start, end, stats, _ = stats_for(cold)

    def replay():
        probe(cold, start, end, stats)

    replay()
    data = trace(cold)
    inject(replay, data, rb"^ARENA .*", 2, lambda r: r[1])
    inject(
        replay, data, rb"^PORT \d+ 2 .*", 3, lambda r: hex(int(r[3], 16) + 8).encode()
    )
    inject(replay, data, rb"^PORT \d+ 2 .*", 1, lambda _: str(end).encode())
    inject(replay, data, rb"^ARENA .*", -1, lambda _: b"0x0")

    job = next(matrix())
    folder = job.folder
    a, b, roi, final = stats_for(job)
    dma, reads = audit(folder, a, b, *job.span, job.gap, 8)

    def cpu():
        check(folder, job.case, *job.spec, job.pool, a, b, reads)

    def links():
        traffic(folder, job, a, b, roi, final, dma)

    cpu()
    links()
    events = trace(job)
    inject(
        cpu,
        events,
        rb"^ARENA .*? [1248] 0 0x[\da-f]+$",
        -1,
        lambda r: hex(int(r[-1], 16) ^ 1).encode(),
    )
    inject(cpu, events, rb"^ARENA .*", 5, lambda r: hex(int(r[5], 16) ^ 4096).encode())
    inject(links, events, rb"^WIRE .*", 2, lambda r: str(int(r[2]) + 1000).encode())
    inject(links, events, rb"^WIRE .*", 5, lambda r: b"0" if r[5] == b"1" else b"1")
    inject(links, events, rb"^PORT \d+ 2 .*", 5, lambda _: b"1")
    line = min(reads)
    i, issued, done, value = reads[line][0]
    reads[line][0] = (i, issued, done, value ^ 1)
    reject("wrong DMA word at the SF grant", cpu)


if __name__ == "__main__":
    main()
