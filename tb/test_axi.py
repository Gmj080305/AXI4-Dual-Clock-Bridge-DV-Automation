import random
from collections import Counter, deque

import cocotb
from cocotb.clock import Clock
from cocotb.queue import Queue
from cocotb.triggers import ClockCycles, RisingEdge, Timer
from pyuvm import (
    ConfigDB, uvm_agent, uvm_analysis_port, uvm_component, uvm_driver, uvm_env, uvm_monitor,
    uvm_root, uvm_sequence, uvm_sequence_item, uvm_sequencer, uvm_subscriber, uvm_test,
)

# channel: (side that drives VALID, side that drives READY, payload fields)
CHANNELS = {
    "aw": ("m", "s", ("awid", "awaddr", "awlen", "awsize", "awburst")),
    "w": ("m", "s", ("wdata", "wstrb", "wlast")),
    "b": ("s", "m", ("bid", "bresp")),
    "ar": ("m", "s", ("arid", "araddr", "arlen", "arsize", "arburst")),
    "r": ("s", "m", ("rid", "rdata", "rresp", "rlast")),
}
FIXED, INCR, WRAP = 0, 1, 2
OKAY, SLVERR, DECERR = 0, 2, 3
BYTES = 4  # DATA_WIDTH / 8

# mclk, sclk periods in ns
CLOCKS = [(10.0, 6.66), (6.66, 10.0), (10.0, 10.0), (4.0, 22.0), (22.0, 4.0)]


# --- Behaviour shared by the slave model and the reference model ---

def resp_for(addr):
    """Address decode: the top two 256 MB regions return errors."""
    return {0xE: SLVERR, 0xF: DECERR}.get(addr >> 28, OKAY)


def beat_addrs(addr, length, size, burst):
    step = 1 << size
    addrs = [addr]
    for _ in range(length):
        nxt = addr if burst == FIXED else (addrs[-1] & ~(step - 1)) + step
        if burst == WRAP:
            span = step * (length + 1)
            nxt = (addr & ~(span - 1)) | (nxt & (span - 1))
        addrs.append(nxt)
    return addrs


def write_mem(mem, addrs, beats):
    for addr, (data, strb) in zip(addrs, beats):
        for lane in range(BYTES):
            if strb >> lane & 1:
                mem[(addr & ~(BYTES - 1)) + lane] = data >> (8 * lane) & 0xFF


def read_mem(mem, addr):
    base = addr & ~(BYTES - 1)
    # Bytes never written read back as a function of their address
    return sum(mem.get(base + i, (base >> 2) * 7 + i & 0xFF) << (8 * i) for i in range(BYTES))


# 1. Sequence Item
class AXIItem(uvm_sequence_item):
    def __init__(self, name="AXIItem"):
        super().__init__(name)
        self.op_type = "WRITE"
        self.id = 0
        self.addr = 0
        self.len = 0
        self.size = 2
        self.burst = INCR
        self.beats = []  # writes: (data, strb) per beat
        self.rdata = []  # reads: filled in by the driver

    def randomize(self, max_len=15):
        """Randomize everything except the direction and ID."""
        self.size = random.choice((0, 1, 2, 2, 2))
        self.burst = random.choice((FIXED, INCR, INCR, WRAP))
        if self.burst == WRAP:
            self.len = random.choice((1, 3, 7, 15))
        else:
            self.len = random.choice((0, random.randint(0, max_len)))
        # Aligned start, and no burst crosses a 4 KB boundary
        region = random.choice((0x0, 0x1, 0x7, 0xE, 0xF))
        offset = random.randrange(0, 4096 - (self.len << self.size), 1 << self.size)
        self.addr = region << 28 | random.randrange(4) << 12 | offset
        self.fill_beats()

    def fill_beats(self):
        self.beats = []
        if self.op_type == "WRITE":
            for addr in self.addrs():
                lanes = ((1 << (1 << self.size)) - 1) << (addr % BYTES)
                strb = lanes & random.choice((0xF, 0xF, random.randrange(16)))
                self.beats.append((random.getrandbits(8 * BYTES), strb))

    def addrs(self):
        return beat_addrs(self.addr, self.len, self.size, self.burst)


