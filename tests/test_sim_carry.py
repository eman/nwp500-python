"""Walks carried on through one tail (``sim.carry_on``)."""

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sim_cases import PARAMS, level_state

from nwp500 import sim
from nwp500.sim import carry

TZ = "America/Los_Angeles"
T0 = datetime(2026, 10, 6, 0, 0, tzinfo=ZoneInfo(TZ))
DAY = timedelta(days=1)
SETTINGS = sim.Settings(setpoint_f=120, hp_lower_on_f=111, hp_lower_off_f=120)
ENV = sim.Environment(ambient_f=62, inlet_f=58)


def at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _draws(day: int) -> tuple[sim.Draw, ...]:
    return tuple(
        sim.Draw(at=at(24 * day + h), gallons=g, duration_s=s)
        for h, g, s in (
            (7.0, 15.0, 600),
            (7.5, 15.0, 600),
            (18.5, 10.0, 900),
            (19.5, 20.0, 720),
            (20.0, 15.0, 600),
        )
    )


BASE = sim.Scenario(
    start=T0,
    horizon=DAY,
    tz=TZ,
    state=sim.HeaterState(upper_f=120, lower_f=118),
    settings=SETTINGS,
    history=sim.History(compressor_stopped_at=T0 - timedelta(hours=3)),
    environment=ENV,
    loads=sim.Loads(draws=_draws(0)),
)
TAIL = sim.Scenario(
    start=T0 + DAY,
    horizon=DAY,
    tz=TZ,
    state=sim.HeaterState(upper_f=120, lower_f=118),
    settings=SETTINGS,
    environment=ENV,
    loads=sim.Loads(draws=_draws(1)),
)


def _boost(setpoint_f: float, hours: float) -> sim.Scenario:
    """A pre-peak boost, back to the standing setpoint at 21:00."""
    return BASE.model_copy(
        update={
            "commands": sim.Commands(
                writes=(
                    sim.Write(at=at(hours), setpoint_f=setpoint_f),
                    sim.Write(at=at(21), setpoint_f=120),
                )
            )
        }
    )


def _price(t: datetime) -> float:
    return 0.50 if 16 <= t.astimezone(ZoneInfo(TZ)).hour < 21 else 0.20


def _cost(slots: list[tuple[datetime, float | None]]) -> float:
    return sum(_price(t) * wh / 1000 for t, wh in slots if wh)


SLOT = timedelta(minutes=15)


#: The boosts: a late one to 145 degF at noon, which the lower trigger's
#: hold (the upper tank 9 degF or more above the setpoint) keeps from
#: reheating the lower tank that evening, and an early one at 10:00.
LATE = (145.0, 12.0)
EARLY = (145.0, 10.0)


@pytest.fixture(scope="module")
def plans() -> list[sim.SimulationResult]:
    return [
        sim.simulate(s, PARAMS) for s in (BASE, _boost(*LATE), _boost(*EARLY))
    ]


@pytest.fixture(scope="module")
def carried(plans: list[sim.SimulationResult]) -> tuple[sim.Carried, ...]:
    return sim.carry_on(plans, TAIL, PARAMS)


