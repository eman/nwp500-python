"""``sim.heat_pump_fit``: a heat pump's recoveries measured from a
history, recovered from a tank planted with a known heat, power, start
hold and stop."""

import math
import warnings
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast

import numpy as np
import pandas as pd
import pytest

from nwp500 import sim
from nwp500.sim import default_params
from nwp500.sim import heat_pump_fit as hpf
from nwp500.sim.calibration import heat_pump_cycles
from nwp500.sim.params import CompressorParams, LossParams
from nwp500.sim.physics import heat_pump as hp
from nwp500.sim.units import WATER_BTU_PER_GAL_F

T0 = datetime(2026, 3, 2, tzinfo=UTC)
#: The planted tank loses through its jacket alone.
PARAMS = replace(
    default_params(),
    loss=LossParams(ua_side_btu_hr_f=4.4, ua_bottom_btu_hr_f=0.0),
)
MASS = PARAMS.tank.volume_gal * WATER_BTU_PER_GAL_F
TARGET = 140.0
OVERSHOOT = 1.2
STEP_S = 30.0
QUANTUM = 0.18


def heat(air: float, water: float) -> float:
    return 4230.0 + 33.0 * (air - 65.0) - 2.0 * (water - 120.0)


def power(water: float) -> float:
    return 406.0 + 2.33 * (water - 120.0)


def hold(minutes_off: float) -> float:
    for edge, value in ((15, 3.0), (60, 4.5), (180, 11.5), (720, 11.4)):
        if minutes_off < edge:
            return value
    return 17.8


def _quantised(x: float, rng: np.random.Generator) -> float:
    return round((x + rng.normal(0.0, 0.03)) / QUANTUM) * QUANTUM


def planted(
    cycles: list[tuple[float, float, float]],
    *,
    draw_in: int | None = None,
    seed: int = 7,
) -> pd.DataFrame:
    """A history of ``cycles``, each ``(minutes off before it, the
    tank's temperature at its start, the air)``: a mixed tank with its
    probes 0.5 °F either side of its mean, sampled every 30 s with a few
    seconds' jitter and 0.18 °F steps; each run holding for ``hold``,
    then heating at ``heat`` less the jacket's loss and drawing
    ``power``, stopping ``OVERSHOOT`` past the target. ``draw_in``: the
    cycle a draw flag is set through."""
    rng = np.random.default_rng(seed)
    rows: list[dict[str, object]] = []
    t = T0
    water = cycles[0][1]
    for k, (off, start_f, air) in enumerate(cycles):
        # Off: the tank brought to the next start, the compressor idle.
        n_off = int(off * 60 / STEP_S)
        for i in range(n_off):
            w = water + (start_f - water) * i / max(n_off, 1)
            rows.append(
                _row(t, w + 0.25, w - 0.25, False, air, math.nan, False, rng)
            )
            t += timedelta(seconds=STEP_S)
        water = start_f
        began = t
        while True:
            minutes = (t - began).total_seconds() / 60.0
            if minutes >= hold(off):
                q = heat(air, water) - 4.4 * (water - air)
                water += q / MASS * STEP_S / 3600.0
                lower = water - 0.25
            else:
                # The lower probe dips at the start, then holds.
                lower = water - 0.25 - (QUANTUM if minutes < 1.0 else 0.0)
            rows.append(
                _row(
                    t,
                    water + 0.25,
                    lower,
                    True,
                    air,
                    power(water),
                    k == draw_in,
                    rng,
                )
            )
            t += timedelta(seconds=STEP_S)
            if lower >= TARGET + OVERSHOOT:
                break
    rows.append(
        _row(t, water + 0.25, water - 0.25, False, 65.0, math.nan, False, rng)
    )
    frame = pd.DataFrame(rows)
    return frame.set_index("at")


def _row(
    t: datetime,
    upper: float,
    lower: float,
    on: bool,
    air: float,
    watts: float,
    drawing: bool,
    rng: np.random.Generator,
) -> dict[str, object]:
    jitter = timedelta(seconds=float(rng.uniform(-3.0, 3.0)))
    return {
        "at": t + jitter,
        "upper_f": _quantised(upper, rng),
        "lower_f": _quantised(lower, rng),
        "compressor_on": on,
        "element_on": False,
        "dhw_in_use": drawing,
        "target_f": TARGET,
        "excluded": False,
        "power_w": watts + rng.normal(0.0, 2.0) if on else 0.0,
        "energy_to_setpoint_wh": math.nan,
        "air_f": air,
        "humidity_pct": 50.0,
    }


#: Off times across the bands; starts in the middle of a probe step.
CYCLES = [
    (900.0, 110.07, 60.0),
    (8.0, 138.99, 70.0),
    (40.0, 136.11, 55.0),
    (120.0, 130.89, 80.0),
    (400.0, 120.09, 65.0),
    (10.0, 139.17, 75.0),
    (1000.0, 100.17, 58.0),
    (30.0, 137.97, 62.0),
]


@pytest.fixture(scope="module")
def frame() -> pd.DataFrame:
    return hpf.recovery_frame(planted(CYCLES))


class TestTheFrame:
    def test_each_run_on_a_minute_grid(self, frame: pd.DataFrame) -> None:
        assert bool(frame["cycle"].nunique() == len(CYCLES))
        steps = frame.groupby("cycle")["minute"].diff().dropna()
        assert bool((steps == 1.0).all())

    def test_the_phases_in_order(self, frame: pd.DataFrame) -> None:
        order = {p: i for i, p in enumerate(hpf.PHASES)}
        for _, g in frame.groupby("cycle"):
            ranks = g["phase"].map(order).to_numpy()  # pyright: ignore[reportArgumentType]
            assert (np.diff(ranks) >= 0).all()
            assert set(g["phase"]) == set(hpf.PHASES)

    def test_the_tank_is_mixed(self, frame: pd.DataFrame) -> None:
        assert bool(frame["mixed"].all())

    def test_the_minutes_off(self, frame: pd.DataFrame) -> None:
        off = frame.drop_duplicates("cycle")["minutes_off"].to_numpy(float)
        assert math.isnan(off[0])
        assert off[1:] == pytest.approx([c[0] for c in CYCLES[1:]], abs=0.2)

    def test_minutes_off_is_a_float_column(self) -> None:
        """The first run's NaN once made an object column, and pandas 2
        warned on concatenating it (FutureWarning, on every
        calibration)."""
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            built = hpf.recovery_frame(planted(CYCLES))
        assert built["minutes_off"].dtype == np.float64

    def test_each_minute_is_the_cycle_s_own(self, frame: pd.DataFrame) -> None:
        starts = {c.start for c in heat_pump_cycles(planted(CYCLES))}
        firsts = frame.drop_duplicates("cycle")["at"]
        assert set(firsts.dt.to_pydatetime()) == starts

    def test_a_draw_inside_a_minute_wets_it(self) -> None:
        history = planted(CYCLES[3:5])
        start = heat_pump_cycles(history)[1].start
        # One sample, past the minute's start.
        inside = history.index[
            np.asarray(
                history.index > start + timedelta(minutes=40, seconds=20)
            )
        ][0]
        history.loc[inside, "dhw_in_use"] = True
        f = hpf.recovery_frame(history)
        wet = f.loc[f["water"], "at"]
        assert len(wet) >= 1
        assert (wet - pd.Timestamp(inside)).abs().min() < timedelta(minutes=1)