# 2. Sequences
class AXIRandomSeq(uvm_sequence):
    """Random reads and writes, with one 256-beat burst of each if `long_bursts`."""
    def __init__(self, name="AXIRandomSeq", count=20, long_bursts=False):
        super().__init__(name)
        self.count = count
        self.long_bursts = long_bursts
        self.items = []

    async def body(self):
        # Work through every direction and ID in random order, so none depends on luck
        kinds = []
        while len(kinds) < self.count:
            kinds += random.sample([(op, axid) for op in ("WRITE", "READ") for axid in range(16)], 32)
        items = []
        for op_type, axid in kinds[:self.count]:
            item = AXIItem("item")
            item.op_type, item.id = op_type, axid
            item.randomize()
            items.append(item)
        for op_type in ("WRITE", "READ") if self.long_bursts else ():
            item = AXIItem("long")
            item.op_type, item.addr, item.len = op_type, 0x1000, 255
            item.fill_beats()
            items.insert(random.randrange(len(items)), item)
        for item in items:
            await self.start_item(item)
            await self.finish_item(item)
            self.items.append(item)


class AXIListSeq(uvm_sequence):
    """Sends the given items in order."""
    def __init__(self, name="AXIListSeq", items=()):
        super().__init__(name)
        self.items = list(items)

    async def body(self):
        for item in self.items:
            await self.start_item(item)
            await self.finish_item(item)


class AXIPort:
    """Pin-level driver for one side of the bridge.

    Every channel runs in its own task, so no handshake waits for another one.
    """
    def __init__(self, dut, side):
        self.dut = dut
        self.side = side
        self.clk = getattr(dut, f"{side}clk")
        self.rst_n = getattr(dut, f"{side}rst_n")
        self.sources = [ch for ch, (src, _, _) in CHANNELS.items() if src == side]
        self.sinks = [ch for ch, (_, dst, _) in CHANNELS.items() if dst == side]
        self.valid_rate = 0.7
        self.ready_rate = 0.5
        self.tasks = []

    def pin(self, name):
        return getattr(self.dut, f"{self.side}_{name}")

    def idle(self):
        """Drive every input of this side to a known value."""
        for ch in self.sources:
            self.pin(f"{ch}valid").value = 0
            for field in CHANNELS[ch][2]:
                self.pin(field).value = 0
        for ch in self.sinks:
            self.pin(f"{ch}ready").value = 0

    def start(self, on_beat):
        self.on_beat = on_beat
        self.queues = {ch: Queue() for ch in self.sources}
        self.tasks = [cocotb.start_soon(self.source(ch)) for ch in self.sources]
        self.tasks += [cocotb.start_soon(self.sink(ch)) for ch in self.sinks]

    def flush(self):
        """Forget everything queued or half-sent, as an agent does when it is reset."""
        for task in self.tasks:
            task.cancel()
        self.idle()
        self.start(self.on_beat)

    async def source(self, ch):
        valid, ready = self.pin(f"{ch}valid"), self.pin(f"{ch}ready")
        while True:
            payload = await self.queues[ch].get()
            while self.rst_n.value != 1 or random.random() >= self.valid_rate:
                await RisingEdge(self.clk)
            for field, value in zip(CHANNELS[ch][2], payload):
                self.pin(field).value = value
            valid.value = 1
            await RisingEdge(self.clk)
            while ready.value != 1:
                await RisingEdge(self.clk)
            valid.value = 0

    async def sink(self, ch):
        valid, ready = self.pin(f"{ch}valid"), self.pin(f"{ch}ready")
        while True:
            ready.value = random.random() < self.ready_rate
            await RisingEdge(self.clk)
            if valid.value == 1 and ready.value == 1:
                self.on_beat[ch](*(int(self.pin(f).value) for f in CHANNELS[ch][2]))


