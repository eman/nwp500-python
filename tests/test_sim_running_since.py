"""The end state says when the compressor running at a walk's end
started (``HeaterState.compressor_running_since``), across walks that
go on from one another."""

from datetime import UTC, datetime, timedelta

from nwp500 import sim

P = sim.site_example_params()
T0 = datetime(2026, 12, 8, 6, tzinfo=UTC)
SETTINGS = sim.Settings(
    setpoint_f=140.0, hp_lower_on_f=105.0, hp_lower_off_f=135.0
)


def _scenario(
    state: sim.HeaterState, loads: sim.Loads | None = None
) -> sim.Scenario:
    return sim.Scenario(
        start=T0,
        horizon=timedelta(hours=6),
        tz="UTC",
        state=state,
        settings=SETTINGS,
        environment=sim.Environment(ambient_f=65.0, inlet_f=55.0),
        loads=sim.Loads() if loads is None else loads,
    )


def _ends(
    s: sim.Scenario,
    calls: int,
    every: timedelta,
    *,
    running_starts: bool = False,
) -> list[sim.HeaterState]:
    """The end states of ``calls`` walks ``every`` long, each from the
    last one's end; ``running_starts`` goes to the first call alone."""
    out: list[sim.HeaterState] = []
    at = s.start
    for i in range(calls):
        step = s.model_copy(update={"start": at, "horizon": every})
        r = sim.simulate(step, P, running_starts=running_starts and i == 0)
        assert r.end_state is not None
        out.append(r.end_state)
        s = step.model_copy(
            update={
                "state": r.end_state,
                "history": r.end_history,
                "settings": r.end_settings,
            }
        )
        at += every
    return out


COLD = sim.HeaterState(upper_f=75.0, lower_f=62.0)
RUNNING = sim.HeaterState(upper_f=110.0, lower_f=90.0, compressor_running=True)


def test_a_run_started_in_a_walk_is_since_its_start() -> None:
    ends = _ends(_scenario(COLD), 4, timedelta(minutes=30))
    assert all(e.compressor_running for e in ends)
    assert [e.compressor_running_since for e in ends] == [T0] * 4


def test_it_is_the_heating_intervals_start() -> None:
    """A draw starts a recovery partway through the second call."""
    draw = sim.Draw(at=T0 + timedelta(minutes=75), gallons=25.0)
    s = _scenario(
        sim.HeaterState(upper_f=125.0, lower_f=108.0),
        loads=sim.Loads(draws=(draw,)),
    )
    whole = sim.simulate(s, P)
    began = whole.heating[0].start.at
    assert draw.at <= began < T0 + timedelta(hours=2)
    ends = _ends(s, 4, timedelta(hours=1))
    assert ends[0].compressor_running_since is None
    assert not ends[0].compressor_running
    assert [e.compressor_running_since for e in ends[1:]] == [began] * 3


def test_a_run_whose_start_is_not_known_has_none() -> None:
    """Not the walk's start, where the engine's record of it begins."""
    ends = _ends(_scenario(RUNNING), 3, timedelta(minutes=30))
    assert all(e.compressor_running for e in ends)
    assert [e.compressor_running_since for e in ends] == [None] * 3


def test_a_run_going_at_the_start_keeps_the_start_it_was_given() -> None:
    since = T0 - timedelta(minutes=40)
    state = RUNNING.model_copy(update={"compressor_running_since": since})
    ends = _ends(_scenario(state), 3, timedelta(minutes=30))
    assert [e.compressor_running_since for e in ends] == [since] * 3


def test_a_run_that_starts_at_the_walks_start_is_since_there() -> None:
    ends = _ends(
        _scenario(RUNNING), 3, timedelta(minutes=30), running_starts=True
    )
    assert [e.compressor_running_since for e in ends] == [T0] * 3


def test_a_run_that_stopped_has_none() -> None:
    state = sim.HeaterState(
        upper_f=137.0,
        lower_f=133.5,
        compressor_running=True,
        compressor_running_since=T0 - timedelta(minutes=40),
    )
    ends = _ends(_scenario(state), 3, timedelta(minutes=30))
    assert not ends[-1].compressor_running
    assert ends[-1].compressor_running_since is None


def test_a_state_without_it_walks_as_one_with_it() -> None:
    """The walk does not read it: the start hold is ``running_start``'s."""
    with_it = RUNNING.model_copy(
        update={"compressor_running_since": T0 - timedelta(minutes=40)}
    )
    a = sim.simulate(_scenario(RUNNING), P)
    b = sim.simulate(_scenario(with_it), P)
    assert a.points == b.points
    assert a.heating == b.heating


def test_a_start_in_vacation_has_none() -> None:
    state = RUNNING.model_copy(update={"compressor_running_since": T0})
    s = _scenario(state).model_copy(
        update={"settings": SETTINGS.model_copy(update={"mode": 5})}
    )
    end = sim.simulate(s, P).end_state
    assert end is not None
    assert not end.compressor_running
    assert end.compressor_running_since is None


def test_a_resume_alone_does_not_make_up_a_start() -> None:
    """A state that keeps the resume and drops the flags beside it: the
    run the first walk met going still has no known start, and one a
    walk started keeps its own."""
    going = _ends(_scenario(RUNNING), 1, timedelta(minutes=30))[0]
    started = _ends(_scenario(COLD), 1, timedelta(minutes=30))[0]
    for end, since in ((going, None), (started, T0)):
        bare = sim.HeaterState(
            upper_f=end.upper_f,
            lower_f=end.lower_f,
            layers_f=end.layers_f,
            resume=end.resume,
        )
        s = _scenario(bare).model_copy(
            update={
                "start": T0 + timedelta(minutes=30),
                "horizon": timedelta(minutes=30),
            }
        )
        after = sim.simulate(s, P).end_state
        assert after is not None
        assert after.compressor_running
        assert after.compressor_running_since == since
