"""The simulator's entry points (``nwp500.sim.simulate``, ``recovery``
and ``standby``).

``simulate`` is held to the engine: each scenario below walks exactly as
the engine does when called by hand with the inputs the scenario stands
for (the TOU windows its periods define, its reservations as entries,
its modes by the engine's names), so the facade adds nothing to the
walk but the translation.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import pytest

from nwp500.sim import (
    Commands,
    Draw,
    Environment,
    HeaterState,
    History,
    Loads,
    ReservationEntry,
    Scenario,
    Schedules,
    Settings,
    TouPeriod,
    Write,
    active_cycle,
    default_params,
    recovery,
    simulate,
    standby,
)
from nwp500.sim.api import LOW_CONFIDENCE_FLOOR
from nwp500.sim.engine import (
    Entry,
    Heater,
    RawWrite,
    SimulationError,
)
from nwp500.sim.engine import simulate as walk
from nwp500.sim.extensions import RecoveryModel
from nwp500.sim.heat_pump_recovery import (
    ModelDuration,
    RecoveryContext,
)
from nwp500.sim.params import HeaterParams
from nwp500.sim.physics.heat_pump import start_hold_min
from nwp500.sim.physics.stratified import estimate, heated_share, layout
from nwp500.sim.tank_physics import TankPhysics

T0 = datetime(2026, 10, 4, 19, 0, tzinfo=UTC)
AMBIENT_F = 68.0
EVERY_DAY = 254


def at(h: float) -> datetime:
    return T0 + timedelta(hours=h)


def _peak(opens: int, closes: int) -> tuple[TouPeriod, ...]:
    """TOU periods whose peak runs ``opens``:00 to ``closes``:00 UTC,
    across midnight."""
    return (
        TouPeriod(
            season=4095,
            week=EVERY_DAY,
            start_hour=0,
            start_minute=0,
            end_hour=closes - 1,
            end_minute=59,
            price_max=5,
        ),
        TouPeriod(
            season=4095,
            week=EVERY_DAY,
            start_hour=closes,
            start_minute=0,
            end_hour=opens - 1,
            end_minute=59,
            price_max=1,
        ),
        TouPeriod(
            season=4095,
            week=EVERY_DAY,
            start_hour=opens,
            start_minute=0,
            end_hour=23,
            end_minute=59,
            price_max=5,
        ),
    )


#: The window ``_peak(23, 4)`` defines over the walks below.
WINDOW = ((at(4.0), at(9.0)),)


def _scenario(**kw: Any) -> Scenario:
    base: dict[str, Any] = {
        "start": T0,
        "horizon": timedelta(hours=12),
        "tz": "UTC",
        "state": HeaterState(upper_f=128.0, lower_f=112.0),
        "settings": Settings(setpoint_f=140.9, hp_lower_on_f=105.0),
        "history": History(compressor_stopped_at=at(-2.0)),
        "environment": Environment(ambient_f=AMBIENT_F, humidity=48.0),
    }
    base.update(kw)
    return Scenario(**base)


def _by_hand(
    params: HeaterParams,
    s: Scenario,
    *,
    model: RecoveryModel | None = None,
    physics_usable: bool | None = None,
    draws_on: bool | None = None,
    **kw: Any,
) -> Any:
    """The engine called directly with what ``s`` stands for: a flat
    ambient on an hourly grid (any grid gives a flat ambient), and a
    run under way at the start, not starting there, its probes less
    their warmth while it heats (``running_probes_warm_f``)."""
    stamps = pd.date_range(at(-2), s.until + timedelta(hours=24), freq="1h")
    frame = pd.DataFrame({"ambient_f": [AMBIENT_F] * len(stamps)}, index=stamps)
    physics = TankPhysics(
        params,
        frame,
        s.environment.humidity,
        draws_on=bool(s.loads.draws) if draws_on is None else draws_on,
        recovery_model=model,
        low_confidence_floor=LOW_CONFIDENCE_FLOOR,
    )
    heater = kw.pop(
        "heater",
        Heater(hp_lower_on_f=105.0, element=params.element),
    )

    def start_hold(off: float | None) -> float:
        return start_hold_min(params.compressor, off)

    kw.setdefault("start_hold", start_hold)
    du, dl = (
        params.compressor.running_probes_warm_f
        if s.state.compressor_running and not kw.get("running_starts")
        else (0.0, 0.0)
    )
    kw.setdefault(
        "heated",
        heated_share(
            s.start,
            running=s.state.compressor_running
            and not kw.get("running_starts")
            and not kw.get("running_hold"),
            since=s.state.compressor_running_since,
            stopped_at=s.history.compressor_stopped_at,
        ),
    )
    return walk(
        start=s.start,
        upper_f=s.state.upper_f - du,
        lower_f=s.state.lower_f - dl,
        running=s.state.compressor_running,
        until=s.until,
        setpoint_f=s.settings.setpoint_f,
        heater=heater,
        physics=physics,
        stopped_at=s.history.compressor_stopped_at,
        controller=params.controller,
        **kw,
    )


@pytest.fixture(scope="module")
def params() -> HeaterParams:
    return default_params()


class TestSimulateIsTheEngine:
    def test_a_coast_into_the_tou_window(self, params: HeaterParams) -> None:
        s = _scenario(
            state=HeaterState(upper_f=125.0, lower_f=118.6),
            schedules=Schedules(tou_periods=_peak(23, 4), tou_enabled=True),
        )
        got = simulate(s, params).simulation
        want = _by_hand(
            params,
            s,
            heater=Heater(
                hp_lower_on_f=105.0, tou_windows=WINDOW, element=params.element
            ),
        )
        assert got == want
        assert got.heating

    def test_tou_off_has_no_window(self, params: HeaterParams) -> None:
        s = _scenario(schedules=Schedules(tou_periods=_peak(23, 4)))
        assert simulate(s, params).simulation == _by_hand(params, s)

    def test_the_commands_switch_tou_on(self, params: HeaterParams) -> None:
        s = _scenario(
            schedules=Schedules(tou_periods=_peak(23, 4)),
            commands=Commands(tou_enabled=True),
        )
        want = _by_hand(
            params,
            s,
            heater=Heater(
                hp_lower_on_f=105.0, tou_windows=WINDOW, element=params.element
            ),
        )
        assert simulate(s, params).simulation == want

    def test_reservations_through_every_mode(
        self, params: HeaterParams
    ) -> None:
        # (hour, minute, device mode, setpoint in half-degrees C)
        rows = [(19, 30, 3, 124), (20, 30, 4, 124), (21, 30, 2, 124)]
        rows += [(22, 30, 1, 121)]
        s = _scenario(
            schedules=Schedules(
                reservations=tuple(
                    ReservationEntry(
                        week=EVERY_DAY,
                        hour=h,
                        minute=m,
                        mode=mode,
                        setpoint_half_c=sp,
                    )
                    for h, m, mode, sp in rows
                )
            )
        )
        names = {1: "heat_pump", 2: "electric", 3: "energy_saver"}
        names[4] = "high_demand"
        fahrenheit = {124: 62.0 * 9 / 5 + 32, 121: 60.5 * 9 / 5 + 32}
        entries = [
            Entry(
                T0.replace(hour=h, minute=m),
                names[mode],  # type: ignore[arg-type]
                fahrenheit[sp],
                T0,
                f"reservation-{i}",
            )
            for i, (h, m, mode, sp) in enumerate(rows)
        ]
        got = simulate(s, params)
        assert got.simulation == _by_hand(params, s, entries=entries)
        assert {m.mode for m in got.modes} == {
            "heat_pump",
            "energy_saver",
            "high_demand",
            "electric",
        }

    def test_an_entry_turns_a_powered_off_heater_on(
        self, params: HeaterParams
    ) -> None:
        """Powered off, an entry fires and the heater heats after it (two
        device runs, 2026-09-24); in Vacation the same entry is skipped."""
        e = ReservationEntry(
            week=EVERY_DAY, hour=20, minute=0, mode=1, setpoint_half_c=124
        )

        def run(mode: int) -> Any:
            return simulate(
                _scenario(
                    state=HeaterState(upper_f=110.0, lower_f=95.0),
                    settings=Settings(
                        setpoint_f=140.9, mode=mode, hp_lower_on_f=105.0
                    ),
                    schedules=Schedules(reservations=(e,)),
                ),
                params,
            )

        off = run(6)
        assert off.heating
        assert off.heating[0].start.at >= T0.replace(hour=20)
        assert "powered_on_by_entry" in off.reasons
        assert not run(5).heating

    @pytest.mark.parametrize("mode", [0, 6])
    def test_an_entry_outside_1_to_5_is_not_modelled(
        self, params: HeaterParams, mode: int
    ) -> None:
        """Entry modes are ``ReservationMode`` ids: 5 is Power Off and 0 an
        unused slot; 6 is what earlier library versions wrote for Power
        Off, and what the heater does with it is not known. Neither is
        modelled, and each says so."""
        e = ReservationEntry(
            week=EVERY_DAY, hour=20, minute=0, mode=mode, setpoint_half_c=124
        )
        s = _scenario(schedules=Schedules(reservations=(e,)))
        got = simulate(s, params)
        assert "reservation_mode_not_modelled" in got.reasons
        assert got.simulation == _by_hand(params, s)

    def test_a_disabled_reservation_schedule_is_not_walked(
        self, params: HeaterParams
    ) -> None:
        e = ReservationEntry(
            week=EVERY_DAY, hour=20, minute=0, mode=3, setpoint_half_c=124
        )
        s = _scenario(
            schedules=Schedules(reservations=(e,), reservations_enabled=False)
        )
        assert simulate(s, params).simulation == _by_hand(params, s)

    def test_writes_and_an_element_running(self, params: HeaterParams) -> None:
        s = _scenario(
            state=HeaterState(
                upper_f=103.9,
                lower_f=98.0,
                element_running=True,
                element_running_since=at(-0.05),
            ),
            settings=Settings(setpoint_f=140.9, mode=3, hp_lower_on_f=105.0),
            history=History(compressor_stopped_at=at(-1.0)),
            commands=Commands(
                writes=(
                    Write(at=at(0.75), setpoint_f=137.3, id="lower"),
                    Write(at=at(1.5), mode=4, id="hd"),
                    Write(at=at(4.5), mode=1, setpoint_f=140.9, id="back"),
                )
            ),
        )
        want = _by_hand(
            params,
            s,
            heater=Heater(
                hp_lower_on_f=105.0, mode="energy_saver", element=params.element
            ),
            element_running=True,
            element_running_since=at(-0.05),
            raw_writes=[
                RawWrite(at(0.75), setpoint_f=137.3, id="lower"),
                RawWrite(at(1.5), mode="high_demand", id="hd"),
                RawWrite(
                    at(4.5), mode="heat_pump", setpoint_f=140.9, id="back"
                ),
            ],
        )
        got = simulate(s, params).simulation
        assert got == want
        assert "element" in {h.source for h in got.heating}

    @pytest.mark.parametrize(("mode", "upper"), [(3, 103.0), (4, 136.0)])
    def test_both_running_at_the_start_run_on(
        self, params: HeaterParams, mode: int, upper: float
    ) -> None:
        """An element on at the walk's start, with the compressor, runs
        on from its own on-edge: the upper zone under the mode's later
        start does not begin it afresh."""
        s = _scenario(
            state=HeaterState(
                upper_f=upper,
                lower_f=upper - 20.0,
                compressor_running=True,
                element_running=True,
                element_running_since=at(-0.05),
            ),
            settings=Settings(setpoint_f=140.9, mode=mode, hp_lower_on_f=105.0),
        )
        got = simulate(s, params).simulation
        assert {h.start.cause for h in got.heating if h.start.at == T0} == {
            "running"
        }

    def test_draws(self, params: HeaterParams) -> None:
        showers = tuple(
            Draw(at=at(0.4) + timedelta(minutes=i), gallons=1.6)
            for i in range(8)
        )
        s = _scenario(loads=Loads(draws=showers))
        want = _by_hand(
            params, s, draws=[(d.at, d.gallons, False) for d in showers]
        )
        assert simulate(s, params).simulation == want

    def test_vacation_starts_no_heating(self, params: HeaterParams) -> None:
        s = _scenario(
            state=HeaterState(upper_f=110.0, lower_f=95.0),
            settings=Settings(setpoint_f=140.9, mode=5, hp_lower_on_f=105.0),
        )
        got = simulate(s, params)
        want = _by_hand(
            params,
            s,
            heater=Heater(
                hp_lower_on_f=105.0,
                heating_disabled=True,
                element=params.element,
            ),
        )
        assert got.simulation == want
        assert not got.heating


class _Model:
    """A model that uses what it is given: the physics' minutes, a fifth
    longer, plus the start's hold. It keeps every context it was asked
    about."""

    def __init__(self) -> None:
        self.asked: list[RecoveryContext] = []

    def duration(self, ctx: RecoveryContext) -> ModelDuration:
        self.asked.append(ctx)
        hold = ctx.start_hold_minutes
        return ModelDuration(
            minutes=ctx.physics.minutes * 1.2 + hold,
            start_hold_minutes=hold,
            confidence=0.9,
            reasons=() if ctx.physics.estimate is not None else ("unusable",),
        )


def _hold(gap: float | None) -> float:
    """A start's hold, minutes: a sixth of the gap since the last stop,
    at most 30 (unknown: 30)."""
    return 30.0 if gap is None else min(gap / 6.0, 30.0)


#: A tank whose lower zone is below the start threshold: a start at T0.
COLD = HeaterState(upper_f=128.0, lower_f=100.0)


class TestAModelsInputs:
    """Each of a model's inputs reaches the engine as given: the walk is
    the engine's called by hand with it, and differs from the walk
    without it."""

    def _both(
        self, params: HeaterParams, s: Scenario, **kw: Any
    ) -> tuple[Any, Any, _Model]:
        model = _Model()
        got = simulate(s, params, recovery=model, **kw).simulation
        want = _by_hand(
            params,
            s,
            model=_Model(),
            draws=[(d.at, d.gallons, False) for d in s.loads.draws],
            **kw,
        )
        return got, want, model

    def test_none_given_is_the_engines_defaults(
        self, params: HeaterParams
    ) -> None:
        s = _scenario(state=COLD)
        got, want, model = self._both(params, s)
        assert got == want
        assert model.asked
        # Stopped two hours before: the parameters' hold.
        assert model.asked[0].start_hold_minutes == start_hold_min(
            params.compressor, 120.0
        )
        assert all(len(c.layers_f) == params.tank.layers for c in model.asked)

    def test_the_start_hold(self, params: HeaterParams) -> None:
        s = _scenario(state=COLD)
        got, want, model = self._both(params, s, start_hold=_hold)
        assert got == want
        # Stopped two hours before: a 20-minute hold.
        assert model.asked[0].start_hold_minutes == pytest.approx(20.0)
        assert got != simulate(s, params, recovery=_Model()).simulation

    def test_a_running_compressors_hold(self, params: HeaterParams) -> None:
        s = _scenario(
            state=HeaterState(
                upper_f=128.0, lower_f=100.0, compressor_running=True
            )
        )
        got, want, _ = self._both(params, s, running_hold=15.0)
        assert got == want
        assert got != simulate(s, params, recovery=_Model()).simulation

    def test_a_running_compressor_starting_now_stirs(
        self, params: HeaterParams
    ) -> None:
        # Under way, its cold bottom was stirred as its heating began;
        # starting at the scenario's start (a recorded start replayed),
        # the stir is its own, and the condenser heats the pool back.
        n = params.tank.layers
        layers = (80.0, 90.0, *([115.0] * (n - 4)), 130.0, 132.0)
        s = _scenario(
            state=HeaterState(
                upper_f=130.0,
                lower_f=115.0,
                layers_f=layers,
                compressor_running=True,
            )
        )
        going = simulate(s, params).simulation.heating[0]
        starting = simulate(s, params, running_starts=True).simulation
        assert starting.heating[0].end - going.end > timedelta(minutes=5)

    def test_with_no_model_the_physics_follows_the_hold(
        self, params: HeaterParams
    ) -> None:
        """The physics climbs after the hold, so a longer one ends the
        recovery that much later, and a little more: the tank cools
        through the hold, which heats nothing."""
        s = _scenario(state=COLD)
        plain = simulate(s, params).simulation.heating[0]
        held = simulate(s, params, start_hold=_hold).simulation.heating[0]
        extra = timedelta(
            minutes=_hold(120.0) - start_hold_min(params.compressor, 120.0)
        )
        assert extra <= held.end - plain.end < extra + timedelta(minutes=1)
        # Level under the lower probe, so the start's stir changes nothing.
        level = estimate(layout(params), 128.0, 100.0).layers_f
        running = _scenario(
            state=HeaterState(
                upper_f=128.0,
                lower_f=100.0,
                layers_f=level,
                compressor_running=True,
            )
        )
        late = simulate(running, params, running_hold=15.0).simulation
        now = simulate(running, params).simulation
        later = late.heating[0].end - now.heating[0].end
        assert timedelta(minutes=15) <= later < timedelta(minutes=16)


class TestWhatTheResultSays:
    def test_defaults_are_named(self, params: HeaterParams) -> None:
        s = _scenario(
            history=History(),
            environment=Environment(ambient_f=AMBIENT_F),
            settings=Settings(setpoint_f=140.9),
        )
        used = simulate(s, params).defaults_used
        assert "humidity=50.0" in used
        assert "inlet_f=58.0" in used
        assert any(d.startswith("compressor_stopped_at=None") for d in used)
        assert any(d.startswith("hp_lower_on_f=None") for d in used)

    def test_a_tank_made_of_its_probes_says_so(
        self, params: HeaterParams
    ) -> None:
        assert "tank_profile_estimated" in simulate(_scenario(), params).reasons

    def test_given_layers_are_where_it_starts(
        self, params: HeaterParams
    ) -> None:
        n = params.tank.layers
        layers = tuple(100.0 + 3.0 * k for k in range(n))
        s = _scenario(
            state=HeaterState(upper_f=125.0, lower_f=110.0, layers_f=layers)
        )
        got = simulate(s, params)
        assert "tank_profile_estimated" not in got.reasons
        physics = TankPhysics(
            params, pd.DataFrame({"ambient_f": []}), None, draws_on=False
        )
        start = got.points[0]
        assert (start.upper_f, start.lower_f) == physics.observe(
            physics.layers(layers)
        )
        assert got.points != simulate(_scenario(), params).points
        wrong = _scenario(
            state=HeaterState(
                upper_f=125.0, lower_f=110.0, layers_f=layers[:-1]
            )
        )
        with pytest.raises(ValueError, match="layers"):
            simulate(wrong, params)

    def test_given_inputs_are_not_defaults(self, params: HeaterParams) -> None:
        s = _scenario(
            environment=Environment(
                ambient_f=AMBIENT_F, humidity=50.0, inlet_f=60.0
            )
        )
        used = simulate(s, params).defaults_used
        assert not [d for d in used if d.startswith(("humidity", "inlet_f"))]

    def test_a_mode_the_engine_does_not_model_is_a_reason(
        self, params: HeaterParams
    ) -> None:
        s = _scenario(
            commands=Commands(writes=(Write(at=at(1.0), mode=5),)),
        )
        assert "write_mode_not_modelled" in simulate(s, params).reasons

    def test_a_write_into_vacation_is_dropped_whole(
        self, params: HeaterParams
    ) -> None:
        s = _scenario(
            commands=Commands(
                writes=(Write(at=at(1.0), mode=5, setpoint_f=120.0),)
            ),
        )
        r = simulate(s, params)
        assert "write_mode_not_modelled" in r.reasons
        assert not r.simulation.writes

    def test_a_truncated_recovery_is_refused_by_name(
        self, params: HeaterParams
    ) -> None:
        weak = replace(
            params,
            compressor=replace(
                params.compressor,
                heat_btu_h=600.0,
                heat_btu_h_per_air_f=0.0,
                heat_btu_h_per_water_f=0.0,
            ),
        )
        s = _scenario(
            state=HeaterState(
                upper_f=110.0, lower_f=100.0, compressor_running=True
            ),
            # Inside the heat pump's range (41 °F and up).
            environment=Environment(ambient_f=45.0),
        )
        # The heater runs on, as a real one short of its target does.
        (run,) = simulate(s, weak).simulation.heating
        assert run.stop == "horizon"
        with pytest.raises(SimulationError, match="short of the target"):
            active_cycle(s.state, s.settings, s.environment, weak, at=s.start)

    def test_an_unmeasured_inlet_with_draws_says_so(
        self, params: HeaterParams
    ) -> None:
        s = _scenario(loads=Loads(draws=(Draw(at=at(1.0), gallons=10.0),)))
        assert "inlet_temp_modelled" in simulate(s, params).reasons
        measured = simulate(s, params, inlet_measured=True)
        assert "inlet_temp_modelled" not in measured.reasons
        assert (
            "inlet_temp_modelled" not in simulate(_scenario(), params).reasons
        )

    def test_standby_says_when_no_tou_schedule_was_laid_out(
        self, params: HeaterParams
    ) -> None:
        s = _scenario()
        t = standby(
            s.state,
            s.environment,
            Loads(),
            params,
            start=s.start,
            until=s.until,
            settings=s.settings,
        )
        assert "tou_schedule_unknown" in t.reasons
        known = standby(
            s.state,
            s.environment,
            Loads(),
            params,
            start=s.start,
            until=s.until,
            settings=s.settings,
            schedules=Schedules(),
        )
        assert "tou_schedule_unknown" not in known.reasons

    def test_a_draw_moves_the_tank(self, params: HeaterParams) -> None:
        """The layers take a draw as water through the tank."""
        s = _scenario(loads=Loads(draws=(Draw(at=at(1.0), gallons=30.0),)))
        t = standby(
            s.state,
            s.environment,
            s.loads,
            params,
            start=s.start,
            until=s.until,
        )
        quiet = standby(
            s.state,
            s.environment,
            Loads(),
            params,
            start=s.start,
            until=s.until,
        )
        assert t.points[-1].lower_f < quiet.points[-1].lower_f - 5.0

    def test_a_written_setpoint_is_held_as_the_device_holds_it(
        self, params: HeaterParams
    ) -> None:
        s = _scenario(
            commands=Commands(writes=(Write(at=at(1.0), setpoint_f=146.0),)),
        )
        (w,) = simulate(s, params).simulation.writes
        assert w.setpoint_f == 146.3

    @pytest.mark.parametrize("slot", [timedelta(0), timedelta(minutes=-10)])
    def test_a_slot_must_be_positive(
        self, params: HeaterParams, slot: timedelta
    ) -> None:
        """Copilot's review of #162: a negative slot walked backwards
        forever, and a zero one divided by zero."""
        r = simulate(
            _scenario(state=HeaterState(upper_f=110.0, lower_f=100.0)), params
        )
        with pytest.raises(ValueError, match="positive"):
            r.energy_by_slot(slot)
        with pytest.raises(ValueError, match="positive"):
            r.energy_by_source(slot)

    def test_energy_adds_up(self, params: HeaterParams) -> None:
        r = simulate(
            _scenario(state=HeaterState(upper_f=110.0, lower_f=100.0)), params
        )
        assert r.input_wh is not None and r.input_wh > 0
        slots = r.energy_by_slot()
        assert sum(wh for _, wh in slots if wh is not None) == pytest.approx(
            r.input_wh
        )
        for (a, total), (b, comp, element) in zip(
            slots, r.energy_by_source(), strict=True
        ):
            assert a == b
            assert total == pytest.approx((comp or 0.0) + element)

    def test_ambient_readings_are_used(self, params: HeaterParams) -> None:
        cold = _scenario(
            state=HeaterState(upper_f=110.0, lower_f=100.0),
            environment=Environment(
                ambient_f=((at(-1), 45.0), (at(12), 45.0)), humidity=48.0
            ),
        )
        warm = cold.model_copy(
            update={"environment": Environment(ambient_f=75.0, humidity=48.0)}
        )
        first_cold = simulate(cold, params).heating[0]
        first_warm = simulate(warm, params).heating[0]
        assert first_cold.end > first_warm.end


class TestRecoveryAndStandby:
    def test_recovery_is_the_first_heating_interval(
        self, params: HeaterParams
    ) -> None:
        state = HeaterState(upper_f=110.0, lower_f=100.0)
        settings = Settings(setpoint_f=140.9, hp_lower_on_f=105.0)
        env = Environment(ambient_f=AMBIENT_F, humidity=48.0)
        r = recovery(state, settings, env, params, at=T0)
        whole = simulate(
            Scenario(
                start=T0,
                horizon=timedelta(hours=24),
                tz="UTC",
                state=state,
                settings=settings,
                environment=env,
            ),
            params,
        )
        assert r.interval == whole.heating[0]
        assert r.ready_at == whole.heating[0].end
        assert r.ready_at is not None
        assert r.minutes == pytest.approx(
            (r.ready_at - T0).total_seconds() / 60
        )
        assert r.path[-1].at <= r.ready_at

    def test_a_full_tank_has_no_recovery(self, params: HeaterParams) -> None:
        r = recovery(
            HeaterState(upper_f=141.0, lower_f=140.5),
            Settings(setpoint_f=140.9, hp_lower_on_f=105.0),
            Environment(ambient_f=AMBIENT_F),
            params,
            at=T0,
            horizon=timedelta(hours=1),
        )
        assert r.interval is None and r.ready_at is None
        assert "no_recovery_within_horizon" in r.reasons

    def test_tou_caps_a_recovery(self, params: HeaterParams) -> None:
        state = HeaterState(upper_f=110.0, lower_f=100.0)
        settings = Settings(setpoint_f=140.9, hp_lower_on_f=105.0)
        env = Environment(ambient_f=AMBIENT_F, humidity=48.0)
        # A window open from the start: far short, the heater starts at
        # once, and the recovery stops short of the setpoint.
        sched = Schedules(tou_periods=_peak(18, 4), tou_enabled=True)
        held = recovery(state, settings, env, params, at=T0, schedules=sched)
        free = recovery(state, settings, env, params, at=T0)
        assert held.interval is not None and free.interval is not None
        assert held.interval.capped and held.interval.stop == "cap"
        assert not free.interval.capped and free.interval.stop == "target"
        assert held.ready_at < free.ready_at  # type: ignore[operator]
        cap = params.controller.tou_cap_f
        assert held.path[-1].lower_f == pytest.approx(140.9 - cap, abs=0.1)

    def test_standby_cools_and_draws_take_heat(
        self, params: HeaterParams
    ) -> None:
        state = HeaterState(upper_f=140.0, lower_f=138.0)
        env = Environment(ambient_f=AMBIENT_F)
        quiet = standby(state, env, Loads(), params, start=T0, until=at(6.0))
        drawn = standby(
            state,
            env,
            Loads(draws=(Draw(at=at(1.0), gallons=15.0),)),
            params,
            start=T0,
            until=at(6.0),
        )
        assert quiet.points[0].at == T0 and quiet.points[-1].at == at(6.0)
        assert quiet.points[-1].upper_f < 140.0
        assert drawn.points[-1].lower_f < quiet.points[-1].lower_f


class TestADrawOnACoastsEdge:
    """A draw at the instant a coast ends is taken once, and the walk
    goes on past it."""

    @staticmethod
    def _physics(params: HeaterParams) -> TankPhysics:
        stamps = pd.date_range(at(-1), at(6), freq="10min")
        frame = pd.DataFrame({"ambient_f": AMBIENT_F}, index=stamps)
        return TankPhysics(params, frame, 50.0, draws_on=True)

    @pytest.mark.parametrize("gal", [20.0, 40.0])
    def test_one_taking_the_upper_zone_to_an_element_starts_it(
        self, params: HeaterParams, gal: float
    ) -> None:
        """High Demand, its lower trigger unknown: the draw takes the
        upper zone past the element's start, which answers the tank the
        draw leaves."""
        draw = (at(32 / 60), gal, False)
        sim = walk(
            start=T0,
            upper_f=118.5,
            lower_f=86.7,
            running=False,
            until=at(50 / 60),
            setpoint_f=130.0,
            heater=Heater(
                hp_lower_on_f=None, mode="high_demand", element=params.element
            ),
            physics=self._physics(params),
            draws=[draw],
            stopped_at=at(-1.0),
        )
        assert [h.start.at for h in sim.heating if h.source == "element"][
            -1
        ] == draw[0]
        assert len([p for p in sim.points if p.at == draw[0]]) == 2

    def test_one_meeting_the_coasts_stop_is_taken_once(
        self, params: HeaterParams
    ) -> None:
        """A draw that takes the lower zone out of the heat pump's range
        ends the coast there: the walk goes on from the tank it left."""
        cold = replace(params, draw=replace(params.draw, inlet_temp_f=40.0))
        physics = self._physics(cold)
        draw = (at(1.0), 30.0, False)
        sim = walk(
            start=T0,
            upper_f=60.0,
            lower_f=53.0,
            running=False,
            until=at(3.0),
            setpoint_f=120.0,
            heater=Heater(hp_lower_on_f=None, heating_disabled=True),
            physics=physics,
            draws=[draw],
        )
        once = physics.advance(
            T0, physics.estimate(60.0, 53.0), at(3.0), [draw]
        )
        end = sim.points[-1]
        assert (end.upper_f, end.lower_f) == pytest.approx(
            physics.observe(once.state), abs=1e-9
        )
        assert len([p for p in sim.points if p.at == draw[0]]) == 2


class TestAnElementStopsAtItsOffPoint:
    """An element stops where its zone reaches its off point, though
    something else lifts the zone too: it is not charged at the
    setpoint for the rest of its rise at its own rate."""

    def test_with_the_compressor_lifting_the_lower_zone(
        self, params: HeaterParams
    ) -> None:
        r = simulate(
            _scenario(
                horizon=timedelta(hours=2),
                state=HeaterState(
                    upper_f=129.0, lower_f=52.0, element_running=True
                ),
                settings=Settings(
                    setpoint_f=122.0, mode=4, hp_lower_on_f=105.0
                ),
            ),
            params,
        )
        (el,) = [h for h in r.heating if h.source == "element"]
        assert el.zone == "lower"
        assert "compressor" in {h.source for h in r.heating}
        at_end = [p for p in r.points if p.at == el.end]
        assert at_end and at_end[-1].lower_f == pytest.approx(122.0, abs=0.06)
        stop = at_end[-1].lower_f
        assert all(p.lower_f < stop for p in r.points if p.at < el.end)

    @pytest.mark.parametrize("mode", [3, 4])
    def test_a_draw_after_its_off_point(
        self, params: HeaterParams, mode: int
    ) -> None:
        """A walk to the next draw in one coast (``_nothing_before``)
        stops at the element's off point as any coast does."""

        def run(draws: tuple[Draw, ...]) -> Any:
            return simulate(
                _scenario(
                    horizon=timedelta(hours=1),
                    state=HeaterState(
                        upper_f=110.0, lower_f=135.0, element_running=True
                    ),
                    settings=Settings(
                        setpoint_f=140.0, mode=mode, hp_lower_on_f=105.0
                    ),
                    environment=Environment(ambient_f=70.0, humidity=48.0),
                    loads=Loads(draws=draws),
                ),
                params,
            )

        late = (Draw(at=at(0.2), gallons=0.5),)
        ends = [
            next(h.end for h in r.heating if h.source == "element")
            for r in (run(()), run(late))
        ]
        assert ends[0] < at(0.2)
        assert abs((ends[1] - ends[0]).total_seconds()) < 1.0

    @pytest.mark.parametrize("mode", [3, 4])
    def test_an_inverted_tank_mixes_wherever_the_walk_is_cut(
        self, params: HeaterParams, mode: int
    ) -> None:
        """A walk starting with the lower zone above the upper mixes it
        at once: the element on then stops where the mixed zone reaches
        its off point, a write mid-run or not."""

        def run(writes: tuple[Write, ...]) -> Any:
            return simulate(
                _scenario(
                    horizon=timedelta(hours=1),
                    state=HeaterState(
                        upper_f=110.0, lower_f=135.0, element_running=True
                    ),
                    settings=Settings(
                        setpoint_f=140.0, mode=mode, hp_lower_on_f=105.0
                    ),
                    environment=Environment(ambient_f=70.0, humidity=48.0),
                    commands=Commands(writes=writes),
                ),
                params,
            )

        plain = run(())
        written = run((Write(at=at(2 / 60), setpoint_f=140.0),))
        ends = [
            [h.end for h in r.heating if h.source == "element"]
            for r in (plain, written)
        ]
        assert len(ends[0]) == 1
        assert abs((ends[0][0] - ends[1][0]).total_seconds()) < 1.0
        # It is not charged with its zone already at its off point.
        end = ends[0][0]
        assert end - T0 < timedelta(minutes=15)
        assert all(p.upper_f < 140.0 for p in plain.points if p.at < end)


