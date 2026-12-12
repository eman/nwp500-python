"""Fitting a heater's own parameters from its history
(``nwp500.sim.calibration``), and the adapter that builds the history.

The fits are held to their source by the parity check run with the
port; these hold what each recovers, screens and reports.
"""

import math
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
import pytest

from nwp500 import sim_adapters as sa
from nwp500.models import DeviceStatus
from nwp500.sim import (
    Draw,
    Environment,
    HeaterState,
    Loads,
    Scenario,
    Settings,
    default_params,
    simulate,
    site_example_params,
)
from nwp500.sim import calibration as cal
from nwp500.sim import history_frame as hf
from nwp500.sim.params import (
    TankParams,
    params_from_document,
    params_to_document,
)
from nwp500.unit_system import reset_unit_system, set_unit_system

T0 = datetime(2026, 1, 5, tzinfo=UTC)
MASS = TankParams().thermal_mass_btu_f


@pytest.fixture(autouse=True)
def _units() -> Iterator[None]:
    yield
    reset_unit_system()


def decay(
    hours: float,
    ua: float,
    *,
    start: datetime = T0,
    tank_f: float = 130.0,
    gap_f: float = 6.0,
    air_f: float = 60.0,
    tau_gap_h: float = 60.0,
    step: timedelta = timedelta(minutes=1),
) -> pd.DataFrame:
    """A quiet tank cooling at ``ua`` toward ``air_f``, its gap relaxing
    on ``tau_gap_h``."""
    rows, t, tank, gap = [], start, tank_f, gap_f
    while t < start + timedelta(hours=hours):
        rows.append((t, tank + gap / 2, tank - gap / 2, air_f))
        h = step.total_seconds() / 3600
        tank -= ua / MASS * (tank - air_f) * h
        gap *= np.exp(-h / tau_gap_h)
        t += step
    frame = pd.DataFrame(
        [r[1:] for r in rows],
        columns=["upper_f", "lower_f", "air_f"],
        index=pd.DatetimeIndex([r[0] for r in rows]),
    )
    for name in ("compressor_on", "element_on", "dhw_in_use"):
        frame[name] = False
    return frame


class TestQuiet:
    def test_heating_and_water_are_busy_and_settle(self) -> None:
        h = decay(12, 5.0)
        h.loc[
            T0 + timedelta(hours=4) : T0 + timedelta(hours=5), "dhw_in_use"
        ] = True
        windows = cal.quiet_windows(h)
        assert windows[0] == (T0, T0 + timedelta(hours=4))
        # The draw's last "on" sample, its next "off", then 45 minutes.
        assert windows[1][0] == T0 + timedelta(hours=5, minutes=46)

    def test_a_meter_replaces_the_heaters_flag(self) -> None:
        h = decay(12, 5.0)
        h["dhw_in_use"] = True
        h["drawing"] = False
        h["circulating"] = False
        assert cal.quiet_windows(h) == [(T0, h.index[-1].to_pydatetime())]

    def test_a_meter_without_circulation_keeps_the_heaters_flag(self) -> None:
        """Only draws recorded: the heater's flag still stands in for
        circulation, which it also fires on."""
        h = decay(12, 5.0)
        h["drawing"] = False
        h.loc[
            T0 + timedelta(hours=4) : T0 + timedelta(hours=5), "dhw_in_use"
        ] = True
        windows = cal.quiet_windows(h)
        assert windows[0] == (T0, T0 + timedelta(hours=4))

    def test_short_gaps_are_not_windows(self) -> None:
        h = decay(5, 5.0)
        h.loc[T0 + timedelta(hours=2), "compressor_on"] = True
        assert cal.quiet_windows(h) == []


def recovery_history(
    runs: list[tuple[float, float, float]],
    *,
    target_f: float = 140.0,
) -> pd.DataFrame:
    """Each run ``(start_h, minutes, start_lower_f)``: the lower probe
    rising from its start to ``target_f`` over the run."""
    index = pd.date_range(T0, T0 + timedelta(hours=48), freq="1min")
    frame = pd.DataFrame(
        {
            "upper_f": 135.0,
            "lower_f": 120.0,
            "compressor_on": False,
            "element_on": False,
            "dhw_in_use": False,
            "target_f": target_f,
            "excluded": False,
            "heater_air_f": np.nan,
        },
        index=index,
    )
    for start_h, minutes, lower in runs:
        a = T0 + timedelta(hours=start_h)
        b = a + timedelta(minutes=minutes)
        span = np.asarray((index >= a) & (index < b))
        frame.loc[span, "compressor_on"] = True
        frame.loc[span, "heater_air_f"] = 65.0
        frame.loc[span, "lower_f"] = np.linspace(lower, target_f, span.sum())
        frame.loc[a - timedelta(minutes=1), "lower_f"] = lower
    return frame


