import os
import sys
from pathlib import Path

from cocotb_tools.check_results import get_results
from cocotb_tools.runner import get_runner

# FIFO depths to test, as log2(depth). FIFO_ASIZE=n in the environment runs just one.
FIFO_ASIZES = [int(os.getenv("FIFO_ASIZE"))] if os.getenv("FIFO_ASIZE") else [2, 3, 4, 5, 6]

def test_axi_runner():
    sim = os.getenv("SIM", "icarus")
    proj_path = Path(__file__).resolve().parent

    # Convert paths to absolute strings for Windows Icarus compatibility
    src_files = [
        str((proj_path / "../async_fifo/fifo.v").resolve()),
        str((proj_path / "../async_fifo/fifomem.v").resolve()),
        str((proj_path / "../async_fifo/rptr_empty.v").resolve()),
        str((proj_path / "../async_fifo/rst_sync.v").resolve()),
        str((proj_path / "../async_fifo/sync_r2w.v").resolve()),
        str((proj_path / "../async_fifo/sync_w2r.v").resolve()),
        str((proj_path / "../async_fifo/wptr_full.v").resolve()),
        str((proj_path / "../AXI_CDC_WRAPPER/AXI_CDC_Wrapper.v").resolve()),
    ]

    TOPLEVEL_NAME = "axi_cdc_wrapper"

    failed = 0
    for asize in FIFO_ASIZES:
        runner = get_runner(sim)
        runner.build(
            sources=src_files, # Fixed deprecation warning
            hdl_toplevel=TOPLEVEL_NAME,
            parameters={"FIFO_ASIZE": asize},
            build_dir=f"sim_build/asize{asize}",
            always=True,
        )
        results = runner.test(
            hdl_toplevel=TOPLEVEL_NAME,
            test_module="test_axi",
        )
        # Outside pytest the runner does not report failed tests by itself
        tests, failures = get_results(results)
        print(f"FIFO_ASIZE={asize}: {tests} tests, {failures} failed")
        failed += failures
    if failed:
        sys.exit(f"{failed} test(s) failed")

if __name__ == "__main__":
    test_axi_runner()