class TestARunUnderWayAtTheStart:
    """Its probes read warm over the water while it heats
    (``CompressorParams.running_probes_warm_f``): the walk starts from
    the water, so much cooler at them."""

    def test_its_tank_is_the_probes_less_their_warmth(
        self, params: HeaterParams
    ) -> None:
        du, dl = params.compressor.running_probes_warm_f
        assert (du, dl) == (0.51, 0.91)
        state = HeaterState(
            upper_f=128.0, lower_f=110.0, compressor_running=True
        )
        first = simulate(_scenario(state=state), params).simulation.points[0]
        assert (first.upper_f, first.lower_f) == pytest.approx(
            (128.0 - du, 110.0 - dl), abs=0.02
        )
        # Its layers given, they are moved so much at the probes.
        n = params.tank.layers
        layers = (95.0, 100.0, *([118.0] * (n - 4)), 127.0, 128.0)
        laid = simulate(
            _scenario(state=state.model_copy(update={"layers_f": layers})),
            params,
        ).simulation.points[0]
        plain = simulate(
            _scenario(
                state=state.model_copy(
                    update={"layers_f": layers, "compressor_running": False}
                )
            ),
            params,
        ).simulation.points[0]
        assert laid.upper_f == pytest.approx(plain.upper_f - du, abs=0.02)
        assert laid.lower_f == pytest.approx(plain.lower_f - dl, abs=0.02)

    def test_it_runs_longer_than_the_probes_as_read(
        self, params: HeaterParams
    ) -> None:
        s = _scenario(
            state=HeaterState(
                upper_f=128.0, lower_f=110.0, compressor_running=True
            )
        )
        warm = simulate(s, params).simulation.heating[0]
        read = simulate(
            s,
            replace(
                params,
                compressor=replace(
                    params.compressor, running_probes_warm_f=(0.0, 0.0)
                ),
            ),
        ).simulation.heating[0]
        assert warm.end - read.end > timedelta(minutes=3)

    def test_a_run_starting_there_reads_them_as_read(
        self, params: HeaterParams
    ) -> None:
        # Starting at the start (a recorded start replayed), its probes
        # are at rest.
        s = _scenario(
            state=HeaterState(
                upper_f=128.0, lower_f=110.0, compressor_running=True
            )
        )
        first = simulate(s, params, running_starts=True).simulation.points[0]
        assert (first.upper_f, first.lower_f) == pytest.approx(
            (128.0, 110.0), abs=0.02
        )
        idle = s.state.model_copy(update={"compressor_running": False})
        first = simulate(
            s.model_copy(update={"state": idle}), params
        ).simulation.points[0]
        assert (first.upper_f, first.lower_f) == pytest.approx(
            (128.0, 110.0), abs=0.02
        )

    def test_a_run_ending_now_ends_on_the_water(
        self, params: HeaterParams
    ) -> None:
        # Its probe at the stop, the water under it is not: the walk and
        # the active cycle both heat on to the water's stop.
        s = _scenario(
            state=HeaterState(
                upper_f=141.0, lower_f=142.2, compressor_running=True
            )
        )
        stop = s.settings.setpoint_f + params.controller.hp_stop_overshoot_f
        assert s.state.lower_f >= stop
        cycle = active_cycle(
            s.state, s.settings, s.environment, params, at=s.start
        )
        run = simulate(s, params).simulation.heating[0]
        assert cycle.remaining_minutes is not None
        assert cycle.remaining_minutes > 0.0
        assert run.end - s.start > timedelta(0)
        dl = params.compressor.running_probes_warm_f[1]
        past = s.state.model_copy(update={"lower_f": stop + dl})
        done = active_cycle(past, s.settings, s.environment, params, at=s.start)
        assert done.remaining_minutes == 0.0

    def test_a_forecast_from_the_water(self, params: HeaterParams) -> None:
        from nwp500.sim.api import forecast

        state = HeaterState(
            upper_f=139.0, lower_f=140.5, compressor_running=True
        )
        got = forecast(
            state,
            Settings(setpoint_f=140.0, hp_lower_on_f=105.0),
            Environment(ambient_f=AMBIENT_F, humidity=48.0),
            params,
            at=T0,
            target_time=T0 + timedelta(hours=1),
            target_lower_f=140.0,
            history=History(compressor_stopped_at=at(-2.0)),
        )
        assert got.status != "no_heating_required"
        dl = params.compressor.running_probes_warm_f[1]
        assert got.lower_f_at_start <= 140.5 - dl + 0.02

    def test_a_walks_end_state_is_its_water_next(
        self, params: HeaterParams
    ) -> None:
        from nwp500.sim.api import next_recovery

        first = simulate(
            _scenario(
                horizon=timedelta(minutes=30),
                state=HeaterState(
                    upper_f=126.0, lower_f=112.0, compressor_running=True
                ),
            ),
            params,
        )
        end = first.end_state
        assert end is not None and end.compressor_running
        then = _scenario(start=first.until, state=end)
        at_rest = replace(
            params,
            compressor=replace(
                params.compressor, running_probes_warm_f=(0.0, 0.0)
            ),
        )
        got = next_recovery(then, params)
        want = next_recovery(
            then.model_copy(
                update={"state": end.model_copy(update={"resume": None})}
            ),
            at_rest,
        )
        assert got == want