def _only_row(frame: pd.DataFrame) -> Any:
    """``frame``'s one row, its columns as attributes."""
    (row,) = frame.itertuples()
    return row


class TestRecoveries:
    def test_a_clean_run(self) -> None:
        row = _only_row(cal.recoveries(recovery_history([(2, 100, 100.0)])))
        assert row.start_time == T0 + timedelta(hours=2)
        assert row.duration_minutes == 100.0
        assert row.t_start_lower == 100.0
        assert row.delta_t_lower == 40.0
        assert row.stratification_gap == 35.0
        assert row.t_amb_mean == 65.0
        # No humidity recorded: unknown, as the model passed it on.
        assert math.isnan(row.h_amb_start)
        assert row.reached

    def test_a_dip_below_the_start_moves_the_row_after_it(self) -> None:
        h = recovery_history([(2, 160, 100.0)])
        # A draw takes the lower probe to 95 °F around the 30-minute
        # snapshot; it then recovers to the target by the end.
        dip = T0 + timedelta(hours=2, minutes=30)
        h.loc[dip - timedelta(minutes=5) : dip, "lower_f"] = 95.0
        row = _only_row(cal.recoveries(h))
        assert row.start_time == dip
        assert row.duration_minutes == 130.0
        assert row.delta_t_lower == 45.0
        assert row.reached

    def test_the_air_falls_back_to_the_last_reading(self) -> None:
        h = recovery_history([(2, 160, 100.0)])
        start = T0 + timedelta(hours=2)
        h.loc[start:, "heater_air_f"] = np.nan
        h.loc[start, "heater_air_f"] = 61.0
        h.loc[
            start + timedelta(minutes=30) - timedelta(minutes=5) : start
            + timedelta(minutes=30),
            "lower_f",
        ] = 95.0
        row = _only_row(cal.recoveries(h))
        # The coldest snapshot has no air after it: the reading before.
        assert row.start_time == start + timedelta(minutes=30)
        assert row.t_amb_mean == 61.0

    def test_a_cycle_without_air_is_no_recovery(self) -> None:
        h = recovery_history([(2, 100, 100.0)])
        h["heater_air_f"] = np.nan
        assert cal.recoveries(h).empty

    def test_the_snapshots(self) -> None:
        start = T0
        assert cal._snapshots(start, start + timedelta(minutes=14)) == []
        assert cal._snapshots(start, start + timedelta(minutes=75)) == [
            start + timedelta(minutes=m) for m in (0, 30, 60)
        ]

    def test_one_stopped_short_is_not_reached(self) -> None:
        h = recovery_history([(2, 100, 100.0)])
        h.loc[h["compressor_on"], "lower_f"] -= 3.4
        assert not cal.recoveries(h)["reached"].item()

    def test_an_element_or_a_hybrid_mode_rules_it_out(self) -> None:
        h = recovery_history([(2, 100, 100.0), (10, 100, 100.0)])
        h.loc[T0 + timedelta(hours=1, minutes=55), "element_on"] = True
        h.loc[T0 + timedelta(hours=10, minutes=30), "excluded"] = True
        assert cal.recoveries(h).empty

    def test_one_cut_short_is_no_recovery(self) -> None:
        h = recovery_history([(2, 100, 100.0)])
        h["energy_to_setpoint_wh"] = 0.0
        end = T0 + timedelta(hours=2, minutes=100)
        # Still to heat once the compressor stopped: the last reading
        # around the end counts.
        tail = slice(end - timedelta(minutes=1), end + timedelta(minutes=1))
        h.loc[tail, "energy_to_setpoint_wh"] = 600.0
        assert cal.recoveries(h).empty
        h.loc[tail, "energy_to_setpoint_wh"] = 400.0
        assert len(cal.recoveries(h)) == 1

    @pytest.mark.parametrize("minutes", [60, 900])
    def test_an_implausible_rate_is_no_recovery(self, minutes: int) -> None:
        # 40 °F in an hour is faster than the heat pump heats; in 15
        # hours, an interruption nobody saw.
        assert cal.recoveries(recovery_history([(2, minutes, 100.0)])).empty

    def test_a_target_below_the_probe_is_no_recovery(self) -> None:
        assert cal.recoveries(
            recovery_history([(2, 100, 141.0)], target_f=140.0)
        ).empty