# 3. Driver (AXI master in the mclk domain, multiple outstanding transactions)
class AXIDriver(uvm_driver):
    def build_phase(self):
        self.port = AXIPort(cocotb.top, "m")
        self.writes = deque()  # waiting for B
        self.reads = deque()   # waiting for the last R beat

    async def run_phase(self):
        self.port.start({"b": self.on_b, "r": self.on_r})
        while True:
            item = await self.seq_item_port.get_next_item()
            address = (item.id, item.addr, item.len, item.size, item.burst)
            if item.op_type == "WRITE":
                self.writes.append(item)
                self.port.queues["aw"].put_nowait(address)
                for i, (data, strb) in enumerate(item.beats):
                    self.port.queues["w"].put_nowait((data, strb, int(i == item.len)))
            else:
                self.reads.append(item)
                self.port.queues["ar"].put_nowait(address)
            self.seq_item_port.item_done()

    # The slave model answers in request order
    def on_b(self, bid, bresp):
        assert self.writes, f"B response id={bid} without an outstanding write"
        item = self.writes.popleft()
        assert (bid, bresp) == (item.id, resp_for(item.addr)), \
            f"write {item.addr:#x} id={item.id}: got bid={bid} bresp={bresp}"

    def on_r(self, rid, rdata, rresp, rlast):
        assert self.reads, f"R beat id={rid} without an outstanding read"
        item = self.reads[0]
        item.rdata.append(rdata)
        last = len(item.rdata) == item.len + 1
        assert (rid, rresp, rlast) == (item.id, resp_for(item.addr), last), \
            f"read {item.addr:#x} id={item.id} beat {len(item.rdata)}: " \
            f"got rid={rid} rresp={rresp} rlast={rlast}"
        if last:
            self.reads.popleft()

    def flush(self):
        self.writes.clear()
        self.reads.clear()
        self.port.flush()


# 4. Slave model (sclk domain): a memory that answers only what it was asked
class AXISlaveModel(uvm_component):
    def build_phase(self):
        self.port = AXIPort(cocotb.top, "s")
        self.mem = {}
        self.aw = deque()
        self.w = []
        self.bursts = deque()  # complete W bursts; may arrive ahead of their AW

    async def run_phase(self):
        self.port.start({"aw": self.on_aw, "w": self.on_w, "ar": self.on_ar})

    def on_aw(self, *address):
        self.aw.append(address)
        self.respond()

    def on_w(self, wdata, wstrb, wlast):
        self.w.append((wdata, wstrb))
        if wlast:
            self.bursts.append(self.w)
            self.w = []
            self.respond()

    def respond(self):
        while self.aw and self.bursts:
            awid, awaddr, awlen, awsize, awburst = self.aw.popleft()
            beats = self.bursts.popleft()
            assert len(beats) == awlen + 1, f"AWLEN={awlen} but {len(beats)} W beats"
            if resp_for(awaddr) == OKAY:
                write_mem(self.mem, beat_addrs(awaddr, awlen, awsize, awburst), beats)
            self.port.queues["b"].put_nowait((awid, resp_for(awaddr)))

    def on_ar(self, arid, araddr, arlen, arsize, arburst):
        for i, addr in enumerate(beat_addrs(araddr, arlen, arsize, arburst)):
            self.port.queues["r"].put_nowait(
                (arid, read_mem(self.mem, addr), resp_for(araddr), int(i == arlen)))

    def flush(self):
        self.aw.clear()
        self.w.clear()
        self.bursts.clear()
        self.port.flush()


# 5. Monitor (passive, one per side; also checks the AXI rules the bridge must keep)
class AXIMonitor(uvm_monitor):
    def build_phase(self):
        self.dut = cocotb.top
        self.side = self.cdb_get("SIDE")
        self.ap = uvm_analysis_port("ap", self)
        self.flush()

    def flush(self):
        self.held = {}         # beats offered by the bridge and not yet accepted
        self.accepting = set()  # channels whose READY has been high since reset

    async def run_phase(self):
        clk = getattr(self.dut, f"{self.side}clk")
        while True:
            await RisingEdge(clk)
            if self.dut.mrst_n.value != 1 or self.dut.srst_n.value != 1:
                self.flush()
                check_outputs_low(self.dut)
                continue
            for ch, (src, _, fields) in CHANNELS.items():
                self.sample(ch, src == self.side, fields)

    def sample(self, ch, entering, fields):
        pin = {n: getattr(self.dut, f"{self.side}_{n}") for n in (f"{ch}valid", f"{ch}ready", *fields)}
        # int() raises on X or Z
        valid, ready = int(pin[f"{ch}valid"].value), int(pin[f"{ch}ready"].value)
        payload = tuple(int(pin[f].value) for f in fields) if valid else None
        if not entering:
            if ch in self.held:
                assert payload == self.held[ch], \
                    f"{self.side}_{ch}: VALID or payload changed before READY"
            self.held.pop(ch, None)
            if valid and not ready:
                self.held[ch] = payload
        if ready:
            self.accepting.add(ch)
        if valid and ready:
            self.ap.write(("in" if entering else "out", ch, payload))
        elif valid and (not entering or ch in self.accepting):
            self.ap.write(("full" if entering else "stalled", ch, None))


