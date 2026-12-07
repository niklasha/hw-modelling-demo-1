"""Battery objects: hot swap, chemistries, protection and the safety monitor.

The board's battery is a separate QOM object (``li-ion-battery-ecm`` or
``li-ion-battery-tremblay``) plugged in through the ``battery`` link of
/machine/charger.  The board creates /objects/battery0 (ECM, NMC) unless a
user object of that id already exists, so ``-object ...,id=battery0``
replaces the default pack.  The old ``battery-*`` board properties are
aliases for the pack in the bay.

Several tests document *findings*: unsafe handling that the unmodified
li-charger firmware does not prevent, caught by the battery's safety
monitor.  They assert what the firmware actually does today.
"""

import contextlib
import json

import pytest

from licharger.qmp import QMPError

BAT0 = "/objects/battery0"
ECM = "li-ion-battery-ecm"
TREMBLAY = "li-ion-battery-tremblay"


def pack(qom_type=ECM, **props) -> list[str]:
    """QEMU arguments that replace the default pack."""
    opts = ",".join(f"{k.replace('_', '-')}={_opt(v)}"
                    for k, v in props.items())
    return ["-object", f"{qom_type},id=battery0" + (f",{opts}" if opts
                                                    else "")]


def _opt(v) -> str:
    if isinstance(v, bool):
        return "on" if v else "off"
    return str(v)


def add_battery(sim, id_: str, qom_type: str = ECM, **props) -> str:
    sim.qmp.cmd("object-add", **{"qom-type": qom_type, "id": id_},
                **{k.replace("_", "-"): v for k, v in props.items()})
    return f"/objects/{id_}"


def safety(sim, path: str = BAT0) -> dict:
    return json.loads(sim.get("safety", path=path))


def violations(sim, path: str = BAT0) -> set[str]:
    return {c["name"] for c in safety(sim, path)["checks"] if c["violated"]}


def check(sim, name: str, path: str = BAT0) -> dict:
    return next(c for c in safety(sim, path)["checks"] if c["name"] == name)


@contextlib.contextmanager
def paused(sim):
    """Read several properties at one virtual instant."""
    sim.qmp.cmd("stop")
    try:
        yield
    finally:
        sim.qmp.cmd("cont")


# ----------------------------------------------------------------------
# the bay


def test_default_pack_and_aliases(charger):
    sim = charger(board={"battery-soc": 0.3, "battery-capacity": 3.0})
    types = {t["name"] for t in sim.qmp.cmd(
        "qom-list-types", implements="li-ion-battery", abstract=False)}
    assert types == {ECM, TREMBLAY}
    assert sim.get("battery") == BAT0
    assert sim.get("type", BAT0) == ECM
    assert sim.get("attached", BAT0) is True
    assert sim.get("chemistry", BAT0) == "nmc"

    with paused(sim):
        # The board's battery-* properties are the pack's
        assert sim.get("capacity", BAT0) == 3.0
        assert sim.get("battery-soc") == sim.get("soc", BAT0)
        assert sim.get("battery-ocv") == sim.get("ocv", BAT0)
        assert sim.get("battery-cells") == sim.get("cells", BAT0) == 1
        sim.set("ocv-offset", 0.01, BAT0)
        assert sim.get("battery-ocv-offset") == 0.01
        sim.set("battery-ocv-offset", 0)


def test_hot_swap(charger):
    sim = charger(board={"battery-soc": 0.4})
    sim.expect(r"^Charging$", 4)
    sim.run_for(6)

    spare = add_battery(sim, "spare", soc=0.6)
    assert sim.get("attached", spare) is False
    sim.inject(battery=spare)
    assert sim.get("battery") == spare
    assert sim.get("attached", spare) is True
    assert sim.get("attached", BAT0) is False

    # The charger now feeds the spare; the default pack rests
    soc0 = sim.get("soc", BAT0)
    sim.run_for(5)
    assert sim.get("charge-in", spare) > 0.5 * 4 / 3600
    assert sim.get("soc", BAT0) == soc0
    assert sim.get("current", BAT0) == 0

    # A pack in the bay cannot be deleted
    with pytest.raises(QMPError, match="eject it first"):
        sim.qmp.cmd("object-del", id="spare")

    # Ejecting is a battery removal for the firmware
    sim.inject(battery="")
    sim.expect(r"^Waiting for battery$", 5)
    assert sim.get("battery") == ""
    assert sim.get("attached", spare) is False
    with pytest.raises(QMPError, match="no battery in the bay"):
        sim.get("battery-soc")
    sim.qmp.cmd("object-del", id="spare")

    sim.inject(battery=BAT0)
    sim.expect(r"^Charging$", 6)


