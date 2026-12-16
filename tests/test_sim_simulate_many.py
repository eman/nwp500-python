"""``simulate_many``: each answer ``simulate``'s own, the tank stepped
once where the alternatives step it alike."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sim_cases import peak

from nwp500 import sim
from nwp500.sim.physics import stratified as st

P = sim.site_example_params()
T0 = datetime(2026, 11, 14, 15, 40, tzinfo=UTC)
LINK = timedelta(minutes=30)
AIR = tuple(
    (T0 + timedelta(minutes=30 * i - 120), 58.0 + i * 7 % 11) for i in range(80)
)


def _scenario(
    *, lower: float = 110.0, mode: int = 1, running: bool = False, **kw: Any
) -> sim.Scenario:
    return sim.Scenario(
        start=T0,
        horizon=LINK,
        tz="UTC",
        state=sim.HeaterState(
            upper_f=lower + 8.0, lower_f=lower, compressor_running=running
        ),
        settings=sim.Settings(setpoint_f=135.0, hp_lower_on_f=121.0, mode=mode),
        environment=sim.Environment(ambient_f=AIR),
        # The peak opens inside the first link.
        schedules=peak(16, 21),
        **kw,
    )


def _alternatives(s: sim.Scenario) -> list[sim.Scenario]:
    """``s`` as it is, with settings other than where it stands, and
    with each kind of command."""

    def settings(**kw: Any) -> sim.Scenario:
        return s.model_copy(
            update={"settings": s.settings.model_copy(update=kw)}
        )

    def commands(**kw: Any) -> sim.Scenario:
        return s.model_copy(update={"commands": sim.Commands(**kw)})

    inside = s.start + timedelta(minutes=13)
    entry = s.start + timedelta(minutes=2)
    return [
        s,
        *(settings(setpoint_f=f) for f in (115.0, 125.0, 140.0, 148.0)),
        *(settings(mode=m) for m in (2, 3, 4, 5, 6)),
        commands(writes=(sim.Write(at=inside, setpoint_f=145.0),)),
        commands(writes=(sim.Write(at=inside, setpoint_f=120.0),)),
        commands(writes=(sim.Write(at=inside, mode=3),)),
        commands(power=sim.PowerCommand(on=False)),
        commands(tou_enabled=False),
        *(
            commands(
                reservations=(
                    sim.ReservationEntry(
                        enabled=True,
                        week=254,
                        hour=entry.hour,
                        minute=entry.minute,
                        mode=mode,
                        setpoint_half_c=half_c,
                    ),
                )
            )
            for mode, half_c in ((1, 100), (1, 125), (4, 120), (6, 110))
        ),
        s,
    ]


def _next(s: sim.Scenario, r: sim.SimulationResult) -> sim.Scenario:
    return s.model_copy(
        update={
            "start": r.until,
            "state": r.end_state,
            "history": r.end_history,
            "settings": r.end_settings,
        }
    )


def _counted(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """The start of each step the tank is made to take."""
    made: list[datetime] = []
    step = st._Walk._step

    def counted(self: Any, a: datetime, *args: Any) -> Any:
        made.append(a)
        return step(self, a, *args)

    monkeypatch.setattr(st._Walk, "_step", counted)
    return made


DRAWN = sim.Loads(
    draws=(
        sim.Draw(at=T0 + timedelta(minutes=5), gallons=6.0, duration_s=200.0),
        sim.Draw(at=T0 + timedelta(minutes=47), gallons=9.0),
    ),
    circulation=(
        sim.CirculationRun(
            start=T0 + timedelta(minutes=10), end=T0 + timedelta(minutes=17)
        ),
    ),
    windows=(
        sim.DrawWindow(
            start=T0 + timedelta(minutes=20),
            end=T0 + timedelta(minutes=50),
            expected_gal=12.0,
        ),
    ),
)


@pytest.mark.parametrize("mode", [1, 2, 3, 4])
@pytest.mark.parametrize(
    "case",
    [
        {"lower": 112.0},
        {"lower": 112.0, "running": True},
        {"lower": 128.0},
        {"lower": 128.0, "loads": DRAWN},
        {"lower": 133.0, "running": True, "loads": DRAWN},
    ],
    ids=["starts", "running", "idle", "drawn from", "running, drawn from"],
)
def test_each_answer_is_simulates_own(mode: int, case: dict[str, Any]) -> None:
    if mode == 2:
        case = {**case, "running": False}
    s = _scenario(mode=mode, **case)
    for k in range(4):
        asked = _alternatives(s)
        one_by_one = [sim.simulate(a, P) for a in asked]
        assert sim.simulate_many(asked, P) == one_by_one
        # On from a different alternative's end each time.
        s = _next(s, one_by_one[(5 * k + 3) % len(asked)])


def test_a_setpoint_the_tank_is_under_starts_the_heat_pump() -> None:
    """A lower setpoint written on an idle heater starts it where the
    upper zone is under that one too: the heater answers the write, where
    the setpoint in force, written before, starts nothing."""
    state = sim.HeaterState(upper_f=124.0, lower_f=119.0)
    s = _scenario().model_copy(
        update={
            "state": state,
            "settings": sim.Settings(
                setpoint_f=135.0, hp_lower_on_f=110.0, mode=1
            ),
            "schedules": sim.Schedules(),
        }
    )
    s = _next(s, sim.simulate(s, P))
    assert s.state.compressor_running is False
    lower = s.model_copy(
        update={"settings": s.settings.model_copy(update={"setpoint_f": 130.0})}
    )
    as_is, written = sim.simulate_many([s, lower], P)
    assert not as_is.simulation.heating
    assert written.simulation.heating
    assert written == sim.simulate(lower, P)


def test_alternatives_that_walk_alike_step_the_tank_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Heating from here to past the end, whatever the target above it.
    s = _scenario(lower=100.0, running=True).model_copy(
        update={"schedules": sim.Schedules()}
    )
    s = _next(s, sim.simulate(s, P))
    higher = [
        s.model_copy(
            update={"settings": s.settings.model_copy(update={"setpoint_f": f})}
        )
        for f in (138.0, 142.0, 146.0)
    ]
    made = _counted(monkeypatch)
    sim.simulate(s, P)
    alone = len(made)
    assert alone
    made.clear()
    answers = sim.simulate_many([s, *higher], P)
    assert len(made) == alone
    ends = [r.end_settings.setpoint_f for r in answers if r.end_settings]
    assert len(set(ends)) == 4


def test_scenarios_that_share_nothing_are_answered_too() -> None:
    s = _scenario(loads=DRAWN)
    others = [
        s,
        s.model_copy(update={"start": T0 + timedelta(minutes=7)}),
        s.model_copy(update={"horizon": timedelta(minutes=50)}),
        s.model_copy(update={"loads": sim.Loads()}),
        s.model_copy(update={"environment": sim.Environment(ambient_f=40.0)}),
        s.model_copy(
            update={
                "environment": sim.Environment(ambient_f=AIR, humidity=50.0)
            }
        ),
        s.model_copy(
            update={"environment": sim.Environment(ambient_f=AIR, inlet_f=48.0)}
        ),
    ]
    assert sim.simulate_many(others, P) == [sim.simulate(a, P) for a in others]
    assert sim.simulate_many([], P) == []


@pytest.mark.parametrize("first", [0, 1, 2])
def test_circulation_known_for_less_of_the_span_is_not_shared(
    first: int,
) -> None:
    """The same runs, known until before them, past them, or not said."""
    s = _scenario(lower=128.0, loads=DRAWN)
    asked = [
        s.model_copy(
            update={
                "loads": DRAWN.model_copy(
                    update={"circulation_known_until": until}
                )
            }
        )
        for until in (T0 + timedelta(minutes=5), T0 + 2 * LINK, None)
    ]
    asked = asked[first:] + asked[:first]
    answers = sim.simulate_many(asked, P)
    assert answers == [sim.simulate(a, P) for a in asked]
    assert len({r.points[-1].lower_f for r in answers}) == 2


def _four_minutes(_since_stop: float | None) -> float:
    return 4.0


def test_the_keyword_inputs_are_simulates() -> None:
    s = _scenario(lower=112.0, running=True, loads=DRAWN)
    kw: dict[str, Any] = {
        "withheld_windows": (
            (T0 + timedelta(minutes=8), T0 + timedelta(minutes=19)),
        ),
        "tou_windows_in_force": ((T0 + LINK / 2, T0 + 3 * LINK),),
        "inlet_measured": True,
        "start_hold": _four_minutes,
        "running_hold": 3.0,
        "running_starts": True,
        "running_since": T0,
        "commands_until": T0 + timedelta(hours=9),
        "active_step": timedelta(minutes=2),
    }
    asked = _alternatives(s)
    assert sim.simulate_many(asked, P, **kw) == [
        sim.simulate(a, P, **kw) for a in asked
    ]


def test_it_raises_what_simulate_raises() -> None:
    s = _scenario()
    bad = s.model_copy(
        update={
            "commands": sim.Commands(
                writes=(sim.Write(at=T0, setpoint_f=200.0),)
            )
        }
    )
    with pytest.raises(ValueError, match="outside the range"):
        sim.simulate_many([s, bad], P)
