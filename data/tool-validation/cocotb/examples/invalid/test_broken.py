import cocotb

@cocotb.test()
async def never_runs(dut):
    assert False
