"""The heat a tank holds above the line (``sim.stored_kwh``)."""

import pytest

from nwp500 import sim
from nwp500.sim.physics.water import btu_per_gal_f
from nwp500.sim.units import BTU_PER_WH

P = sim.site_example_params()
LAYERS = P.tank.layers
LAYER_GAL = P.tank.volume_gal / LAYERS


def _kwh_per_gal(low_f: float, high_f: float, steps: int = 200) -> float:
    """A gallon's heat from ``low_f`` to ``high_f``, kWh: its heat per °F
    integrated by Simpson's rule."""
    h = (high_f - low_f) / steps
    total = btu_per_gal_f(low_f) + btu_per_gal_f(high_f)
    for k in range(1, steps):
        total += (4 if k % 2 else 2) * btu_per_gal_f(low_f + k * h)
    return total * h / 3.0 / BTU_PER_WH / 1000.0


def _state(*layers: float) -> sim.HeaterState:
    return sim.HeaterState(
        upper_f=layers[-2], lower_f=layers[LAYERS // 2], layers_f=layers
    )


def test_a_hot_tank_holds_every_gallon_above_the_line() -> None:
    got = sim.stored_kwh(P, _state(*(140.0,) * LAYERS))
    want = P.tank.volume_gal * _kwh_per_gal(105.0, 140.0)
    assert got == pytest.approx(want, rel=1e-4)
    assert got == pytest.approx(5.34, abs=0.01)


def test_a_depleted_tank_holds_none() -> None:
    assert sim.stored_kwh(P, _state(*(100.0,) * LAYERS)) == 0.0


def test_a_stratified_tank_holds_its_layers_above_the_line() -> None:
    # The bottom half at the mains, the top half 130 to 140 degF.
    top = [130.0 + 2.0 * k for k in range(LAYERS // 2)]
    layers = (60.0,) * (LAYERS // 2) + tuple(top)
    got = sim.stored_kwh(P, _state(*layers))
    want = sum(LAYER_GAL * _kwh_per_gal(105.0, t) for t in top)
    assert got == pytest.approx(want, rel=1e-4)


def test_the_line_given_is_the_one_counted() -> None:
    state = _state(*(140.0,) * LAYERS)
    got = sim.stored_kwh(P, state, line_f=120.0)
    assert got == pytest.approx(
        P.tank.volume_gal * _kwh_per_gal(120.0, 140.0), rel=1e-4
    )
    assert sim.stored_kwh(P, state, line_f=140.0) == 0.0


def test_without_layers_it_reads_the_probes_profile() -> None:
    """The profile two probes stand for (``stratified.estimate``), as
    ``deliverable`` reads them."""
    from nwp500.sim.physics import stratified as st

    probes = sim.HeaterState(upper_f=138.0, lower_f=120.0)
    lay = st.layout(P)
    profile = st.mix(
        st.estimate(lay, 138.0, 120.0, P.draw.inlet_temp_f)
    ).layers_f
    assert sim.stored_kwh(P, probes) == pytest.approx(
        sum(LAYER_GAL * _kwh_per_gal(105.0, t) for t in profile if t > 105.0),
        rel=1e-4,
    )


def test_a_walks_end_is_priced() -> None:
    """A walk that heats leaves more above the line than it started
    with."""
    from datetime import UTC, datetime, timedelta

    start = sim.HeaterState(upper_f=120.0, lower_f=95.0)
    s = sim.Scenario(
        start=datetime(2026, 12, 8, 6, tzinfo=UTC),
        horizon=timedelta(hours=6),
        tz="UTC",
        state=start,
        settings=sim.Settings(
            setpoint_f=140.0, hp_lower_on_f=105.0, hp_lower_off_f=135.0
        ),
        environment=sim.Environment(ambient_f=65.0),
    )
    end = sim.simulate(s, P).end_state
    assert end is not None and end.layers_f is not None
    assert sim.stored_kwh(P, end) > sim.stored_kwh(P, start) + 1.0


def test_net_is_the_plain_figure_with_no_layer_under_the_line() -> None:
    layers = tuple(106.0 + 3.0 * i for i in range(LAYERS))
    state = _state(*layers)
    assert sim.stored_kwh(P, state, net=True) == sim.stored_kwh(P, state)


def test_net_is_below_zero_for_a_tank_under_the_line() -> None:
    """A tank all at 90 °F is short of the line by every gallon's heat
    from 90 to 105 °F, where the plain figure reads none."""
    state = _state(*(90.0,) * LAYERS)
    assert sim.stored_kwh(P, state) == 0.0
    assert sim.stored_kwh(P, state, net=True) == pytest.approx(
        -P.tank.volume_gal * _kwh_per_gal(90.0, 105.0), rel=1e-6
    )


def test_net_adds_up_layer_by_layer() -> None:
    """Half the tank at 135 °F over half at 75 °F: what the warm half
    holds less what the cold half is short."""
    half = LAYERS // 2
    state = _state(*(75.0,) * half, *(135.0,) * (LAYERS - half))
    warm = (LAYERS - half) * LAYER_GAL * _kwh_per_gal(105.0, 135.0)
    short = half * LAYER_GAL * _kwh_per_gal(75.0, 105.0)
    assert sim.stored_kwh(P, state) == pytest.approx(warm, rel=1e-6)
    assert sim.stored_kwh(P, state, net=True) == pytest.approx(
        warm - short, rel=1e-6
    )


def test_net_takes_a_line_of_its_own() -> None:
    state = _state(*(120.0,) * LAYERS)
    assert sim.stored_kwh(P, state, line_f=120.0, net=True) == 0.0
    assert sim.stored_kwh(P, state, line_f=140.0, net=True) < 0.0