def check_outputs_low(dut):
    for ch, (src, dst, _) in CHANNELS.items():
        for name in (f"{dst}_{ch}valid", f"{src}_{ch}ready"):
            assert getattr(dut, name).value == 0, f"{name} is not low during reset"


# 6. Scoreboard: what enters a channel must leave it once, unchanged and in order
class AXIScoreboard(uvm_subscriber):
    def build_phase(self):
        self.flush()

    def flush(self):
        self.pending = {ch: deque() for ch in CHANNELS}
        self.entered = Counter()
        self.left = Counter()
        self.expected = Counter()

    def expect(self, items):
        """Beat counts the stimulus must produce, independent of what the monitors saw."""
        for item in items:
            if item.op_type == "WRITE":
                self.expected.update(aw=1, w=item.len + 1, b=1)
            else:
                self.expected.update(ar=1, r=item.len + 1)

    def write(self, event):
        kind, ch, payload = event
        if kind == "in":
            self.pending[ch].append(payload)
            self.entered[ch] += 1
        elif kind == "out":
            assert self.pending[ch], f"{ch}: {payload} came out but nothing went in"
            want = self.pending[ch].popleft()
            assert payload == want, f"{ch} beat {self.left[ch]}: expected {want}, got {payload}"
            self.left[ch] += 1

    def check(self):
        assert self.entered == self.expected, \
            f"beats entered {dict(self.entered)}, expected {dict(self.expected)}"
        assert self.left == self.expected, \
            f"beats delivered {dict(self.left)}, expected {dict(self.expected)}"

    def check_phase(self):
        self.check()
        self.logger.info(f"beats compared since the last reset: {dict(self.left)}")


# 7. Functional coverage: each test lists the bins it must hit
class AXICoverage(uvm_subscriber):
    def build_phase(self):
        self.bins = Counter()
        self.goals = set()

    def hit(self, *bins):
        self.bins.update(bins)

    def write(self, event):
        kind, ch, payload = event
        if kind in ("full", "stalled"):
            self.hit(f"{ch} {kind}")
        elif kind == "in" and ch in ("aw", "ar"):
            axid, _, length, _, burst = payload
            self.hit(f"{ch} id {axid}", f"{ch} burst {burst}",
                     f"{ch} len " + ("1" if length == 0 else "2-16" if length < 16 else "17-256"))
        elif kind == "in" and ch == "w":
            self.hit("w strb " + ("full" if payload[1] == 0xF else "partial"))
        elif kind == "in":
            self.hit(f"{ch} resp {payload[1 if ch == 'b' else 2]}")

    def check_phase(self):
        missed = sorted(goal for goal in self.goals if not self.bins[goal])
        assert not missed, f"coverage bins not hit: {missed}"
        self.logger.info(f"coverage: {len(self.goals)} of {len(self.goals)} required bins hit")


TRAFFIC_GOALS = {
    *(f"{ch} id {i}" for ch in ("aw", "ar") for i in range(16)),
    *(f"{ch} burst {b}" for ch in ("aw", "ar") for b in (FIXED, INCR, WRAP)),
    *(f"{ch} len {n}" for ch in ("aw", "ar") for n in ("1", "2-16", "17-256")),
    *(f"{ch} resp {r}" for ch in ("b", "r") for r in (OKAY, SLVERR, DECERR)),
    *(f"{ch} stalled" for ch in CHANNELS),
    "w strb full", "w strb partial",
}


# 8. Env & Agent Packaging
class AXIAgent(uvm_agent):
    def build_phase(self):
        self.seqr = uvm_sequencer("seqr", self)
        self.driver = AXIDriver("driver", self)

    def connect_phase(self):
        self.driver.seq_item_port.connect(self.seqr.seq_item_export)