class TestCalibrate:
    def test_an_unrecorded_stop_threshold_is_the_usual_one(self) -> None:
        h = recovery_history([(2, 100, 100.0)]).drop(columns=["target_f"])
        row = _only_row(cal.recoveries(h))
        assert row.delta_t_lower == pytest.approx(
            cal.UNRECORDED_TARGET_F - row.t_start_lower
        )

    def test_too_little_history_keeps_the_base(self) -> None:
        base = default_params()
        got = cal.calibrate(recovery_history([(2, 100, 100.0)]), base)
        assert got.heat_pump.heat is None and got.heat_pump.power is None
        # Base's values, the heat pump's named as not fitted on this
        # heater, and base's own record of every other group kept.
        assert replace(got.params, unfitted=base.unfitted) == base
        assert got.params.unfitted == (
            "compressor",
            "power",
            "draw",
        )
        site = cal.calibrate(
            recovery_history([(2, 100, 100.0)]),
            replace(site_example_params(), unfitted=("tank",)),
        )
        assert site.params.unfitted == ("compressor", "power", "tank")
        assert len(got.recoveries) == 1

    def test_the_fit_is_checked_where_this_heater_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The heat pump's claims are checked over the base's own
        # envelope, not the manual's.
        from nwp500.sim import heat_pump_fit as hpf

        seen: list[tuple[Any, ...]] = []
        fit = hpf.fit_heat_pump

        def spy(*args: Any, **kwargs: Any) -> hpf.HeatPumpFit:
            seen.append(args[2:])
            return fit(*args, **kwargs)

        monkeypatch.setattr(hpf, "fit_heat_pump", spy)
        base = default_params()
        base = replace(
            base,
            controller=replace(
                base.controller,
                hp_air_range_f=(50.0, 100.0),
                hp_water_range_f=(60.0, 140.0),
            ),
        )
        cal.calibrate(recovery_history([(2, 100, 100.0)]), base)
        assert seen == [((50.0, 100.0), (60.0, 140.0))]

    def test_what_was_not_fitted_says_so_in_its_answers(self) -> None:
        got = cal.calibrate(
            recovery_history([(2, 100, 100.0)]), default_params()
        )
        p = got.params
        t0 = datetime(2026, 10, 5, tzinfo=UTC)
        s = Scenario(
            start=t0,
            horizon=timedelta(hours=6),
            tz="UTC",
            state=HeaterState(
                upper_f=120.0, lower_f=110.0, compressor_running=True
            ),
            settings=Settings(setpoint_f=140.9, hp_lower_on_f=105.0),
            environment=Environment(ambient_f=65.0),
            loads=Loads(draws=(Draw(at=t0 + timedelta(hours=1), gallons=5.0),)),
        )
        r = simulate(s, p)
        for reason in (
            "physics_uncalibrated",
            "energy_uncalibrated",
            "draw_uncalibrated",
        ):
            assert reason in r.reasons
        # The record survives the parameters' document.
        assert params_from_document(params_to_document(p)).unfitted == (
            p.unfitted
        )