class TestTheRuns:
    def test_a_run_open_at_either_end_is_none(self) -> None:
        history = planted(CYCLES[:3])
        cycles = heat_pump_cycles(history)
        # Cut inside the last run, and from inside the first.
        cut = history.loc[
            (history.index > cycles[0].start + timedelta(minutes=30))
            & (history.index < cycles[2].end - timedelta(minutes=5))
        ]
        assert [c.start for c in heat_pump_cycles(cut)] == [cycles[1].start]

    def test_a_gap_since_the_last_stop_is_no_time_off(self) -> None:
        history = planted(CYCLES[3:5])
        first, _ = heat_pump_cycles(history)
        history["unrecorded"] = False
        between = (history.index > first.end) & (
            history.index < first.end + timedelta(minutes=10)
        )
        history.loc[between, "unrecorded"] = True
        assert heat_pump_cycles(history)[1].stopped_at is None
        f = hpf.recovery_frame(history)
        assert bool(f.drop_duplicates("cycle")["minutes_off"].isna().all())

    def test_a_flag_before_the_lead_leaves_a_start_clean(self) -> None:
        history = planted(CYCLES[3:5])
        start = heat_pump_cycles(history)[1].start
        early = (history.index > start - timedelta(minutes=40)) & (
            history.index < start - timedelta(minutes=31)
        )
        history.loc[early, "dhw_in_use"] = True
        (cycle,) = [c for c in heat_pump_cycles(history) if c.start == start]
        holds = hpf.start_holds(hpf.recovery_frame(history))
        assert cycle.draw_free
        assert holds["start_clean"].tolist() == [True, True]


class TestTheHold:
    def test_each_hold_by_its_minutes_off(self, frame: pd.DataFrame) -> None:
        holds = hpf.start_holds(frame)
        want = [hold(off) for off, _, _ in CYCLES]
        # Read on the minute grid, at the first 0.18 °F step of a slow
        # climb: up to a few minutes late, never early.
        late = holds["hold_minutes"].to_numpy() - want
        assert late.min() >= -0.5
        assert late.max() <= 3.0
        assert bool(holds["draw_free"].all())

    def test_a_step_and_back_is_not_the_climb(self) -> None:
        history = planted(CYCLES[:2])
        start = heat_pump_cycles(history)[1].start
        after = history.index > start + timedelta(minutes=1)
        flip = after & (history.index < start + timedelta(minutes=2))
        history.loc[flip, "lower_f"] += 2 * QUANTUM
        holds = hpf.start_holds(hpf.recovery_frame(history))
        assert holds["hold_minutes"].iloc[1] >= hold(CYCLES[1][0])

    def test_water_at_the_start_is_no_clean_start(self) -> None:
        history = planted(CYCLES[3:5])
        start = heat_pump_cycles(history)[1].start
        near = abs(history.index - start) < timedelta(minutes=2)
        history.loc[near, "dhw_in_use"] = True
        holds = hpf.start_holds(hpf.recovery_frame(history))
        assert holds["start_clean"].tolist() == [True, False]


class TestTheRunOn:
    def test_the_stop_is_the_overshoot(self, frame: pd.DataFrame) -> None:
        found, fit = hpf.run_ons(frame)
        assert len(found) == len(CYCLES)
        assert fit.n == len(CYCLES)
        assert fit.overshoot_f == pytest.approx(OVERSHOOT, abs=0.2)
        assert fit.minutes == pytest.approx(10.0, abs=1.5)

    def test_the_rule_that_stopped_it_fits_better(self) -> None:
        # The air apart, so the run-on's rate is: a stop at an overshoot
        # is no fixed number of minutes.
        cycles = [
            (60.0, 130.05 + i * 0.18, (50.0, 90.0)[i % 2]) for i in range(8)
        ]
        _, fit = hpf.run_ons(hpf.recovery_frame(planted(cycles)))
        assert fit.overshoot_mae_min is not None
        assert fit.minutes_mae_min is not None
        assert fit.overshoot_mae_min < fit.minutes_mae_min

    def test_a_run_on_that_never_climbs_is_left_out_of_both(
        self, frame: pd.DataFrame
    ) -> None:
        flat = frame.copy()
        one = (flat["cycle"] == flat["cycle"].iloc[0]) & (
            flat["phase"] == "run_on"
        )
        flat.loc[one, "lower_f"] = flat.loc[one, "lower_f"].iloc[0]
        _, fit = hpf.run_ons(flat)
        _, whole = hpf.run_ons(frame)
        assert fit.unstopped == 1
        assert whole.unstopped == 0
        assert fit.minutes_mae_min != whole.minutes_mae_min

    def test_too_few_to_judge(self) -> None:
        _, fit = hpf.run_ons(hpf.recovery_frame(planted(CYCLES[:2])))
        assert fit.n == 2
        assert fit.minutes is not None
        assert fit.minutes_mae_min is None


