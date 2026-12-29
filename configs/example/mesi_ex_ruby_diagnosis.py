"""Optional gem5 entry point for the P1 host-side resource experiments."""

import os
from pathlib import Path
from typing import NamedTuple


class Resources(NamedTuple):
    per_core_ruby_limit: int = 16
    SQEntries: int = 32
    LQEntries: int = 32
    numIQEntries: int = 64
    numROBEntries: int = 192


# The native P1 configuration runs without this wrapper.
PRESETS = {
    "base": Resources(),
    "sq": Resources(16, 96),
    "ooo": Resources(16, 96, 96, 128, 384),
    "seq": Resources(64),
    "both": Resources(64, 96),
    "wide": Resources(64, 96, 96, 128, 384),
}
PRESET_ENV = "MESI_EX_RUBY_DIAGNOSIS"


def main():
    from m5.util import addToPath

    addToPath(str(Path(__file__).resolve().parent))
    import mesi_ex_server as server

    preset = PRESETS[os.environ[PRESET_ENV]]
    original_setup = server.setup

    def setup(system, opts):
        home = original_setup(system, opts)
        for i, cpu in enumerate(system.cpu):
            seq = getattr(system.ruby, f"l0_cntrl{i}").sequencer
            seq.max_outstanding_requests = preset.per_core_ruby_limit
            cpu.SQEntries = preset.SQEntries
            cpu.LQEntries = preset.LQEntries
            cpu.numIQEntries = preset.numIQEntries
            cpu.numROBEntries = preset.numROBEntries
        return home

    server.setup = setup
    server.main()


if __name__ == "__m5_main__":
    main()