class TestTheLowerTriggersHoldMargin:
    """In ``heat_pump`` the lower trigger waits only while the upper zone
    is ``ControllerParams.lower_hold_margin_f`` or more above the
    setpoint: two starts nearer it, and the hold it was built on."""

    PST = "America/Los_Angeles"

    @staticmethod
    def _walk(
        params: HeaterParams,
        start: datetime,
        upper: float,
        lower: float,
        *,
        windows: tuple[tuple[datetime, datetime], ...] = (),
        hours: float = 3.0,
    ) -> Any:
        return simulate(
            Scenario(
                start=start,
                horizon=timedelta(hours=hours),
                tz=TestTheLowerTriggersHoldMargin.PST,
                state=HeaterState(upper_f=upper, lower_f=lower),
                settings=Settings(setpoint_f=120.2, hp_lower_on_f=104.9),
                history=History(
                    compressor_stopped_at=start - timedelta(hours=3)
                ),
                environment=Environment(ambient_f=AMBIENT_F, humidity=48.0),
            ),
            params,
            tou_windows_in_force=windows,
        )

    def test_at_a_windows_close_2_f_above_the_setpoint_it_starts(
        self, params: HeaterParams
    ) -> None:
        """2026-12-01 21:00:01 PST, the TOU window's close: upper zone
        122.2 °F, lower 75.2 °F, setpoint 120.2 °F; it started."""
        closes = datetime(2026, 12, 2, 5, 0, tzinfo=UTC)  # 21:00 PST
        start = closes - timedelta(minutes=20)
        got = self._walk(
            params,
            start,
            122.4,
            75.4,
            windows=((closes - timedelta(hours=5), closes),),
        )
        first = got.heating[0].start
        assert (first.at, first.trigger) == (closes, "lower_at_tou_close")
        assert "lower_trigger_held_uncertain" not in got.reasons

    def test_outside_a_window_6_3_f_above_the_setpoint_it_starts(
        self, params: HeaterParams
    ) -> None:
        """2026-12-02 07:00:45 PST, outside any window: upper zone
        ~126.5 °F, the lower crossing ~104.2 °F, setpoint 120.2 °F; it
        started within the minute."""
        start = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)  # 07:00 PST
        got = self._walk(params, start, 126.5, 104.2)
        first = got.heating[0].start
        assert (first.at, first.trigger) == (start, "lower")
        assert "lower_trigger_held_uncertain" not in got.reasons

    def test_14_f_above_the_setpoint_it_still_holds(
        self, params: HeaterParams
    ) -> None:
        """2026-10-03: the hold-off entry left the upper zone 14.04 °F
        above a 120.2 °F setpoint, the lower zone fell to 99.5 °F, and
        nothing started."""
        start = datetime(2026, 10, 3, 18, 0, tzinfo=UTC)
        got = self._walk(params, start, 134.24, 99.5, hours=1.0)
        assert got.heating == []
        assert "lower_trigger_held_uncertain" in got.reasons


