"""``_clock_network_cells`` stops at an ICG latch's data pin.

A latch on the clock network is an integrated clock gate's enable
latch: its ``EN`` carries the clock, its ``D`` the gate enable. The
logic that computes the enable, and the flops that hold it, are data,
not clock distribution. Walking ``D`` pulled every clock gate's whole
enable cone into the network, which hid clock-as-data findings there
(CDC-008) and made CDC-010 walk the fanin of every cell in it.
"""

from __future__ import annotations

from rtl_buddy_cdc.netlist import Cell, Module, Port
from rtl_buddy_cdc.rules import _bit_drivers, _clock_network_cells


def _icg_with_registered_enable() -> Module:
    cells = {
        "en_logic": Cell("en_logic", "$not", {"A": (2,), "Y": (20,)}),
        "en_ff": Cell("en_ff", "$dff", {"CLK": (1,), "D": (20,), "Q": (21,)}),
        "clk_n": Cell("clk_n", "$not", {"A": (1,), "Y": (22,)}),
        "en_latch": Cell("en_latch", "$dlatch", {"EN": (22,), "D": (21,), "Q": (23,)}),
        "gate": Cell("gate", "$and", {"A": (1,), "B": (23,), "Y": (24,)}),
        "gated_ff": Cell("gated_ff", "$dff", {"CLK": (24,), "D": (3,), "Q": (30,)}),
    }
    ports = {
        "clk": Port("clk", "input", (1,)),
        "en": Port("en", "input", (2,)),
        "d": Port("d", "input", (3,)),
        "q": Port("q", "output", (30,)),
    }
    return Module(name="icg", ports=ports, cells=cells, netnames={})


def test_icg_latch_enable_cone_is_not_clock_network() -> None:
    module = _icg_with_registered_enable()
    cells = _clock_network_cells(module, _bit_drivers(module))
    assert cells == {"gate", "en_latch", "clk_n"}
