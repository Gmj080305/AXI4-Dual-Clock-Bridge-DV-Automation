# tb/Makefile
SIM ?= icarus
TOPLEVEL_LANG ?= verilog

# Point to ALL your Verilog directories
VERILOG_SOURCES += $(PWD)/../async_fifo/fifo.v
VERILOG_SOURCES += $(PWD)/../async_fifo/fifomem.v
VERILOG_SOURCES += $(PWD)/../async_fifo/rptr_empty.v
VERILOG_SOURCES += $(PWD)/../async_fifo/rst_sync.v
VERILOG_SOURCES += $(PWD)/../async_fifo/sync_r2w.v
VERILOG_SOURCES += $(PWD)/../async_fifo/sync_w2r.v
VERILOG_SOURCES += $(PWD)/../async_fifo/wptr_full.v
VERILOG_SOURCES += $(PWD)/../AXI_CDC_WRAPPER/AXI_CDC_Wrapper.v

# Ensure this exactly matches the module name inside AXI_CDC_Wrapper.v
TOPLEVEL = axi_cdc_wrapper

# The name of your Python test file (without the .py)
MODULE = test_axi

# FIFO depth is 2^FIFO_ASIZE. Run `make clean` when changing it.
FIFO_ASIZE ?= 4
ifeq ($(SIM),icarus)
COMPILE_ARGS += -P$(TOPLEVEL).FIFO_ASIZE=$(FIFO_ASIZE)
else ifeq ($(SIM),verilator)
EXTRA_ARGS += -GFIFO_ASIZE=$(FIFO_ASIZE)
endif

include $(shell cocotb-config --makefiles)/Makefile.sim
