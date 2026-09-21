# AXI4 Dual-Clock Bridge

Verilog AXI4 clock-domain-crossing bridge: a master in `mclk` talks to a slave in `sclk` (unrelated clocks) through five asynchronous FIFOs, one per AXI channel. Includes a cocotb + pyuvm testbench.

## Architecture

```mermaid
flowchart LR
    M["AXI master<br/>(mclk)"] -- AW / W / AR --> F1["async FIFOs<br/>AW, W, AR"] --> S["AXI slave<br/>(sclk)"]
    S -- B / R --> F2["async FIFOs<br/>B, R"] --> M
```

- Each channel's payload is packed into one word and pushed through an async FIFO, so multi-bit fields cross the clock boundary together.
- FIFO design follows Cummings' *Simulation and Synthesis Techniques for Asynchronous FIFO Design* (PDF in repo): Gray-coded pointers, 2-flop synchronizers, `full` generated in the write domain, `empty` in the read domain.
- Back-pressure: `AWREADY/WREADY/ARREADY = ~fifo_full`, `xVALID = ~fifo_empty`.

## Repo layout

| Path | Contents |
|---|---|
| `AXI_CDC_WRAPPER/AXI_CDC_Wrapper.v` | Top module `axi_cdc_wrapper` (5 FIFO instances) |
| `async_fifo/` | `fifo`, `fifomem`, `wptr_full`, `rptr_empty`, `sync_r2w`, `sync_w2r` |
| `tb/` | cocotb/pyuvm testbench (`test_axi.py`), `Makefile`, `run.py` |

## Interface

Master side: `mclk`, `mrst_n`, `m_*` (slave port facing the master). Slave side: `sclk`, `srst_n`, `s_*` (master port facing the slave). Resets are active-low, one per domain.

| Parameter | Default | Note |
|---|---|---|
| `ID_WIDTH` | 4 | |
| `ADDR_WIDTH` | 32 | |
| `DATA_WIDTH` | 32 | `WSTRB` = `DATA_WIDTH/8` |
| `FIFO_ASIZE` | 4 | FIFO depth = 2^`FIFO_ASIZE` |

Signals carried per channel:

| Channel | Signals |
|---|---|
| AW / AR | ID, ADDR, LEN, SIZE, BURST, VALID/READY |
| W | DATA, STRB, LAST, VALID/READY |
| B | ID, RESP, VALID/READY |
| R | ID, DATA, RESP, LAST, VALID/READY |

## Run

Requires Icarus Verilog, Python 3, `pip install cocotb pyuvm`.

```bash
cd tb
make            # or: python run.py
```

## Verification status

Current test (`tb/test_axi.py`, pyuvm agent/driver/monitor/scoreboard):

- 10 random single-beat writes, master → slave
- `mclk` = 100 MHz, `sclk` ≈ 150 MHz, reset then traffic
- Slave side always ready


## References

- Cummings, *Simulation and Synthesis Techniques for Asynchronous FIFO Design* (`Simulation_and_Synthesis_Techniques_for_Asynchrono.pdf`)
- [Arm AMBA AXI](https://developer.arm.com/Architectures/AMBA)
- [pulp-platform/axi](https://github.com/pulp-platform/axi) (production-grade reference)

## Author

Gaurang Joshi, ECE
