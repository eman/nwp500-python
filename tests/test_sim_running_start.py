"""A walk started with the compressor already running
(``sim.running_start``)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from nwp500 import sim

T0 = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)


def _params() -> sim.HeaterParams:
    """The site's heater with a hold in each band of time off: 30 min
    after under 15 min off, 20 under 60, 10 under 180, 5 under 720, and
    2 from 720 on or with no stop known."""
    p = sim.site_example_params()
    return replace(
        p,
        compressor=replace(
            p.compressor,
            start_hold_after_min=(15.0, 60.0, 180.0, 720.0),
            start_hold_min=(30.0, 20.0, 10.0, 5.0, 2.0),
        ),
    )


def _scenario(
    *, running: bool = True, stopped_at: datetime | None = None
) -> sim.Scenario:
    return sim.Scenario(
        start=T0,
        horizon=timedelta(hours=4),
        tz="UTC",
        state=sim.HeaterState(
            upper_f=125.0, lower_f=100.0, compressor_running=running
        ),
        settings=sim.Settings(setpoint_f=140.0, hp_lower_off_f=135.0),
        history=sim.History(compressor_stopped_at=stopped_at),
        environment=sim.Environment(ambient_f=65.0),
    )


def test_a_run_inside_its_hold_keeps_the_rest() -> None:
    # Off 90 min before it: a 10 min hold, 4 of it had by the start.
    s = _scenario(stopped_at=T0 - timedelta(minutes=94))
    got = sim.running_start(s, _params(), T0 - timedelta(minutes=4))
    assert got == sim.RunningStart(
        running_hold=6.0, running_since=T0 - timedelta(minutes=4)
    )


def test_a_run_older_than_its_hold_heats() -> None:
    s = _scenario(stopped_at=T0 - timedelta(minutes=130))
    got = sim.running_start(s, _params(), T0 - timedelta(minutes=40))
    assert got == sim.RunningStart(
        running_hold=0.0, running_since=T0 - timedelta(minutes=40)
    )


def test_a_run_started_at_the_walk_starts_there() -> None:
    # Off 10 min: the first band's 30 min, all of it to come.
    s = _scenario(stopped_at=T0 - timedelta(minutes=10))
    got = sim.running_start(s, _params(), T0)
    assert got == sim.RunningStart(
        running_hold=30.0, running_starts=True, running_since=T0
    )


def test_no_stop_known_takes_the_longest_band() -> None:
    got = sim.running_start(_scenario(), _params(), T0 - timedelta(minutes=1))
    assert got == sim.RunningStart(
        running_hold=1.0, running_since=T0 - timedelta(minutes=1)
    )


def test_an_unknown_run_start_heats() -> None:
    s = _scenario(stopped_at=T0 - timedelta(minutes=10))
    assert sim.running_start(s, _params(), None) == sim.RunningStart()


def test_no_compressor_running_has_no_hold() -> None:
    s = _scenario(running=False, stopped_at=T0 - timedelta(minutes=10))
    assert sim.running_start(s, _params(), T0) == sim.RunningStart()


def test_a_run_after_the_walks_start_is_refused() -> None:
    with pytest.raises(ValueError, match="after the walk's start"):
        sim.running_start(_scenario(), _params(), T0 + timedelta(minutes=1))


def test_a_stop_after_the_run_started_is_refused() -> None:
    s = _scenario(stopped_at=T0 - timedelta(minutes=2))
    with pytest.raises(ValueError, match="after the run started"):
        sim.running_start(s, _params(), T0 - timedelta(minutes=5))


def test_its_arguments_are_simulates() -> None:
    """The walk it gives is the one walked with the two passed by hand:
    the hold left delays the run's heat."""
    p = _params()
    s = _scenario(stopped_at=T0 - timedelta(minutes=94))
    start = sim.running_start(s, p, T0 - timedelta(minutes=4))
    walked = sim.simulate(s, p, **start.kwargs())
    by_hand = sim.simulate(s, p, running_hold=6.0, running_starts=False)
    assert walked.points == by_hand.points
    heating = sim.simulate(s, p)
    first = next(
        h for h in walked.simulation.heating if h.source == "compressor"
    )
    free = next(
        h for h in heating.simulation.heating if h.source == "compressor"
    )
    assert first.end > free.end
