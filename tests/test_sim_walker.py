"""One scenario walked as many short steps (``sim.Walker``): the steps
end to end are the scenario walked whole."""

import dataclasses
import math
from datetime import timedelta

import pytest
from sim_cases import days_of_draws, peak

from nwp500 import sim
from nwp500.sim import ReservationEntry
from nwp500.sim.engine import HeatingInterval, PathPoint
from nwp500.sim.inputs import PowerCommand, VacationCommand, Write

P = sim.site_example_params()


def _base(*, tou: bool = False, series: bool = False) -> sim.Scenario:
    """Two days of draws with four windows, one of them open across
    midnight and one past the end."""
    s = days_of_draws(2)
    t0 = s.start

    def window(h0: float, h1: float, gal: float | None) -> sim.DrawWindow:
        return sim.DrawWindow(
            start=t0 + timedelta(hours=h0),
            end=t0 + timedelta(hours=h1),
            expected_gal=gal,
        )

    update: dict[str, object] = {
        "loads": s.loads.model_copy(
            update={
                "windows": (
                    window(0.5, 0.75, 14.0),
                    window(12.0, 12.4, 18.0),
                    window(16.25, 18.5, None),
                    window(47.0, 49.0, 10.0),
                )
            }
        )
    }
    if tou:
        update["schedules"] = peak(14, 2)
    if series:
        update["environment"] = s.environment.model_copy(
            update={
                "ambient_f": tuple(
                    (
                        t0 + timedelta(hours=h),
                        62.0 + 9.0 * math.sin(h / 24.0 * 2.0 * math.pi),
                    )
                    for h in range(-1, 51)
                )
            }
        )
    return s.model_copy(update=update)


def _walked(walker: sim.Walker, every: timedelta) -> sim.Step:
    s = walker.scenario
    step: sim.Step | None = None
    at = s.start
    while at < s.until:
        at = min(at + every, s.until)
        step = walker.step(step, at)
    assert step is not None
    return step


def _points(step: sim.Step) -> list[PathPoint]:
    out: list[PathPoint] = []
    for one in step.chain():
        out += one.result.points[1:] if out else one.result.points
    return out


def _same_heating(a: list[HeatingInterval], b: list[HeatingInterval]) -> bool:
    """Equal intervals, their electricity to rounding (summed by step)."""
    return len(a) == len(b) and all(
        (x.start, x.end, x.stop, x.source) == (y.start, y.end, y.stop, y.source)
        and (x.input_wh is None) == (y.input_wh is None)
        and (
            x.input_wh is None
            or y.input_wh is None
            or math.isclose(x.input_wh, y.input_wh, rel_tol=1e-9, abs_tol=1e-6)
        )
        for x, y in zip(a, b, strict=True)
    )


def _windows(windows: tuple[sim.DrawWindowResult, ...]) -> list[object]:
    """``windows`` with each one's recovery less its electricity, which
    the steps sum to rounding (``_same_heating``)."""
    return [
        dataclasses.replace(
            w,
            recovery=None
            if w.recovery is None
            else dataclasses.replace(w.recovery, input_wh=None),
        )
        for w in windows
    ]


@pytest.mark.parametrize("minutes", [10, 30, 60, 170])
@pytest.mark.parametrize(
    ("tou", "series"),
    [(False, False), (True, False), (False, True)],
    ids=["plain", "tou", "air-series"],
)
def test_steps_end_to_end_are_the_walk_whole(
    minutes: int, tou: bool, series: bool
) -> None:
    """Points, layers and electricity bit for bit, with one air
    temperature and with a series of them; the heating intervals with
    their electricity summed by step; the windows as the whole walk
    reads them."""
    s = _base(tou=tou, series=series)
    whole = sim.simulate(s, P)
    walker = sim.Walker(s, P)
    last = _walked(walker, timedelta(minutes=minutes))
    assert _points(last) == list(whole.points)
    heating = list(walker.heating(last))
    assert _same_heating(heating, list(whole.simulation.heating))
    assert sorted((h.start for h in heating), key=lambda x: x.at) == (
        whole.simulation.starts
    )
    assert _windows(walker.windows(last)) == _windows(whole.windows)
    assert last.until == s.until
    assert last.end_settings == whole.end_settings
    assert last.end_history == whole.end_history
    assert whole.end_state is not None
    assert last.end_state.layers_f == whole.end_state.layers_f