class TestCarryOn:
    def test_a_plan_and_its_tail_are_one_walk(
        self, carried: tuple[sim.Carried, ...]
    ) -> None:
        boost = _boost(*LATE)
        whole = sim.simulate(
            boost.model_copy(
                update={
                    "horizon": 2 * DAY,
                    "loads": sim.Loads(draws=_draws(0) + _draws(1)),
                }
            ),
            PARAMS,
        )
        assert carried[1].input_wh == pytest.approx(whole.input_wh, rel=1e-6)
        assert _cost(carried[1].energy_by_slot(SLOT)) == pytest.approx(
            _cost(whole.energy_by_slot(SLOT)), rel=1e-6
        )

    def test_what_a_plan_leaves_is_paid_for_after_it(
        self, carried: tuple[sim.Carried, ...]
    ) -> None:
        base, late, early = carried
        # Over its own day the late boost is the cheapest; it leaves the
        # lower tank short, and the tail heats it again.
        assert _cost(late.walk.energy_by_slot(SLOT)) < _cost(
            base.walk.energy_by_slot(SLOT)
        )
        assert late.walk.end_state is not None
        assert late.walk.end_state.lower_f < 100.0
        assert _cost(late.energy_by_slot(SLOT)) > _cost(
            base.energy_by_slot(SLOT)
        )
        assert _cost(early.energy_by_slot(SLOT)) > _cost(
            base.energy_by_slot(SLOT)
        )

    def test_a_day_long_tail_settles_them(
        self, carried: tuple[sim.Carried, ...]
    ) -> None:
        assert carried[0].residual_wh == 0.0
        assert carried[0].residual_f == 0.0
        assert all(c.settled for c in carried)
        assert all(abs(c.residual_wh) < 100.0 for c in carried)

    def test_a_short_one_does_not(
        self, plans: list[sim.SimulationResult]
    ) -> None:
        short = sim.carry_on(
            plans,
            TAIL.model_copy(update={"horizon": timedelta(hours=12)}),
            PARAMS,
        )
        early = short[2]
        assert not early.settled
        assert early.residual_f > sim.SETTLED_F
        # Its tank still short of the base plan's when the tail ends.
        assert early.residual_wh < 0.0

    def test_the_tail_writes_its_settings_over_what_a_plan_left(self) -> None:
        electric = sim.simulate(
            BASE.model_copy(
                update={
                    "commands": sim.Commands(
                        writes=(sim.Write(at=at(20), mode=2, setpoint_f=130),)
                    )
                }
            ),
            PARAMS,
        )
        assert electric.end_settings is not None
        assert electric.end_settings.mode == 2
        [c] = sim.carry_on([electric], TAIL, PARAMS)
        assert c.tail.modes[0].mode == "heat_pump"
        assert c.tail.modes[0].start == TAIL.start

    def test_a_slot_the_plan_and_tail_share_holds_both(self) -> None:
        off_grid = BASE.model_copy(
            update={"horizon": DAY + timedelta(minutes=7)}
        )
        plan = sim.simulate(off_grid, PARAMS)
        tail = TAIL.model_copy(update={"start": plan.until})
        [c] = sim.carry_on([plan], tail, PARAMS)
        slots = c.energy_by_slot(SLOT)
        assert len({t for t, _ in slots}) == len(slots)
        assert sum(wh for _, wh in slots if wh) == pytest.approx(c.input_wh)

    def test_the_tail_walks_with_the_walks_inputs(
        self, plans: list[sim.SimulationResult]
    ) -> None:
        def held(_off: float | None) -> float:
            return 30.0

        [plain] = sim.carry_on(plans[2:], TAIL, PARAMS)
        [slow] = sim.carry_on(plans[2:], TAIL, PARAMS, start_hold=held)
        first = plain.tail.heating[0].start.at
        assert slow.tail.heating[0].start.at == first
        assert slow.tail.heating[0].end > plain.tail.heating[0].end

    def test_a_run_under_way_in_one_tail_is_not_settled(
        self, plans: list[sim.SimulationResult]
    ) -> None:
        # At 11:00 the next day the base walk's morning recovery is over
        # and a boost to 149 degF at 14:00's still under way.
        short = TAIL.model_copy(update={"horizon": timedelta(hours=11)})
        boost = sim.simulate(_boost(149, 14), PARAMS)
        base, boosted = sim.carry_on([plans[0], boost], short, PARAMS)
        assert base.tail.end_state is not None
        assert boosted.tail.end_state is not None
        assert not base.tail.end_state.compressor_running
        assert boosted.tail.end_state.compressor_running
        assert base.heating_alike
        assert not boosted.heating_alike
        assert not boosted.settled

    def test_a_held_mode_does_not_outlast_the_tails_settings(self) -> None:
        # Electric in force at 22:00 inside a window open since 21:00,
        # a Heat Pump entry at 23:30 held to the window's end.
        from nwp500 import sim_adapters as sa

        held = BASE.model_copy(
            update={
                "start": at(22),
                "horizon": timedelta(hours=2),
                "loads": sim.Loads(
                    draws=(sim.Draw(at=at(23.8), gallons=45, duration_s=600),)
                ),
                "settings": SETTINGS.model_copy(update={"mode": 2}),
                "commands": sim.Commands(
                    reservations=(
                        sa.reservation_entry(
                            days=range(7),
                            hour=23,
                            minute=30,
                            mode=1,
                            temperature=120.0,
                        ),
                    )
                ),
            }
        )
        walk = sim.simulate(
            held, PARAMS, tou_windows_in_force=[(at(21), at(25))]
        )
        end = walk.end_state
        assert end is not None and end.resume is not None
        assert '"held": {' in end.resume
        # No window opens at the tail's start to drop the element mode.
        [c] = sim.carry_on([walk], TAIL, PARAMS)
        written = TAIL.model_copy(
            update={
                "commands": sim.Commands(
                    writes=(sim.Write(at=TAIL.start, mode=1, setpoint_f=120),)
                )
            }
        )
        [w] = sim.carry_on([walk], written, PARAMS)
        heats = [h for h in c.tail.heating if h.start.at >= TAIL.start]
        assert heats[0].source == "compressor"
        assert heats[0].start.at - TAIL.start < timedelta(minutes=1)
        assert c.input_wh == pytest.approx(w.input_wh)
        electric = TAIL.model_copy(
            update={"settings": SETTINGS.model_copy(update={"mode": 2})}
        )
        [e] = sim.carry_on([walk], electric, PARAMS)
        assert e.input_wh != pytest.approx(c.input_wh)

    def test_a_start_pending_is_heating_under_way(self) -> None:
        # One tank just under the lower trigger inside the restart
        # lockout, its start pending past the tail's end; one just over.
        def walk(lower_f: float, stopped: timedelta) -> sim.SimulationResult:
            return sim.simulate(
                BASE.model_copy(
                    update={
                        "horizon": timedelta(minutes=1),
                        "loads": sim.Loads(),
                        "state": level_state(PARAMS, 120, lower_f),
                        "history": sim.History(
                            compressor_stopped_at=T0 - stopped
                        ),
                    }
                ),
                PARAMS,
            )

        idle = walk(111.2, timedelta(hours=3))
        pending = walk(110.8, timedelta(minutes=1))
        tail = TAIL.model_copy(
            update={
                "start": T0 + timedelta(minutes=1),
                "horizon": timedelta(minutes=2),
                "loads": sim.Loads(),
            }
        )
        first, other = sim.carry_on([idle, pending], tail, PARAMS)
        assert first.heating_alike
        assert other.residual_f <= sim.SETTLED_F
        assert not other.heating_alike
        assert not other.settled

    def test_an_elements_heat_still_arriving_is_under_way(self) -> None:
        # High Demand: the upper element's midday run, the walk
        # ending 30 s after it stops with nothing running, its heat
        # reaching the water a dead time (``upper_dead_time_min``,
        # 1.21 min) after.
        high = BASE.model_copy(
            update={
                "loads": sim.Loads(),
                "state": sim.HeaterState(upper_f=119, lower_f=112),
                "settings": SETTINGS.model_copy(update={"mode": 4}),
            }
        )
        probe = sim.simulate(high, PARAMS)
        stop = next(
            h.end
            for h in probe.heating
            if h.source == "element" and h.start.at > at(6)
        )
        span = {"horizon": stop + timedelta(seconds=30) - T0}
        walk = sim.simulate(high.model_copy(update=span), PARAMS)
        assert walk.end_state is not None
        assert not walk.end_state.element_running
        assert not walk.end_state.compressor_running
        assert walk.until < max(carry._due(walk, PARAMS))
        # The same layers with no heat on its way: their tails end
        # within SETTLED_F, the heat still arriving parts them after.
        e = walk.end_state
        bare = sim.simulate(
            BASE.model_copy(
                update={
                    "start": walk.until - timedelta(seconds=1),
                    "horizon": timedelta(seconds=1),
                    "loads": sim.Loads(),
                    "state": sim.HeaterState(
                        upper_f=e.upper_f,
                        lower_f=e.lower_f,
                        layers_f=e.layers_f,
                    ),
                    "history": walk.end_history,
                    "settings": SETTINGS.model_copy(update={"mode": 4}),
                }
            ),
            PARAMS,
        )
        tail = TAIL.model_copy(
            update={
                "start": walk.until,
                "horizon": timedelta(seconds=10),
                "loads": sim.Loads(),
                "settings": SETTINGS.model_copy(update={"mode": 4}),
            }
        )
        _, other = sim.carry_on([bare, walk], tail, PARAMS)
        assert other.residual_f <= sim.SETTLED_F
        assert not other.heating_alike
        assert not other.settled

    def test_a_lockout_with_no_start_wanted_is_none(self) -> None:
        # Both compressors off at the tail's end, one stopped a minute
        # before it: its next start waits out the restart lockout.
        def walk(stopped: timedelta) -> sim.SimulationResult:
            return sim.simulate(
                BASE.model_copy(
                    update={
                        "horizon": timedelta(minutes=1),
                        "loads": sim.Loads(),
                        "state": level_state(PARAMS, 120, 118),
                        "history": sim.History(
                            compressor_stopped_at=T0 - stopped
                        ),
                    }
                ),
                PARAMS,
            )

        tail = TAIL.model_copy(
            update={
                "start": T0 + timedelta(minutes=1),
                "horizon": timedelta(minutes=1),
                "loads": sim.Loads(),
            }
        )
        free, locked = walk(timedelta(hours=3)), walk(timedelta(minutes=1))
        _, other = sim.carry_on([free, locked], tail, PARAMS)
        # A full tank: no start is wanted in the lockout.
        assert other.tail.until < max(carry._due(other.tail, PARAMS))
        assert other.heating_alike
        assert other.settled

    def test_a_held_mode_is_written_over_only_where_nothing_else_decides(
        self,
    ) -> None:
        from nwp500 import sim_adapters as sa

        def held_walk(mode: int, entry_mode: int) -> sim.SimulationResult:
            return sim.simulate(
                BASE.model_copy(
                    update={
                        "start": at(22),
                        "horizon": timedelta(hours=2),
                        "loads": sim.Loads(),
                        "settings": SETTINGS.model_copy(update={"mode": mode}),
                        "commands": sim.Commands(
                            reservations=(
                                sa.reservation_entry(
                                    days=range(7),
                                    hour=23,
                                    minute=30,
                                    mode=entry_mode,
                                    temperature=120.0,
                                ),
                            )
                        ),
                    }
                ),
                PARAMS,
                tou_windows_in_force=[(at(21), at(25))],
            )

        heat_pump_held = held_walk(2, 1)
        writes = carry._over_a_hold(heat_pump_held, TAIL).writes
        assert [(w.at, w.mode) for w in writes] == [(TAIL.start, 1)]
        # The tail's mode is not the one held: simulate writes it.
        electric = TAIL.model_copy(
            update={"settings": SETTINGS.model_copy(update={"mode": 2})}
        )
        assert carry._over_a_hold(heat_pump_held, electric).writes == ()
        # An element mode held: written inside a window, held again.
        saver_held = held_walk(1, 3)
        for walk in (heat_pump_held, saver_held):
            assert walk.end_state is not None and walk.end_state.resume
            assert '"held": {' in walk.end_state.resume
        saver = TAIL.model_copy(
            update={"settings": SETTINGS.model_copy(update={"mode": 3})}
        )
        assert carry._over_a_hold(saver_held, saver).writes == ()
        # An entry firing at the tail's start decides the mode there.
        midnight = TAIL.model_copy(
            update={
                "commands": sim.Commands(
                    reservations=(
                        sa.reservation_entry(
                            days=range(7),
                            hour=0,
                            minute=0,
                            mode=3,
                            temperature=120.0,
                        ),
                    )
                )
            }
        )
        assert carry._over_a_hold(heat_pump_held, midnight).writes == ()
        # One the simulation does not model (Power Off) decides nothing.
        off = TAIL.model_copy(
            update={
                "commands": sim.Commands(
                    reservations=(
                        sa.reservation_entry(
                            days=range(7),
                            hour=0,
                            minute=0,
                            mode=5,
                            temperature=120.0,
                        ),
                    )
                )
            }
        )
        writes = carry._over_a_hold(heat_pump_held, off).writes
        assert [(w.at, w.mode) for w in writes] == [(TAIL.start, 1)]

    def test_a_tail_goes_on_with_its_own_schedule(self) -> None:
        # The tail's own entry raises the setpoint at 00:02; one tank's
        # start waits out a lockout, the recoveries run out of step, and
        # at 02:22 one is still heating to the new setpoint, the other
        # done. Gone on in the tail's standing settings, both would stop
        # and read alike.
        from nwp500 import sim_adapters as sa

        def walk(stopped: timedelta) -> sim.SimulationResult:
            return sim.simulate(
                BASE.model_copy(
                    update={
                        "horizon": timedelta(minutes=1),
                        "loads": sim.Loads(),
                        "state": level_state(PARAMS, 120, 110.8),
                        "history": sim.History(
                            compressor_stopped_at=T0 - stopped
                        ),
                    }
                ),
                PARAMS,
            )

        tail = TAIL.model_copy(
            update={
                "start": T0 + timedelta(minutes=1),
                "horizon": timedelta(minutes=141),
                "loads": sim.Loads(),
                "commands": sim.Commands(),
                "schedules": sim.Schedules(
                    reservations=(
                        sa.reservation_entry(
                            days=range(7),
                            hour=0,
                            minute=2,
                            mode=1,
                            temperature=130.0,
                        ),
                    )
                ),
            }
        )
        first, other = sim.carry_on(
            [walk(timedelta(hours=3)), walk(timedelta(minutes=1))], tail, PARAMS
        )
        assert first.tail.end_state is not None
        assert other.tail.end_state is not None
        assert first.tail.end_state.compressor_running
        assert not other.tail.end_state.compressor_running
        assert other.residual_f <= sim.SETTLED_F
        assert not other.heating_alike

    def test_a_start_a_window_holds_off_is_heating_to_come(self) -> None:
        # A peak 00:30-01:15: at 01:03 the tank below its trigger waits
        # for the window's close, stored as no pending start.
        periods = (
            sim.TouPeriod(
                season=0xFFF, week=0xFE, start_hour=0, start_minute=0,
                end_hour=0, end_minute=29, price_max=10,
            ),
            sim.TouPeriod(
                season=0xFFF, week=0xFE, start_hour=0, start_minute=30,
                end_hour=1, end_minute=14, price_max=50,
            ),
            sim.TouPeriod(
                season=0xFFF, week=0xFE, start_hour=1, start_minute=15,
                end_hour=23, end_minute=59, price_max=10,
            ),
        )  # fmt: skip
        schedules = sim.Schedules(tou_enabled=True, tou_periods=periods)

        def walk(lower_f: float) -> sim.SimulationResult:
            return sim.simulate(
                BASE.model_copy(
                    update={
                        "start": at(1),
                        "horizon": timedelta(minutes=1),
                        "loads": sim.Loads(),
                        "state": level_state(PARAMS, 120, lower_f),
                        "schedules": schedules,
                        "history": sim.History(
                            compressor_stopped_at=at(1) - timedelta(hours=3)
                        ),
                    }
                ),
                PARAMS,
            )

        tail = TAIL.model_copy(
            update={
                "start": at(1) + timedelta(minutes=1),
                "horizon": timedelta(minutes=2),
                "loads": sim.Loads(),
                "schedules": schedules,
            }
        )
        _, owing = sim.carry_on([walk(111.2), walk(110.8)], tail, PARAMS)
        assert owing.residual_f <= sim.SETTLED_F
        assert not owing.heating_alike
        assert not owing.settled

    def test_no_water_drawn_past_a_tail_is_walked_on(self) -> None:
        # One draw 30 s past the tail's end, one running across it:
        # walked on, the tail draws only what it drew before its end,
        # and no circulation known past it.
        end = TAIL.until
        loads = sim.Loads(
            draws=(
                sim.Draw(
                    at=end - timedelta(minutes=2), gallons=6.0, duration_s=360.0
                ),
                sim.Draw(at=end + timedelta(seconds=30), gallons=20.0),
            )
        )
        kept = carry._drawn_by(loads, end, PARAMS)
        assert [
            (at, round(g, 6)) for d in kept.draws for at, g in d.pieces()
        ] == [
            (end - timedelta(minutes=2), 1.0),
            (end - timedelta(minutes=1), 1.0),
        ]
        assert {d.per_draw_gal for d in kept.draws} == {6.0}
        whole = sim.Loads(
            draws=(sim.Draw(at=at(12), gallons=6.0, duration_s=60.0),)
        )
        assert carry._drawn_by(whole, end, PARAMS) == whole

        assert (
            carry._drawn_by(loads, end, PARAMS).circulation_known_until is None
        )
        quiet = sim.Loads(circulation=())
        assert (
            carry._drawn_by(quiet, end, PARAMS).circulation_known_until == end
        )
        # A run starting at the end is past it; two either side of it,
        # closer than the run gap, are the one run the tail ran through
        # its end, kept to it; one under way at the end goes on as given,
        # and a chain merged on past it is not run.
        m = timedelta(minutes=1)
        runs = sim.Loads(
            circulation=(
                sim.CirculationRun(start=end - 9 * m, end=end - 2 * m),
                sim.CirculationRun(start=end + m, end=end + 4 * m),
                sim.CirculationRun(start=end + 30 * m, end=end + 35 * m),
            )
        )
        kept_runs = carry._drawn_by(runs, end, PARAMS).circulation
        assert kept_runs is not None
        assert [(r.start, r.end) for r in kept_runs] == [(end - 9 * m, end)]
        chain = sim.Loads(
            circulation=tuple(
                sim.CirculationRun(
                    start=end - 2 * m + 15 * k * m, end=end + 3 * m + 15 * k * m
                )
                for k in range(8)
            )
        )
        kept_chain = carry._drawn_by(chain, end, PARAMS).circulation
        assert kept_chain is not None
        assert [(r.start, r.end) for r in kept_chain] == [
            (end - 2 * m, end + 3 * m)
        ]
        at_end = sim.Loads(
            circulation=(sim.CirculationRun(start=end, end=end + 5 * m),)
        )
        assert carry._drawn_by(at_end, end, PARAMS).circulation == ()
        # Walked with what is kept, the tail is the tail.
        cold = TAIL.model_copy(
            update={
                "state": sim.HeaterState(upper_f=110, lower_f=100),
                "loads": runs.model_copy(update={"draws": loads.draws}),
            }
        )
        cut = cold.model_copy(
            update={"loads": carry._drawn_by(cold.loads, end, PARAMS)}
        )
        whole_tail, cut_tail = (
            sim.simulate(cold, PARAMS),
            sim.simulate(cut, PARAMS),
        )
        assert cut_tail.input_wh == whole_tail.input_wh
        assert cut_tail.end_state == whole_tail.end_state

    def test_a_tail_and_its_walk_on_run_the_same_circulation(self) -> None:
        # A recovery model's climb looks past the tail's end at the
        # circulation to come; the tail is walked on the circulation its
        # walk-on runs, so the walk-on is the tail up to its end.
        from nwp500.sim.heat_pump_recovery import ModelDuration

        class Fixed:
            def duration(self, ctx: Any) -> ModelDuration:
                h = ctx.start_hold_minutes
                return ModelDuration(
                    minutes=120.0 + h, start_hold_minutes=h, confidence=0.9
                )

        m = timedelta(minutes=1)
        tail = TAIL.model_copy(
            update={
                "horizon": timedelta(minutes=90),
                "loads": sim.Loads(
                    circulation=(
                        sim.CirculationRun(
                            start=TAIL.start + 91 * m, end=TAIL.start + 490 * m
                        ),
                    )
                ),
            }
        )

        def walk() -> sim.SimulationResult:
            return sim.simulate(
                BASE.model_copy(
                    update={
                        "start": TAIL.start - m,
                        "horizon": m,
                        "loads": sim.Loads(),
                        "state": sim.HeaterState(upper_f=110, lower_f=100),
                        # Locked out: the recovery starts in the tail.
                        "history": sim.History(
                            compressor_stopped_at=TAIL.start - m
                        ),
                    }
                ),
                PARAMS,
            )

        (carried,) = sim.carry_on([walk()], tail, PARAMS, recovery=Fixed())
        alone = sim.simulate(
            tail.model_copy(
                update={
                    "state": carried.walk.end_state,
                    "history": carried.walk.end_history,
                    "loads": carry._drawn_by(tail.loads, tail.until, PARAMS),
                }
            ),
            PARAMS,
            recovery=Fixed(),
        )
        assert carried.walk.heating == []
        assert carried.tail.heating
        assert carried.tail.input_wh == alone.input_wh
        assert carried.tail.end_state == alone.end_state

    def test_nothing_past_a_tail_hides_a_start_owed(self) -> None:
        # In a window to 17:30, one tank at 17:03 waits for its close to
        # start, the other is above its trigger. Water drawn or
        # circulation run past the tail's end would make both start.
        window = [(at(16), at(17.5))]

        def walk(lower_f: float) -> sim.SimulationResult:
            return sim.simulate(
                BASE.model_copy(
                    update={
                        "start": at(17),
                        "horizon": timedelta(minutes=1),
                        "loads": sim.Loads(),
                        "state": level_state(PARAMS, 120, lower_f),
                        "history": sim.History(compressor_stopped_at=at(14)),
                    }
                ),
                PARAMS,
                tou_windows_in_force=window,
            )

        walks = [walk(111.2), walk(110.8)]
        runs = tuple(
            sim.CirculationRun(
                start=at(17.1) + timedelta(minutes=10 * k),
                end=at(17.1) + timedelta(minutes=10 * k + 5),
            )
            for k in range(2)
        )
        for loads in (
            sim.Loads(
                draws=(sim.Draw(at=at(17.25), gallons=30.0, duration_s=600),)
            ),
            sim.Loads(circulation=runs),
        ):
            tail = TAIL.model_copy(
                update={
                    "start": at(17) + timedelta(minutes=1),
                    "horizon": timedelta(minutes=2),
                    "loads": loads,
                }
            )
            _, owing = sim.carry_on(
                walks, tail, PARAMS, tou_windows_in_force=window
            )
            assert owing.residual_f <= sim.SETTLED_F
            assert not owing.heating_alike

    def test_a_window_opening_past_a_tail_is_walked_through(self) -> None:
        # One tank's lockout ends 90 s past the tail and it would start;
        # a window opening 10 s past the end holds it to the close.
        def walk(lower_f: float, stopped: timedelta) -> sim.SimulationResult:
            return sim.simulate(
                BASE.model_copy(
                    update={
                        "horizon": timedelta(minutes=1),
                        "loads": sim.Loads(),
                        "state": level_state(PARAMS, 120, lower_f),
                        "history": sim.History(
                            compressor_stopped_at=T0 - stopped
                        ),
                    }
                ),
                PARAMS,
            )

        tail = TAIL.model_copy(
            update={
                "start": T0 + timedelta(minutes=1),
                "horizon": timedelta(minutes=2),
                "loads": sim.Loads(),
            }
        )
        end = tail.until
        window = [(end + timedelta(seconds=10), end + timedelta(minutes=30))]
        _, owing = sim.carry_on(
            [
                walk(111.4, timedelta(minutes=30)),
                walk(111.02, timedelta(minutes=1)),
            ],
            tail,
            PARAMS,
            tou_windows_in_force=window,
        )
        assert owing.residual_f <= sim.SETTLED_F
        assert not owing.heating_alike

    def test_a_window_longer_than_16_h_is_walked_through(self) -> None:
        # In a window closing 20 h past the tail, one tank has cooled
        # past its trigger (99 degF) by the close and starts there, the
        # other has not. Walked on only 16 h, both are still held and
        # would read alike.
        window = [(at(16), at(37))]
        settings = SETTINGS.model_copy(update={"hp_lower_on_f": 99.0})

        def walk(lower_f: float) -> sim.SimulationResult:
            return sim.simulate(
                BASE.model_copy(
                    update={
                        "settings": settings,
                        "start": at(17),
                        "horizon": timedelta(minutes=1),
                        "loads": sim.Loads(),
                        "state": level_state(PARAMS, 120, lower_f),
                        "history": sim.History(compressor_stopped_at=at(14)),
                    }
                ),
                PARAMS,
                tou_windows_in_force=window,
            )

        tail = TAIL.model_copy(
            update={
                "settings": settings,
                "start": at(17) + timedelta(minutes=1),
                "horizon": timedelta(minutes=2),
                "loads": sim.Loads(),
            }
        )
        same, owing = sim.carry_on(
            [walk(110.9), walk(110.5)],
            tail,
            PARAMS,
            tou_windows_in_force=window,
        )
        assert same.heating_alike
        assert owing.residual_f <= sim.SETTLED_F
        assert not owing.heating_alike

    def test_a_tail_never_shown_going_on_is_not_alike(self) -> None:
        # A window past every length walked on: whether the tails go on
        # alike cannot be seen, so none is counted alike, the first
        # included.
        tail = TAIL.model_copy(
            update={
                "start": at(17) + timedelta(minutes=1),
                "horizon": timedelta(minutes=2),
                "loads": sim.Loads(),
            }
        )
        window = [(at(16), tail.until + carry.GO_ON_MAX + DAY)]
        walk = sim.simulate(
            BASE.model_copy(
                update={
                    "start": at(17),
                    "horizon": timedelta(minutes=1),
                    "loads": sim.Loads(),
                    "history": sim.History(compressor_stopped_at=at(14)),
                }
            ),
            PARAMS,
            tou_windows_in_force=window,
        )
        (carried,) = sim.carry_on(
            [walk], tail, PARAMS, tou_windows_in_force=window
        )
        assert carried.residual_f == 0.0
        assert not carried.heating_alike
        assert not carried.settled

    def test_a_tail_is_walked_on_to_go_on_max_and_no_farther(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A window closing so the walk on needs GO_ON_MAX exactly is
        # walked through; one closing a second later is not walked on
        # at all: the tail is its one walk.
        tail = TAIL.model_copy(
            update={
                "start": at(17) + timedelta(minutes=1),
                "horizon": timedelta(minutes=2),
                "loads": sim.Loads(),
            }
        )
        reach = tail.until + carry.GO_ON_MAX - carry.GO_ON_PAST
        for close, shown in (
            (reach, True),
            (reach + timedelta(seconds=1), False),
        ):
            window = [(at(16), close)]
            walk = sim.simulate(
                BASE.model_copy(
                    update={
                        "start": at(17),
                        "horizon": timedelta(minutes=1),
                        "loads": sim.Loads(),
                        "history": sim.History(compressor_stopped_at=at(14)),
                    }
                ),
                PARAMS,
                tou_windows_in_force=window,
            )
            horizons: list[timedelta] = []
            walked = carry.simulate

            def counted(scenario: sim.Scenario, *a: Any, **k: Any) -> Any:
                horizons.append(scenario.horizon)
                return walked(scenario, *a, **k)

            monkeypatch.setattr(carry, "simulate", counted)
            (carried,) = sim.carry_on(
                [walk], tail, PARAMS, tou_windows_in_force=window
            )
            monkeypatch.undo()
            assert carried.heating_alike is shown
            on = [tail.horizon + carry.GO_ON_MAX] if shown else []
            assert horizons == [tail.horizon, *on]

    def test_a_tail_runs_no_circulation_started_past_its_end(self) -> None:
        # A recovery under way at the end, a window opening after it: the
        # tail keeps the run under way at the end, to its given end, and
        # not the one starting past it. Given only the runs starting
        # before its end, the tail is simulate's.
        m = timedelta(minutes=1)
        start = TAIL.start
        end = start + 60 * m
        under_way = sim.CirculationRun(start=end - 3 * m, end=end + 30 * m)
        later = sim.CirculationRun(start=end + 50 * m, end=end + 350 * m)
        draw = sim.Draw(at=start + 5 * m, gallons=50.0, duration_s=600.0)
        tail = TAIL.model_copy(
            update={
                "horizon": 60 * m,
                "loads": sim.Loads(
                    draws=(draw,), circulation=(under_way, later)
                ),
            }
        )
        window = [(end + 60 * m, end + 300 * m)]
        walk = sim.simulate(
            TAIL.model_copy(
                update={
                    "start": start - 10 * m,
                    "horizon": 10 * m,
                    "loads": sim.Loads(),
                    "state": sim.HeaterState(upper_f=120, lower_f=118),
                }
            ),
            PARAMS,
        )
        (carried,) = sim.carry_on(
            [walk], tail, PARAMS, tou_windows_in_force=window
        )

        def alone(runs: tuple[sim.CirculationRun, ...]) -> sim.SimulationResult:
            return sim.simulate(
                tail.model_copy(
                    update={
                        "state": walk.end_state,
                        "history": walk.end_history,
                        "loads": sim.Loads(draws=(draw,), circulation=runs),
                    }
                ),
                PARAMS,
                tou_windows_in_force=window,
            )

        kept = carry._circulated_by(tail.loads, tail.until, PARAMS)
        assert kept.circulation == (under_way,)
        before = alone((under_way,))
        assert carried.tail.input_wh == before.input_wh
        assert carried.tail.end_state == before.end_state

    def test_refuses(self, plans: list[sim.SimulationResult]) -> None:
        with pytest.raises(ValueError, match="no walks"):
            sim.carry_on([], TAIL, PARAMS)
        later = TAIL.model_copy(
            update={"start": TAIL.start + timedelta(hours=1)}
        )
        with pytest.raises(ValueError, match="ends at"):
            sim.carry_on(plans, later, PARAMS)