class TestTheHistoryAdapter:
    def _status(self, d: dict[str, Any], **kw: Any) -> DeviceStatus:
        return DeviceStatus.model_validate(d | kw)

    def test_it_reads_the_status(
        self, device_status_dict: dict[str, Any]
    ) -> None:
        on = self._status(
            device_status_dict, compUse=2, dhwUse=2, ambientTemperature=200
        )
        off = self._status(device_status_dict, currentHeatUse=2, errorCode=96)
        h = sa.history(
            [(T0 + timedelta(minutes=1), off), (T0, on)],
            air=[(T0, 20.0), (T0 + timedelta(minutes=2), 22.0)],
        )
        assert list(h.index) == [T0, T0 + timedelta(minutes=1)]
        first, second = h.iloc[0], h.iloc[1]
        assert first.upper_f == pytest.approx(95.0)
        assert first.power_w == on.current_inst_power
        assert first.target_f == pytest.approx(140.0)
        assert first.compressor_on and first.dhw_in_use
        assert first.heater_air_f == pytest.approx(68.0)
        assert not first.element_on and not first.excluded
        assert np.isnan(second.heater_air_f)
        assert second.element_on and second.excluded
        # The air in °F, its preferred unit by default.
        assert second.air_f == pytest.approx(21.0)

    def test_the_air_in_the_preferred_unit(
        self, device_status_dict: dict[str, Any]
    ) -> None:
        set_unit_system("metric")
        s = self._status(device_status_dict)
        h = sa.history([(T0, s)], air=[(T0, 20.0)])
        assert h.iloc[0].air_f == pytest.approx(68.0)

    def test_a_gap_in_the_readings_is_unobserved(
        self, device_status_dict: dict[str, Any]
    ) -> None:
        s = self._status(device_status_dict)
        minutes = [0, 1, 2, 30, 31]
        readings = [(T0 + timedelta(minutes=m), s) for m in minutes]
        h = sa.history(readings, max_gap=timedelta(minutes=5))
        assert list(h["dhw_in_use"]) == [False, False, True, False, False]
        assert list(h["excluded"]) == [False, False, True, False, False]
        # Without it, every span is taken as observed.
        assert not bool(sa.history(readings)["dhw_in_use"].any())

    def test_a_gap_splits_the_quiet_windows(
        self, device_status_dict: dict[str, Any]
    ) -> None:
        s = self._status(device_status_dict)
        readings = [
            (T0 + timedelta(minutes=m), s)
            for m in [*range(0, 240, 2), *range(600, 840, 2)]
        ]
        h = sa.history(readings, max_gap=timedelta(minutes=5))
        windows = cal.quiet_windows(h)
        assert len(windows) == 2
        assert all(
            b <= T0 + timedelta(minutes=240) or a >= T0 + timedelta(hours=10)
            for a, b in windows
        )

    def test_a_gap_with_a_meter_marks_its_draws(
        self, device_status_dict: dict[str, Any]
    ) -> None:
        s = self._status(device_status_dict)
        readings = [(T0 + timedelta(minutes=m), s) for m in (0, 30)]
        h = sa.history(
            readings,
            drawing=[],
            circulating=[],
            max_gap=timedelta(minutes=5),
        )
        assert list(h["drawing"]) == [True, False]
        assert not bool(h["circulating"].any())

    def test_a_meters_spans(self, device_status_dict: dict[str, Any]) -> None:
        s = self._status(device_status_dict)
        h = sa.history(
            [(T0 + timedelta(minutes=m), s) for m in range(4)],
            drawing=[(T0 + timedelta(minutes=1), T0 + timedelta(minutes=3))],
            circulating=[],
        )
        assert list(h["drawing"]) == [False, True, True, False]
        assert not bool(h["circulating"].any())


class TestTheEnergyIntegral:
    def test_it_holds_each_reading(self) -> None:
        s = np.array([0.0, 600.0, 1200.0]) + T0.timestamp()
        w = np.array([400.0, 500.0, 300.0])
        end = T0 + timedelta(minutes=30)
        # 10 min at 400, 10 at 500, 10 at 300.
        assert hf.energy_wh(w, s, T0, end) == pytest.approx(200.0)
        # No reading before the start: the first is back-filled to it.
        late = T0 - timedelta(minutes=5)
        assert hf.energy_wh(w, s, late, end) == pytest.approx(
            400 * 15 / 60 + 500 * 10 / 60 + 300 * 10 / 60
        )
        assert hf.energy_wh(np.array([]), np.array([]), T0, end) is None


class TestSnapshots:
    def test_snapshots_carry_the_cycles_draws(self) -> None:
        h = recovery_history([(2, 100, 100.0)])
        start = T0 + timedelta(hours=2)
        draws = [
            (start + timedelta(minutes=20), 3.0),
            (start - timedelta(minutes=10), 2.0),
        ]
        runs = [(start + timedelta(minutes=30), start + timedelta(minutes=40))]
        rows = cal.snapshots(h, draws=draws, circulation=runs)
        row = next(rows.loc[rows.offset_minutes == 0].itertuples())
        assert row.draw_gal == 3.0
        assert row.circulation_runs == ((10.0, 135.0, None, 0.0),)
        plain = cal.snapshots(h)
        assert plain.draw_gal.isna().all()


