"""How near a walk came to the heat pump's start triggers
(``nwp500.sim.margins``)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sim_cases import level_state
from test_sim_api import WINDOW, _peak, _scenario, at

from nwp500.sim import (
    CirculationRun,
    Draw,
    HeaterState,
    Loads,
    Schedules,
    Settings,
    default_params,
    simulate,
)
from nwp500.sim.engine import PathPoint
from nwp500.sim.margins import StartMargin, start_margins
from nwp500.sim.params import ControllerParams
from nwp500.sim.physics.element import HeaterMode
from nwp500.sim.tou_triggers import UPPER_DEFICIT_F

T0 = datetime(2026, 10, 18, 7, 0, tzinfo=UTC)
SETPOINT = 141.8


def _p(
    minutes: float,
    upper: float,
    lower: float,
    *,
    heating: bool = False,
    mode: HeaterMode = "heat_pump",
    setpoint: float = SETPOINT,
    disabled: bool = False,
) -> PathPoint:
    return PathPoint(
        at=T0 + timedelta(minutes=minutes),
        upper_f=upper,
        lower_f=lower,
        setpoint_f=setpoint,
        heating=heating,
        input_wh=None,
        mode=mode,
        heating_disabled=disabled,
    )


def test_each_coast_its_nearest_approach_to_the_lower_trigger() -> None:
    points = [
        _p(0, 135.0, 120.0),
        _p(10, 134.0, 110.0),
        _p(20, 133.0, 115.0),
        _p(30, 133.0, 104.0, heating=True),
        _p(40, 140.0, 140.0),
        _p(50, 139.0, 130.0),
    ]
    got = start_margins(points, 104.9)
    assert [(m.trigger, m.started) for m in got] == [
        ("lower", True),
        ("lower", False),
    ]
    first, second = got
    assert (first.start, first.end) == (points[0].at, points[2].at)
    assert first.at == points[1].at
    assert first.margin_f == pytest.approx(110.0 - 104.9)
    assert second.margin_f == pytest.approx(130.0 - 104.9)


def test_the_lower_trigger_held_while_the_upper_zone_is_well_above() -> None:
    # Heat Pump holds it with the upper zone the hold's margin or more
    # above the setpoint: that point does not count.
    margin = ControllerParams().lower_hold_margin_f
    hot = SETPOINT + margin
    points = [_p(0, hot, 100.0), _p(10, 138.0, 108.0)]
    (m,) = start_margins(points, 104.9)
    assert m.margin_f == pytest.approx(108.0 - 104.9)
    # Nearer the setpoint than the margin (a start at +6.3 °F,
    # 2026-12-02), it does not.
    near = [_p(0, SETPOINT + 6.3, 100.0), _p(10, 138.0, 108.0)]
    (m,) = start_margins(near, 104.9)
    assert m.margin_f == pytest.approx(100.0 - 104.9)
    # The walk's own parameters' margin is the one read.
    wide = replace(
        default_params(),
        controller=ControllerParams(lower_hold_margin_f=margin + 1.0),
    )
    (m,) = start_margins(points, 104.9, params=wide)
    assert m.margin_f == pytest.approx(100.0 - 104.9)
    # High Demand does not hold it.
    held = [_p(0, hot, 100.0, mode="high_demand")]
    (m,) = start_margins(held, 104.9)
    assert m.margin_f == pytest.approx(100.0 - 104.9)


def test_inside_a_window_the_upper_deficit_and_the_lower_crossing() -> None:
    # The lower trigger reads inside the window too: a crossing there
    # starts the heater at the close.
    window = ((T0 + timedelta(minutes=10), T0 + timedelta(minutes=30)),)
    points = [
        _p(0, 135.0, 112.0),
        _p(10, 130.0, 100.0),
        _p(20, 129.0, 99.0),
        _p(30, 128.5, 101.0),
    ]
    lower, upper = start_margins(points, 104.9, window)
    assert (lower.trigger, upper.trigger) == ("lower", "upper_at_tou_open")
    assert upper.at == points[2].at
    assert upper.margin_f == pytest.approx(129.0 - (SETPOINT - UPPER_DEFICIT_F))
    assert lower.at == points[2].at
    assert lower.margin_f == pytest.approx(99.0 - 104.9)


def test_the_lower_trigger_no_nearer_than_the_setpoint() -> None:
    # A low setpoint under hp_lower_on: the compressor's trigger is the
    # setpoint (controller.lower_trigger_f).
    points = [_p(0, 100.0, 104.0, mode="high_demand", setpoint=102.5)]
    (m,) = start_margins(points, 118.0)
    assert m.margin_f == pytest.approx(104.0 - 102.5)


def test_energy_saver_a_draw_releases_the_held_lower_trigger() -> None:
    points = [
        _p(0, SETPOINT + 15.0, 110.0, mode="energy_saver"),
        _p(10, SETPOINT + 14.0, 96.0, mode="energy_saver"),
        _p(20, SETPOINT + 13.0, 95.0, mode="energy_saver"),
    ]
    assert start_margins(points, 104.9) == ()
    drew = (Draw(at=T0 + timedelta(minutes=5), gallons=8.0),)
    (m,) = start_margins(points, 104.9, loads=Loads(draws=drew))
    assert m.at == points[1].at
    assert m.margin_f == pytest.approx(96.0 - 104.9)


def test_energy_saver_released_only_by_a_drop() -> None:
    # Held, the upper zone 13-15 °F above the setpoint (2026-09-21's
    # 11-19): a draw that leaves the lower zone where it was does not
    # release the hold; a circulation run that takes it down does.
    es: HeaterMode = "energy_saver"
    points = [
        _p(0, SETPOINT + 15.0, 98.0, mode=es),
        _p(10, SETPOINT + 14.0, 98.0, mode=es),
        _p(20, SETPOINT + 13.0, 96.0, mode=es),
    ]
    flat = Loads(draws=(Draw(at=T0 + timedelta(minutes=5), gallons=0.5),))
    assert start_margins(points, 104.9, loads=flat) == ()
    run = CirculationRun(
        start=T0 + timedelta(minutes=12), end=T0 + timedelta(minutes=18)
    )
    (m,) = start_margins(points, 104.9, loads=Loads(circulation=(run,)))
    assert m.at == points[2].at
    assert m.margin_f == pytest.approx(96.0 - 104.9)


def test_energy_saver_circulation_as_the_walk_takes_it() -> None:
    # Two runs 6 min apart, neither in the step from 0 to 5 min, merge
    # within the default gap into one that is: the drop over the step
    # releases the hold. A run past circulation_known_until is not taken
    # and releases nothing.
    es: HeaterMode = "energy_saver"
    points = [
        _p(0, SETPOINT + 15.0, 98.0, mode=es),
        _p(5, SETPOINT + 14.0, 97.0, mode=es),
    ]
    runs = (
        CirculationRun(start=T0 - timedelta(minutes=6), end=T0),
        CirculationRun(
            start=T0 + timedelta(minutes=6), end=T0 + timedelta(minutes=10)
        ),
    )
    (m,) = start_margins(points, 104.9, loads=Loads(circulation=runs))
    assert m.at == points[1].at
    late = (
        CirculationRun(
            start=T0 + timedelta(minutes=2), end=T0 + timedelta(minutes=4)
        ),
    )
    unknown = Loads(circulation=late, circulation_known_until=T0)
    assert start_margins(points, 104.9, loads=unknown) == ()
    assert start_margins(points, 104.9, loads=Loads(circulation=late))


def test_energy_saver_a_draw_over_minutes_releases_at_each_piece() -> None:
    # Held in Energy Saver, the upper zone over the setpoint: the
    # engine starts at the draw's piece that takes the lower zone under
    # its trigger, minutes after the draw's onset.
    s = _scenario(
        state=HeaterState(upper_f=135.0, lower_f=110.0),
        settings=Settings(setpoint_f=118.0, mode=3, hp_lower_on_f=105.0),
        loads=Loads(draws=(Draw(at=at(1), gallons=15.0, duration_s=900.0),)),
    )
    result = simulate(s, default_params())
    (start,) = [h.start for h in result.heating][:1]
    assert start.trigger == "lower"
    assert start.at > at(1)
    got = start_margins(result.points, 105.0, loads=s.loads)
    lower = next(m for m in got if m.started)
    assert lower.end == start.at
    assert lower.margin_f <= 0.0


def test_heating_disabled_counts_for_neither() -> None:
    points = [_p(0, 120.0, 100.0, disabled=True), _p(10, 119.0, 99.0)]
    (m,) = start_margins(points, 104.9)
    assert m.at == points[1].at


def test_no_points_no_margins() -> None:
    assert start_margins([], 104.9) == ()


def test_a_draw_s_start_reads_the_state_after_the_drop() -> None:
    # The engine writes the state just after a draw at a start's instant,
    # heating, at the last coast point's instant: that is what crossed.
    s = _scenario(loads=Loads(draws=(Draw(at=at(1), gallons=20.0),)))
    result = simulate(s, default_params())
    (start,) = [h.start for h in result.heating]
    assert (start.at, start.trigger) == (at(1), "lower")
    lower = next(m for m in start_margins(result.points, 105.0) if m.started)
    assert lower.end == start.at
    assert lower.margin_f < 0.0


def test_a_vacation_walk_has_no_margins() -> None:
    s = _scenario(
        settings=Settings(setpoint_f=140.9, mode=5, hp_lower_on_f=105.0),
        loads=Loads(draws=(Draw(at=at(1), gallons=20.0),)),
    )
    result = simulate(s, default_params())
    assert result.heating == []
    assert start_margins(result.points, 105.0) == ()


def test_electric_and_no_lower_setting_count_for_neither() -> None:
    points = [_p(0, 120.0, 100.0, mode="electric")]
    assert start_margins(points, 104.9) == ()
    assert start_margins([_p(0, 130.0, 100.0)], None) == ()


def test_a_walk_s_start_at_a_window_opening_reached_its_trigger() -> None:
    # Level under the lower probe, so the draw leaves the start to the
    # window.
    s = _scenario(
        state=level_state(default_params(), 128.0, 112.0),
        schedules=Schedules(tou_enabled=True, tou_periods=_peak(23, 4)),
        loads=Loads(draws=(Draw(at=at(1), gallons=6.0),)),
    )
    result = simulate(s, default_params(), tou_windows_in_force=WINDOW)
    (start,) = [h.start for h in result.heating]
    assert start.trigger == "upper_at_tou_open"
    got = start_margins(result.points, 105.0, WINDOW)
    upper = next(
        m for m in got if m.trigger == "upper_at_tou_open" and m.end == start.at
    )
    assert upper.started
    assert upper.margin_f <= 0.0
    # The coast after the recovery, to the walk's end, starts nothing.
    assert all(m.margin_f > 0.0 for m in got if not m.started)


def test_each_margin_the_gallons_drawn_in_the_hour_up_to_it() -> None:
    points = [_p(0, 135.0, 120.0), _p(30, 134.0, 110.0), _p(90, 133.0, 112.0)]
    draws = (
        # Out of the hour before the nearest point (30 min), by a minute.
        Draw(at=T0 - timedelta(minutes=31), gallons=4.0),
        # Over 10 minutes, every piece in the hour.
        Draw(at=T0 + timedelta(minutes=5), gallons=6.0, duration_s=600.0),
        # At the point itself: its drop is read there.
        Draw(at=T0 + timedelta(minutes=30), gallons=2.5),
        # After it.
        Draw(at=T0 + timedelta(minutes=40), gallons=9.0),
    )
    (m,) = start_margins(points, 104.9, loads=Loads(draws=draws))
    assert m.at == points[1].at
    assert m.drawn_gal == pytest.approx(8.5)
    assert m.after_large_draw


def test_a_draw_over_the_hour_s_edge_counts_its_pieces_inside() -> None:
    # 12 gal over 20 minutes, a minute's piece each, from 70 min before
    # the point: those from 60 min before it on count (the 11th to the
    # 20th minute, 10 of 20), 6 gal.
    points = [_p(0, 135.0, 120.0), _p(70, 134.0, 110.0)]
    d = Draw(at=T0, gallons=12.0, duration_s=1200.0)
    (m,) = start_margins(points, 104.9, loads=Loads(draws=(d,)))
    assert m.drawn_gal == pytest.approx(6.0)
    assert not m.after_large_draw


def test_without_the_loads_the_gallons_are_not_known() -> None:
    (m,) = start_margins([_p(0, 135.0, 120.0)], 104.9)
    assert m.drawn_gal is None
    assert not m.after_large_draw
    (m,) = start_margins([_p(0, 135.0, 120.0)], 104.9, loads=Loads())
    assert m.drawn_gal == 0.0


def test_a_walk_s_start_after_a_large_draw_is_marked() -> None:
    s = _scenario(loads=Loads(draws=(Draw(at=at(1), gallons=20.0),)))
    result = simulate(s, default_params())
    lower = next(
        m
        for m in start_margins(result.points, 105.0, loads=s.loads)
        if m.started
    )
    assert lower.drawn_gal == pytest.approx(20.0)
    assert lower.after_large_draw


def test_the_hour_holds_both_its_ends_and_eight_gallons_is_large() -> None:
    points = [_p(0, 135.0, 120.0), _p(60, 134.0, 110.0)]
    edge = Draw(at=T0, gallons=8.0)
    (m,) = start_margins(points, 104.9, loads=Loads(draws=(edge,)))
    assert m.at == points[1].at
    assert m.drawn_gal == pytest.approx(8.0)
    assert m.after_large_draw
    before = Draw(at=T0 - timedelta(seconds=1), gallons=8.0)
    (m,) = start_margins(points, 104.9, loads=Loads(draws=(before,)))
    assert m.drawn_gal == 0.0
    small = Draw(at=T0, gallons=7.9)
    (m,) = start_margins(points, 104.9, loads=Loads(draws=(small,)))
    assert not m.after_large_draw


def test_simulate_carries_the_walk_s_margins() -> None:
    s = _scenario(loads=Loads(draws=(Draw(at=at(1), gallons=20.0),)))
    p = default_params()
    result = simulate(s, p)
    assert result.margins == start_margins(
        result.points, s.settings.hp_lower_on_f, (), s.loads, p
    )
    (lower,) = [m for m in result.margins if m.started]
    assert lower.after_large_draw
    assert lower.drawn_gal == pytest.approx(20.0)


def test_simulate_s_margins_read_the_windows_in_force() -> None:
    s = _scenario(state=HeaterState(upper_f=139.0, lower_f=130.0))
    p = default_params()
    result = simulate(s, p, tou_windows_in_force=WINDOW)
    assert result.margins == start_margins(
        result.points, s.settings.hp_lower_on_f, WINDOW, s.loads, p
    )
    assert "upper_at_tou_open" in {m.trigger for m in result.margins}
    alone = simulate(s, p)
    assert "upper_at_tou_open" not in {m.trigger for m in alone.margins}


def test_simulate_s_margins_read_the_schedule_s_windows() -> None:
    sched = Schedules(tou_enabled=True, tou_periods=_peak(4, 9))
    s = _scenario(
        state=HeaterState(upper_f=139.0, lower_f=130.0), schedules=sched
    )
    result = simulate(s, default_params())
    assert "upper_at_tou_open" in {m.trigger for m in result.margins}
    off = simulate(_scenario(state=s.state), default_params())
    assert "upper_at_tou_open" not in {m.trigger for m in off.margins}


def test_simulate_without_a_lower_setting_reads_only_the_windows() -> None:
    s = _scenario(
        settings=Settings(setpoint_f=140.9, hp_lower_on_f=None),
        state=HeaterState(upper_f=139.0, lower_f=130.0),
    )
    result = simulate(s, default_params(), tou_windows_in_force=WINDOW)
    assert {m.trigger for m in result.margins} == {"upper_at_tou_open"}


def test_a_draw_before_the_walk_is_not_counted() -> None:
    # The engine takes the draws from the start on; one before it is in
    # the state given, not in the hour the walk drew.
    early = Draw(at=at(-0.5), gallons=20.0)
    s = _scenario(
        state=HeaterState(upper_f=139.0, lower_f=105.2),
        loads=Loads(draws=(early,)),
    )
    result = simulate(s, default_params())
    assert result.margins
    assert all(m.drawn_gal == 0.0 for m in result.margins)
    assert not any(m.after_large_draw for m in result.margins)


def test_simulate_reads_its_margins_on_its_own_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nwp500.sim.api as api

    seen: list[object] = []

    def spy(*args: object, **kw: object) -> tuple[StartMargin, ...]:
        seen.append(args[4] if len(args) > 4 else kw.get("params"))
        return start_margins(*args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(api, "start_margins", spy)
    p = default_params()
    simulate(_scenario(), p)
    assert seen == [p]


def test_a_draw_at_the_walk_s_end_is_not_counted() -> None:
    # The engine takes no draw at ``until``; the helper, given no end,
    # reads one at its last point.
    s = _scenario(
        state=HeaterState(upper_f=139.0, lower_f=130.0),
        loads=Loads(draws=(Draw(at=at(12), gallons=20.0),)),
    )
    result = simulate(s, default_params())
    assert result.points[-1].at == s.until
    assert result.margins
    assert all(m.drawn_gal == 0.0 for m in result.margins)
    inclusive = start_margins(result.points, 105.0, loads=s.loads)
    assert any(m.after_large_draw for m in inclusive)