def test_a_step_reads_a_window_that_opens_in_it_at_its_onset() -> None:
    """Cut at the window's start, the step's own reading of it has the
    whole walk's tank, deliverable gallons and expected volume."""
    s = _base()
    whole = sim.simulate(s, P)
    walker = sim.Walker(s, P)
    w = s.loads.windows[1]
    head = walker.step(None, w.start)
    step = walker.step(head, w.start + timedelta(minutes=10))
    (got,) = step.result.windows
    want = whole.windows[1]
    assert (got.start, got.end) == (want.start, want.end)
    assert got.expected_gal == want.expected_gal
    assert got.deliverable_gal == want.deliverable_gal
    assert got.margin_gal == want.margin_gal
    assert (got.upper_f, got.lower_f) == (want.upper_f, want.lower_f)


def test_many_steps_go_on_from_one() -> None:
    """A step is not used up: each program from it walks on its own."""
    s = _base()
    walker = sim.Walker(s, P)
    head = walker.step(None, s.start + timedelta(hours=6))
    until = s.start + timedelta(hours=9)
    plain = walker.step(head, until)
    raised = walker.step(
        head,
        until,
        commands=sim.Commands(writes=(Write(at=head.until, setpoint_f=140.0),)),
    )
    again = walker.step(head, until)
    assert again.result.points == plain.result.points
    assert raised.end_settings.setpoint_f == 140.0
    assert plain.end_settings.setpoint_f == s.settings.setpoint_f
    more, less = raised.result.input_wh, plain.result.input_wh
    assert more is not None
    assert less is not None
    assert more > less
    assert raised.before is head


def test_a_write_outside_the_step_is_not_made() -> None:
    s = _base()
    walker = sim.Walker(s, P)
    head = walker.step(None, s.start + timedelta(hours=1))
    later = sim.Commands(
        writes=(Write(at=s.start + timedelta(hours=5), setpoint_f=140.0),)
    )
    step = walker.step(head, s.start + timedelta(hours=2), commands=later)
    assert step.end_settings.setpoint_f == s.settings.setpoint_f


def test_a_step_that_does_not_go_forward_is_refused() -> None:
    s = _base()
    walker = sim.Walker(s, P)
    head = walker.step(None, s.start + timedelta(hours=1))
    with pytest.raises(ValueError, match="ends after it"):
        walker.step(head, head.until)
    with pytest.raises(ValueError, match="ends after it"):
        walker.step(head, s.until + timedelta(minutes=10))


def test_the_first_step_is_simulates_walk() -> None:
    s = _base()
    until = s.start + timedelta(hours=4)
    step = sim.Walker(s, P).step(None, until)
    want = sim.simulate(
        s.model_copy(
            update={
                "horizon": until - s.start,
                "loads": s.loads.model_copy(
                    update={
                        "draws": tuple(d for d in s.loads.draws if d.at < until)
                    }
                ),
            }
        ),
        P,
        commands_until=s.until,
    )
    assert step.result.points == want.points
    assert step.result.simulation.heating == want.simulation.heating
    assert step.before is None


@pytest.mark.parametrize(
    "commands",
    [
        sim.Commands(vacation=VacationCommand(days=1)),
        sim.Commands(vacation=VacationCommand(days=3)),
        sim.Commands(power=PowerCommand(on=False)),
    ],
    ids=["vacation-returns-inside", "vacation-throughout", "power-off"],
)
def test_the_scenarios_commands_are_given_once(commands: sim.Commands) -> None:
    """A vacation that returns inside the span is not walked, and given
    again at a later step it would be, its return counted from there."""
    s = _base().model_copy(update={"commands": commands})
    whole = sim.simulate(s, P)
    last = _walked(sim.Walker(s, P), timedelta(hours=3))
    assert _points(last) == list(whole.points)
    assert last.end_settings == whole.end_settings


def test_a_long_draw_is_in_each_step_it_is_drawn_in() -> None:
    """Forty minutes of draw across two cuts: the steps take each
    minute's water once, as the whole walk does."""
    s = _base()
    long = sim.Draw(
        at=s.start + timedelta(hours=3, minutes=45),
        gallons=30.0,
        duration_s=2400.0,
    )
    s = s.model_copy(
        update={
            "loads": s.loads.model_copy(
                update={"draws": (*s.loads.draws, long)}
            )
        }
    )
    whole = sim.simulate(s, P)
    last = _walked(sim.Walker(s, P), timedelta(minutes=30))
    assert _points(last) == list(whole.points)


