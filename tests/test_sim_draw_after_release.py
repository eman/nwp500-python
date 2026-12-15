"""The heater's own start near a draw: the same walked whole or resumed
at the draw, and not moved by a draw that follows it."""

import math
from datetime import UTC, datetime, timedelta

import pytest
from sim_cases import peak

from nwp500 import sim

P = sim.default_params(3)
T = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
STEP = timedelta(minutes=10)


def _starts(*walks: sim.SimulationResult) -> list[datetime]:
    return sorted({h.start.at for w in walks for h in w.heating})


def _scenario(
    upper_f: float, lower_f: float, mode: int = 1, tou: bool = False
) -> sim.Scenario:
    return sim.Scenario(
        start=T,
        horizon=timedelta(hours=4),
        tz="UTC",
        state=sim.HeaterState(upper_f=upper_f, lower_f=lower_f),
        settings=sim.Settings(setpoint_f=105.0, mode=mode, hp_lower_on_f=105.0),
        environment=sim.Environment(ambient_f=60.0, inlet_f=60.0),
        schedules=peak(9, 13) if tou else sim.Schedules(),
    )


def _resumed_at(
    s: sim.Scenario, cut: datetime
) -> tuple[sim.SimulationResult, sim.SimulationResult]:
    """``s`` walked to ``cut``, and from there to its end."""
    first = sim.simulate(s.model_copy(update={"horizon": cut - s.start}), P)
    rest = s.model_copy(
        update={
            "start": first.until,
            "horizon": s.start + s.horizon - first.until,
            "state": first.end_state,
            "history": first.end_history,
            "settings": first.end_settings,
        }
    )
    return first, sim.simulate(rest, P)


@pytest.mark.parametrize(
    ("upper_f", "lower_f", "mode", "tou"),
    [
        (114.8, 70.0, 1, False),
        (115.2, 85.0, 1, False),
        (114.6, 95.0, 3, False),
        # Inside a window: the upper zone 14.4 °F under the setpoint.
        (91.0, 80.0, 1, True),
    ],
)
def test_a_draw_after_the_release_leaves_the_start(
    upper_f: float, lower_f: float, mode: int, tou: bool
) -> None:
    s = _scenario(upper_f, lower_f, mode, tou)
    alone = _starts(sim.simulate(s, P))[0]
    assert alone > T
    draw_at = T + STEP * math.ceil((alone - T) / STEP)
    assert alone < draw_at
    drawn = s.model_copy(
        update={"loads": sim.Loads(draws=(sim.Draw(at=draw_at, gallons=0.05),))}
    )
    whole = sim.simulate(drawn, P)
    assert _starts(whole)[0] == alone

    assert _starts(*_resumed_at(drawn, draw_at)) == _starts(whole)


def test_circulation_takes_the_lower_zone_to_its_trigger_gradually() -> None:
    """The start is where the lower zone crosses inside the step, not at
    its end, with a draw beginning in the run or without one, and so is
    the walk's resumed at the draw."""
    draw_at = T + timedelta(hours=1)
    run = sim.CirculationRun(
        start=draw_at - timedelta(seconds=55),
        end=draw_at + timedelta(seconds=215),
    )
    for lower_f, draws in (
        (105.5, (sim.Draw(at=draw_at, gallons=9.0, duration_s=500.0),)),
        (105.4, ()),
    ):
        s = _scenario(111.0, lower_f).model_copy(
            update={"loads": sim.Loads(draws=draws, circulation=(run,))}
        )
        whole = sim.simulate(s, P)
        start = _starts(whole)[0]
        assert run.start < start < run.end and start.second
        there = next(p for p in whole.simulation.points if p.at == start)
        assert there.lower_f == pytest.approx(105.0, abs=0.02)
        assert _starts(*_resumed_at(s, draw_at)) == _starts(whole)
