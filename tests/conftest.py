"""pytest fixtures for the li-charger regression suite."""

import pytest

from licharger import LiChargerSim


def pytest_addoption(parser):
    parser.addoption("--runslow", action="store_true",
                     help="also run tests marked slow (long virtual time)")


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "slow: minutes of wall time; needs --runslow")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--runslow"):
        return
    skip = pytest.mark.skip(reason="needs --runslow")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip)


class SimFactory:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.sims: list[LiChargerSim] = []

    def __call__(self, **kwargs) -> LiChargerSim:
        sim = LiChargerSim(self.tmp_path / f"sim{len(self.sims)}", **kwargs)
        self.sims.append(sim)
        return sim.start()


@pytest.fixture
def charger(tmp_path):
    """Factory: charger(eeprom=..., board={...}) -> running LiChargerSim.

    On teardown every simulation is checked for watchdog resets and for
    accesses to unmodelled hardware (QEMU guest_errors log)."""
    factory = SimFactory(tmp_path)
    yield factory
    problems = []
    for sim in factory.sims:
        if sim.proc and sim.proc.poll() is None:
            resets = sim.wdt_resets()
            if resets:
                problems.append(f"{sim.workdir}: {resets} watchdog resets")
        sim.stop()
        log = sim.workdir / "qemu.log"
        if log.exists() and log.read_text().strip():
            problems.append(f"{sim.workdir}: guest errors:\n"
                            f"{log.read_text()[-2000:]}")
    assert not problems, "\n".join(problems)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    factory = item.funcargs.get("charger") if hasattr(item, "funcargs") \
        else None
    if rep.when == "call" and rep.failed and isinstance(factory, SimFactory):
        for sim in factory.sims:
            rep.sections.append((f"serial console ({sim.workdir})",
                                 sim.output[-3000:]))