class AXIEnv(uvm_env):
    def build_phase(self):
        self.agent = AXIAgent("agent", self)
        self.slave = AXISlaveModel("slave", self)
        self.monitors = []
        for side in ("m", "s"):
            ConfigDB().set(self, f"monitor_{side}", "SIDE", side)
            self.monitors.append(AXIMonitor(f"monitor_{side}", self))
        self.scoreboard = AXIScoreboard("scoreboard", self)
        self.coverage = AXICoverage("coverage", self)

    def connect_phase(self):
        for monitor in self.monitors:
            monitor.ap.connect(self.scoreboard.analysis_export)
            monitor.ap.connect(self.coverage.analysis_export)

    def flush(self):
        for part in (self.agent.driver, self.slave, *self.monitors, self.scoreboard):
            part.flush()


# 9. UVM Tests
class AXIBaseTest(uvm_test):
    def build_phase(self):
        self.dut = cocotb.top
        self.cfg = self.cdb_get("CFG")
        self.env = AXIEnv("env", self)

    def end_of_elaboration_phase(self):
        self.master = self.env.agent.driver
        self.slave = self.env.slave
        self.scoreboard = self.env.scoreboard
        self.coverage = self.env.coverage

    async def run_phase(self):
        self.raise_objection()
        await self.power_up()
        await self.scenario()
        await self.drain()
        self.drop_objection()

    async def power_up(self):
        """Start both clocks with every input driven, then release the resets one by one."""
        self.master.port.idle()
        self.slave.port.idle()
        resets = [self.dut.mrst_n, self.dut.srst_n]
        for rst_n in resets:
            rst_n.value = 0
        await Timer(1, unit="ns")
        mclk_ns, sclk_ns = self.cfg["clocks"]
        Clock(self.dut.mclk, mclk_ns, unit="ns").start()
        await Timer(random.randrange(int(sclk_ns * 1000)) + 1, unit="ps")
        Clock(self.dut.sclk, sclk_ns, unit="ns").start()
        random.shuffle(resets)
        for rst_n in resets:
            await self.settle(5)
            rst_n.value = 1

    async def settle(self, cycles=10):
        """Wait for a number of cycles of both clocks."""
        await ClockCycles(self.dut.mclk, cycles)
        await ClockCycles(self.dut.sclk, cycles)

    async def send(self, seq):
        await seq.start(self.env.agent.seqr)
        self.scoreboard.expect(seq.items)
        return seq.items

    async def drain(self):
        """Wait for every expected beat, then keep looking for extra ones."""
        idle, last = 0, None
        while self.scoreboard.left != self.scoreboard.expected:
            await self.settle(10)
            idle = idle + 1 if self.scoreboard.left == last else 0
            last = self.scoreboard.left.copy()
            assert idle < 50, f"traffic stopped: delivered {dict(last)}, " \
                              f"expected {dict(self.scoreboard.expected)}"
        await self.settle(20)
        self.scoreboard.check()

    async def scenario(self):
        raise NotImplementedError


class RandomTrafficTest(AXIBaseTest):
    async def scenario(self):
        self.coverage.goals |= TRAFFIC_GOALS
        await self.send(AXIRandomSeq(count=300, long_bursts=True))


class WriteReadbackTest(AXIBaseTest):
    """Data written through the bridge must be what is read back through it."""
    async def scenario(self):
        seq = AXIRandomSeq(count=80)
        writes = [item for item in await self.send(seq) if item.op_type == "WRITE"]
        await self.drain()

        golden = {}
        reads = []
        for item in writes:
            if resp_for(item.addr) == OKAY:
                write_mem(golden, item.addrs(), item.beats)
                read = AXIItem("read")
                read.op_type = "READ"
                read.id, read.addr, read.len = item.id, item.addr, item.len
                read.size, read.burst = item.size, item.burst
                reads.append(read)
        assert reads
        await self.send(AXIListSeq(items=reads))
        await self.drain()
        for read in reads:
            want = [read_mem(golden, addr) for addr in read.addrs()]
            assert read.rdata == want, f"readback at {read.addr:#x} differs"


