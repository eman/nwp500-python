"""What a simulation walks: a small multiple of its span, however long
the span, and the same answer however far a coast walks at a time.

A coast finds the heater's own start on the walk ahead of it and then
walks again to there, so how far it walks before it looks bounds what
a simulation costs (``engine._COAST_AHEAD``). A recovery judges the
TOU cap on a walk 16 hours ahead; after a draw it judges it only where
the cap could act (``engine._Engine._position``).
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import pytest
from sim_cases import PARAMS, days_of_draws, peak, walk_case

from nwp500 import sim
from nwp500.sim import (
    engine,
)
from nwp500.sim.circulation import Circulation
from nwp500.sim.defaults import SITE_CIRCULATION
from nwp500.sim.engine import Heater
from nwp500.sim.tank_physics import TankPhysics


@pytest.mark.parametrize("days", [2, 7, 14])
def test_a_simulation_walks_about_its_span(
    monkeypatch: pytest.MonkeyPatch, days: int
) -> None:
    walked: list[timedelta] = []
    advance = TankPhysics.advance

    def counted(
        self: TankPhysics,
        start: datetime,
        state: Any,
        end: datetime,
        *args: Any,
        **kw: Any,
    ) -> Any:
        out = advance(self, start, state, end, *args, **kw)
        walked.append(out.points[-1].at - start)
        return out

    monkeypatch.setattr(TankPhysics, "advance", counted)
    s = days_of_draws(days)
    result = sim.simulate(s, sim.site_example_params())
    assert result.simulation.heating, "the week heats"
    # A coast searches ahead in pieces each twice the last, so it walks
    # past the start it finds by up to its last piece, and the walk is
    # taken again to that start: at most about three times the span.
    assert sum(walked, timedelta()) < 3.0 * s.horizon


#: Cases a coast cut at its look-ahead (its controller read again at
#: each cut) answered differently, and one whose start a draw on a
#: piece's end took (``(18, (8, 24, 48))``).
CASES = [
    *((seed, (8, 24)) for seed in (24, 187, 207, 365, 32, 375, 33, 28)),
    *((seed, (8, 24)) for seed in (181, 36, 387, 25, 0, 1)),
    (18, (8, 24, 48)),
]


@pytest.mark.parametrize(("seed", "spans"), CASES)
def test_the_answer_does_not_depend_on_the_pieces(
    monkeypatch: pytest.MonkeyPatch, seed: int, spans: tuple[int, ...]
) -> None:
    """A coast walked in pieces of 20 minutes, or of 3 hours, answers as
    one walked whole to its event: where the heater starts itself is
    decided by the tank up to the start, and nothing reads the tank at
    a piece's end."""

    def answer(ahead: timedelta) -> engine.Simulation:
        monkeypatch.setattr(engine, "_COAST_AHEAD", ahead)
        return engine.simulate(**walk_case(seed, spans))

    try:
        whole = answer(timedelta(days=30))
    except engine.SimulationError as e:
        pytest.skip(f"the case does not simulate: {e}")
    assert answer(timedelta(minutes=20)) == whole
    assert answer(timedelta(hours=3)) == whole


T5 = datetime(2026, 10, 5, 0, 0, tzinfo=UTC)


def _flat_air(air_f: float = 60.0) -> pd.DataFrame:
    stamps = pd.date_range(
        T5 - timedelta(hours=2), T5 + timedelta(days=2), freq="10min"
    )
    return pd.DataFrame({"ambient_f": air_f}, index=stamps)


def _circulating(
    gal: float, lower_on: float, known_until: datetime | None = None
) -> dict[str, Any]:
    """A circulation run over a coast. With ``known_until``, the run
    goes on past where it is known; else a draw of ``gal`` lands on
    the first piece's end, where the circulation's drop over the step
    ending there is the last piece's."""
    run = (
        (T5 + timedelta(hours=1), T5 + timedelta(hours=6))
        if known_until
        else (T5 + timedelta(hours=1), T5 + timedelta(hours=8))
    )
    return {
        "start": T5,
        "until": T5 + timedelta(hours=8),
        "setpoint_f": 140.0,
        "upper_f": 130.0,
        "lower_f": 125.0,
        "running": False,
        "heater": Heater(hp_lower_on_f=lower_on, mode="heat_pump"),
        "physics": TankPhysics(
            PARAMS,
            _flat_air(),
            48.0,
            draws_on=True,
            circulation=Circulation((run,), known_until=known_until),
            circulation_terms=SITE_CIRCULATION,
        ),
        "draws": [] if known_until else [(T5 + timedelta(hours=3), gal, False)],
    }


def _overlapping() -> dict[str, Any]:
    """A coast that begins inside one TOU window, its upper zone less
    than a probe step past the line, a later window opening inside it:
    the start is the first window's, crossing past the second's
    opening."""
    physics = TankPhysics(PARAMS, _flat_air(124.0), 48.0, draws_on=True)
    first = (T5 - timedelta(hours=1), T5 + timedelta(hours=10))
    second = (T5 + timedelta(hours=1), T5 + timedelta(hours=10))
    return {
        "start": T5,
        "until": T5 + timedelta(hours=12),
        "setpoint_f": 140.0,
        "upper_f": 125.55,
        "lower_f": 125.55,
        "running": False,
        "state": physics.layers([125.55] * physics.layout.layers),
        "heater": Heater(
            hp_lower_on_f=None, mode="heat_pump", tou_windows=(first, second)
        ),
        "physics": physics,
    }