def test_a_steps_end_says_when_the_running_compressor_started() -> None:
    """Across steps, the start the whole walk's heating gives."""
    s = _base()
    whole = sim.simulate(s, P)
    first = whole.simulation.heating[0]
    assert first.source == "compressor"
    walker = sim.Walker(s, P)
    step: sim.Step | None = None
    at = s.start
    seen = 0
    while at < first.end - timedelta(minutes=30):
        at += timedelta(minutes=30)
        step = walker.step(step, at)
        if at > first.start.at:
            assert step.end_state.compressor_running_since == first.start.at
            seen += 1
        else:
            assert step.end_state.compressor_running_since is None
    assert seen >= 2


def _reserved() -> sim.Scenario:
    """Two days with TOU on and a reservation raising the setpoint to
    140 °F at 10:00 every day."""
    # 60 °C, in half degrees.
    entry = ReservationEntry(
        week=0xFE, hour=10, minute=0, mode=1, setpoint_half_c=120
    )
    s = _base(tou=True)
    return s.model_copy(
        update={
            "schedules": s.schedules.model_copy(
                update={"reservations": (entry,)}
            )
        }
    )


def test_what_a_steps_commands_leave_on_the_heater_stays() -> None:
    """A step clears the reservations and turns TOU off; the steps that
    go on from it, given no commands, walk as a scenario with neither."""
    s = _reserved()
    cut = s.start + timedelta(hours=1)
    cleared = sim.Commands(reservations=(), tou_enabled=False)
    bare = sim.simulate(s.model_copy(update={"commands": cleared}), P)
    kept = sim.simulate(s, P)
    assert bare.points != kept.points

    walker = sim.Walker(s, P)
    step = walker.step(
        walker.step(None, cut), cut + timedelta(hours=2), commands=cleared
    )
    at = step.until
    while at < s.until:
        at = min(at + timedelta(hours=3), s.until)
        step = walker.step(step, at)
    # The first hour was walked with both; nothing of either falls in it.
    assert _points(step) == list(bare.points)
    assert step.end_settings.setpoint_f == s.settings.setpoint_f


def test_a_later_steps_commands_change_one_and_keep_the_other() -> None:
    s = _reserved()
    walker = sim.Walker(s, P)
    head = walker.step(
        None,
        s.start + timedelta(hours=1),
        commands=sim.Commands(reservations=(), tou_enabled=False),
    )
    on = walker.step(
        head,
        head.until + timedelta(hours=1),
        commands=sim.Commands(tou_enabled=True),
    )
    assert on.held.tou_enabled is True
    assert on.held.reservations == ()
    after = walker.step(on, on.until + timedelta(hours=1))
    assert after.held == on.held


def _switched() -> sim.Scenario:
    """TOU on with a peak from 14:00 to 02:00, the switch recorded off
    at 17:00 and on again at 03:00: off, a recovery starts at 19:07
    that the window would hold."""
    s = _base(tou=True)
    t0 = s.start
    return s.model_copy(
        update={
            "schedules": s.schedules.model_copy(
                update={
                    "tou_switches": (
                        (t0 + timedelta(hours=10), False),
                        (t0 + timedelta(hours=20), True),
                    )
                }
            )
        }
    )


@pytest.mark.parametrize("minutes", [30, 180])
def test_the_recorded_tou_switches_are_walked_as_the_whole_walk(
    minutes: int,
) -> None:
    s = _switched()
    whole = sim.simulate(s, P)
    assert whole.points != sim.simulate(_base(tou=True), P).points
    last = _walked(sim.Walker(s, P), timedelta(minutes=minutes))
    assert _points(last) == list(whole.points)
    assert last.held.tou_enabled is True


def test_a_tou_command_after_a_recorded_switch_off_turns_it_on() -> None:
    """Switched off on the record at 17:00, turned on by a step's
    command at 18:00: on from there, through the steps after it, as a
    walk with the switch recorded on at 18:00."""
    s = _switched()
    t0 = s.start
    at = t0 + timedelta(hours=11)
    walker = sim.Walker(s, P)
    step = walker.step(None, at)
    assert step.held.tou_enabled is False
    step = walker.step(
        step,
        at + timedelta(hours=1),
        commands=sim.Commands(tou_enabled=True),
    )
    assert step.held.tou_enabled is True
    while step.until < s.until:
        step = walker.step(step, min(step.until + timedelta(hours=3), s.until))
    recorded = s.model_copy(
        update={
            "schedules": s.schedules.model_copy(
                update={
                    "tou_switches": (
                        *s.schedules.tou_switches,
                        (at, True),
                    )
                }
            )
        }
    )
    want = sim.simulate(recorded, P)
    assert want.points != sim.simulate(s, P).points
    assert _points(step) == list(want.points)