class TestTheHeat:
    def test_the_planted_heat_and_power(self, frame: pd.DataFrame) -> None:
        got = hpf.climb_heat(frame, PARAMS)
        # The top-offs from near the target climb for under 20 minutes.
        assert len(got) >= 4
        for r in got.itertuples():
            assert r.heat_btu_h == pytest.approx(  # type: ignore[attr-defined]
                heat(r.air_f, r.water_f),  # type: ignore[attr-defined]
                rel=0.04,
            )
            assert r.power_w == pytest.approx(power(r.water_f), abs=6.0)  # type: ignore[attr-defined]
            assert r.cop == pytest.approx(  # type: ignore[attr-defined]
                r.heat_btu_h / (r.power_w * 3.412141633),  # type: ignore[attr-defined]
            )

    def test_the_ends_loss_is_priced(self, frame: pd.DataFrame) -> None:
        """The heat is what the tank kept plus what it lost: through its
        sides, its bottom and its top, the tank mixed."""
        ends = replace(
            PARAMS,
            loss=replace(
                PARAMS.loss, ua_bottom_btu_hr_f=1.5, ua_top_btu_hr_f=0.5
            ),
        )
        plain = hpf.climb_heat(frame, PARAMS)
        more = hpf.climb_heat(frame, ends)
        added = more["heat_btu_h"] - plain["heat_btu_h"]
        assert added.to_numpy() == pytest.approx(
            (2.0 * (plain["water_f"] - plain["air_f"])).to_numpy()
        )

    def test_the_air_raises_the_heat(self, frame: pd.DataFrame) -> None:
        got = hpf.climb_heat(frame, PARAMS)
        slope = np.polyfit(got["air_f"], got["heat_btu_h"], 1)[0]
        assert slope == pytest.approx(33.0, abs=10.0)

    def test_a_run_with_a_draw_gives_none(self) -> None:
        history = planted(CYCLES[3:5], draw_in=0)
        cycles = heat_pump_cycles(history)
        assert [c.draw_free for c in cycles] == [False, True]
        got = hpf.climb_heat(hpf.recovery_frame(history), PARAMS)
        assert set(got["cycle"]) <= {cycles[1].n}


class TestThePower:
    def test_blocks_at_the_planted_power(self, frame: pd.DataFrame) -> None:
        got = hpf.power_blocks(frame)
        assert len(got) > 50
        water = (got["upper_f"] + got["lower_f"]) / 2.0
        assert np.abs(got["power_w"] - water.map(power)).max() < 5.0
        assert set(got["phase"]) <= set(hpf.PHASES)
        # Read at the lower probe, until a replay places the condenser.
        assert bool((got["water_f"] == got["lower_f"]).all())
        # The run's least air to each block's end, every minute of it.
        for n, g in got.groupby("cycle"):
            run = frame.loc[frame["cycle"] == n].sort_values("at")
            for start, coldest in zip(
                g["start"], g["run_air_min_f"], strict=True
            ):
                end = start + pd.Timedelta(minutes=hpf.POWER_BLOCK_MINUTES)
                seen = run.loc[run["at"] < end, "air_f"].min()
                assert coldest == pytest.approx(seen)


@pytest.fixture(scope="module")
def found() -> hpf.Evidence:
    """Three passes of ``CYCLES``: enough of each measure to fit."""
    return hpf.evidence(planted(CYCLES * 3, seed=11), PARAMS)


