"""What a simulation walks: a small multiple of its span, however long
the span, and the same answer however far a coast walks at a time.

A coast finds the heater's own start on the walk ahead of it and then
walks again to there, so how far it walks before it looks bounds what
a simulation costs (``engine._COAST_AHEAD``). A recovery judges the
TOU cap on a walk 16 hours ahead, only where the cap could act
(``engine._Engine._position``), in that walk or one going on from it.
"""

import dataclasses
import json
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
from nwp500.sim.params import ControllerParams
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


def _but_the_resume(result: sim.SimulationResult) -> sim.SimulationResult:
    """``result`` without its end state's resume, which says whether the
    stop is judged yet."""
    assert result.end_state is not None
    return dataclasses.replace(
        result, end_state=result.end_state.model_copy(update={"resume": None})
    )


def _layers(walk: engine.Simulation) -> list[tuple[float, ...] | None]:
    """The tank's layers along ``walk``, which ``==`` leaves out."""
    return [p.layers_f for p in walk.points]


def _judged_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cap judged at each start, write and draw, as it was before it
    was deferred."""
    position = engine._Engine._position  # pyright: ignore[reportPrivateUsage]

    def eager(self: Any) -> None:
        position(self)
        if self.pending is not None:
            self._settle(self.cycle)

    monkeypatch.setattr(engine._Engine, "_position", eager)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("start_h", [0, 8, 16])
@pytest.mark.parametrize("setpoint_f", [120.2, 141.8])
def test_the_cap_judged_where_it_acts_answers_as_at_each_draw(
    monkeypatch: pytest.MonkeyPatch, start_h: int, setpoint_f: float
) -> None:
    params = sim.site_example_params()
    s = _peak_day(True, start_h, setpoint_f)
    deferred = sim.simulate(s, params)
    _judged_at_once(monkeypatch)
    eager = sim.simulate(s, params)
    assert _but_the_resume(eager) == _but_the_resume(deferred)
    assert _layers(eager.simulation) == _layers(deferred.simulation)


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
    _judged_at_once(monkeypatch)
    eager = engine.simulate(**walk_case(seed, spans))
    assert eager == deferred
    assert _layers(eager) == _layers(deferred)


#: A recovery from 90 °F at 08:00 to 140 °F, as ``_links`` walks it:
#: the TOU window's opening and closing hours, the mode, the writes and
#: draws, and the withheld window, in minutes from the start.
RECOVERIES: dict[str, dict[str, Any]] = {
    "opens-inside-a-link": {"window": (135, 375)},
    "opens-at-a-links-edge": {"window": (120, 360)},
    "opens-past-the-chain": {"window": (14 * 60, 16 * 60)},
    "level-before-the-window": {"window": (365, 480)},
    "level-before-an-edge": {"window": (360, 480)},
    "level-inside-the-window": {"window": (60, 900)},
    "level-after-the-window": {"window": (10, 40)},
    "at-the-level-in-the-window": {"window": (0, 120), "lower_f": 138.5},
    "write": {"window": (200, 500), "writes": ((95, 125.0), (150, 145.0))},
    "draws": {"window": (200, 500), "draws": ((40, 8.0), (130, 5.0))},
    "withheld": {"window": (200, 500), "withheld": (70, 160)},
    "element": {"window": (200, 500), "mode": "high_demand"},
    "element-after-a-draw": {
        "window": (240, 500),
        "mode": "energy_saver",
        "draws": ((65, 30.0),),
    },
}


def _links(
    every: timedelta | None,
    *,
    window: tuple[int, int],
    lower_f: float = 90.0,
    mode: Any = "heat_pump",
    writes: tuple[tuple[int, float], ...] = (),
    draws: tuple[tuple[int, float], ...] = (),
    withheld: tuple[int, int] | None = None,
) -> list[engine.Simulation]:
    """Twelve hours from ``T5``, whole or in links ``every`` long, each
    going on from the last's resume, through its document."""

    def at(minutes: float) -> datetime:
        return T5 + timedelta(minutes=minutes)

    physics = TankPhysics(PARAMS, _flat_air(), 48.0, draws_on=True)
    end = at(12 * 60)
    start, setpoint_f, probes = T5, 140.0, (lower_f + 5.0, lower_f)
    state: Any = None
    resume: engine.Resume | None = None
    out: list[engine.Simulation] = []
    while start < end:
        until = end if every is None else start + every
        got = engine.simulate(
            start=start,
            until=until,
            upper_f=probes[0],
            lower_f=probes[1],
            state=state,
            running=True,
            setpoint_f=setpoint_f,
            heater=Heater(
                hp_lower_on_f=105.0,
                mode=mode
                if resume is None
                else resume.controller.mode.commanded,
                tou_windows=((at(window[0]), at(window[1])),),
            ),
            physics=physics,
            draws=[(at(m), g, False) for m, g in draws if start <= at(m)],
            raw_writes=[
                engine.RawWrite(at(m), setpoint_f=f)
                for m, f in writes
                if start <= at(m)
            ],
            withheld_windows=[(at(withheld[0]), at(withheld[1]))]
            if withheld
            else [],
            resume=resume,
        )
        out.append(got)
        assert got.resume is not None
        resume = engine.Resume.from_document(
            json.loads(json.dumps(got.resume.to_document()))
        )
        last = got.points[-1]
        assert last.layers_f is not None
        start, probes = until, (last.upper_f, last.lower_f)
        state = physics.layers(last.layers_f)
        setpoint_f = resume.controller.setpoint_f
    return out


