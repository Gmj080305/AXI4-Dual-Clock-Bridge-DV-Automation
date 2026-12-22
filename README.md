# AXI4 Dual-Clock Bridge

Verilog AXI4 clock-domain-crossing bridge: a master in `mclk` talks to a slave in `sclk` (unrelated clocks) through five asynchronous FIFOs, one per AXI channel. Includes a cocotb + pyuvm testbench.

## Architecture

```mermaid
flowchart LR
    M["AXI master<br/>(mclk)"] -- AW / W / AR --> F1["async FIFOs<br/>AW, W, AR"] --> S["AXI slave<br/>(sclk)"]
    S -- B / R --> F2["async FIFOs<br/>B, R"] --> M
```

- Each channel's payload is packed into one word and pushed through an async FIFO, so multi-bit fields cross the clock boundary together.
- FIFO design follows Cummings' *Simulation and Synthesis Techniques for Asynchronous FIFO Design* ([reference](#references)): Gray-coded pointers, 2-flop synchronizers, `full` generated in the write domain, `empty` in the read domain.
- Back-pressure: `xREADY = ~fifo_full`, `xVALID = ~fifo_empty`. Both are low in reset.

## Repo layout

| Path | Contents |
|---|---|
| `AXI_CDC_WRAPPER/AXI_CDC_Wrapper.v` | Top module `axi_cdc_wrapper` (5 FIFO instances) |
| `async_fifo/` | `fifo`, `fifomem`, `wptr_full`, `rptr_empty`, `sync_r2w`, `sync_w2r`, plus the reset synchronizer `rst_sync` |
| `tb/` | cocotb/pyuvm testbench (`test_axi.py`), `Makefile`, `run.py` |

## Interface