class TestTheFits:
    def test_the_evidence_in_time_order(self, found: hpf.Evidence) -> None:
        for rows in (found.heat, found.power, found.runs):
            assert rows["start"].is_monotonic_increasing
        assert bool((found.power["phase"] == "climb").all())

    def test_it_recovers_the_planted_heat_pump(
        self, found: hpf.Evidence
    ) -> None:
        fit = hpf.fit_heat_pump(found, CompressorParams())
        assert fit.n_heat >= hpf.MIN_HEAT_STRETCHES
        assert fit.heat is not None and fit.power is not None
        assert fit.heat.level == pytest.approx(heat(65.0, 120.0), rel=0.03)
        assert fit.heat.per_air == pytest.approx(33.0, abs=10.0)
        # The power is read at the lower probe, a quarter degree under
        # the planted tank's mean.
        assert fit.power.level == pytest.approx(power(120.25), abs=2.0)
        assert fit.power.per_water == pytest.approx(2.33, abs=0.1)
        assert fit.power.per_air == pytest.approx(0.0, abs=0.2)
        assert fit.overshoot_f == pytest.approx(OVERSHOOT, abs=0.2)
        assert fit.violations == ()
        # Each plane is read over what it was fitted on.
        water = cast(pd.Series, found.heat["water_f"])
        assert fit.heat.water_f == (
            math.floor(water.min()),
            math.ceil(water.max()),
        )
        applied = hpf.with_planes(CompressorParams(), fit.heat, fit.power)
        assert applied.heat_domain_water_f == fit.heat.water_f
        assert applied.power_domain_air_f == fit.power.air_f
        assert fit.heat_error is not None and fit.heat_error < 200.0

    def test_the_hold_is_measured_and_not_fitted(
        self, found: hpf.Evidence
    ) -> None:
        # The record's holds are what the layers' own hold is checked
        # against (``start_holds``); the fit carries none.
        fit = hpf.fit_heat_pump(found, CompressorParams())
        assert not hasattr(fit, "start_hold_min")
        got = hpf.with_heat_pump(sim.default_params(), fit)
        assert got.compressor.start_hold_min == (0.0,) * 5

    def test_a_replay_reads_it_at_the_condenser(
        self, found: hpf.Evidence, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Each block at the replay's condenser water over its minutes;
        # one the replay has no point in is left out.
        asked: list[tuple[datetime, datetime]] = []

        def water(
            _p: object, _r: object, spans: list[tuple[datetime, datetime]]
        ) -> list[float]:
            asked.extend(spans)
            return [math.nan, *(100.0 + k for k in range(1, len(spans)))]

        monkeypatch.setattr(hpf.tf, "condenser_water", water)
        got = hpf.in_condenser_water(found, PARAMS, None)  # type: ignore[arg-type]
        span = timedelta(minutes=hpf.POWER_BLOCK_MINUTES)
        assert asked == [(t, t + span) for t in found.power["start"]]
        assert len(got.power) == len(found.power) - 1
        assert list(got.power["water_f"]) == [
            100.0 + k for k in range(1, len(found.power))
        ]
        assert got.heat is found.heat and got.runs is found.runs

    def test_too_little_fits_nothing(self) -> None:
        empty = hpf.evidence(planted(CYCLES[:2]), PARAMS)
        fit = hpf.fit_heat_pump(empty, CompressorParams())
        assert fit.heat is None and fit.power is None
        assert fit.overshoot_f is None
        base = sim.default_params()
        assert hpf.with_heat_pump(base, fit) == base

    def test_a_fit_applies_where_it_had_the_evidence(
        self, found: hpf.Evidence
    ) -> None:
        fit = hpf.fit_heat_pump(found, CompressorParams())
        got = hpf.with_heat_pump(sim.default_params(), fit)
        assert fit.heat is not None and fit.overshoot_f is not None
        assert got.compressor.heat_btu_h == fit.heat.level
        assert got.controller.hp_stop_overshoot_f == fit.overshoot_f
        claims = replace(fit, heat_violations=("cop_over_carnot",))
        base = sim.default_params()
        kept = hpf.with_heat_pump(base, claims)
        assert kept.compressor.heat_btu_h == base.compressor.heat_btu_h
        assert kept.compressor.power_w == base.compressor.power_w

    def test_the_errors_are_the_maps_own(self, found: hpf.Evidence) -> None:
        c = CompressorParams()
        fit = hpf.fit_heat_pump(found, c)
        better = hpf.with_planes(c, fit.heat, fit.power)
        heat_before = hpf.heat_map_error(found.heat, c)
        heat_after = hpf.heat_map_error(found.heat, better)
        assert heat_before is not None and heat_after is not None
        assert heat_after < heat_before
        assert hpf.overshoot_error(found.runs, OVERSHOOT) == pytest.approx(
            0.0, abs=0.2
        )


class TestTheSlopesSigns:
    """A plane's slopes take the sign the cycle gives them
    (``HEAT_SLOPE_SIGNS``, ``POWER_SLOPE_SIGNS``): one fitted the other
    way is pinned at 0."""

    @staticmethod
    def _heat(per_air: float, per_water: float, noise: float = 0.0):
        rng = np.random.default_rng(7)
        air = rng.uniform(60.0, 90.0, 40)
        water = rng.uniform(114.0, 144.0, 40)
        heat = (
            4500.0
            + per_air * (air - 65.0)
            + per_water * (water - 120.0)
            + noise * rng.standard_normal(40)
        )
        return pd.DataFrame(
            {
                "air_f": air,
                "water_f": water,
                "heat_btu_h": heat,
                "minutes": 30.0,
            }
        )

    def test_a_plane_of_the_cycles_signs_is_its_own(self) -> None:
        got = hpf.fit_heat_map(self._heat(55.0, -16.0))
        assert got is not None
        assert got.per_air == pytest.approx(55.0)
        assert got.per_water == pytest.approx(-16.0)

    def test_a_heat_rising_with_the_water_is_pinned(self) -> None:
        got = hpf.fit_heat_map(self._heat(55.0, 8.0))
        assert got is not None
        assert got.per_water == 0.0
        # The air's slope refitted with the water's at 0.
        assert got.per_air == pytest.approx(55.0, rel=0.1)
        assert got.level > 4500.0

    def test_both_wrong_leaves_the_level(self) -> None:
        rows = self._heat(-30.0, 20.0)
        got = hpf.fit_heat_map(rows)
        assert got is not None
        assert (got.per_air, got.per_water) == (0.0, 0.0)
        assert got.level == pytest.approx(
            np.average(rows["heat_btu_h"], weights=rows["minutes"])
        )

    def test_correlated_air_and_water_keep_the_better_slope(self) -> None:
        # Warmer air with warmer water: the unconstrained plane takes the
        # air's slope negative and the water's positive. Pinning the
        # worse of them and refitting pins the other too; the air's
        # slope alone fits better.
        air = np.array([64.0, 64.0, 66.0, 66.0] * 3)
        water = np.array([116.0, 118.0, 122.0, 124.0] * 3)
        rows = pd.DataFrame(
            {
                "air_f": air,
                "water_f": water,
                "heat_btu_h": 4500.0
                - 20.0 * (air - 65.0)
                + 10.0 * (water - 120.0),
                "minutes": 30.0,
            }
        )
        got = hpf.fit_heat_map(rows)
        assert got is not None
        assert got.per_water == 0.0
        assert got.per_air == pytest.approx(10.0)
        assert got.level == pytest.approx(4500.0)

    @staticmethod
    def _fanned(seed: int) -> pd.DataFrame:
        # 1.2 W per °F of air, and the fan's high speed 24 W under 60 °F.
        rng = np.random.default_rng(seed)
        air = rng.uniform(45.0, 90.0, 120)
        water = rng.uniform(70.0, 145.0, 120)
        return pd.DataFrame(
            {
                "air_f": air,
                "water_f": water,
                "power_w": 400.0
                + 1.2 * (air - 65.0)
                + 2.7 * (water - 120.0)
                + 24.0 * (air < 60.0),
            }
        )

    def test_the_power_is_fitted_with_its_fan(self) -> None:
        rows = self._fanned(5)
        got = hpf.fit_power_map(rows, 60.0)
        assert got is not None
        assert got.per_air == pytest.approx(1.2)
        assert got.fan_high == pytest.approx(24.0)
        assert got.level == pytest.approx(400.0)
        # The span is every block's, the fan's high speed's too.
        assert got.air_f is not None
        assert got.air_f[0] < 50.0
        plain = hpf.fit_power_map(rows)
        assert plain is not None
        assert plain.fan_high is None

    def test_the_fit_reads_the_bases_fan(self) -> None:
        base = replace(default_params().compressor, fan_high_below_air_f=60.0)
        found = hpf.Evidence(
            heat=pd.DataFrame(), power=self._fanned(6), runs=pd.DataFrame()
        )
        fit = hpf.fit_heat_pump(found, base)
        assert fit.power is not None
        assert fit.power.fan_high == pytest.approx(24.0)
        assert fit.power_error == pytest.approx(0.0, abs=1e-6)
        c = hpf.with_planes(base, None, fit.power)
        assert c.fan_high_w == pytest.approx(24.0)
        assert c.fan_high_below_air_f == 60.0

    def test_the_fans_step_is_not_negative(self) -> None:
        rows = self._fanned(7)
        rows["power_w"] -= 40.0 * (rows["air_f"] < 60.0)
        got = hpf.fit_power_map(rows, 60.0)
        assert got is not None
        assert got.fan_high == 0.0

    def test_too_little_at_the_low_speed_fits_no_plane(self) -> None:
        rows = self._fanned(8)
        # Every block at the low speed at one water: no plane there.
        one_water = rows.assign(
            water_f=rows["water_f"].where(rows["air_f"] < 60.0, 120.0)
        )
        assert hpf.fit_power_map(one_water, 60.0) is None
        # Fewer blocks at the low speed than a fit needs.
        assert hpf.fit_power_map(rows, 88.0) is None
        assert hpf.fit_power_map(rows) is not None

    def test_no_block_at_the_high_speed_keeps_the_step(self) -> None:
        rows = self._fanned(9)
        warm = rows.loc[rows["air_f"] >= 60.0].reset_index(drop=True)
        got = hpf.fit_power_map(warm, 60.0)
        assert got is not None
        assert got.fan_high is None
        base = replace(
            default_params().compressor,
            fan_high_below_air_f=60.0,
            fan_high_w=18.0,
        )
        assert hpf.with_planes(base, None, got).fan_high_w == 18.0

    @staticmethod
    def _cold_heat(seed: int, n: int = 60) -> pd.DataFrame:
        # 50 BTU/h per °F of air, and 250 BTU/h more in air under 60 °F.
        rng = np.random.default_rng(seed)
        air = rng.uniform(45.0, 90.0, n)
        water = rng.uniform(114.0, 144.0, n)
        return pd.DataFrame(
            {
                "air_f": air,
                "water_f": water,
                "heat_btu_h": 4500.0
                + 50.0 * (air - 65.0)
                - 17.0 * (water - 120.0)
                + 250.0 * (air < 60.0),
                "minutes": rng.uniform(20.0, 60.0, n),
            }
        )

    def test_the_heat_is_fitted_with_its_cold_airs_step(self) -> None:
        rows = self._cold_heat(5)
        got = hpf.fit_heat_map(rows, 60.0)
        assert got is not None
        assert got.level == pytest.approx(4500.0)
        assert got.per_air == pytest.approx(50.0)
        assert got.per_water == pytest.approx(-17.0)
        assert got.fan_high == pytest.approx(250.0)
        assert got.fan_below_f == 60.0
        # The span is every stretch's, the cold air's too.
        assert got.air_f is not None
        assert got.air_f[0] < 50.0
        # A plane through all of them takes the step into its slopes.
        plain = hpf.fit_heat_map(rows)
        assert plain is not None
        assert plain.fan_high is None and plain.fan_below_f is None
        assert plain.per_air < 49.0
        base = default_params().compressor
        c = hpf.with_planes(base, got, None)
        assert c.cold_air_heat_btu_h == pytest.approx(250.0)
        assert c.cold_air_heat_below_f == 60.0
        # The fan's own air and step are the power's.
        assert c.fan_high_below_air_f == base.fan_high_below_air_f
        assert c.fan_high_w == base.fan_high_w
        assert hpf.heat_map_error(rows, c) == pytest.approx(0.0, abs=1e-6)

    def test_the_heats_step_is_whatever_the_fans_speed(self) -> None:
        rows = self._cold_heat(6)
        # Half the cold stretches at the fan's low speed, as recorded.
        rows["fan_recorded_high"] = np.arange(len(rows)) % 2.0
        assert hpf.fit_heat_map(rows, 60.0) == hpf.fit_heat_map(
            rows.drop(columns="fan_recorded_high"), 60.0
        )

    def test_the_heats_step_is_not_negative(self) -> None:
        rows = self._cold_heat(7)
        rows["heat_btu_h"] -= 600.0 * (rows["air_f"] < 60.0)
        got = hpf.fit_heat_map(rows, 60.0)
        assert got is not None
        assert got.fan_high == 0.0

    def test_the_heats_step_weighs_each_stretch_by_its_minutes(self) -> None:
        rows = self._cold_heat(8)
        under = rows["air_f"].to_numpy(dtype=float) < 60.0
        first = int(np.flatnonzero(under)[0])
        # One long stretch in cold air reads 400 BTU/h higher.
        rows.loc[first, "heat_btu_h"] += 400.0
        rows.loc[first, "minutes"] = 600.0
        got = hpf.fit_heat_map(rows, 60.0)
        assert got is not None
        share = 600.0 / float(rows.loc[under, "minutes"].sum())
        assert got.fan_high == pytest.approx(250.0 + 400.0 * share)

    def test_the_heat_is_checked_at_its_cold_air(self) -> None:
        base = replace(
            default_params().compressor,
            fan_high_below_air_f=None,
            cold_air_heat_below_f=59.0,
            cold_air_heat_btu_h=5000.0,
        )
        air_f, water_f = (40.0, 110.0), (70.0, 140.0)
        # The heat less the power is under 0 from 59 °F to 59.5 at the
        # hottest water, between the grid's 50 and 60 °F: over 0 at
        # every other point of it, and with the step under 59 °F.
        short = hp.evaporator_btu_h(base, 59.5, water_f[1])
        c = replace(base, heat_btu_h=base.heat_btu_h - short)
        assert hp.evaporator_btu_h(c, 59.0, water_f[1]) < 0.0
        assert hp.evaporator_btu_h(c, 60.0, water_f[1]) > 0.0
        assert "evaporator_heat_negative" in hpf.violations(c, air_f, water_f)

    def test_a_fans_step_goes_only_with_the_air_it_was_fitted_under(
        self,
    ) -> None:
        base = replace(default_params().compressor, fan_high_below_air_f=59.0)
        at_58 = hpf.Plane(400.0, 1.2, 2.7, fan_high=24.0, fan_below_f=58.0)
        with pytest.raises(ValueError, match="58 °F"):
            hpf.with_planes(base, None, at_58)
        none = replace(base, fan_high_below_air_f=None)
        assert hpf.with_planes(none, None, at_58).fan_high_below_air_f == 58.0
        # One fitted on the fan's recorded speeds brings its own.
        recorded = replace(at_58, fan_recorded=True)
        got = hpf.with_planes(base, None, recorded)
        assert got.fan_high_below_air_f == 58.0
        assert got.fan_high_w == 24.0
        # The heat's step brings its own air, which is not the fan's.
        at_60 = hpf.Plane(4400.0, 50.0, -15.0, fan_high=200.0, fan_below_f=60.0)
        got = hpf.with_planes(base, at_60, None)
        assert got.cold_air_heat_below_f == 60.0
        assert got.fan_high_below_air_f == 59.0

    def test_too_few_climbs_in_warmer_air_fit_no_heat(self) -> None:
        rows = self._cold_heat(9)
        assert hpf.fit_heat_map(rows, 89.5) is None
        assert hpf.fit_heat_map(rows) is not None

    def test_no_climb_in_cold_air_keeps_the_heats_step(self) -> None:
        rows = self._cold_heat(10)
        warm = rows.loc[rows["air_f"] >= 60.0].reset_index(drop=True)
        got = hpf.fit_heat_map(warm, 60.0)
        assert got is not None
        assert got.fan_high is None
        base = replace(
            default_params().compressor,
            cold_air_heat_below_f=60.0,
            cold_air_heat_btu_h=180.0,
        )
        kept = hpf.with_planes(base, got, None)
        assert kept.cold_air_heat_btu_h == 180.0
        assert kept.cold_air_heat_below_f == 60.0

    def test_a_base_without_either_air_takes_the_heaters(self) -> None:
        base = replace(
            default_params().compressor,
            fan_high_below_air_f=None,
            fan_high_w=0.0,
        )
        assert base.cold_air_heat_below_f is None
        heat = self._cold_heat(11)
        heat["heat_btu_h"] += 250.0 * (
            (heat["air_f"] < hpf.COLD_AIR_HEAT_BELOW_F).astype(float)
            - (heat["air_f"] < 60.0)
        )
        power = self._fanned(12)
        power["power_w"] += 24.0 * (
            (power["air_f"] < hpf.FAN_HIGH_BELOW_AIR_F).astype(float)
            - (power["air_f"] < 60.0)
        )
        fit = hpf.fit_heat_pump(
            hpf.Evidence(heat=heat, power=power, runs=pd.DataFrame()), base
        )
        assert fit.heat is not None and fit.power is not None
        assert fit.heat.fan_high == pytest.approx(250.0)
        assert fit.power.fan_high == pytest.approx(24.0)
        c = hpf.with_heat_pump(replace(default_params(), compressor=base), fit)
        assert c.compressor.fan_high_below_air_f == hpf.FAN_HIGH_BELOW_AIR_F
        assert c.compressor.cold_air_heat_below_f == hpf.COLD_AIR_HEAT_BELOW_F
        assert c.compressor.cold_air_heat_btu_h == pytest.approx(250.0)
        assert c.compressor.fan_high_w == pytest.approx(24.0)
        assert fit.heat_error == pytest.approx(0.0, abs=1e-6)

    def test_the_heat_reads_the_bases_cold_air(self) -> None:
        base = replace(default_params().compressor, cold_air_heat_below_f=60.0)
        heat = self._cold_heat(15)
        fit = hpf.fit_heat_pump(
            hpf.Evidence(heat=heat, power=pd.DataFrame(), runs=pd.DataFrame()),
            base,
        )
        assert fit.heat is not None
        assert fit.heat.fan_below_f == 60.0
        assert fit.heat.fan_high == pytest.approx(250.0)

    def test_a_winters_climbs_step_the_bases_plane(self) -> None:
        # Cold air's climbs and too few others to place a plane: the
        # base's plane stays and they place the step over it.
        heat = self._cold_heat(14, 120)
        cold = heat.loc[heat["air_f"] < 60.0].reset_index(drop=True)
        warm = heat.loc[heat["air_f"] >= 60.0].iloc[:3]
        rows = pd.concat([cold, warm], ignore_index=True)
        assert len(cold) >= hpf.MIN_HEAT_STRETCHES
        assert hpf.fit_heat_map(rows, 60.0) is None
        base = replace(
            default_params().compressor,
            heat_btu_h=4500.0,
            heat_btu_h_per_air_f=50.0,
            heat_btu_h_per_water_f=-17.0,
            heat_btu_h_per_air_water_f=0.0,
            heat_domain_air_f=(61.0, 89.0),
            heat_domain_water_f=(114.0, 141.0),
            cold_air_heat_below_f=60.0,
        )
        fit = hpf.fit_heat_pump(
            hpf.Evidence(heat=rows, power=pd.DataFrame(), runs=pd.DataFrame()),
            base,
            base_fitted=True,
        )
        got = fit.heat
        assert got is not None
        assert (got.level, got.per_air, got.per_water) == (4500.0, 50.0, -17.0)
        assert got.fan_high == pytest.approx(250.0)
        assert got.fan_below_f == 60.0
        # The span reaches the cold air's climbs.
        assert got.air_f is not None and got.air_f[0] < 50.0
        assert got.air_f[1] == 89.0
        c = hpf.with_planes(base, got, None)
        assert c.cold_air_heat_btu_h == pytest.approx(250.0)
        assert fit.heat_error == pytest.approx(0.0, abs=1e-6)
        # A base not fitted on the heater is no plane to step: the
        # plane runs through every climb.
        plain = hpf.fit_heat_pump(
            hpf.Evidence(heat=rows, power=pd.DataFrame(), runs=pd.DataFrame()),
            replace(base, cold_air_heat_below_f=None),
        )
        assert plain.heat == hpf.fit_heat_map(rows)
        # A step is one mean: fewer climbs place it than a plane.
        few = cold.iloc[: hpf.MIN_COLD_STEP_STRETCHES]
        step = hpf.fit_cold_air_step(few, base, 60.0)
        assert step is not None and step.fan_high == pytest.approx(250.0)
        # Too few in the cold air too: nothing to place.
        assert hpf.fit_cold_air_step(few.iloc[:-1], base, 60.0) is None

    def test_too_few_climbs_for_the_step_keep_the_bases_plane(self) -> None:
        # Enough climbs for a plane through all, too few in warmer air
        # for one apart, and too few in the cold air for the step: the
        # fitted base's heat stays, not a plane through the winter's
        # few climbs.
        heat = self._cold_heat(14, 120)
        cold = heat.loc[heat["air_f"] < 60.0].reset_index(drop=True)
        warm = heat.loc[heat["air_f"] >= 60.0].reset_index(drop=True)
        n = hpf.MIN_COLD_STEP_STRETCHES
        rows = pd.concat(
            [cold.iloc[: n - 1], warm.iloc[: hpf.MIN_HEAT_STRETCHES - 1]],
            ignore_index=True,
        )
        assert len(rows) >= hpf.MIN_HEAT_STRETCHES
        assert hpf.fit_heat_map(rows, 60.0) is None
        assert hpf.fit_heat_map(rows) is not None
        base = replace(
            default_params().compressor,
            heat_btu_h=4500.0,
            heat_btu_h_per_air_f=50.0,
            heat_btu_h_per_water_f=-17.0,
            heat_btu_h_per_air_water_f=0.0,
        )
        assert base.cold_air_heat_below_f is None
        found = hpf.Evidence(
            heat=rows, power=pd.DataFrame(), runs=pd.DataFrame()
        )
        fit = hpf.fit_heat_pump(found, base, base_fitted=True)
        assert fit.heat is None
        # One more in the cold air places the step over the base's plane.
        more = pd.concat([rows, cold.iloc[n - 1 : n]], ignore_index=True)
        fit = hpf.fit_heat_pump(
            replace(found, heat=more), base, base_fitted=True
        )
        assert fit.heat is not None
        assert (fit.heat.level, fit.heat.per_air) == (4500.0, 50.0)
        assert fit.heat.fan_high == pytest.approx(250.0)

    def test_a_base_without_the_cold_air_and_none_recorded_is_plain(
        self,
    ) -> None:
        base = default_params().compressor
        assert base.cold_air_heat_below_f is None
        heat = self._cold_heat(13)
        warm = heat.loc[heat["air_f"] >= 60.0].reset_index(drop=True)
        fit = hpf.fit_heat_pump(
            hpf.Evidence(heat=warm, power=pd.DataFrame(), runs=pd.DataFrame()),
            base,
        )
        assert fit.heat == hpf.fit_heat_map(warm)
        assert fit.heat is not None and fit.heat.fan_high is None
        got = hpf.with_planes(base, fit.heat, None)
        assert got.cold_air_heat_below_f is None
        # Too few in warmer air to place the plane apart: the plane
        # runs through every climb.
        cold = heat.loc[heat["air_f"] < 62.0].reset_index(drop=True)
        assert len(cold) >= hpf.MIN_HEAT_STRETCHES
        fit = hpf.fit_heat_pump(
            hpf.Evidence(heat=cold, power=pd.DataFrame(), runs=pd.DataFrame()),
            base,
        )
        assert fit.heat == hpf.fit_heat_map(cold)
        assert fit.heat is not None and fit.heat.fan_high is None

    @staticmethod
    def _recorded(seed: int) -> pd.DataFrame:
        # ``_fanned``'s blocks, the fan recorded high under 56 °F of its
        # run's air and its step 24 W there.
        rng = np.random.default_rng(seed)
        air = rng.uniform(45.0, 90.0, 240)
        water = rng.uniform(70.0, 145.0, 240)
        high = air < 56.0
        return pd.DataFrame(
            {
                "air_f": air,
                "run_air_min_f": air,
                "water_f": water,
                "fan_recorded_high": high.astype(float),
                "power_w": 400.0
                + 1.2 * (air - 65.0)
                + 2.7 * (water - 120.0)
                + 24.0 * high,
            }
        )

    def test_a_recorded_speed_is_the_blocks_in_the_fit_alone(self) -> None:
        rows = self._recorded(21)
        air = rows["air_f"].to_numpy(dtype=float)
        # A walk's rule reads the air, recorded speed or not.
        assert list(hpf.fan_high(rows, 60.0)) == list(air < 60.0)
        assert not hpf.fan_high(rows, None).any()
        # The fit at 60 °F with the recorded speeds places the step where
        # they say; without them, where the air does.
        got = hpf.fit_power_map(rows, 60.0, recorded=True)
        assert got is not None and got.fan_high == pytest.approx(24.0)
        blind = hpf.fit_power_map(rows, 60.0)
        assert blind is not None and blind.fan_high is not None
        assert blind.fan_high < 23.0
        # A block with none recorded is told by its air.
        some = rows.assign(
            fan_recorded_high=rows["fan_recorded_high"].where(air > 70.0)
        )
        assert hpf.fit_power_map(some, 60.0, recorded=True) == blind

    def test_the_power_is_judged_by_the_walks_fan(self) -> None:
        # The judge reads each block's speed as a walk would, from the
        # air, so the fan's air is judged with the plane.
        rows = self._recorded(24)
        fit = hpf.fit_power_map(rows, 56.0, recorded=True)
        assert fit is not None
        base = replace(default_params().compressor, fan_high_below_air_f=56.0)
        right = hpf.with_planes(base, None, fit)
        wrong = replace(right, fan_high_below_air_f=70.0)
        got = hpf.power_map_error(rows, right)
        assert got is not None and got < 1.0
        off = hpf.power_map_error(rows, wrong)
        assert off is not None and off > got + 5.0

    def test_a_fan_held_at_one_speed_is_not_read(self) -> None:
        # A fan's entity held at its low speed through the record: the
        # speeds place no air, and the power is fitted on its air alone,
        # the base's step kept where it was.
        rows = self._recorded(25).assign(fan_recorded_high=0.0)
        base = replace(
            default_params().compressor,
            fan_high_below_air_f=56.0,
            fan_high_w=5.0,
        )
        fit = hpf.fit_heat_pump(
            hpf.Evidence(heat=pd.DataFrame(), power=rows, runs=pd.DataFrame()),
            base,
        )
        assert fit.power is not None and not fit.power.fan_recorded
        assert fit.power.fan_high == pytest.approx(24.0)
        assert fit.power.per_air == pytest.approx(1.2)

    def test_the_fans_air_from_its_recorded_speed(self) -> None:
        rows = self._recorded(22)
        air = np.sort(rows["air_f"].to_numpy(dtype=float))
        got = hpf.fan_air(rows)
        assert got is not None
        # Between the warmest block at the high speed and the coldest
        # at the low.
        assert air[air < 56.0][-1] - 0.05 <= got <= air[air >= 56.0][0] + 0.05
        # One block told wrong either way moves it little.
        odd = rows.copy()
        odd.loc[
            int(np.argmax(odd["air_f"].to_numpy())), "fan_recorded_high"
        ] = 1.0
        assert hpf.fan_air(odd) == got
        # Blocks a tenth of a degree apart are told apart.
        close = pd.DataFrame(
            {
                "run_air_min_f": [56.0, 56.1, 56.2],
                "fan_recorded_high": [1.0, 0.0, 0.0],
            }
        )
        got = hpf.fan_air(close)
        assert got is not None and 56.0 < got <= 56.1
        # None where the air does not tell the speed: both at one air,
        # or no air telling more of them than none does.
        same = rows.assign(run_air_min_f=55.0)
        assert hpf.fan_air(same) is None
        odd = pd.DataFrame(
            {
                "run_air_min_f": [50.0, 60.0, 70.0, 80.0],
                "fan_recorded_high": [0.0, 0.0, 1.0, 0.0],
            }
        )
        assert hpf.fan_air(odd) is None
        # None without both speeds, or with none recorded.
        assert hpf.fan_air(rows.loc[rows["air_f"] >= 56.0]) is None
        assert hpf.fan_air(rows.loc[rows["air_f"] < 56.0]) is None
        assert hpf.fan_air(rows.drop(columns="fan_recorded_high")) is None
        assert hpf.fan_air(rows.drop(columns="run_air_min_f")) is None

    def test_the_power_is_fitted_with_the_recorded_fan(self) -> None:
        rows = self._recorded(23)
        # A base that names another air for its fan.
        base = replace(
            default_params().compressor,
            fan_high_below_air_f=59.0,
            fan_high_w=5.0,
        )
        fit = hpf.fit_heat_pump(
            hpf.Evidence(heat=pd.DataFrame(), power=rows, runs=pd.DataFrame()),
            base,
        )
        assert fit.power is not None and fit.power.fan_recorded
        assert fit.power.fan_below_f == hpf.fan_air(rows)
        assert fit.power.fan_high == pytest.approx(24.0)
        assert fit.power.per_air == pytest.approx(1.2)
        c = hpf.with_planes(base, None, fit.power)
        assert c.fan_high_below_air_f == fit.power.fan_below_f
        assert c.fan_high_w == pytest.approx(24.0)
        assert fit.power_error == pytest.approx(0.0, abs=1e-6)
        # By its air alone at the base's 59 °F the step is diluted.
        blind = hpf.fit_power_map(rows.drop(columns="fan_recorded_high"), 59.0)
        assert blind is not None and blind.fan_high is not None
        assert blind.fan_high < 23.0

    @staticmethod
    def _one_climb(rpm: list[float] | None) -> pd.DataFrame:
        # An hour's climb in 55 °F air, a row a minute.
        n = 60
        frame = pd.DataFrame(
            {
                "cycle": 1,
                "at": pd.date_range("2026-01-01", periods=n, freq="1min"),
                "minute": np.arange(n, dtype=float),
                "phase": "climb",
                "upper_f": 120.0,
                "lower_f": 118.0,
                "gap_f": 2.0,
                "mixed": True,
                "water": False,
                "air_f": 55.0,
                "humidity_pct": 50.0,
                "power_w": 450.0,
                "target_f": 140.0,
                "draw_free": True,
            }
        )
        return frame if rpm is None else frame.assign(fan_rpm=rpm)

    def test_a_block_carries_its_fans_recorded_speed(self) -> None:
        # To its high speed 25 minutes in.
        rpm = [550.0] * 25 + [900.0] * 35

        def read(frame: pd.DataFrame) -> tuple[list[int], np.ndarray]:
            got = hpf.power_blocks(frame)
            starts = [t.minute for t in pd.DatetimeIndex(got["start"])]
            high = got["fan_recorded_high"].to_numpy(dtype=float)
            # In air under any fan's air throughout: a walk's rule says
            # high, whatever was recorded.
            assert hpf.fan_high(got, 59.0).all()
            return starts, high

        # The block the speed changed in is left out.
        starts, high = read(self._one_climb(rpm))
        assert starts == [0, 10, 30, 40, 50]
        assert list(high) == [0.0, 0.0, 1.0, 1.0, 1.0]
        # With none recorded every block is kept, its speed unknown.
        for frame in (
            self._one_climb(None),
            self._one_climb([math.nan] * 60),
        ):
            starts, high = read(frame)
            assert len(starts) == 6
            assert np.isnan(high).all()
        # Recorded from part way: a block with a minute unknown is
        # left out, as one whose speed changed.
        starts, high = read(self._one_climb([math.nan] * 15 + [900.0] * 45))
        assert starts == [0, 20, 30, 40, 50]
        assert np.isnan(high[0])
        assert list(high[1:]) == [1.0] * 4

    def test_the_frame_carries_the_fans_speed(
        self, frame: pd.DataFrame
    ) -> None:
        assert "fan_rpm" in frame.columns

    def test_a_runs_blocks_hold_the_high_speed(self) -> None:
        t = pd.Timestamp("2026-01-01", tz="UTC")
        rows = pd.DataFrame(
            {
                "cycle": [1, 1, 1, 2, 2],
                "start": [
                    t + pd.Timedelta(minutes=m) for m in (20, 0, 10, 0, 10)
                ],
                "air_f": [62.0, 61.0, 59.0, 63.0, 59.0],
            }
        )
        # Run 1 by start: 61, 59 (high), then 62 (held high).
        assert list(hpf.fan_high(rows, 60.0)) == [
            True,
            False,
            True,
            False,
            True,
        ]
        assert not hpf.fan_high(rows, None).any()
        bare = rows.drop(columns=["cycle", "start"])
        assert list(hpf.fan_high(bare, 60.0)) == [
            False,
            False,
            True,
            False,
            True,
        ]

    def test_a_runs_unkept_minutes_hold_it_too(self) -> None:
        # The run's air under the fan's at a minute no block keeps.
        rows = pd.DataFrame(
            {
                "cycle": [1, 1],
                "start": pd.to_datetime(
                    ["2026-01-01 00:10", "2026-01-01 00:20"], utc=True
                ),
                "air_f": [62.0, 63.0],
                "run_air_min_f": [62.0, 58.0],
            }
        )
        assert list(hpf.fan_high(rows, 60.0)) == [False, True]

    def test_the_powers_air_is_free(self) -> None:
        rng = np.random.default_rng(3)
        air = rng.uniform(50.0, 90.0, 60)
        water = rng.uniform(70.0, 145.0, 60)
        rows = pd.DataFrame(
            {
                "air_f": air,
                "water_f": water,
                "power_w": 400.0 - 1.5 * (air - 65.0) + 2.7 * (water - 120.0),
            }
        )
        got = hpf.fit_power_map(rows)
        assert got is not None
        assert got.per_air == pytest.approx(-1.5)
        rows["power_w"] = 400.0 - 2.0 * (water - 120.0)
        pinned = hpf.fit_power_map(rows)
        assert pinned is not None
        assert pinned.per_water == 0.0