@pytest.mark.parametrize("name", RECOVERIES)
@pytest.mark.parametrize("minutes", [None, 30, 60])
def test_a_recovery_answers_as_judged_at_once(
    monkeypatch: pytest.MonkeyPatch, name: str, minutes: int | None
) -> None:
    """Whole and in links, a recovery whose cap is judged where it could
    act answers as one judged where it starts, is written to or drawn
    on."""
    every = None if minutes is None else timedelta(minutes=minutes)
    deferred = _links(every, **RECOVERIES[name])
    _judged_at_once(monkeypatch)
    eager = _links(every, **RECOVERIES[name])
    assert eager == deferred
    assert [_layers(s) for s in eager] == [_layers(s) for s in deferred]


@pytest.mark.parametrize(
    ("name", "stop", "opens"),
    [
        ("opens-past-the-chain", "target", None),
        ("level-after-the-window", "target", None),
        ("level-inside-the-window", "cap", None),
        ("level-before-the-window", "cap", 365),
        ("level-before-an-edge", "cap", 360),
        ("at-the-level-in-the-window", "cap", 0),
    ],
)
def test_the_recoveries_cover_each_stop(
    name: str, stop: str, opens: int | None
) -> None:
    """The cases above stop at the target, at the cap's level inside the
    window, and as the window opens (``opens``)."""
    (whole,) = _links(None, **RECOVERIES[name])
    run = next(h for h in whole.heating if h.source == "compressor")
    assert run.stop == stop
    if opens is not None:
        assert run.end == T5 + timedelta(minutes=opens)
    elif stop == "cap":
        assert run.end > T5 + timedelta(minutes=RECOVERIES[name]["window"][0])


def _looks_ahead(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    looked: list[datetime] = []
    ahead = engine._Engine._ahead  # pyright: ignore[reportPrivateUsage]

    def counted(self: Any, *args: Any) -> Any:
        looked.append(self.t)
        return ahead(self, *args)

    monkeypatch.setattr(engine._Engine, "_ahead", counted)  # pyright: ignore[reportPrivateUsage]
    return looked


def test_a_link_the_cap_cannot_act_in_does_not_look_ahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Half-hour links of a recovery, a write in one: none ending before
    the window opens and below the cap's level walks past its end."""
    looked = _looks_ahead(monkeypatch)
    calls = _links(
        timedelta(minutes=30), window=(135, 375), writes=((45, 142.0),)
    )
    assert calls[3].points[-1].lower_f < 130.0, "below the cap's level"
    assert calls[3].resume is not None
    assert calls[3].resume.cycle is not None
    assert looked, "judged where the window opens"
    assert min(looked) >= T5 + timedelta(minutes=120)


def test_a_window_the_walk_before_did_not_have_caps_the_recovery() -> None:
    """A recovery over the cap's level cools below it with no heat
    credited, its stop not judged, and the walk that goes on has a
    window already open: it stops at the cap's level there, not at the
    target."""
    physics = TankPhysics(PARAMS, _flat_air(), 48.0, draws_on=True)
    level = 140.0 - ControllerParams().tou_cap_f
    cut = T5 + timedelta(hours=1)
    tank = physics.layers([level + 0.01] * physics.layout.layers)
    later = (T5 + timedelta(hours=12), T5 + timedelta(hours=14))

    def walk(start: datetime, until: datetime, **kw: Any) -> engine.Simulation:
        upper_f, lower_f = physics.observe(kw["state"])
        return engine.simulate(
            start=start,
            until=until,
            upper_f=upper_f,
            lower_f=lower_f,
            running=True,
            setpoint_f=140.0,
            physics=physics,
            withheld_windows=[(T5, cut)],
            **kw,
        )

    first = walk(
        T5,
        cut,
        state=tank,
        heater=Heater(hp_lower_on_f=105.0, tou_windows=(later,)),
    )
    last = first.points[-1]
    assert first.resume is not None and first.resume.unjudged is not None
    assert last.layers_f is not None and last.lower_f < level
    then = walk(
        cut,
        cut + timedelta(hours=3),
        state=physics.layers(last.layers_f),
        heater=Heater(
            hp_lower_on_f=105.0,
            tou_windows=((T5, T5 + timedelta(hours=8)), later),
        ),
        resume=first.resume,
    )
    (run,) = then.heating
    assert run.stop == "cap"
    assert max(p.lower_f for p in then.points) == pytest.approx(level, abs=0.05)


def test_a_resume_of_the_version_before_is_read() -> None:
    """Version 1 holds each stop judged, and no ``unjudged``."""
    (first, *_) = _links(timedelta(hours=6), window=(13 * 60, 14 * 60))
    assert first.resume is not None
    doc = first.resume.to_document()
    del doc["unjudged"]
    read = engine.Resume.from_document({**doc, "version": 1})
    assert read == dataclasses.replace(first.resume, unjudged=None)
