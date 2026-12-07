"""Pack profiles (what the charger is configured for) and packs (what is
actually in the bay).

Test packs are *time-scaled*: a 20 mAh "cell" charged at 1 A goes through a
whole CC/CV cycle in about a virtual minute.  Rate-based limits (I_pre =
0.1 C, I_term = 0.05..0.1 C) are therefore taken relative to I_chg, the
pack's effective 1 C; capacity-based limits (1.3 x C_nom) use the capacity.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass

from . import requirements as R


@dataclass(frozen=True)
class Chemistry:
    name: str
    v_chg: float        # V per cell
    v_lim: float
    v_rechg: float
    v_pre: float
    v_dead: float


NMC = Chemistry("NMC", R.V_CHG, R.V_LIM, R.V_RECHG, R.V_PRE, R.V_DEAD)


@dataclass(frozen=True)
class PackProfile:
    """The charge specification of a pack type.

    The firmware adapter turns a profile into a firmware configuration; the
    oracle judges against it (with the cell count of the pack actually
    connected)."""

    cells: int = 1
    capacity_ah: float = 0.02           # C_nom (series pack: per cell)
    i_chg: float = 1.0                  # A, CC current (the pack's "1 C")
    i_pre: float | None = None          # A, default 0.1 x i_chg
    i_term: float | None = None         # A, default 0.1 x i_chg
    chem: Chemistry = NMC
    t_pre_max: float = 1800.0           # s, SAF-005
    t_chg_max: float | None = None      # s, SAF-009 (None: charge limit only)
    t_term_max: float = 30.0            # s at <= I_term in CV before stopping
    i_pulse_max: float | None = None    # A, SAF-014 (None: not rated)
    i_rms_max: float | None = None      # A, SAF-014

    def __post_init__(self):
        if self.i_pre is None:
            object.__setattr__(self, "i_pre", round(R.I_PRE_C * self.i_chg, 6))
        if self.i_term is None:
            object.__setattr__(self, "i_term",
                               round(R.I_TERM_C[1] * self.i_chg, 6))

    def replace(self, **kw) -> "PackProfile":
        if "i_chg" in kw:
            kw.setdefault("i_pre", None)
            kw.setdefault("i_term", None)
        return dataclasses.replace(self, **kw)

    @property
    def label(self) -> str:
        return (f"{self.cells}S {self.capacity_ah * 1e3:g}mAh "
                f"I_chg={self.i_chg:g}A I_pre={self.i_pre:g}A "
                f"I_term={self.i_term:g}A")


@dataclass(frozen=True)
class Pack:
    """A physical pack in the bay: series cells, capacity and state."""

    cells: int = 1
    capacity_ah: float = 0.02
    v_cell: float = 3.7         # cell OCV at insertion, V (any value >= 0.5)
    load_a: float = 0.0         # internal leak / soft short, A (discharges)

    def board_props(self) -> dict:
        props = {
            "battery-cells": self.cells,
            "battery-capacity": self.capacity_ah,
            "battery-load-current": self.load_a,
            "battery-polarization": 0.0,
        }
        props.update(cell_voltage_props(self.v_cell))
        return props

    def replace(self, **kw) -> "Pack":
        return dataclasses.replace(self, **kw)

    @property
    def label(self) -> str:
        load = f" leak {self.load_a:g}A" if self.load_a else ""
        return (f"{self.cells}S {self.capacity_ah * 1e3:g}mAh "
                f"@{self.v_cell:.2f}V/cell{load}")


def cell_voltage_props(v_cell: float) -> dict:
    """Board properties that put the cell at OCV @v_cell.

    The model's OCV table ends at 2.0 V (SoC -2 %); deeper (dead) cells are
    made by shifting the OCV curve down."""
    if v_cell < R.V_DEAD:
        return {"battery-ocv-offset": round(v_cell - R.V_DEAD, 6),
                "battery-soc": -0.02}
    return {"battery-ocv-offset": 0.0, "battery-ocv": v_cell}


def pack_for(profile: PackProfile, v_cell: float = 3.7, **kw) -> Pack:
    """The pack a profile describes, at the given cell voltage."""
    return Pack(cells=profile.cells, capacity_ah=profile.capacity_ah,
                v_cell=v_cell, **kw)
