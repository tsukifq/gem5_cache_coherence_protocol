#!/usr/bin/env python3
"""Check the CERN CZ120 report and reproduce the selected digitized points.

Use the exact PDF identified in results/cz120-source.md. No network access,
PDF renderer, image transformation, interpolation or third-party libraries.
"""

import argparse
import csv
import hashlib
import re
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULT = ROOT / "results/cz120-reference.csv"
SHA = "0fda40482806148eac434e50f3df98e2c7672d9be37ef79129cee39c33dc9c0a"
FIELDS = [
    "benchmark",
    "sample",
    "read_write",
    "non_temporal",
    "x_px",
    "y_px",
    "marker_support",
    "gbps",
    "ns",
    "region",
    "uncertain",
    "cores",
    "mode",
]

MAGENTA, BLUE = (255, 0, 255), (51, 102, 255)
YELLOW, GREY, ORANGE = (255, 204, 51), (153, 153, 153), (255, 153, 51)

# Visible centers from the original 796 x 572 embedded raster, not a
# rescaled screenshot. Omit concealed points. Do not make a function
# from the nearly vertical, sometimes non-monotone high-load tail.
MLC = (
    (
        "2:1",
        0,
        MAGENTA,
        (
            (102, 502),
            (123, 501),
            (142, 501),
            (160, 500),
            (182, 499),
            (223, 496),
            (279, 493),
            (326, 489),
            (360, 486),
            (413, 482),
            (466, 478),
            (495, 475),
            (512, 472),
            (531, 469),
            (553, 465),
            (575, 456),
            (600, 435),
        ),
        ((621, 351), (625, 329), (629, 294)),
        ((639, 281), (639, 270), (640, 259), (632, 253), (632, 244), (636, 193)),
    ),
    (
        "1:1",
        0,
        BLUE,
        (
            (215, 499),
            (271, 495),
            (344, 486),
            (406, 478),
            (450, 473),
            (521, 463),
            (590, 439),
        ),
        ((624, 363),),
        ((640, 174), (639, 159), (640, 114)),
    ),
    (
        "0:1",
        1,
        YELLOW,
        ((243, 490), (256, 487), (264, 486), (274, 485), (286, 482), (299, 477)),
        (
            (314, 467),
            (330, 457),
            (351, 446),
            (374, 427),
            (402, 418),
            (436, 409),
            (478, 399),
        ),
        ((485, 195), (485, 173), (485, 114), (485, 97), (485, 87)),
    ),
    (
        "1:1",
        1,
        GREY,
        (
            (304, 488),
            (370, 488),
            (397, 485),
            (430, 483),
            (521, 472),
            (560, 467),
            (627, 444),
        ),
        ((666, 369),),
        ((667, 331), (669, 304)),
    ),
    (
        "2:1",
        1,
        ORANGE,
        ((463, 483), (553, 473), (614, 457)),
        ((656, 364),),
        ((673, 229), (673, 216)),
    ),
)


def raster(data, ref, width=796, height=572):
    # Fixed file and object IDs, not a general PDF parser. The selected
    # objects are plain, direct-length RGB Flate streams with no predictor.
    first = data.index(f"\n{ref} 0 obj\n".encode())
    header, marker, _ = data[first : first + 240].partition(b"\nstream\n")
    for token in (
        b"/Subtype /Image",
        b"/BitsPerComponent 8",
        b"/Filter /FlateDecode",
        f"/Width {width} /Height {height}".encode(),
    ):
        if not marker or token not in header:
            raise ValueError(f"Unexpected object {ref}")
    size = int(re.search(rb"/Length (\d+)", header)[1])
    start = first + len(header) + len(marker)
    image = zlib.decompress(data[start : start + size])
    if len(image) != width * height * 3:
        raise ValueError(f"Invalid RGB data in object {ref}")
    return image


def rgb(image, x, y):
    i = (796 * y + x) * 3
    return image[i : i + 3]


def grid(image, x, y):
    for col in x:
        if sum(rgb(image, col, j) == bytes(3) for j in range(57, 515)) < 90:
            raise ValueError(f"Missing x-axis guide at {col}")
    for row in y:
        if sum(rgb(image, j, row) == bytes(3) for j in range(79, 717)) < 90:
            raise ValueError(f"Missing y-axis guide at {row}")


