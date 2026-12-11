"""The walk's step while something heats or flows
(``simulate(active_step=)``)."""

from datetime import UTC, datetime, timedelta

import pytest

from nwp500 import sim

P = sim.site_example_params()
T0 = datetime(2026, 12, 8, 6, tzinfo=UTC)


def _scenario() -> sim.Scenario:
    """A cold tank heated over ten hours, drawn from four times."""
    return sim.Scenario(
        start=T0,
        horizon=timedelta(hours=10),
        tz="UTC",
        state=sim.HeaterState(upper_f=75.0, lower_f=62.0),
        settings=sim.Settings(
            setpoint_f=140.0, hp_lower_on_f=105.0, hp_lower_off_f=135.0
        ),
        environment=sim.Environment(ambient_f=65.0, inlet_f=55.0),
        loads=sim.Loads(
            draws=tuple(
                sim.Draw(at=T0 + timedelta(hours=h), gallons=g)
                for h, g in ((1, 10), (2.5, 15), (4, 8), (6, 20))
            )
        ),
    )


def _wh(r: sim.SimulationResult) -> float:
    return sum((p.input_wh or 0.0) + p.element_wh for p in r.points)


@pytest.fixture(scope="module")
def by_minute() -> sim.SimulationResult:
    return sim.simulate(_scenario(), P)


def test_the_default_is_a_minute(by_minute: sim.SimulationResult) -> None:
    explicit = sim.simulate(_scenario(), P, active_step=timedelta(minutes=1))
    assert explicit.points == by_minute.points
    assert [p.layers_f for p in explicit.points] == [
        p.layers_f for p in by_minute.points
    ]


@pytest.mark.parametrize(("minutes", "within"), [(2, 0.005), (5, 0.012)])
def test_a_longer_step_walks_fewer_points_to_nearly_the_same(
    by_minute: sim.SimulationResult, minutes: int, within: float
) -> None:
    r = sim.simulate(_scenario(), P, active_step=timedelta(minutes=minutes))
    assert len(r.points) < len(by_minute.points) * 1.2 / minutes
    assert _wh(r) == pytest.approx(_wh(by_minute), rel=within)
    end, ends = by_minute.points[-1], r.points[-1]
    assert ends.at == end.at
    assert ends.upper_f == pytest.approx(end.upper_f, abs=0.5)
    assert ends.lower_f == pytest.approx(end.lower_f, abs=0.5)
    assert len(r.simulation.heating) == len(by_minute.simulation.heating)


def test_a_draw_between_steps_still_falls_on_its_instant() -> None:
    """17 s past the hour is on no step's grid."""
    at = T0 + timedelta(hours=3, seconds=17)
    s = _scenario()
    s = s.model_copy(
        update={
            "loads": sim.Loads(
                draws=(*s.loads.draws, sim.Draw(at=at, gallons=12.0))
            )
        }
    )
    r = sim.simulate(s, P, active_step=timedelta(minutes=5))
    instants = {p.at for p in r.points}
    for d in s.loads.draws:
        assert d.at in instants
    # Two points at the draw's instant: the tank before it and after.
    held, drawn = (p for p in r.points if p.at == at)
    assert drawn.lower_f < held.lower_f - 1.0


@pytest.mark.parametrize(
    "step",
    [
        timedelta(0),
        timedelta(minutes=-1),
        timedelta(minutes=3),
        timedelta(minutes=20),
    ],
)
def test_a_step_that_does_not_divide_ten_minutes_is_refused(
    step: timedelta,
) -> None:
    with pytest.raises(ValueError, match="must divide the ten-minute"):
        sim.simulate(_scenario(), P, active_step=step)
