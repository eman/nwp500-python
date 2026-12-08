"""Deliverable gallons along a walk's path (``sim.deliverable_along``)."""

from datetime import UTC, datetime, timedelta

import pytest

from nwp500 import sim
from nwp500.sim.delivery import deliverable

P = sim.site_example_params()
T0 = datetime(2026, 12, 8, 6, tzinfo=UTC)
OPENS = T0 + timedelta(hours=2)
CLOSES = T0 + timedelta(hours=4)


def _scenario(inlet_f: float | None = None) -> sim.Scenario:
    """A recovery under way at the start, a two-hour window from 2 h in
    expecting 51 metered gallons (60 delivered, the site's meter reading
    0.85 of a gallon), nothing drawn."""
    return sim.Scenario(
        start=T0,
        horizon=timedelta(hours=6),
        tz="UTC",
        state=sim.HeaterState(
            upper_f=118.0, lower_f=96.0, compressor_running=True
        ),
        settings=sim.Settings(
            setpoint_f=140.0, hp_lower_on_f=105.0, hp_lower_off_f=135.0
        ),
        environment=sim.Environment(ambient_f=65.0, inlet_f=inlet_f),
        loads=sim.Loads(
            windows=(
                sim.DrawWindow(start=OPENS, end=CLOSES, expected_gal=51.0),
            )
        ),
    )


@pytest.fixture(scope="module")
def walked() -> sim.SimulationResult:
    return sim.simulate(_scenario(), P)


def test_each_point_is_deliverable_on_its_layers(
    walked: sim.SimulationResult,
) -> None:
    along = sim.deliverable_along(walked, P)
    assert [at for at, _ in along] == [p.at for p in walked.points]
    for p, (_, gal) in zip(walked.points, along, strict=True):
        assert p.layers_f is not None
        assert (
            gal
            == deliverable(
                P,
                p.upper_f,
                p.lower_f,
                p.layers_f,
                inlet_f=P.draw.mains_on(p.at.date()),
            ).gal
        )


def test_a_recovery_finishing_inside_a_window_fills_it(
    walked: sim.SimulationResult,
) -> None:
    """Short at the window's onset, the tank holds the window's gallons
    by the time the recovery inside it stops."""
    (w,) = walked.windows
    (run,) = [h for h in walked.heating if h.source == "compressor"]
    assert OPENS < run.end < CLOSES
    along = dict(sim.deliverable_along(walked, P))
    assert along[OPENS] == w.deliverable_gal
    assert w.margin_gal is not None and w.margin_gal < 0.0
    assert w.expected_gal is not None
    assert along[run.end] > w.expected_gal > along[OPENS]


def test_a_given_inlet_is_the_one_met() -> None:
    measured = sim.simulate(_scenario(inlet_f=50.0), P)
    (w,) = measured.windows
    along = dict(sim.deliverable_along(measured, P, inlet_f=50.0))
    assert along[OPENS] == w.deliverable_gal
    assert along[OPENS] != dict(sim.deliverable_along(measured, P))[OPENS]