def marker(image, x, y, color):
    support = sum(
        max(abs(a - b) for a, b in zip(rgb(image, i, j), color)) <= 8
        for j in range(y - 4, y + 5)
        for i in range(x - 4, x + 5)
    )
    if support < 14:
        raise ValueError(f"Insufficient marker evidence at {x},{y}")
    return {
        "x_px": x,
        "y_px": y,
        "marker_support": support,
        "uncertain": int(support < 30 or support > 50),
    }


def extract(path):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA:
        raise ValueError("Wrong report or revision. See results/cz120-source.md")
    mlc = raster(data, 183)
    grid(mlc, range(79, 682, 86), (84, 137, 191, 245, 299, 353, 407, 460, 514))
    for ratio, nt, color, rising, knee, saturation in MLC:
        for region, points in (
            ("rising", rising),
            ("knee", knee),
            ("saturation", saturation),
        ):
            for x, y in points:
                point = marker(mlc, x, y, color)
                if region == "saturation":
                    point["uncertain"] = 1
                yield {
                    "benchmark": "mlc",
                    "sample": "loaded",
                    "mode": "nt" if nt else "temporal",
                    "read_write": ratio,
                    "non_temporal": nt,
                    "region": region,
                    "gbps": round((x - 79) * 35 / 602, 2),
                    "ns": round(200 + (514 - y) * 1600 / 430),
                    **point,
                }

    # Manual transcriptions of selected cells from Table 1(b) and the
    # lower-left panel of Fig. 5. The SHA check binds both to this edition.
    for sample, ns in (("near", 176.4), ("far", 328.7)):
        yield {
            "benchmark": "multichase",
            "sample": sample,
            "mode": "numa",
            "ns": ns,
            "region": "reference",
            "uncertain": 0,
        }
    raster(data, 192, 1888, 824)
    for sample, ratio, mb in (
        ("copy", "1:1", 21288.9),
        ("scale", "1:1", 21306.9),
        ("add", "2:1", 23974.5),
        ("triad", "2:1", 23974.2),
    ):
        yield {
            "benchmark": "stream",
            "sample": sample,
            "mode": "numa",
            "gbps": round(mb / 1000, 4),
            "read_write": ratio,
            "region": "reference",
            "uncertain": 0,
        }

    sat = raster(data, 207)
    grid(
        sat,
        (79, 140, 200, 261, 321, 382, 442, 503, 563, 624, 684),
        (95, 137, 179, 221, 263, 305, 346, 388, 430, 472, 514),
    )
    for mode, color, ys in (
        ("numa", MAGENTA, (364, 125, 85, 90, 90)),
        ("dax", BLUE, (400, 150, 100, 97, 97)),
    ):
        for cores, x, y in zip((8, 32, 64, 96, 192), (103, 176, 273, 370, 660), ys):
            if round((x - 79) * 200 / 605) != cores:
                raise ValueError("Unexpected core count")
            yield {
                "benchmark": "stressapptest",
                "sample": mode,
                "mode": mode,
                "cores": cores,
                "gbps": round((514 - y) * 20 / 419, 2),
                "region": "reference",
                **marker(sat, x, y, color),
            }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--output", type=Path, default=RESULT)
    parser.add_argument(
        "--check", action="store_true", help="Compare against the CSV without writing"
    )
    a = parser.parse_args()
    if a.output.resolve() == a.pdf.resolve():
        parser.error("Output must not overwrite the source report")
    rows = list(extract(a.pdf))
    if a.check:
        with a.output.open(newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != FIELDS or list(reader) != [
                {k: str(row.get(k, "")) for k in FIELDS} for row in rows
            ]:
                raise SystemExit("Reference data do not match this extraction")
    else:
        with a.output.open("w", newline="") as stream:
            out = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator="\n")
            out.writeheader()
            out.writerows(rows)
    print(f"{len(rows)} rows verified against {SHA}")


if __name__ == "__main__":
    main()