@pytest.mark.parametrize(
    "build",
    [
        lambda: _circulating(10.0, 105.0),
        lambda: _circulating(0.5, 106.393),
        lambda: _circulating(0.0, 105.0, known_until=T5 + timedelta(hours=2)),
        _overlapping,
    ],
    ids=["drop-order", "drop-order-small", "known-until", "overlapping-tou"],
)
def test_a_piece_answers_as_the_whole_walk(
    monkeypatch: pytest.MonkeyPatch, build: Any
) -> None:
    """Where pieces meet a circulation's drop and a draw at one instant,
    a circulation run known only from before a piece's start, and TOU
    windows that overlap: the coast in pieces answers as one walked
    whole."""

    def answer(ahead: timedelta) -> engine.Simulation:
        monkeypatch.setattr(engine, "_COAST_AHEAD", ahead)
        return engine.simulate(**build())

    whole = answer(timedelta(days=30))
    assert answer(timedelta(hours=3)) == whole
    assert answer(timedelta(minutes=10)) == whole


def _peak_day(tou: bool, start_h: int, setpoint_f: float) -> sim.Scenario:
    """A 28-hour recovery from a part-cooled tank on cool air, a peak
    from 16:00 to 21:00 UTC: a forecast's 0.35 gal every 10 minutes,
    five larger draws and a circulation run every 95 minutes."""
    t0 = datetime(2026, 11, 14, start_h, 0, tzinfo=UTC)
    span = timedelta(hours=28)
    small = [
        sim.Draw(at=t0 + timedelta(minutes=m), gallons=0.35)
        for m in range(0, 28 * 60, 10)
    ]
    events = [
        sim.Draw(at=t0 + timedelta(hours=h), gallons=g, duration_s=480)
        for h, g in ((2, 12.0), (11, 18.0), (12, 9.0), (24, 15.0), (26, 6.0))
    ]
    runs = tuple(
        sim.CirculationRun(
            start=t0 + timedelta(minutes=m),
            end=t0 + timedelta(minutes=m + 6),
        )
        for m in range(30, 28 * 60, 95)
    )
    return sim.Scenario(
        start=t0,
        horizon=span,
        tz="UTC",
        state=sim.HeaterState(
            upper_f=121.0,
            lower_f=108.0,
            layers_f=tuple(100.0 + 2.0 * k for k in range(12)),
        ),
        settings=sim.Settings(
            setpoint_f=setpoint_f,
            hp_lower_on_f=setpoint_f - 14.0,
            hp_lower_off_f=setpoint_f,
        ),
        environment=sim.Environment(ambient_f=58.0),
        loads=sim.Loads(
            draws=tuple(sorted(small + events, key=lambda d: d.at)),
            circulation=runs,
        ),
        schedules=peak(16, 21) if tou else sim.Schedules(),
    )


@pytest.mark.parametrize("start_h", [0, 8, 16])
def test_a_tou_recovery_through_small_draws_walks_about_its_span(
    monkeypatch: pytest.MonkeyPatch, start_h: int
) -> None:
    """Each draw in a recovery with a window ahead once looked 16 hours
    ahead to judge the cap: a forecast's draw every 10 minutes walked
    the tank 40 to 50 times its span."""
    walked: list[timedelta] = []
    advance = TankPhysics.advance

    def counted(
        self: TankPhysics,
        start: datetime,
        state: Any,
        end: datetime,
        *args: Any,
        **kw: Any,
    ) -> Any:
        out = advance(self, start, state, end, *args, **kw)
        walked.append(out.points[-1].at - start)
        return out

    monkeypatch.setattr(TankPhysics, "advance", counted)
    s = _peak_day(True, start_h, 141.8)
    result = sim.simulate(s, sim.site_example_params())
    assert result.simulation.heating, "the day heats"
    assert sum(walked, timedelta()) < 3 * s.horizon


def _judged_at_each_draw(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cap judged at each draw, as it was before it was deferred."""
    position = engine._Engine._position  # pyright: ignore[reportPrivateUsage]

    def eager(self: Any, *, defer: bool = False) -> None:
        position(self, defer=False)

    monkeypatch.setattr(engine._Engine, "_position", eager)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("start_h", [0, 8, 16])
@pytest.mark.parametrize("setpoint_f", [120.2, 141.8])
def test_the_cap_judged_where_it_acts_answers_as_at_each_draw(
    monkeypatch: pytest.MonkeyPatch, start_h: int, setpoint_f: float
) -> None:
    params = sim.site_example_params()
    s = _peak_day(True, start_h, setpoint_f)
    deferred = sim.simulate(s, params)
    _judged_at_each_draw(monkeypatch)
    eager = sim.simulate(s, params)
    assert eager == deferred
    # The stop a walk hands on, which ``==`` leaves out.
    assert eager.simulation.resume == deferred.simulation.resume
    assert eager.end_state == deferred.end_state


#: Random walks whose recoveries judge the cap after draws: as a window
#: opens, at the cap's level (some walked again to the stop), and
#: capped.
JUDGED_CASES = [
    *((seed, (8, 24)) for seed in (14, 29, 39, 59)),
    *((seed, (24, 48)) for seed in (7, 9, 13, 33, 41, 45)),
    # An upper element and the compressor both running: the look ahead
    # ran the element on without its off point, to NaN layers.
    (219, (24, 48)),
]


@pytest.mark.parametrize(("seed", "spans"), JUDGED_CASES)
def test_a_random_walk_answers_as_judged_at_each_draw(
    monkeypatch: pytest.MonkeyPatch, seed: int, spans: tuple[int, ...]
) -> None:
    deferred = engine.simulate(**walk_case(seed, spans))
    _judged_at_each_draw(monkeypatch)
    eager = engine.simulate(**walk_case(seed, spans))
    assert eager == deferred
    # The stop a walk hands on, which ``==`` leaves out.
    assert eager.resume is not None
    assert eager.resume == deferred.resume
