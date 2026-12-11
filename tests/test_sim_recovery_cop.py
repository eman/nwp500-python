"""What a kWh of electricity leaves in the tank over a recovery
(``sim.recovery_cop``)."""

from datetime import UTC, datetime

import pytest

from nwp500 import sim
from nwp500.sim.api import RECOVERY_HORIZON
from nwp500.sim.physics import stratified
from nwp500.sim.result import heatings
from nwp500.sim.units import BTU_PER_WH

P = sim.site_example_params()
T0 = datetime(2026, 12, 8, 6, tzinfo=UTC)
SETTINGS = sim.Settings(
    setpoint_f=140.0, hp_lower_on_f=105.0, hp_lower_off_f=135.0
)
AT_TRIGGER = sim.HeaterState(upper_f=125.0, lower_f=104.5)


def _air(ambient_f: float) -> sim.Environment:
    return sim.Environment(ambient_f=ambient_f, inlet_f=55.0)


def _by_hand(state: sim.HeaterState, ambient_f: float) -> float:
    """The tank's gain over the first heating of ``simulate``'s walk,
    over the electricity of the intervals in it."""
    r = sim.simulate(
        sim.Scenario(
            start=T0,
            horizon=RECOVERY_HORIZON,
            tz="UTC",
            state=state,
            settings=SETTINGS,
            environment=_air(ambient_f),
        ),
        P,
    )
    heating = heatings(r.simulation)[0]
    lay = stratified.layout(P)
    heat: list[float] = []
    for p in r.points:
        if heating.start <= p.at <= heating.end:
            assert p.layers_f is not None
            tank = stratified.TankState(tuple(p.layers_f))
            heat.append(stratified.energy_btu(lay, tank))
    wh = heating.input_wh
    assert wh is not None
    assert wh > 0.0
    return (heat[-1] - heat[0]) / BTU_PER_WH / wh


def test_a_heat_pump_recovery() -> None:
    got = sim.recovery_cop(AT_TRIGGER, SETTINGS, _air(65.0), P, at=T0)
    r = sim.recovery(AT_TRIGGER, SETTINGS, _air(65.0), P, at=T0)
    assert r.interval is not None
    assert r.interval.start.source == "compressor"
    assert got is not None
    assert got == pytest.approx(_by_hand(AT_TRIGGER, 65.0), rel=1e-12)
    assert 2.0 < got < 4.5


def test_warmer_air_gives_more() -> None:
    cool = sim.recovery_cop(AT_TRIGGER, SETTINGS, _air(45.0), P, at=T0)
    warm = sim.recovery_cop(AT_TRIGGER, SETTINGS, _air(90.0), P, at=T0)
    assert cool is not None
    assert warm is not None
    assert cool < warm


def test_in_air_too_cold_for_the_heat_pump_the_elements_count() -> None:
    got = sim.recovery_cop(AT_TRIGGER, SETTINGS, _air(20.0), P, at=T0)
    r = sim.recovery(AT_TRIGGER, SETTINGS, _air(20.0), P, at=T0)
    assert r.interval is not None
    assert r.interval.start.source == "element"
    assert got is not None
    assert got == pytest.approx(_by_hand(AT_TRIGGER, 20.0), rel=1e-12)
    # An element's heat, less the jacket's loss meanwhile.
    assert 0.9 < got < 1.0


def test_no_heating_is_none() -> None:
    hot = sim.HeaterState(upper_f=139.0, lower_f=137.0)
    assert sim.recovery_cop(hot, SETTINGS, _air(65.0), P, at=T0) is None
    assert (
        sim.recovery_cop(
            AT_TRIGGER,
            SETTINGS.model_copy(update={"mode": 5}),
            _air(65.0),
            P,
            at=T0,
        )
        is None
    )