class FifoFillTest(AXIBaseTest):
    """Each FIFO must take exactly 2^FIFO_ASIZE beats, then stall, then drain intact."""
    async def scenario(self):
        depth = 2 ** int(self.dut.FIFO_ASIZE.value)
        self.coverage.goals |= {f"{ch} full" for ch in CHANNELS}
        items = []
        for i in range(4 * depth):
            item = AXIItem("item")
            item.op_type = ("WRITE", "READ")[i % 2]
            item.id, item.addr = i % 16, i * BYTES
            item.fill_beats()
            items.append(item)

        self.master.port.valid_rate = 1.0
        self.master.port.ready_rate = 0.0
        self.slave.port.ready_rate = 0.0
        await self.send(AXIListSeq(items=items))
        await self.settle(4 * depth + 20)
        for ch in ("aw", "w", "ar"):
            assert self.scoreboard.entered[ch] == depth, \
                f"{ch} FIFO took {self.scoreboard.entered[ch]} beats, depth is {depth}"

        self.slave.port.valid_rate = 1.0
        self.slave.port.ready_rate = 1.0
        await self.settle(8 * depth + 40)
        for ch in ("b", "r"):
            assert self.scoreboard.entered[ch] == depth, \
                f"{ch} FIFO took {self.scoreboard.entered[ch]} beats, depth is {depth}"

        self.master.port.ready_rate = 1.0


class OneSidedResetTest(AXIBaseTest):
    """Pulse one reset alone. In-flight traffic is lost; nothing stale may appear later."""
    async def scenario(self):
        side, busy = self.cfg["side"], self.cfg["busy"]
        reset_bin = f"{side}rst_n {'busy' if busy else 'idle'}"
        self.coverage.goals.add(reset_bin)
        rst_n = getattr(self.dut, f"{side}rst_n")
        for width_ns in (100, 1):  # 1 ns is shorter than any clock period used
            await self.send(AXIRandomSeq(count=60 if busy else 30))
            if busy:
                await self.settle(random.randint(5, 25))
                pending = self.scoreboard.pending
                while not (any(pending[ch] for ch in ("aw", "w", "ar")) and (pending["b"] or pending["r"])):
                    await Timer(random.randint(1, 3000), unit="ps")
                    assert self.scoreboard.left != self.scoreboard.expected, "never busy"
            else:
                await self.drain()

            # Both agents drop their outstanding transactions, as README.md requires
            rst_n.value = 0
            self.env.flush()
            await Timer(1, unit="ps")
            check_outputs_low(self.dut)
            self.coverage.hit(reset_bin)
            await Timer(width_ns, unit="ns")
            rst_n.value = 1

            for _ in range(40):
                await self.settle(1)
                for ch, (_, dst, _) in CHANNELS.items():
                    assert getattr(self.dut, f"{dst}_{ch}valid").value == 0, \
                        f"{dst}_{ch}valid rose with no traffic after {side}rst_n alone"
        await self.send(AXIRandomSeq(count=30))


class ValidHeldInResetTest(AXIBaseTest):
    """An agent that keeps VALID high through the other side's reset must not lose a beat."""
    async def scenario(self):
        side = self.cfg["side"]
        other = self.master.port if side == "s" else self.slave.port
        rst_n = getattr(self.dut, f"{side}rst_n")
        other.valid_rate = 0.0  # nothing has entered the FIFOs `other` feeds
        await self.send(AXIRandomSeq(count=30))
        await self.settle(300)
        assert not any(self.scoreboard.pending.values())
        rst_n.value = 0
        other.valid_rate = 1.0
        await self.settle(20)
        for ch in other.sources:
            assert other.pin(f"{ch}valid").value == 1
            assert self.scoreboard.entered[ch] == 0
        rst_n.value = 1


# 10. Cocotb Entry
async def run(test_name, **cfg):
    ConfigDB().clear()
    ConfigDB().set(None, "*", "CFG", cfg)
    await uvm_root().run_test(test_name, keep_set={ConfigDB})


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(clocks=CLOCKS)
async def test_random_traffic(dut, clocks):
    await run("RandomTrafficTest", clocks=clocks)


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def test_write_readback(dut):
    await run("WriteReadbackTest", clocks=CLOCKS[0])


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(clocks=CLOCKS)
async def test_fifo_fill(dut, clocks):
    await run("FifoFillTest", clocks=clocks)


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(clocks=CLOCKS, side=["m", "s"], busy=[False, True])
async def test_one_sided_reset(dut, clocks, side, busy):
    await run("OneSidedResetTest", clocks=clocks, side=side, busy=busy)


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(clocks=CLOCKS, side=["m", "s"])
async def test_valid_held_in_reset(dut, clocks, side):
    await run("ValidHeldInResetTest", clocks=clocks, side=side)
