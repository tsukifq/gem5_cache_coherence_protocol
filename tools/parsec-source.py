"""Fetch only the pinned PARSEC Black-Scholes worker and reference data."""

import hashlib
import subprocess
from pathlib import Path

SOURCE = (
    "https://raw.githubusercontent.com/bamos/parsec-benchmark/"
    "2e492f771c6749577fe4e7610d516a9e7f8ad580/pkgs/apps/blackscholes/src/"
)
FILES = {
    "blackscholes.c": "0925afb46301eea609b9f5249afa4b01fc93af495330b8d6c14a0f9b0e34d796",
    "optionData.txt": "2b7e68e90055c124b93e3924d5c144e2314704589527b01f859e32e843353786",
}
target = Path(__file__).resolve().parents[1] / ".build/parsec"
target.mkdir(exist_ok=True, parents=True)
for name, digest in FILES.items():
    path = target / name
    data = (
        path.read_bytes()
        if path.is_file()
        else subprocess.check_output(
            ["curl", "-fsSL", "--retry", "2", "--max-time", "60", SOURCE + name]
        )
    )
    if hashlib.sha256(data).hexdigest() != digest:
        raise RuntimeError(f"Unexpected PARSEC content for {path}")
    if not path.exists():
        path.write_bytes(data)