class TestTheLeadByInterval:
    """A meter's flag marks a sample's interval (``sim_adapters``): a
    draw inside the lead but before its first sample is on the sample
    before."""

    def frame(self) -> pd.DataFrame:
        h = recovery_history([(2, 100, 100.0)])
        h["energy_to_setpoint_wh"] = 0.0
        h["circulating"] = False
        h["drawing"] = False
        # Samples 23:59:40-like: none between 29.5 and 28.5 min before.
        lead_start = T0 + timedelta(hours=2) - cal.DRAW_LEAD
        keep = (h.index < lead_start - timedelta(seconds=20)) | (
            h.index > lead_start + timedelta(seconds=100)
        )
        return h.loc[keep]

    def test_the_sample_before_the_lead_counts(self) -> None:
        h = self.frame()
        before = h.index[
            np.asarray(h.index < T0 + timedelta(hours=2) - cal.DRAW_LEAD)
        ][-1]
        assert cal.recoveries(h, air="heater_air_f")["draw_free"].item()
        h.loc[before, "drawing"] = True
        assert not cal.recoveries(h, air="heater_air_f")["draw_free"].item()

    def test_activity_after_the_recovery_does_not_count(self) -> None:
        h = self.frame()
        end = h.index[
            np.asarray(
                ~h["compressor_on"] & (h.index > T0 + timedelta(hours=2))
            )
        ][0]
        h.loc[end, "circulating"] = True
        assert cal.recoveries(h, air="heater_air_f")["draw_free"].item()

    def test_not_for_the_heaters_own_flag(self) -> None:
        h = self.frame().drop(columns=["drawing", "circulating"])
        before = h.index[
            np.asarray(h.index < T0 + timedelta(hours=2) - cal.DRAW_LEAD)
        ][-1]
        h.loc[before, "dhw_in_use"] = True
        assert cal.recoveries(h, air="heater_air_f")["draw_free"].item()


class TestTheCirculationFlow:
    @staticmethod
    def _runs(
        flows: list[float], start: datetime = datetime(2026, 1, 5, tzinfo=UTC)
    ) -> tuple[list[tuple[datetime, datetime]], list[tuple[datetime, float]]]:
        # A run an hour, five minutes long, read each minute: its first
        # reading low (the pump still reaching its speed) and a 0 among
        # the rest.
        runs, readings = [], []
        for i, f in enumerate(flows):
            a = start + timedelta(hours=i)
            runs.append((a, a + timedelta(minutes=5)))
            readings += [(a, 0.3), (a + timedelta(minutes=1), 0.0)]
            readings += [(a + timedelta(minutes=m), f) for m in (2, 3, 4)]
        return runs, readings

    def test_each_run_reads_its_settled_flow(self) -> None:
        runs, readings = self._runs([1.0, 1.2])
        got = cal.run_flows(runs, readings)
        assert [f for _, _, f in got] == [1.0, 1.2]
        # A run with only its first reading is left out.
        a = runs[-1][1] + timedelta(hours=1)
        alone = [*runs, (a, a + timedelta(minutes=5))]
        assert len(cal.run_flows(alone, [*readings, (a, 1.5)])) == 2

    def test_the_flow_is_the_runs_median(self) -> None:
        runs, readings = self._runs([1.0, 1.0, 1.4, 1.0, 0.98, 1.02])
        got = cal.measure_circulation_flow(runs, readings)
        assert got is not None
        assert got.flow_gpm == pytest.approx(1.0)
        assert got.n_runs == 6
        assert (got.start, got.end) == (runs[0][0], runs[-1][1])
        # Only the last 14 days' runs, the flow a setting that moves.
        old, old_readings = self._runs([2.0] * 6)
        late = old[-1][1] + cal.RECENT_FLOW_WINDOW + timedelta(hours=1)
        runs2, readings2 = self._runs([1.0] * 6, start=late)
        got = cal.measure_circulation_flow(
            [*old, *runs2], [*old_readings, *readings2]
        )
        assert got is not None and got.flow_gpm == pytest.approx(1.0)
        assert got.n_runs == 6
        every = cal.run_flows(
            [*old, *runs2], [*old_readings, *readings2], window=None
        )
        assert len(every) == 12
        # The 14 days back from a given end, and no run past it: the
        # last of the late runs ends after it.
        got = cal.measure_circulation_flow(
            [*old, *runs2],
            [*old_readings, *readings2],
            until=runs2[-1][0],
        )
        assert got is not None and got.n_runs == 5
        # Too few runs: none.
        assert cal.measure_circulation_flow(runs[:4], readings) is None
        assert (
            cal.measure_circulation_flow(runs[:4], readings, min_runs=4)
            is not None
        )
