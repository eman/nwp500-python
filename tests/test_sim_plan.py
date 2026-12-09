"""A plan's segments as reservation entries, and what the heater did
with each (``sim_plan.plan_entries``, ``sim_plan.segment_results``)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sim_cases import peak

from nwp500 import sim, sim_plan
from nwp500.sim.profile import heater_profile
from nwp500.sim.schedules import week_bit

P = sim.site_example_params()
PROFILE = heater_profile(P.tank, P.readiness.line_f)
# A Tuesday.
T0 = datetime(2026, 12, 8, 6, tzinfo=UTC)
UNTIL = T0 + timedelta(hours=12)


def at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def laid(*segments: dict[str, Any], **kw: Any) -> sim_plan.PlanEntries:
    return sim_plan.plan_entries(segments, T0, UNTIL, "UTC", PROFILE, **kw)


def walk(
    plan: sim_plan.PlanEntries, **update: Any
) -> tuple[sim.SimulationResult, tuple[sim_plan.SegmentResult, ...]]:
    s = sim.Scenario(
        start=T0,
        horizon=UNTIL - T0,
        tz="UTC",
        state=sim.HeaterState(upper_f=130.0, lower_f=125.0),
        settings=sim.Settings(setpoint_f=130.0, hp_lower_on_f=110.0),
        environment=sim.Environment(ambient_f=65.0),
        commands=sim.Commands(reservations=plan.entries),
    ).model_copy(update=update)
    r = sim.simulate(s, P)
    return r, sim_plan.segment_results(r, plan)


class TestEntries:
    def test_one_entry_at_its_minute_with_its_whole_state(self) -> None:
        p = laid(
            {
                "start": at(2) + timedelta(minutes=17, seconds=45),
                "mode": "energy_saver",
                "setpoint_f": 130.0,
            },
        )
        (e,) = p.entries
        assert (e.week, e.hour, e.minute) == (week_bit(T0.date()), 8, 17)
        assert (e.enabled, e.mode, e.setpoint_half_c) == (True, 3, 109)
        assert (p.rejections, p.entry_of) == ((), (0,))

    def test_the_minute_is_the_zones(self) -> None:
        p = sim_plan.plan_entries(
            [{"start": at(2), "mode": "heat_pump", "setpoint_f": 130.0}],
            T0,
            UNTIL,
            "America/Los_Angeles",
            PROFILE,
        )
        # 08:00 UTC is midnight in Los Angeles, the same Tuesday.
        (e,) = p.entries
        assert (e.week, e.hour, e.minute) == (week_bit(T0.date()), 0, 0)

    @pytest.mark.parametrize(
        ("setpoint_f", "half_c"), [(120.2, 98), (130.0, 109), (140.0, 120)]
    )
    def test_the_setpoint_is_quantised(
        self, setpoint_f: float, half_c: int
    ) -> None:
        p = laid(
            {"start": at(1), "mode": "heat_pump", "setpoint_f": setpoint_f}
        )
        assert p.entries[0].setpoint_half_c == half_c

    def test_no_mode_keeps_the_one_before(self) -> None:
        p = laid(
            {"start": at(3), "setpoint_f": 125.0},
            {"start": at(1), "mode": "high_demand", "setpoint_f": 130.0},
        )
        # In time order: high demand, then the segment without a mode.
        assert [e.mode for e in p.entries] == [4, 4]
        assert p.entry_of == (1, 0)

    def test_no_mode_first_is_the_heaters(self) -> None:
        first = {"start": at(1), "setpoint_f": 125.0}
        assert laid(first).entries[0].mode == 1
        assert laid(first, mode="electric").entries[0].mode == 2

    def test_power_off_keeps_the_heaters_setpoint(self) -> None:
        p = laid(
            {"start": at(1), "mode": "heat_pump", "setpoint_f": 130.0},
            {"start": at(2), "mode": "power_off"},
            {"start": at(3)},
        )
        assert [e.mode for e in p.entries] == [1, 5, 5]
        # It writes no setpoint: the entry carries the last one.
        assert {e.setpoint_half_c for e in p.entries} == {109}

    def test_the_last_before_the_walk_fires_at_its_start(self) -> None:
        start = T0 + timedelta(seconds=20)
        p = sim_plan.plan_entries(
            [
                {"start": at(-3), "mode": "electric", "setpoint_f": 120.0},
                {"start": at(-1), "mode": "heat_pump", "setpoint_f": 130.0},
                {"start": at(1), "setpoint_f": 125.0},
            ],
            start,
            UNTIL,
            "UTC",
            PROFILE,
        )
        assert p.superseded == {0}
        assert p.entry_of == (None, 0, 1)
        # The walk's first whole minute.
        first = p.entries[0]
        assert (first.hour, first.minute, first.mode) == (6, 1, 1)
        assert p.entries[1].mode == 1

    def test_nothing_else_is_applied(self) -> None:
        """Like segments stay apart, as many as given."""
        segments = [
            {"start": at(h / 4), "mode": "heat_pump", "setpoint_f": 130.0}
            for h in range(40)
        ]
        assert len(laid(*segments).entries) == 40

    def test_rejections(self) -> None:
        p = laid(
            {"start": at(1), "mode": "heat_pump", "setpoint_f": 160.0},
            {"start": at(2), "mode": "vacation", "setpoint_f": 130.0},
            {"start": at(3), "mode": "turbo", "setpoint_f": 130.0},
            {"start": at(4), "mode": "electric", "setpoint_f": 100.0},
            {"start": at(5), "setpoint_f": 130.0},
        )
        assert [(r.segment, r.reason) for r in p.rejections] == [
            (0, "out_of_bounds"),
            (1, "mode_not_allowed"),
            (2, "mode_not_allowed"),
            (3, "out_of_bounds"),
        ]
        # A rejected segment's mode is not carried on.
        assert p.entry_of == (None, None, None, None, 0)
        assert p.entries[0].mode == 1

    def test_a_setpoint_at_the_profiles_limits_is_in_bounds(self) -> None:
        p = laid(
            {
                "start": at(1),
                "mode": "heat_pump",
                "setpoint_f": PROFILE.setpoint_min_f,
            },
            {
                "start": at(2),
                "mode": "heat_pump",
                "setpoint_f": PROFILE.setpoint_max_f,
            },
        )
        assert p.rejections == ()

    def test_refused(self) -> None:
        with pytest.raises(ValueError, match="no setpoint"):
            laid({"start": at(1), "mode": "heat_pump"})
        with pytest.raises(ValueError, match="longer than the week"):
            sim_plan.plan_entries(
                [], T0, T0 + timedelta(days=8), "UTC", PROFILE
            )
        with pytest.raises(ValueError, match="a week or more"):
            laid(
                {"start": at(7 * 24), "mode": "heat_pump", "setpoint_f": 130.0}
            )


LA = "America/Los_Angeles"


class TestDaylightSaving:
    """Entries repeat every seven local days, at a local hour and
    minute (Los Angeles: forward 2026-03-08, back 2026-11-01)."""

    LA = "America/Los_Angeles"

    def test_a_walk_over_seven_local_days_is_refused(self) -> None:
        # 167.5 h, but a Sunday 04:00 entry would fire on both Sundays.
        start = datetime(2026, 3, 1, 12, tzinfo=UTC)
        with pytest.raises(ValueError, match="longer than the week"):
            sim_plan.plan_entries(
                [], start, start + timedelta(hours=167.5), self.LA, PROFILE
            )

    def test_a_segment_seven_local_days_on_is_refused(self) -> None:
        # 167 h on, the same Sunday 04:00: it would fire a week early.
        start = datetime(2026, 3, 1, 12, tzinfo=UTC)
        with pytest.raises(ValueError, match="a week or more"):
            sim_plan.plan_entries(
                [
                    {
                        "start": start + timedelta(hours=167),
                        "mode": "heat_pump",
                        "setpoint_f": 130.0,
                    }
                ],
                start,
                start + timedelta(hours=2),
                self.LA,
                PROFILE,
            )

    @pytest.mark.parametrize(
        "local",
        [
            # In the first pass of 01:00-02:00, and a breath before the
            # spring gap: neither is a second pass.
            datetime(2026, 11, 1, 1, 10, 20, tzinfo=ZoneInfo(LA)),
            datetime(2026, 3, 8, 1, 59, 30, tzinfo=ZoneInfo(LA)),
        ],
    )
    def test_a_local_start_carries_a_segment_in(self, local: datetime) -> None:
        p = sim_plan.plan_entries(
            [
                {
                    "start": local - timedelta(hours=1),
                    "mode": "heat_pump",
                    "setpoint_f": 130.0,
                }
            ],
            local,
            local + timedelta(hours=2),
            self.LA,
            PROFILE,
        )
        assert p.rejections == ()
        (e,) = p.entries
        first = (local.astimezone(UTC) + timedelta(seconds=40)).replace(
            second=0
        )
        assert (e.hour, e.minute) == (
            first.astimezone(ZoneInfo(self.LA)).hour,
            first.astimezone(ZoneInfo(self.LA)).minute,
        )

    def test_a_minute_skipped_a_week_before_is_not_representable(
        self,
    ) -> None:
        """Sunday 02:30 a week on: on the walk's Sunday 02:30 does not
        exist, and the entry would fire through the gap, at 03:30 PDT."""
        start = datetime(2026, 3, 8, 10, tzinfo=UTC)
        p = sim_plan.plan_entries(
            [
                {
                    "start": datetime(2026, 3, 15, 9, 30, tzinfo=UTC),
                    "mode": "heat_pump",
                    "setpoint_f": 130.0,
                }
            ],
            start,
            start + timedelta(hours=1),
            self.LA,
            PROFILE,
        )
        assert [(r.segment, r.reason) for r in p.rejections] == [
            (0, "not_representable")
        ]

    def test_the_second_pass_of_a_repeated_minute_is_not_representable(
        self,
    ) -> None:
        start = datetime(2026, 11, 1, 6, tzinfo=UTC)
        p = sim_plan.plan_entries(
            [
                # 01:30 PDT, then 01:30 PST an hour later.
                {
                    "start": datetime(2026, 11, 1, 8, 30, tzinfo=UTC),
                    "mode": "heat_pump",
                    "setpoint_f": 130.0,
                },
                {
                    "start": datetime(2026, 11, 1, 9, 30, tzinfo=UTC),
                    "mode": "heat_pump",
                    "setpoint_f": 125.0,
                },
            ],
            start,
            start + timedelta(hours=12),
            self.LA,
            PROFILE,
        )
        assert [(r.segment, r.reason) for r in p.rejections] == [
            (1, "not_representable")
        ]
        assert [(e.hour, e.minute) for e in p.entries] == [(1, 30)]


class TestResults:
    def test_fired_pending_superseded_rejected(self) -> None:
        plan = laid(
            {"start": at(-2), "mode": "electric", "setpoint_f": 120.0},
            {"start": at(-1), "mode": "heat_pump", "setpoint_f": 125.0},
            {"start": at(2) + timedelta(seconds=30), "setpoint_f": 135.0},
            {"start": at(3), "mode": "heat_pump", "setpoint_f": 170.0},
            {"start": at(13), "setpoint_f": 130.0},
        )
        r, results = walk(plan)
        assert [x.status for x in results] == [
            "superseded",
            "fired",
            "fired",
            "rejected",
            "pending",
        ]
        assert [x.fired_at for x in results[1:3]] == [T0, at(2)]
        assert all(x.mode_dropped_at is None for x in results)
        # Read from the walk's writes, by their ``serves`` id.
        assert {w.serves for w in r.writes} == {
            "reservation-0",
            "reservation-1",
        }

    def test_skipped_in_vacation(self) -> None:
        plan = laid({"start": at(1), "mode": "heat_pump", "setpoint_f": 130.0})
        _, (x,) = walk(plan, settings=sim.Settings(setpoint_f=130.0, mode=5))
        assert (x.status, x.fired_at) == ("skipped", None)

    def test_a_mode_dropped_at_a_window_opening(self) -> None:
        """Electric written ahead of a TOU window: its opening drops it,
        and a heat-pump segment's mode is kept."""
        plan = laid(
            {"start": at(1), "mode": "electric", "setpoint_f": 130.0},
            {"start": at(5), "mode": "heat_pump", "setpoint_f": 130.0},
        )
        _, (electric, heat_pump) = walk(plan, schedules=peak(9, 10))
        assert electric.status == "fired"
        assert electric.mode_dropped_at == at(3)
        assert (heat_pump.status, heat_pump.mode_dropped_at) == ("fired", None)

    @pytest.mark.parametrize(
        ("second", "dropped"),
        [("electric", (None, at(3))), ("heat_pump", (at(3), None))],
    )
    def test_a_segment_at_a_window_opening(
        self, second: str, dropped: tuple[datetime | None, datetime | None]
    ) -> None:
        """An entry fires before a window opening in its minute: a second
        Electric segment at the opening is the one in force when the
        opening drops Electric; a Heat Pump one leaves the drop with the
        Electric segment."""
        plan = laid(
            {"start": at(2), "mode": "electric", "setpoint_f": 130.0},
            {"start": at(3), "mode": second, "setpoint_f": 125.0},
        )
        _, results = walk(plan, schedules=peak(9, 10))
        assert tuple(x.mode_dropped_at for x in results) == dropped

    @pytest.mark.parametrize(
        ("segments", "dropped"),
        [
            # The heater in Electric, kept by a segment carried in.
            ([(-1, "electric")], (at(0),)),
            # Kept twice at the start: the last to fire has it.
            ([(-1, "electric"), (0, "electric")], (None, at(0))),
            # Heat Pump written in the window, then Electric over it.
            ([(0, "heat_pump"), (0, "electric")], (None, at(0))),
        ],
    )
    def test_a_window_open_at_the_start_drops_electric_as_it_takes(
        self,
        segments: list[tuple[float, str]],
        dropped: tuple[datetime | None, ...],
    ) -> None:
        """The walk starts as a window opens, the heater in Electric: the
        walk runs the heat pump from the start and records no Electric
        stretch; a segment's Electric that took then was dropped as it
        took."""
        plan = laid(
            *(
                {"start": at(h), "mode": m, "setpoint_f": 130.0}
                for h, m in segments
            )
        )
        _, results = walk(
            plan,
            schedules=peak(6, 7),
            settings=sim.Settings(
                setpoint_f=130.0, hp_lower_on_f=110.0, mode=2
            ),
        )
        assert tuple(x.mode_dropped_at for x in results) == dropped

    def test_a_mode_replaced_in_its_minute_is_not_dropped(self) -> None:
        """Two segments in one minute, no window: the later replaces the
        Electric the first wrote, which the heater did not drop."""
        plan = laid(
            {
                "start": at(2) + timedelta(seconds=10),
                "mode": "electric",
                "setpoint_f": 130.0,
            },
            {
                "start": at(2) + timedelta(seconds=40),
                "mode": "heat_pump",
                "setpoint_f": 130.0,
            },
        )
        r, results = walk(plan)
        assert r.simulation.drops == []
        assert [x.mode_dropped_at for x in results] == [None, None]

    def test_a_mode_kept_while_held_is_dropped_when_it_took(self) -> None:
        """Electric written inside a window is held to its close; a
        second Electric segment keeps the held write, and the next
        window's opening drops it there."""
        two = sim.Schedules(
            tou_enabled=True,
            tou_periods=tuple(
                sim.TouPeriod(
                    season=0xFFF,
                    week=0xFE,
                    start_hour=h0,
                    start_minute=0,
                    end_hour=h1,
                    end_minute=59,
                    price_max=price,
                )
                for h0, h1, price in (
                    (0, 8, 1),
                    (9, 9, 5),
                    (10, 10, 1),
                    (11, 11, 5),
                    (12, 23, 1),
                )
            ),
        )
        plan = laid(
            {"start": at(3.25), "mode": "electric", "setpoint_f": 130.0},
            {"start": at(3.5), "mode": "electric", "setpoint_f": 125.0},
        )
        r, (first, kept) = walk(plan, schedules=two)
        (written,) = r.mode_writes
        assert (written.held, written.took_at) == (True, at(4))
        assert (first.mode_dropped_at, kept.mode_dropped_at) == (None, at(5))

    def test_a_mode_kept_is_dropped_with_the_segment_in_force(self) -> None:
        """A second Electric segment writes no mode (it is in force); the
        opening drops it under that segment, not the one before."""
        plan = laid(
            {"start": at(2), "mode": "electric", "setpoint_f": 130.0},
            {"start": at(2.5), "mode": "electric", "setpoint_f": 125.0},
        )
        r, (first, kept) = walk(plan, schedules=peak(9, 10))
        assert [m.serves for m in r.mode_writes] == ["reservation-0"]
        assert (first.status, first.mode_dropped_at) == ("fired", None)
        assert (kept.status, kept.mode_dropped_at) == ("fired", at(3))