Master side: `mclk`, `mrst_n`, `m_*` (slave port facing the master). Slave side: `sclk`, `srst_n`, `s_*` (master port facing the slave). Resets are active-low, one per domain, but **either one resets the whole bridge**; see [Resets](#resets).

| Parameter | Default | Note |
|---|---|---|
| `ID_WIDTH` | 4 | |
| `ADDR_WIDTH` | 32 | |
| `DATA_WIDTH` | 32 | `WSTRB` = `DATA_WIDTH/8` |
| `FIFO_ASIZE` | 4 | FIFO depth = 2^`FIFO_ASIZE`. Minimum 2; smaller values stop elaboration with `FIFO_ASIZE_must_be_at_least_2`. Tested from 2 to 6 |

Signals carried per channel:

| Channel | Signals |
|---|---|
| AW / AR | ID, ADDR, LEN, SIZE, BURST, VALID/READY |
| W | DATA, STRB, LAST, VALID/READY |
| B | ID, RESP, VALID/READY |
| R | ID, DATA, RESP, LAST, VALID/READY |

### Signals that do not cross

The bridge has no ports for `AxLOCK`, `AxPROT`, `AxCACHE`, `AxQOS`, `AxREGION` or any `xUSER` signal. Whatever the master drives on them is lost, and the slave's inputs must be tied off:

| Signal | Consequence |
|---|---|
| `AxLOCK` | Exclusive accesses are not supported. They reach the slave as normal accesses, so the master gets `OKAY` instead of `EXOKAY`, and an exclusive write is performed unconditionally. Do not use them through this bridge. |
| `AxPROT` | The slave cannot see privilege, security or instruction/data attributes. Do not rely on `AxPROT` checks behind the bridge, and tie it to the least trusted value the slave should accept. |
| `AxCACHE` | Memory attributes are lost. `4'b0000` (Device Non-bufferable) is the conservative tie-off. |
| `AxQOS`, `AxREGION` | No priority or region information. Tie to 0. |

## Resets

Asserting `mrst_n` or `srst_n`, even alone, clears both sides of all five FIFOs. Clearing only one side would leave the read and write pointers out of step, and the bridge would replay old entries.

- **Assertion** is asynchronous. All `VALID` and `READY` outputs on both sides go low at once.
- **Release** starts when both inputs are high, and is synchronized separately to `mclk` and `sclk`, so both clocks must be running. No `VALID` rises until both sides are out of reset and a new beat has been accepted.

**Everything in flight is dropped.** The bridge does not track outstanding transactions, send error responses for lost ones, or finish a burst that was cut short. When one side is reset alone, the system must:

1. **Stop and reset (or flush) the agent on the other side too**, before releasing the reset.
   - A master that keeps running waits forever for responses that were dropped, and may be part-way through a write burst.
   - A slave that keeps running may be waiting for the rest of a write burst. It may also still answer requests it accepted before the reset, and the bridge will pass those responses to a master that never asked for them.
2. **Treat the state of lost writes as unknown.** They may or may not have reached the slave. Reissue or recover in software.
3. **Ignore the bridge outputs during the reset.** On the side that was not reset, `VALID` can fall without a handshake, and the outputs change asynchronously to that side's clock. Quiesce that agent first if the reset is planned.

If the two domains never need separate resets, drive both inputs from the same source.

## Run

Requires Icarus Verilog, Python 3, `pip install "cocotb>=2.0" pyuvm` (tested with Icarus 12.0, cocotb 2.1.0, pyuvm 5.0.0).

```bash
cd tb
python run.py                # FIFO_ASIZE 2 to 6; about 2 minutes
make                         # default depth only
make clean && make FIFO_ASIZE=5
```

Both return a non-zero exit code if any test fails. Stimulus is random; to repeat a run, set `COCOTB_RANDOM_SEED` to the seed printed at the top of its log.

## Verification status

`tb/test_axi.py` is a pyuvm environment: a master driver with multiple outstanding transactions, a memory-backed slave model that answers only what it was asked, and a passive monitor on each side. The scoreboard compares every beat that enters a channel with what leaves it (data, order and count), and checks the counts against the stimulus. The monitors also check that `VALID` and payload hold until `READY`, and that nothing is X.

| Test | What it covers |
|---|---|
| `test_random_traffic` | Mixed reads and writes: all 16 IDs, FIXED/INCR/WRAP, 1 to 256 beats, partial strobes, OKAY/SLVERR/DECERR, random back-pressure on every channel |
| `test_write_readback` | Data written through the bridge is read back and compared with a reference memory |
| `test_fifo_fill` | Each FIFO accepts exactly 2^`FIFO_ASIZE` beats, stalls, then drains intact |
| `test_one_sided_reset` | Each reset pulsed alone, idle and mid-traffic, 100 ns and 1 ns wide: outputs go low at once, nothing stale appears, new traffic is clean |
| `test_valid_held_in_reset` | Beats offered during the other side's reset are neither lost nor duplicated |

Each test fails if a coverage bin it requires is not hit. All tests except the readback run at five clock pairs (`mclk`/`sclk` periods of 10/6.66, 6.66/10, 10/10, 4/22 and 22/4 ns).

Not covered: metastability (RTL simulation does not model it), widths other than the defaults, synthesis, and timing constraints. The repo has no SDC/XDC; a real design needs CDC constraints on the Gray-coded pointers and the reset synchronizers.

## References

- C. E. Cummings, *Simulation and Synthesis Techniques for Asynchronous FIFO Design*, SNUG San Jose 2002, rev 1.2. [Archived PDF](https://web.archive.org/web/20201111202454/http://www.sunburst-design.com/papers/CummingsSNUG2002SJ_FIFO1.pdf); the original Sunburst Design site now redirects to the [Paradigm Works technical library](https://www.paradigm-works.com/technical-library) (login required).
- [Arm AMBA AXI](https://developer.arm.com/Architectures/AMBA)
- [pulp-platform/axi](https://github.com/pulp-platform/axi) (production-grade reference)

## License

[MIT](LICENSE)

## Author

Gaurang Joshi, ECE