class TestAPowerOffPartwayThrough:
    """A Power Off entry or write later in the walk: on the heater
    tested, a Power Off entry powered it off at its minute, it kept its
    own setpoint, and the next entry turned it on again."""

    OFF = ReservationEntry(
        week=EVERY_DAY, hour=20, minute=0, mode=5, setpoint_half_c=100
    )
    ON = ReservationEntry(
        week=EVERY_DAY, hour=23, minute=0, mode=1, setpoint_half_c=122
    )
    DRAW = Draw(at=T0.replace(hour=21), gallons=40.0)

    def _off_then_on(self, params: HeaterParams) -> Any:
        return simulate(
            _scenario(
                horizon=timedelta(hours=6),
                state=HeaterState(
                    upper_f=125.0, lower_f=100.0, compressor_running=True
                ),
                schedules=Schedules(reservations=(self.OFF, self.ON)),
                loads=Loads(draws=(self.DRAW,)),
            ),
            params,
        )

    def test_it_stops_a_run_and_holds_through_a_draw(
        self, params: HeaterParams
    ) -> None:
        off, on = T0.replace(hour=20), T0.replace(hour=23)
        got = self._off_then_on(params)
        first = got.heating[0]
        assert (first.start.cause, first.end, first.stop) == (
            "running",
            off,
            "power",
        )
        later = [h.start.at for h in got.heating[1:]]
        assert later and all(t >= on for t in later)
        assert "powered_on_by_entry" in got.reasons
        # Off through the draw, the lower zone under its setting.
        span = [p for p in got.points if off < p.at < on]
        assert span and all(p.heating_disabled for p in span)
        assert min(p.lower_f for p in span) < 105.0
        assert not any(p.heating_disabled for p in got.points if p.at > on)
        # The entry fired, its setpoint not taken: the heater keeps its
        # own.
        fired = [w for w in got.writes if w.at == off]
        assert [(w.mode, w.setpoint_f, w.outcome) for w in fired] == [
            ("power_off", None, "fired")
        ]
        assert all(p.setpoint_f == 140.9 for p in span)
        took = [m for m in got.mode_writes if m.mode == "power_off"]
        assert [m.took_at for m in took] == [off]
        assert got.end_history.compressor_stopped_at is not None

    def test_it_loses_heat_at_the_standby_rate(
        self, params: HeaterParams
    ) -> None:
        """Off, the tank coasts as one walked from the same tank in Power
        Off does: the same standby loss and the same draw."""
        off, on = T0.replace(hour=20), T0.replace(hour=23)
        got = self._off_then_on(params)
        at_off = [p for p in got.points if p.at == off][-1]
        assert at_off.layers_f is not None
        alone = simulate(
            _scenario(
                start=off,
                horizon=on - off,
                state=HeaterState(
                    upper_f=at_off.upper_f,
                    lower_f=at_off.lower_f,
                    layers_f=at_off.layers_f,
                ),
                settings=Settings(
                    setpoint_f=140.9, mode=6, hp_lower_on_f=105.0
                ),
                history=History(compressor_stopped_at=off),
                loads=Loads(draws=(self.DRAW,)),
            ),
            params,
        )
        assert alone.heating == []

        def path(points: Any) -> list[tuple[datetime, float, float]]:
            return [
                (p.at, p.upper_f, p.lower_f) for p in points if off < p.at < on
            ]

        ours, theirs = path(got.points), path(alone.points)
        assert [q[0] for q in ours] == [q[0] for q in theirs]
        for (_, u0, l0), (_, u1, l1) in zip(ours, theirs, strict=True):
            assert (u0, l0) == pytest.approx((u1, l1), abs=1e-9)

    def test_a_direct_power_off_write(self, params: HeaterParams) -> None:
        """``Write(mode=6)``: the heater turned off at its instant, with
        what runs stopped, and no entry to turn it on again."""
        at_ = at(0.5)
        got = simulate(
            _scenario(
                horizon=timedelta(hours=3),
                state=HeaterState(
                    upper_f=125.0, lower_f=100.0, compressor_running=True
                ),
                commands=Commands(writes=(Write(at=at_, mode=6, id="off"),)),
            ),
            params,
        )
        assert "write_mode_not_modelled" not in got.reasons
        assert [(h.end, h.stop) for h in got.heating] == [(at_, "power")]
        assert [(m.mode, m.owner, m.took_at) for m in got.mode_writes] == [
            ("power_off", "raw", at_)
        ]
        assert got.end_settings is not None and got.end_settings.mode == 6

    def test_a_start_due_at_its_minute_is_dropped(
        self, params: HeaterParams
    ) -> None:
        """A start the lockout deferred to the Power Off's minute does
        not run for no time: the Power Off drops it."""
        off = T0.replace(hour=20)
        lockout = params.controller.restart_lockout
        got = simulate(
            _scenario(
                start=off - timedelta(minutes=2),
                horizon=timedelta(hours=1),
                state=HeaterState(upper_f=125.0, lower_f=100.0),
                history=History(compressor_stopped_at=off - lockout),
                schedules=Schedules(reservations=(self.OFF,)),
            ),
            params,
        )
        assert got.heating == []
        assert got.end_settings is not None and got.end_settings.mode == 6

    @pytest.mark.parametrize("first", [2, 6])
    def test_a_start_made_at_its_instant_does_not_run(
        self, params: HeaterParams, first: int
    ) -> None:
        """Electric and Power Off written at one instant, in either
        order: the Power Off wins, and the element Electric would start
        there does not run."""
        at_ = at(0.5)
        modes = (first, 8 - first)
        got = simulate(
            _scenario(
                horizon=timedelta(hours=2),
                state=HeaterState(
                    upper_f=125.0, lower_f=100.0, compressor_running=True
                ),
                commands=Commands(
                    writes=tuple(Write(at=at_, mode=m) for m in modes)
                ),
            ),
            params,
        )
        # The run under way stops there; no element is started.
        assert [(h.source, h.end) for h in got.heating] == [("compressor", at_)]
        assert got.end_settings is not None and got.end_settings.mode == 6

    def test_its_entry_setpoint_is_not_checked(
        self, params: HeaterParams
    ) -> None:
        """A Power Off entry's setpoint is not written, so one outside
        the range does not refuse the walk."""
        off = self.OFF.model_copy(update={"setpoint_half_c": 0})
        got = simulate(
            _scenario(
                horizon=timedelta(hours=6),
                commands=Commands(reservations=(off,)),
            ),
            params,
        )
        assert [m.mode for m in got.mode_writes] == ["power_off"]

    def test_a_direct_write_turns_it_on(self, params: HeaterParams) -> None:
        """Off by a write and on by another: the heater heats after."""
        off, on = at(0.5), at(2.0)
        got = simulate(
            _scenario(
                horizon=timedelta(hours=6),
                state=HeaterState(upper_f=125.0, lower_f=100.0),
                commands=Commands(
                    writes=(Write(at=off, mode=6), Write(at=on, mode=1))
                ),
            ),
            params,
        )
        assert "powered_on_by_write" in got.reasons
        first, *later = got.heating
        assert (first.end, first.stop) == (off, "power")
        assert later and all(h.start.at >= on for h in later)
        assert got.end_settings is not None and got.end_settings.mode == 1

    @pytest.mark.parametrize(
        ("upper", "lower", "starts"),
        [(123.6, 113.7, True), (129.0, 118.2, False)],
    )
    @pytest.mark.parametrize("by", ["start", "walk"])
    def test_a_power_on_starts_on_the_lower_zone(
        self,
        params: HeaterParams,
        upper: float,
        lower: float,
        starts: bool,
        by: str,
    ) -> None:
        """Turned on in ``heat_pump`` with the upper zone above the
        setpoint, the compressor starts at the entry's minute when the
        lower zone is ``mode_write_lower_starts_f`` or more short, and
        not when it is less (device power-ons of 2026-12-04), whether
        the walk began off or a Power Off came in it."""
        on = T0.replace(minute=20)
        entry = ReservationEntry(
            week=EVERY_DAY, hour=19, minute=20, mode=1, setpoint_half_c=98
        )
        got = simulate(
            _scenario(
                horizon=timedelta(hours=1),
                state=HeaterState(upper_f=upper, lower_f=lower),
                settings=Settings(
                    setpoint_f=120.2,
                    mode=6 if by == "start" else 1,
                    hp_lower_on_f=105.0,
                ),
                schedules=Schedules(reservations=(entry,)),
                commands=Commands(
                    writes=() if by == "start" else (Write(at=at(0.1), mode=6),)
                ),
            ),
            params,
        )
        assert "powered_on_by_entry" in got.reasons
        starts_at = [h.start.at for h in got.heating]
        if starts:
            assert starts_at and on <= starts_at[0] < on + timedelta(minutes=1)
        else:
            assert not starts_at

    def test_inside_a_tou_window_it_is_taken_at_its_minute(
        self, params: HeaterParams
    ) -> None:
        """An entry's mode is held to a window's close; a Power Off entry
        is taken at its minute there too, which nothing has shown."""
        off = ReservationEntry(
            week=EVERY_DAY, hour=0, minute=0, mode=5, setpoint_half_c=100
        )
        got = simulate(
            _scenario(
                start=at(3.5),
                horizon=timedelta(hours=3),
                state=HeaterState(upper_f=120.0, lower_f=100.0),
                schedules=Schedules(
                    tou_enabled=True,
                    tou_periods=_peak(23, 4),
                    reservations=(off,),
                ),
            ),
            params,
        )
        minute = at(5.0)
        assert WINDOW[0][0] < minute < WINDOW[0][1]
        took = [m for m in got.mode_writes if m.mode == "power_off"]
        assert [(m.took_at, m.held) for m in took] == [(minute, False)]
        assert all(p.heating_disabled for p in got.points if p.at > minute)
        assert all(h.end <= minute for h in got.heating)
        assert "power_off_in_window_unobserved" in got.reasons
