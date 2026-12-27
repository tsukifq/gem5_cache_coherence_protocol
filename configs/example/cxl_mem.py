"""Compatibility entry point for the original CXL.mem workload."""

from mesi_ex import main

if __name__ == "__m5_main__":
    main(default_mode="cxl")