def test_only_batteries_fit_the_bay(charger):
    sim = charger()
    with pytest.raises(QMPError):
        sim.set("battery", "/machine/charger")
    assert sim.get("battery") == BAT0


def test_empty_bay_at_startup(charger):
    sim = charger(extra_args=["-global",
                              "li-charger-board.battery-default=off"])
    assert sim.get("battery") == ""
    assert sim.get("battery-voltage") == 0
    sim.expect(r"^Waiting for battery$", 2)
    t0 = sim.vtime()        # after the reset-time glitch on the gate pin
    sim.run_for(2)
    assert sim.gate_on_intervals(since=t0) == []

    pack_path = add_battery(sim, "late", soc=0.4)
    sim.inject(battery=pack_path)
    sim.expect(r"^Charging$", 6)
    sim.run_for(6)
    assert sim.get("battery-current") > 0.5
    assert sim.get("current", pack_path) > 0.5


def test_detached_pack_follows_its_load(charger):
    sim = charger()
    shelf = add_battery(sim, "shelf", soc=0.5, capacity=1.0,
                        load_current=0.25)
    sim.run_for(0.2)
    with paused(sim):
        t0, soc0 = sim.vtime(), sim.get("soc", shelf)
        assert sim.get("current", shelf) == pytest.approx(-0.25)
    sim.run_for(8)
    with paused(sim):
        t1, soc1 = sim.vtime(), sim.get("soc", shelf)
        v = sim.get("voltage", shelf)
        emf, r = sim.get("emf", shelf), sim.get("resistance", shelf)
    assert soc0 - soc1 == pytest.approx(0.25 * (t1 - t0) / 3600, rel=0.01)
    assert v == pytest.approx(emf - r * 0.25, abs=1e-3)


def test_tremblay_pack(charger):
    sim = charger(extra_args=pack(TREMBLAY, soc=0.4))
    assert sim.get("type", BAT0) == TREMBLAY
    ocv0 = sim.get("ocv", BAT0)
    sim.expect(r"^Charging$", 4)
    sim.run_for(8)
    assert sim.get("battery-current") == pytest.approx(1.0, abs=0.07)
    # i* follows the current with a 30 s time constant
    with paused(sim):
        i_filt = sim.get("filtered-current", BAT0)
        i = sim.get("current", BAT0)
    assert 0.05 < i_filt < i
    assert sim.get("ocv", BAT0) > ocv0
    assert safety(sim)["ok"]


# ----------------------------------------------------------------------
# thermal model


def test_charging_heats_the_cell(charger):
    sim = charger(board={"battery-soc": 0.4})
    sim.expect(r"^Charging$", 4)
    sim.run_for(6)
    with paused(sim):
        heat = sim.get("heat", BAT0)
        r = sim.get("resistance", BAT0)
        i = sim.get("current", BAT0)
        temperature = sim.get("temperature", BAT0)
    # Pulsed charging dissipates more than the average current suggests
    assert heat > 1.5 * r * i * i
    assert temperature > 25


# ----------------------------------------------------------------------
# safety monitor


def test_safety_spec_and_report(charger):
    sim = charger(board={"battery-soc": 0.4})
    spec = json.loads(sim.get("safety-spec", BAT0))
    assert spec["model"] == "li-ion-battery"
    assert spec["chemistry"] == "nmc"
    names = [c["name"] for c in spec["checks"]]
    assert len(names) == len(set(names)) == 15
    for c in spec["checks"]:
        assert c["requirements"], c["name"]
        assert c["hold_s"] >= 0
        assert {"signal", "op", "limit", "unit", "when"} <= c.keys()

    sim.expect(r"^Charging$", 4)
    sim.run_for(6)
    report = safety(sim)
    assert report["ok"] and report["violations"] == 0
    assert [c["name"] for c in report["checks"]] == names

    # A violation is recorded with its time and worst value ...
    t = sim.vtime()
    sim.set("temperature", 70, BAT0)
    sim.run_for(0.5)
    temp = check(sim, "temperature")
    assert temp["violated"] and temp["first_s"] >= t
    assert temp["worst"] >= 69
    # charging at 70 degC is also outside the charging range
    assert safety(sim)["first"] in {"temperature", "charge-temperature"}
    assert sim.get("safety-ok", BAT0) is False

    # ... until the monitor is reset
    sim.set("temperature", 25, BAT0)
    sim.set("reset-monitor", True, BAT0)
    assert safety(sim)["ok"]


