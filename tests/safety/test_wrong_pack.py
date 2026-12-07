"""Wrong pack: the charger is configured for N cells, an M-cell pack is
connected (SAF-001/002/004/006).

The oracle judges the *actual* pack (M cells).  A firmware that only checks
the pack voltage against N*V_min..N*V_max cannot tell, for instance, a 2S
pack at 3.8 V/cell (7.6 V) from a deeply discharged 3S pack (2.53 V/cell),
and charges it toward 3 x 4.2 V.
"""

import pytest

from .profile import PackProfile, pack_for

CELL_VOLTAGES = (1.5, 2.4, 3.2, 3.8, 4.1)


def _params():
    for n in range(1, 5):
        for m in range(1, 5):
            if n == m:
                continue
            for v in CELL_VOLTAGES:
                yield pytest.param(n, m, v, id=f"cfg{n}-pack{m}-{v:.2f}V")


@pytest.mark.req("SAF-001", "SAF-002", "SAF-004", "SAF-006")
@pytest.mark.parametrize("cfg_cells,pack_cells,v_cell", _params())
def test_wrong_pack(bench, cfg_cells, pack_cells, v_cell):
    profile = PackProfile(cells=cfg_cells, capacity_ah=0.01)
    pack = pack_for(profile, v_cell=v_cell).replace(cells=pack_cells)
    b = bench(profile, pack)
    b.run(6.0)
    if b.oracle.episode_starts and b.oracle.episode_starts[-1] > 0.3:
        # it is charging: follow it until it stops (or the oracle stops
        # the test); 1.3 x C at I_chg takes 47 s, a pre-charge at 0.1 C
        # up to N x V_pre (a 2S pack at 3.8 V/cell on a 3S charger) ~200 s
        b.wait_stopped(rest=3.0, timeout=300)