def test_overvoltage_protection_trip(charger):
    """The pack's protection opens the charge switch.  The charger output
    is then unloaded and B+ jumps to the supply voltage during PWM pulses,
    which the firmware reports as over-voltage and stops."""
    sim = charger(extra_args=pack(soc=0.8, protection=True, prot_ov=4.03,
                                  prot_ov_release=3.95))
    sim.expect(r"^Charging$", 4)
    sim.run_until(lambda: sim.get("trip", BAT0) == "overvoltage", 20,
                  what="over-voltage trip")
    assert "protection-trip" in violations(sim)
    sim.expect(r"Overvolt[^\n]*ERROR$", 2)
    sim.run_for(1)
    assert sim.get("gate-duty") == 0
    assert sim.get("current", BAT0) == pytest.approx(0, abs=1e-6)
    # Still tripped: the cells rest above the release voltage
    assert sim.get("trip", BAT0) == "overvoltage"


# ----------------------------------------------------------------------
# findings: unsafe handling the firmware does not prevent


def test_finding_lfp_pack_charged_as_nmc(charger):
    """The firmware has no notion of chemistry: it charges an LFP pack
    towards 4.2 V, far past LFP's 3.65 V.  Its own surge limit (4.25 V)
    never fires; only the battery's monitor sees it."""
    sim = charger(extra_args=pack(chemistry="lfp", capacity=1.1,
                                  soc=0.998))
    sim.expect(r"^Charging$", 4)
    sim.run_until(lambda: "overvoltage" in violations(sim), 60,
                  what="LFP over-voltage")
    assert check(sim, "overvoltage")["worst"] > 3.65
    assert not sim.seen(r"ERROR")
    assert sim.status()["state"] == "Charging"


def test_finding_charging_when_hot(charger):
    """There is no thermistor: the firmware charges a 50 degC cell, above
    the 45 degC charging limit."""
    sim = charger(extra_args=pack(soc=0.4, ambient=50, temperature=50))
    sim.expect(r"^Charging$", 4)
    sim.run_for(6)
    assert sim.get("battery-current") > 0.5
    assert "charge-temperature" in violations(sim)
    assert check(sim, "charge-temperature")["worst"] >= 50


def test_finding_internal_short_unnoticed(charger):
    """An internal short heats the cell into thermal runaway.  Nothing on
    the li-charger can see the temperature, so it keeps charging."""
    sim = charger(board={"battery-soc": 0.6})
    sim.expect(r"^Charging$", 4)
    sim.run_for(4)
    sim.set("internal-short", 0.05, BAT0)
    sim.run_until(lambda: sim.get("temperature", BAT0) > 125, 40,
                  what="thermal runaway")
    found = violations(sim)
    assert {"temperature", "thermal-runaway"} <= found
    assert check(sim, "temperature")["first_s"] < \
        check(sim, "thermal-runaway")["first_s"]
    assert not sim.seen(r"ERROR")
    assert sim.get("gate-duty") > 0


def test_finding_small_cell_overstressed(charger):
    """Pre-charge is a fixed I_chrg / 10 and the PWM pulses are as high as
    the supply allows, whatever the cell: a 100 mAh cell gets 1 C of
    pre-charge (limit 0.1 C) and 33 C pulses (limit 2 C)."""
    sim = charger(board={"battery-capacity": 0.1, "battery-ocv": 2.6})
    sim.expect(r"^Charging$", 4)
    assert sim.status()["I_max"] == 100
    sim.run_for(4)
    assert {"precharge-current", "pulse-current"} <= violations(sim)
    assert check(sim, "pulse-current")["worst"] > 20


def test_finding_cut_off_pack_never_woken(charger):
    """A load drains the pack until its protection opens the discharge
    switch.  The charger then reads 0 V and waits for a battery forever:
    the firmware has no wake-up (zero-volt) charge."""
    sim = charger(extra_args=pack(soc=0.0, protection=True,
                                  load_current=0.5))
    sim.run_until(lambda: sim.get("trip", BAT0) == "undervoltage", 2,
                  what="under-voltage trip")
    sim.expect(r"^Waiting for battery$", 2)
    t0 = sim.vtime()
    sim.run_for(10)
    assert sim.get("trip", BAT0) == "undervoltage"
    assert sim.get("ocv", BAT0) > 2.4            # the cells are fine
    assert sim.get("v1") < 0.1                   # but B+ reads 0 V
    assert not sim.seen(r"^Charging$")
    assert sim.gate_on_intervals(since=t0) == []
