"""Measuring a heat pump's recoveries from a heater's history: how long
the lower probe holds at a start, how long the compressor runs past its
target, and the heat it puts into the tank and the power it draws while
the tank climbs. No model of the cycle: what a model of it should be
fitted to.

The history is ``sim.calibration``'s frame, and its recoveries are
``calibration.heat_pump_cycles``'. ``recovery_frame`` puts each on a
minute grid, with each minute's phase:

- **hold**: from the start until the lower probe reads above its
  reading from before the start and stays above it for ``CLIMB_HELD``,
  while the refrigerant circuit and the condenser warm;
- **climb**: from there until the lower probe reaches the target;
- **run_on**: from there until the compressor stops.

``start_holds``, ``run_ons``, ``climb_heat`` and ``power_blocks``
measure from that frame, and ``fit_heat_pump`` fits the heat pump's
parameters on them (``evidence``): the heat's and the power's maps
(``physics.heat_pump``) and the overshoot at the stop. The hold is
measured (``start_holds``) and not fitted: the simulator's hold is the
layers' own, the stir a compressor's start gives the cold bottom
(``physics.stratified.stir``) and the time the condenser takes to heat
it back, so the record's holds are what that is checked against.
"""

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import cast

import numpy as np
import pandas as pd

from nwp500.sim import history_frame as hf
from nwp500.sim import tank_fit as tf
from nwp500.sim.calibration import (
    DRAW_LEAD,
    REACHED_TOLERANCE_F,
    heat_pump_cycles,
    water_in_use,
    water_over,
)
from nwp500.sim.history import true_runs
from nwp500.sim.params import (
    MAP_REF_AIR_F,
    MAP_REF_WATER_F,
    CompressorParams,
    ControllerParams,
    HeaterParams,
)
from nwp500.sim.physics import heat_pump as hp
from nwp500.sim.physics import stratified as st
from nwp500.sim.physics.water import btu_per_gal_f
from nwp500.sim.units import BTU_PER_WH

#: The grid a recovery is read on.
GRID = timedelta(minutes=1)
GRID_MINUTES = GRID.total_seconds() / 60.0
#: A minute is mixed with the upper probe within this of the lower, °F:
#: from below (an inversion, the condenser heating the bottom) or
#: above.
MIXED_BELOW_F = 5.0
MIXED_ABOVE_F = 1.0
#: The shortest stretch a heating rate is fitted on, minutes: a probe
#: reports in 0.18 °F steps, under two minutes of a recovery's climb.
MIN_STRETCH_MINUTES = 20
#: How long the lower probe must stay above its reading from before a
#: start for its climb to have begun: a probe at rest flips a 0.18 °F
#: step and back. At one installation (94 clean starts, December 2025
#: to October 2026), requiring 5 minutes took the median hold after
#: 3-12 hours off from 6.0 to 18.0 minutes and after over 12 hours from
#: 18.0 to 22.0; within 3 hours of a stop it did not move.
CLIMB_HELD = timedelta(minutes=5)
#: The blocks power is averaged over, minutes.
POWER_BLOCK_MINUTES = 10
#: A recorded fan speed over this is the high speed, rpm: one
#: NWP500-65's fan targets 550 rpm at its low speed and 900 at its
#: high.
FAN_HIGH_RPM = 700.0

PHASES = ("hold", "climb", "run_on")

_FRAME_COLUMNS = (
    "cycle",
    "at",
    "minute",
    "phase",
    "upper_f",
    "lower_f",
    "gap_f",
    "mixed",
    "water",
    "air_f",
    "humidity_pct",
    "power_w",
    "target_f",
    "fan_rpm",
    "draw_free",
    "start_clean",
    "minutes_off",
)


def _held(
    values: np.ndarray, seconds: np.ndarray, at: np.ndarray
) -> np.ndarray:
    """``values``' last finite reading at or before each of ``at``
    (epoch seconds); NaN before the first."""
    ok = np.isfinite(values)
    v, s = values[ok], seconds[ok]
    if not len(v):
        return np.full(len(at), np.nan)
    k = np.searchsorted(s, at, side="right") - 1
    return np.where(k >= 0, v[np.maximum(k, 0)], np.nan)


def _first_above(
    values: np.ndarray,
    seconds: np.ndarray,
    level: float,
    held: timedelta = timedelta(0),
) -> float | None:
    """The first sample reading above ``level`` with every sample to
    ``held`` after it above it too, epoch seconds; None if none does."""
    above = values > level
    span = held.total_seconds()
    for k in np.flatnonzero(above):
        stop = int(np.searchsorted(seconds, seconds[k] + span, side="right"))
        if above[k:stop].all():
            return float(seconds[k])
    return None


@dataclass(frozen=True)
class _Cycle:
    """A recovery's phase boundaries, epoch seconds."""

    climb: float | None
    reach: float | None


def _phases(
    lower: np.ndarray,
    seconds: np.ndarray,
    start: datetime,
    end: datetime,
    target: float,
) -> _Cycle:
    """Where a recovery's climb and run-on begin (``PHASES``), from the
    lower probe's samples ``[start, end]``: None for a phase it never
    reached."""
    a, b = start.timestamp(), end.timestamp()
    inside = (seconds >= a) & (seconds <= b) & np.isfinite(lower)
    lo, s = lower[inside], seconds[inside]
    # The reading in force before the start: the start's own sample can
    # already hold the dip.
    before = hf.asof(lower, seconds, start - timedelta(microseconds=1))
    if before is None or not len(lo):
        return _Cycle(None, None)
    climb = _first_above(lo, s, before, CLIMB_HELD)
    reach = _first_above(lo, s, target - REACHED_TOLERANCE_F - 1e-9)
    if climb is not None and reach is not None:
        climb = min(climb, reach)
    return _Cycle(climb, reach)


def recovery_frame(
    history: pd.DataFrame, *, air: str = "air_f"
) -> pd.DataFrame:
    """Each heat-pump recovery (``calibration.heat_pump_cycles``) on a
    ``GRID``, ``[start, end)``, a row a minute. Its columns: ``cycle``
    (the run's ``n``), ``at``, ``minute`` (since the start), ``phase``
    (``PHASES``), the probes as of the minute and ``gap_f`` (upper less
    lower), ``mixed`` (``MIXED_BELOW_F``, ``MIXED_ABOVE_F``), ``water``
    (``calibration.water_in_use``), the ``air`` column's reading
    (the sensor's by default) and ``humidity_pct``, ``power_w``,
    ``target_f``, ``fan_rpm`` (the fan's recorded speed, NaN without
    one), the run's ``draw_free`` and ``start_clean`` (no water
    in use from ``calibration.DRAW_LEAD`` before it to the end of its
    hold, read as ``draw_free`` is), and ``minutes_off`` (since the run
    before it stopped; NaN for the history's first, or with the heater
    unrecorded since). ``water`` is any sample in force over the minute
    reading water in use."""
    cycles = heat_pump_cycles(history)
    if not cycles:
        return pd.DataFrame(columns=list(_FRAME_COLUMNS))
    when = hf.instants(history)
    seconds = np.array([t.timestamp() for t in when])
    lower_f = hf.floats(history, "lower_f")
    upper_f = hf.floats(history, "upper_f")
    columns = {
        "upper_f": upper_f,
        "lower_f": lower_f,
        "air_f": hf.floats(history, air),
        "humidity_pct": hf.floats(history, "humidity_pct"),
        "power_w": hf.floats(history, "power_w"),
        "target_f": hf.floats(history, "target_f"),
        "fan_rpm": hf.floats(history, "fan_rpm"),
    }
    index = pd.DatetimeIndex(history.index)
    tier1, water = water_in_use(history)
    # Water in use at any sample up to each one: a minute is wet with
    # one inside it.
    wet = np.concatenate(([0], np.cumsum(water)))
    parts: list[pd.DataFrame] = []
    for c in cycles:
        a, b = c.start.timestamp(), c.end.timestamp()
        step = GRID.total_seconds()
        # The grid's instants from the start's own, to the nanosecond.
        at = pd.date_range(
            pd.Timestamp(c.start),
            periods=math.ceil((b - a) / step),
            freq=GRID,
        )
        grid = a + step * np.arange(len(at))
        bounds = _phases(lower_f, seconds, c.start, c.end, c.target_f)
        climb = math.inf if bounds.climb is None else bounds.climb
        reach = math.inf if bounds.reach is None else bounds.reach
        phase = np.where(
            grid < climb, "hold", np.where(grid < reach, "climb", "run_on")
        )
        held = {k: _held(v, seconds, grid) for k, v in columns.items()}
        held["target_f"] = np.where(
            np.isfinite(held["target_f"]), held["target_f"], c.target_f
        )
        # The samples in force over each minute: the one at its start to
        # the last before the next.
        first = np.maximum(np.searchsorted(seconds, grid, side="right") - 1, 0)
        last = np.searchsorted(seconds, grid + step, side="left")
        minute_wet = wet[np.maximum(last, first + 1)] > wet[first]
        # The climb's first sample, as the history holds its instant.
        held_to = (
            c.end
            if math.isinf(climb)
            else min(c.end, when[int(np.searchsorted(seconds, climb))])
        )
        start_clean = not water_over(
            index, water, tier1, c.start - DRAW_LEAD, held_to
        )
        gap = held["upper_f"] - held["lower_f"]
        off = (
            math.nan
            if c.stopped_at is None
            else (c.start - c.stopped_at).total_seconds() / 60.0
        )
        parts.append(
            pd.DataFrame(
                {
                    "cycle": c.n,
                    "at": at,
                    "minute": (grid - a) / 60.0,
                    "phase": phase,
                    **held,
                    "gap_f": gap,
                    "mixed": (gap >= -MIXED_BELOW_F) & (gap <= MIXED_ABOVE_F),
                    "water": minute_wet,
                    "draw_free": c.draw_free,
                    "start_clean": start_clean,
                    # An array, so a NaN is a float column: a scalar NaN
                    # makes an object column that pandas 2 warns about
                    # concatenating.
                    "minutes_off": np.full(len(at), off),
                },
                columns=list(_FRAME_COLUMNS),
            )
        )
    return pd.concat(parts, ignore_index=True)


def _cycles(frame: pd.DataFrame) -> list[pd.DataFrame]:
    return [g for _, g in frame.groupby("cycle", sort=True)]


def start_holds(frame: pd.DataFrame) -> pd.DataFrame:
    """Each recovery's hold (``recovery_frame``): ``cycle``, ``start``,
    ``minutes_off``, ``hold_minutes`` (to the climb's first minute; NaN
    for a run that never climbed), ``lower_f`` at the start,
    ``draw_free`` and ``start_clean``: the hold is measured on the
    clean starts."""
    rows: list[dict[str, object]] = []
    for g in _cycles(frame):
        climbing = g["phase"].to_numpy() != "hold"
        minutes = g["minute"].to_numpy(dtype=float)
        rows.append(
            {
                "cycle": int(g["cycle"].iloc[0]),
                "start": g["at"].iloc[0],
                "minutes_off": float(g["minutes_off"].iloc[0]),
                "hold_minutes": (
                    float(minutes[np.argmax(climbing)])
                    if climbing.any()
                    else math.nan
                ),
                "lower_f": float(g["lower_f"].iloc[0]),
                "draw_free": bool(g["draw_free"].iloc[0]),
                "start_clean": bool(g["start_clean"].iloc[0]),
            }
        )
    return pd.DataFrame(
        rows,
        columns=[
            "cycle",
            "start",
            "minutes_off",
            "hold_minutes",
            "lower_f",
            "draw_free",
            "start_clean",
        ],
    )


@dataclass(frozen=True)
class RunOnFit:
    """Two rules for when a compressor stops past its target, each
    judged leaving each recovery out of its own median:

    - ``minutes``: a fixed run-on after the lower probe reaches the
      target, the median of ``n`` recoveries' run-ons;
    - ``overshoot_f``: the lower probe passing the target by the median
      overshoot at the stop.

    ``*_mae_min``: the mean absolute error each puts on the stop,
    minutes, over the same recoveries; None with under three.
    ``unstopped``: the recoveries the overshoot rule could not place a
    stop on (a run-on that did not climb), left out of both."""

    n: int
    minutes: float | None
    overshoot_f: float | None
    minutes_mae_min: float | None
    overshoot_mae_min: float | None
    unstopped: int = 0


def _crossing_minute(
    minutes: np.ndarray, lower: np.ndarray, level: float
) -> float | None:
    """The minute the lower probe first reads ``level`` or above over a
    run-on; past its last minute, extrapolated at the run-on's rate;
    None if it did not climb."""
    hit = np.flatnonzero(lower >= level - 1e-9)
    if len(hit):
        return float(minutes[hit[0]])
    rise = float(lower[-1] - lower[0])
    span = float(minutes[-1] - minutes[0])
    if rise <= 0.0 or span <= 0.0:
        return None
    return float(minutes[-1]) + (level - float(lower[-1])) * span / rise


def run_ons(frame: pd.DataFrame) -> tuple[pd.DataFrame, RunOnFit]:
    """Each recovery that reached its target with the target unchanged
    through it (``recovery_frame``): ``cycle``, ``start``, ``target_f``,
    ``reached_minute`` and ``end_minute`` (since the start),
    ``run_on_minutes``, ``overshoot_f`` (the lower probe at the stop
    less the target) and ``draw_free``; and the two stop rules judged
    on the draw-free ones (``RunOnFit``)."""
    rows: list[dict[str, object]] = []
    traces: list[tuple[np.ndarray, np.ndarray]] = []
    for g in _cycles(frame):
        target = g["target_f"].to_numpy(dtype=float)
        run_on = g["phase"].to_numpy() == "run_on"
        if not run_on.any() or float(np.ptp(target)) > 0.01:
            continue
        minutes = g["minute"].to_numpy(dtype=float)
        lower = g["lower_f"].to_numpy(dtype=float)
        reached = float(minutes[np.argmax(run_on)])
        end = float(minutes[-1]) + GRID_MINUTES
        rows.append(
            {
                "cycle": int(g["cycle"].iloc[0]),
                "start": g["at"].iloc[0],
                "target_f": float(target[0]),
                "reached_minute": reached,
                "end_minute": end,
                "run_on_minutes": end - reached,
                "overshoot_f": float(lower[-1] - target[0]),
                "draw_free": bool(g["draw_free"].iloc[0]),
            }
        )
        traces.append((minutes[run_on], lower[run_on]))
    found = pd.DataFrame(
        rows,
        columns=[
            "cycle",
            "start",
            "target_f",
            "reached_minute",
            "end_minute",
            "run_on_minutes",
            "overshoot_f",
            "draw_free",
        ],
    )
    free = found["draw_free"].to_numpy(dtype=bool)
    keep = np.flatnonzero(free)
    runs = found["run_on_minutes"].to_numpy(dtype=float)[keep]
    over = found["overshoot_f"].to_numpy(dtype=float)[keep]
    if not len(keep):
        return found, RunOnFit(0, None, None, None, None)
    fit_minutes, fit_over = float(np.median(runs)), float(np.median(over))
    if len(keep) < 3:
        return found, RunOnFit(len(keep), fit_minutes, fit_over, None, None)
    ends = found["end_minute"].to_numpy(dtype=float)[keep]
    reached = found["reached_minute"].to_numpy(dtype=float)[keep]
    targets = found["target_f"].to_numpy(dtype=float)[keep]
    by_minutes: list[float] = []
    by_over: list[float] = []
    unstopped = 0
    for j, i in enumerate(keep):
        rest = np.delete(np.arange(len(keep)), j)
        level = targets[j] + float(np.median(over[rest]))
        stop = _crossing_minute(*traces[int(i)], level)
        if stop is None:
            # Both rules on the same recoveries, or neither.
            unstopped += 1
            continue
        by_over.append(abs(stop + GRID_MINUTES - ends[j]))
        by_minutes.append(
            abs(reached[j] + float(np.median(runs[rest])) - ends[j])
        )
    return found, RunOnFit(
        len(keep),
        fit_minutes,
        fit_over,
        float(np.mean(by_minutes)) if by_minutes else None,
        float(np.mean(by_over)) if by_over else None,
        unstopped,
    )


def _mean(values: np.ndarray) -> float:
    """The finite values' mean; NaN with none."""
    ok = np.isfinite(values)
    return float(np.mean(values[ok])) if ok.any() else math.nan


def _recorded_high(frame: pd.DataFrame) -> np.ndarray:
    """Each of ``recovery_frame``'s minutes' recorded fan speed: 1 at
    the high speed (``fan_rpm`` over ``FAN_HIGH_RPM``), 0 under it, NaN
    with none recorded."""
    if "fan_rpm" not in frame.columns:
        return np.full(len(frame), np.nan)
    rpm = frame["fan_rpm"].to_numpy(dtype=float)
    return np.where(
        np.isfinite(rpm), (rpm > FAN_HIGH_RPM).astype(float), np.nan
    )


_HEAT_COLUMNS = (
    "cycle",
    "start",
    "minutes",
    "water_f",
    "lower_f",
    "air_f",
    "humidity_pct",
    "rise_f_h",
    "loss_btu_h",
    "heat_btu_h",
    "power_w",
    "cop",
)


def climb_heat(
    frame: pd.DataFrame,
    params: HeaterParams,
    *,
    min_minutes: int = MIN_STRETCH_MINUTES,
) -> pd.DataFrame:
    """The heat a recovery puts into the tank, from its draw-free climbs
    with the tank mixed (``recovery_frame``): the probes' mean is then
    the tank's, and the heat is its mass, at the mean's water
    (``physics.water``), times the mean's rise (a
    least-squares slope over at least ``min_minutes``) plus what the
    tank ``params`` lay out loses at that temperature, mixed: its sides',
    top's and bottom's UA (``physics.stratified.layout``) against the
    air. A row a stretch:
    ``cycle``, ``start``, ``minutes``, ``water_f`` (the mean's mean),
    ``lower_f``, ``air_f``,
    ``humidity_pct``, ``rise_f_h``,
    ``loss_btu_h``, ``heat_btu_h``, the metered ``power_w`` (NaN
    without a reading) and ``cop`` (the heat over the power)."""
    lay = st.layout(params)
    ua = lay.ua_btu_hr_f + lay.ua_top_btu_hr_f + lay.ua_bottom_btu_hr_f
    rows: list[dict[str, object]] = []
    for g in _cycles(frame):
        if not bool(g["draw_free"].iloc[0]):
            continue
        ok = (
            (g["phase"].to_numpy() == "climb")
            & g["mixed"].to_numpy(dtype=bool)
            & ~g["water"].to_numpy(dtype=bool)
            & np.isfinite(g["air_f"].to_numpy(dtype=float))
        )
        for i, j in true_runs(ok):
            if j - i < min_minutes:
                continue
            s = g.iloc[i:j]
            minutes = s["minute"].to_numpy(dtype=float)
            mean = (
                s["upper_f"].to_numpy(dtype=float)
                + s["lower_f"].to_numpy(dtype=float)
            ) / 2.0
            rise = float(np.polyfit(minutes, mean, 1)[0]) * 60.0
            water = float(np.mean(mean))
            air = float(np.mean(s["air_f"].to_numpy(dtype=float)))
            lost = ua * (water - air)
            heat = lay.volume_gal * btu_per_gal_f(water) * rise + lost
            power = _mean(s["power_w"].to_numpy(dtype=float))
            rows.append(
                {
                    "cycle": int(s["cycle"].iloc[0]),
                    "start": s["at"].iloc[0],
                    "minutes": j - i,
                    "water_f": water,
                    "lower_f": _mean(s["lower_f"].to_numpy(dtype=float)),
                    "air_f": air,
                    "humidity_pct": _mean(
                        s["humidity_pct"].to_numpy(dtype=float)
                    ),
                    "rise_f_h": rise,
                    "loss_btu_h": lost,
                    "heat_btu_h": heat,
                    "power_w": power,
                    "cop": heat / (power * BTU_PER_WH)
                    if power > 0.0
                    else math.nan,
                }
            )
    return pd.DataFrame(rows, columns=list(_HEAT_COLUMNS))


_POWER_COLUMNS = (
    "cycle",
    "start",
    "phase",
    "lower_f",
    "upper_f",
    "gap_f",
    "mixed",
    "air_f",
    "run_air_min_f",
    "fan_recorded_high",
    "water_f",
    "power_w",
    "draw_free",
)


def power_blocks(
    frame: pd.DataFrame, *, block_minutes: int = POWER_BLOCK_MINUTES
) -> pd.DataFrame:
    """The power a recovery draws, metered, over blocks of
    ``block_minutes`` within one phase (``recovery_frame``), the tank
    stratified or mixed: ``cycle``, ``start``, ``phase``, the probes'
    and the gap's means, ``mixed`` (every minute of it), ``air_f``,
    ``water_f`` (the water the power is read at: the lower probe's
    mean, until a replay places the condenser's,
    ``in_condenser_water``), ``power_w``, the run's ``draw_free``, and
    ``run_air_min_f``, the least air of every minute of its run to the
    block's end, whatever phase or metering (``fan_high``), and
    ``fan_recorded_high`` (1 or 0 as the fan's recorded speed was the
    high one or not, ``_recorded_high``, NaN without one). A block with
    a minute unmetered, or that the fan's recorded speed changed in, is
    left out."""
    rows: list[dict[str, object]] = []
    for g in _cycles(frame):
        phase = g["phase"].to_numpy()
        coldest = np.fmin.accumulate(g["air_f"].to_numpy(dtype=float))
        speed = np.nan_to_num(_recorded_high(g), nan=-1.0)
        for name in PHASES:
            for i, j in true_runs(phase == name):
                for a in range(i, j - block_minutes + 1, block_minutes):
                    s = g.iloc[a : a + block_minutes]
                    watts = s["power_w"].to_numpy(dtype=float)
                    if not np.isfinite(watts).all():
                        continue
                    fan = speed[a : a + block_minutes]
                    if (fan != fan[0]).any():
                        continue
                    rows.append(
                        {
                            "cycle": int(s["cycle"].iloc[0]),
                            "start": s["at"].iloc[0],
                            "phase": name,
                            "lower_f": float(s["lower_f"].mean()),
                            "upper_f": float(s["upper_f"].mean()),
                            "gap_f": float(s["gap_f"].mean()),
                            "mixed": bool(s["mixed"].all()),
                            "air_f": float(s["air_f"].mean()),
                            "run_air_min_f": float(
                                coldest[a + block_minutes - 1]
                            ),
                            "fan_recorded_high": float(fan[0])
                            if fan[0] >= 0.0
                            else math.nan,
                            "water_f": float(s["lower_f"].mean()),
                            "power_w": float(watts.mean()),
                            "draw_free": bool(s["draw_free"].iloc[0]),
                        }
                    )
    return pd.DataFrame(rows, columns=list(_POWER_COLUMNS))


# ── the heat pump's parameters, fitted on these measures ────────────

#: The air a heater's fan runs high under, °F, where its parameters
#: name none (``CompressorParams.fan_high_below_air_f``) and its record
#: has no fan speed to fit one on (``fan_air``): one NWP500-65's fan
#: went to its high speed in air under about it, drawing about 40 W
#: more.
FAN_HIGH_BELOW_AIR_F = 59.0
#: The air a heat pump heats more than its plane under, °F, where its
#: parameters name none (``CompressorParams.cold_air_heat_below_f``):
#: one NWP500-65 heated about 250 BTU/h over its warmer air's plane in
#: air under it, at either speed of its fan.
COLD_AIR_HEAT_BELOW_F = 59.0

#: Fewer than these and a part is not fitted: stretches for the heat,
#: climb blocks for the power, and draw-free run-ons for the overshoot.
MIN_HEAT_STRETCHES = 10
MIN_POWER_BLOCKS = 30
MIN_RUN_ONS = 5
#: Fewer climbs in the cold air than these and its step over a fitted
#: base's plane is not placed (``fit_cold_air_step``): the step is one
#: mean, not a plane's three terms. On one NWP500-65, whose climbs
#: there scatter about 410 BTU/h around their mean, a step from 5 of
#: them fell between 107 and 433 BTU/h nine times in ten, about the
#: 281 of all 15.
MIN_COLD_STEP_STRETCHES = 5
#: What a fitted map may claim anywhere the heat pump runs (the
#: controller's ``hp_air_range_f`` and ``hp_water_range_f``), checked on
#: a ``CHECK_POINTS`` × ``CHECK_POINTS`` grid: a COP no more than
#: ``CARNOT_SHARE`` of the ideal heat pump's between the evaporator's
#: coil and the water (``heat_pump.refrigerant_carnot_cop``), heat taken
#: from the air (not given to it), and at least ``MIN_POWER_W``.
CARNOT_SHARE = 0.6
MIN_POWER_W = 50.0
CHECK_POINTS = 8


@dataclass(frozen=True)
class Evidence:
    """What the heat pump's parameters are fitted on, each in time
    order: ``climb_heat``'s stretches, ``power_blocks``' climb blocks
    with their air, water and power read, and the draw-free run-ons
    (``run_ons``)."""

    heat: pd.DataFrame
    power: pd.DataFrame
    runs: pd.DataFrame


def evidence(
    history: pd.DataFrame,
    params: HeaterParams,
    *,
    air: str = "air_f",
) -> Evidence:
    """``Evidence`` from ``history`` (``recovery_frame``, read with
    ``air``), the heat priced against the loss of the tank ``params``
    lay out (``climb_heat``)."""
    frame = recovery_frame(history, air=air)
    heat = climb_heat(frame, params).dropna(
        subset=["air_f", "water_f", "heat_btu_h"]
    )
    blocks = power_blocks(frame)
    power = blocks.loc[blocks["phase"] == "climb"].dropna(
        subset=["air_f", "water_f", "power_w"]
    )
    runs, _ = run_ons(frame)
    runs = runs.loc[runs["draw_free"].astype(bool)]
    return Evidence(
        *(
            cast(pd.DataFrame, d.sort_values("start").reset_index(drop=True))
            for d in (heat, power, runs)
        )
    )


def in_condenser_water(
    found: Evidence, params: HeaterParams, record: tf.TankRecord
) -> Evidence:
    """``found`` with its power blocks read at the water the walk reads
    the power map at, the condenser's (``tank_fit.condenser_water``,
    on the record's replay with the tank ``params`` lay out), not the
    lower probe's: the condenser wraps the water below the probe, which
    a recovery leaves colder. A block the replay has no point in is
    left out."""
    blocks = found.power
    if blocks.empty:
        return found
    span = timedelta(minutes=POWER_BLOCK_MINUTES)
    starts = [
        cast(datetime, pd.Timestamp(t).to_pydatetime()) for t in blocks["start"]
    ]
    water = tf.condenser_water(params, record, [(t, t + span) for t in starts])
    power = blocks.assign(water_f=water).dropna(subset=["water_f"])
    return replace(found, power=power.reset_index(drop=True))


@dataclass(frozen=True)
class Plane:
    """A map's plane: its value at ``params.MAP_REF_AIR_F`` air and
    ``params.MAP_REF_WATER_F`` water, its slopes per °F of each, and the
    air and the water it was fitted over, to the whole degree (None:
    the parameters' own)."""

    level: float
    per_air: float
    per_water: float
    air_f: tuple[float, float] | None = None
    water_f: tuple[float, float] | None = None
    #: The step over the plane: for the power's, what the fan's high
    #: speed adds, W (``CompressorParams.fan_high_w``); for the heat's,
    #: what cold air adds, BTU/h (``cold_air_heat_btu_h``). None when
    #: not fitted (no air given for it, or none of the evidence under
    #: it): ``with_planes`` keeps the parameters' own.
    fan_high: float | None = None
    #: The air the step was fitted under, °F
    #: (``CompressorParams.fan_high_below_air_f``,
    #: ``cold_air_heat_below_f``); None for a plane through all the
    #: evidence alike.
    fan_below_f: float | None = None
    #: Whether the power's air was fitted on the fan's recorded speeds
    #: (``fan_air``): ``with_planes`` then sets it over the parameters'
    #: own.
    fan_recorded: bool = False


#: The sign each map's slope takes, per °F of the air and of the water,
#: 0 for either: warmer air boils the refrigerant warmer and denser, so
#: the compressor moves more of it and the heat rises; warmer water
#: condenses it hotter, so the heat falls and the compressor's work
#: rises. The power in the air is left free: a compressor's work rises
#: or falls with the denser gas by how far it lifts it. A fit whose
#: slope takes the other sign is refitted with it pinned at 0, or the
#: other with it, whichever errs less (``_fit_plane``).
HEAT_SLOPE_SIGNS = (1, -1)
POWER_SLOPE_SIGNS = (0, 1)


def _span(values: np.ndarray) -> tuple[float, float]:
    return (
        float(math.floor(float(np.min(values)))),
        float(math.ceil(float(np.max(values)))),
    )


def _fit_plane(
    air: np.ndarray,
    water: np.ndarray,
    y: np.ndarray,
    weight: np.ndarray,
    signs: tuple[int, int],
) -> Plane | None:
    """The weighted least-squares plane through ``y``, each slope of the
    sign ``signs`` gives it (``HEAT_SLOPE_SIGNS``, ``POWER_SLOPE_SIGNS``):
    of the planes with each signed slope free or pinned at 0, the one of
    least error whose slopes all take their sign, the fit so
    constrained; None when the air and the water do not place one."""
    x = np.column_stack(
        [np.ones(len(y)), air - MAP_REF_AIR_F, water - MAP_REF_WATER_F]
    )
    w = np.sqrt(weight)[:, None]
    if np.linalg.matrix_rank(x * w) < 3:
        return None
    best: tuple[float, np.ndarray] | None = None
    # The constrained optimum pins some set of the signed slopes, so it
    # is the best of the planes the sets give that keep every sign.
    for pinned in ((), (1,), (2,), (1, 2)):
        if any(not signs[k - 1] for k in pinned):
            continue
        free = [k for k in (0, 1, 2) if k not in pinned]
        got, *_ = np.linalg.lstsq(x[:, free] * w, y * w[:, 0], rcond=None)
        coef = np.zeros(3)
        coef[free] = got
        if any(signs[k - 1] * coef[k] < 0.0 for k in (1, 2)):
            continue
        error = float(np.sum(((x @ coef - y) * w[:, 0]) ** 2))
        if best is None or error < best[0]:
            best = (error, coef)
    # Both pinned keeps every sign, so one always stands.
    assert best is not None
    coef = best[1]
    return Plane(
        float(coef[0]),
        float(coef[1]),
        float(coef[2]),
        _span(air),
        _span(water),
    )


def _columns(rows: pd.DataFrame, *names: str) -> list[np.ndarray]:
    return [rows[n].to_numpy(dtype=float) for n in names]


def _fit_stepped(
    air: np.ndarray,
    water: np.ndarray,
    y: np.ndarray,
    weight: np.ndarray,
    signs: tuple[int, int],
    below_f: float | None,
    stepped: np.ndarray,
    needed: int,
) -> Plane | None:
    """``_fit_plane``, and with the air a step is taken under
    (``below_f``) the plane fitted on the evidence not ``stepped``,
    None unless it numbers ``needed`` and places one (a plane through
    the rest too would take in the step it is to leave), and the step
    on what the plane leaves of the rest, their weighted mean and at
    least 0, None with none there; the span is all the evidence's."""
    if below_f is None:
        return _fit_plane(air, water, y, weight, signs)
    over = ~stepped
    if int(over.sum()) < needed:
        return None
    plane = _fit_plane(air[over], water[over], y[over], weight[over], signs)
    if plane is None:
        return None
    left = y[stepped] - (
        plane.level
        + plane.per_air * (air[stepped] - MAP_REF_AIR_F)
        + plane.per_water * (water[stepped] - MAP_REF_WATER_F)
    )
    step = (
        max(0.0, float(np.average(left, weights=weight[stepped])))
        if len(left)
        else None
    )
    return replace(
        plane,
        air_f=_span(air),
        water_f=_span(water),
        fan_high=step,
        fan_below_f=below_f,
    )


def fit_heat_map(
    rows: pd.DataFrame, below_f: float | None = None
) -> Plane | None:
    """The heat's plane through ``Evidence.heat``'s stretches, each
    weighted by its minutes, in the air and the tank's mean (the tank
    is mixed); None with fewer than ``MIN_HEAT_STRETCHES``. With the
    air the heat pump heats more under
    (``CompressorParams.cold_air_heat_below_f``) the plane is fitted on
    the stretches in air at or over it, None unless they number
    ``MIN_HEAT_STRETCHES`` and place one, and the cold air's step on
    what the plane leaves of the rest, their mean by their minutes and
    at least 0, None with no stretch there; the span is every
    stretch's. A stretch is in cold air by its minutes' mean."""
    if len(rows) < MIN_HEAT_STRETCHES:
        return None
    air, water, heat, minutes = _columns(
        rows, "air_f", "water_f", "heat_btu_h", "minutes"
    )
    return _fit_stepped(
        air,
        water,
        heat,
        minutes,
        HEAT_SLOPE_SIGNS,
        below_f,
        air < (math.inf if below_f is None else below_f),
        MIN_HEAT_STRETCHES,
    )


def fit_cold_air_step(
    rows: pd.DataFrame, base: CompressorParams, below_f: float
) -> Plane | None:
    """The cold air's step over ``base``'s heat plane, for evidence
    that cannot place a plane of its own in warmer air (``fit_heat_map``
    None): ``base``'s plane, and the step on what it leaves of
    ``Evidence.heat``'s stretches in air under ``below_f``, their mean
    by their minutes and at least 0; the span ``base``'s and theirs.
    None with fewer than ``MIN_COLD_STEP_STRETCHES`` there. A winter's
    few weeks hold the cold air's climbs and few others."""
    if len(rows) < MIN_COLD_STEP_STRETCHES:
        return None
    cold = rows.loc[rows["air_f"].to_numpy(dtype=float) < below_f]
    if len(cold) < MIN_COLD_STEP_STRETCHES:
        return None
    air, water, heat, minutes = _columns(
        cold, "air_f", "water_f", "heat_btu_h", "minutes"
    )
    plane = Plane(
        level=base.heat_btu_h,
        per_air=base.heat_btu_h_per_air_f,
        per_water=base.heat_btu_h_per_water_f,
    )
    # The plane as ``with_planes`` applies it: no cross term, no step.
    flat = with_planes(replace(base, cold_air_heat_below_f=None), plane, None)
    left = heat - np.array(
        [hp.heat_btu_h(flat, a, w) for a, w in zip(air, water, strict=True)]
    )
    a_lo, a_hi = _span(air)
    w_lo, w_hi = _span(water)
    return replace(
        plane,
        air_f=(
            min(a_lo, base.heat_domain_air_f[0]),
            max(a_hi, base.heat_domain_air_f[1]),
        ),
        water_f=(
            min(w_lo, base.heat_domain_water_f[0]),
            max(w_hi, base.heat_domain_water_f[1]),
        ),
        fan_high=max(0.0, float(np.average(left, weights=minutes))),
        fan_below_f=below_f,
    )


def fit_power_map(
    rows: pd.DataFrame,
    fan_below_f: float | None = None,
    *,
    recorded: bool = False,
) -> Plane | None:
    """The power's plane through ``Evidence.power``'s blocks, in the
    air and the water they were read at (``power_blocks``' ``water_f``);
    None with fewer than ``MIN_POWER_BLOCKS``. With the air the fan runs
    high under (``CompressorParams.fan_high_below_air_f``) the plane is
    fitted on the blocks at the low speed (``fan_high``: held to a
    run's end), None unless they number ``MIN_POWER_BLOCKS`` and place
    one (a plane through the high speed's too would take in the step it
    is to leave), and the fan's step on what the plane leaves of the
    rest, their mean and at least 0, None with no block there; the span
    is every block's. ``recorded``: a block whose fan's speed was
    recorded (``fan_recorded_high``) is at that speed, whatever its
    air."""
    if len(rows) < MIN_POWER_BLOCKS:
        return None
    air, water, power = _columns(rows, "air_f", "water_f", "power_w")
    stepped = fan_high(rows, fan_below_f)
    if recorded:
        speed = _recorded(rows)
        stepped = np.where(np.isfinite(speed), speed > 0.5, stepped)
    return _fit_stepped(
        air,
        water,
        power,
        np.ones(len(rows)),
        POWER_SLOPE_SIGNS,
        fan_below_f,
        stepped,
        MIN_POWER_BLOCKS,
    )


def heat_map_error(rows: pd.DataFrame, c: CompressorParams) -> float | None:
    """``c``'s heat against ``Evidence.heat``'s stretches: the RMS
    error weighted by their minutes, BTU/h; None with none."""
    if rows.empty:
        return None
    air, water, heat, minutes = _columns(
        rows, "air_f", "water_f", "heat_btu_h", "minutes"
    )
    got = np.array(
        [hp.heat_btu_h(c, a, w) for a, w in zip(air, water, strict=True)]
    )
    return float(np.sqrt(np.average((got - heat) ** 2, weights=minutes)))


def fan_high(rows: pd.DataFrame, below_f: float | None) -> np.ndarray:
    """Whether each of ``Evidence.power``'s blocks ran its fan at the
    high speed, as a walk holds it (``heat_pump.fan_high_from``): its
    run's air under ``below_f`` at any minute to the block's end
    (``run_air_min_f``, which counts the minutes of the run no block
    keeps); where that is not given, its air or an earlier block's of
    its run (``cycle``, by ``start``) under it; each block's own air
    alone without those; a recorded speed is not read
    (``fit_power_map``'s ``recorded``). All False with no
    ``below_f``."""
    if below_f is None:
        return np.zeros(len(rows), dtype=bool)
    out = rows["air_f"].to_numpy(dtype=float) < below_f
    if "cycle" in rows.columns and "start" in rows.columns:
        held = (
            pd.DataFrame(
                {"cycle": rows["cycle"].to_numpy(), "start": rows["start"]},
            )
            .assign(under=out, at=np.arange(len(rows)))
            .sort_values(["cycle", "start"], kind="stable")
        )
        held["held"] = held.groupby("cycle")["under"].cummax()
        out = np.zeros(len(rows), dtype=bool)
        out[held["at"].to_numpy()] = held["held"].to_numpy(dtype=bool)
    if "run_air_min_f" in rows.columns:
        coldest = rows["run_air_min_f"].to_numpy(dtype=float)
        out = np.where(np.isfinite(coldest), coldest < below_f, out)
    return out


def _recorded(rows: pd.DataFrame) -> np.ndarray:
    """Each row's ``fan_recorded_high``, NaN throughout without it."""
    if "fan_recorded_high" not in rows.columns:
        return np.full(len(rows), np.nan)
    return rows["fan_recorded_high"].to_numpy(dtype=float)


def fan_air(rows: pd.DataFrame) -> float | None:
    """The air a heater's fan runs high under
    (``CompressorParams.fan_high_below_air_f``), °F, from
    ``Evidence.power``'s blocks whose fan's speed was recorded
    (``fan_recorded_high``): the air that,
    read as a walk reads it (a run's least air so far under it,
    ``run_air_min_f``), tells the most of them by their recorded
    speed, the lowest of several that do. None unless some ran at each
    speed, and unless that air tells more of them than no air does
    (none at the high speed)."""
    if "run_air_min_f" not in rows.columns:
        return None
    high, air = _recorded(rows), rows["run_air_min_f"].to_numpy(dtype=float)
    ok = np.isfinite(high) & np.isfinite(air)
    high, air = high[ok] > 0.5, air[ok]
    if not high.any() or high.all():
        return None
    at = np.unique(air)
    between = (at[:-1] + at[1:]) / 2.0
    wrong = [int(((air < t) != high).sum()) for t in between]
    if not wrong or min(wrong) >= int(high.sum()):
        return None
    return float(between[int(np.argmin(wrong))])


def power_map_error(rows: pd.DataFrame, c: CompressorParams) -> float | None:
    """``c``'s power against ``Evidence.power``'s blocks, each fan's
    speed as a walk holds it (``fan_high``): the RMS error, W; None
    with none."""
    if rows.empty:
        return None
    air, water, power = _columns(rows, "air_f", "water_f", "power_w")
    high = fan_high(rows, c.fan_high_below_air_f)
    got = np.array(
        [
            hp.power_w(c, a, w, fan_high=bool(h))
            for a, w, h in zip(air, water, high, strict=True)
        ]
    )
    return float(np.sqrt(np.mean((got - power) ** 2)))


def fit_overshoot(rows: pd.DataFrame) -> float | None:
    """The median overshoot at the stop of ``Evidence.runs``' run-ons,
    °F (``run_ons``), at least 0: a heater does not stop short of its
    target on its own; None with fewer than ``MIN_RUN_ONS``."""
    if len(rows) < MIN_RUN_ONS:
        return None
    return max(0.0, float(np.median(rows["overshoot_f"].to_numpy(dtype=float))))


def overshoot_error(rows: pd.DataFrame, overshoot_f: float) -> float | None:
    """``overshoot_f`` against ``Evidence.runs``' run-ons: the mean
    absolute error, °F; None with none."""
    if rows.empty:
        return None
    return float(
        np.mean(np.abs(rows["overshoot_f"].to_numpy(dtype=float) - overshoot_f))
    )


def violations(
    c: CompressorParams,
    air_f: tuple[float, float] = ControllerParams().hp_air_range_f,
    water_f: tuple[float, float] = ControllerParams().hp_water_range_f,
) -> tuple[str, ...]:
    """What ``c``'s map claims somewhere the heat pump runs, the air
    ``air_f`` and the water ``water_f`` (the controller's envelope),
    that no heat pump does (``CARNOT_SHARE``, ``MIN_POWER_W``):
    ``cop_over_carnot``, ``evaporator_heat_negative``,
    ``power_too_low``; empty when none. Each fan speed is a plane in
    the power, and the grid holds the corners of where each runs, where
    the heat less the power has its extremes: the low speed at the air
    the fan runs high under (``fan_high_below_air_f``) and over, the
    high at any air (a run holds it to its end, ``heat_pump.
    fan_high_from``) when that air is over the envelope's coldest,
    where a run can go to it; and the air at the cold air's step in the
    heat (``cold_air_heat_below_f``) and just under it."""
    found: set[str] = set()
    grid = np.linspace(*air_f, CHECK_POINTS)
    cold = c.cold_air_heat_below_f
    if cold is not None and air_f[0] < cold <= air_f[1]:
        grid = np.unique([*grid, cold, np.nextafter(cold, -math.inf)])
    fan = c.fan_high_below_air_f
    speeds: list[tuple[bool, np.ndarray]] = [(False, grid)]
    if fan is not None:
        low = grid[grid >= fan]
        if air_f[0] < fan <= air_f[1]:
            low = np.unique(np.append(low, fan))
        speeds = [(False, low)]
        if fan > air_f[0]:
            speeds.append((True, grid))
    waters = np.linspace(*water_f, CHECK_POINTS)
    for high, airs in speeds:
        for air in airs:
            for water in waters:
                a, w = float(air), float(water)
                power = hp.power_w(c, a, w, fan_high=high)
                if power < MIN_POWER_W:
                    found.add("power_too_low")
                    continue
                heat = hp.heat_btu_h(c, a, w)
                carnot = CARNOT_SHARE * hp.refrigerant_carnot_cop(a, w)
                if heat / (power * BTU_PER_WH) > carnot:
                    found.add("cop_over_carnot")
                if heat - power * BTU_PER_WH < 0.0:
                    found.add("evaporator_heat_negative")
    return tuple(sorted(found))


def with_planes(
    c: CompressorParams, heat: Plane | None, power: Plane | None
) -> CompressorParams:
    """``c`` with the planes given, the cross terms 0 where one is, the
    span each was fitted on where it says, and each one's step with the
    air it was fitted under (``Plane.fan_below_f``): the heat's, the
    cold air's; the power's, the fan's, which replaces ``c``'s where it
    was fitted on the fan's recorded speeds (``Plane.fan_recorded``).
    ValueError where the power's step was fitted under another air than
    ``c``'s fan's."""
    if heat is not None:
        c = replace(
            c,
            heat_btu_h=heat.level,
            heat_btu_h_per_air_f=heat.per_air,
            heat_btu_h_per_water_f=heat.per_water,
            heat_btu_h_per_air_water_f=0.0,
            heat_domain_air_f=heat.air_f or c.heat_domain_air_f,
            heat_domain_water_f=heat.water_f or c.heat_domain_water_f,
        )
        if heat.fan_high is not None:
            c = replace(
                c,
                cold_air_heat_btu_h=heat.fan_high,
                cold_air_heat_below_f=(
                    c.cold_air_heat_below_f
                    if heat.fan_below_f is None
                    else heat.fan_below_f
                ),
            )
    if power is not None:
        c = replace(
            c,
            power_w=power.level,
            power_w_per_air_f=power.per_air,
            power_w_per_water_f=power.per_water,
            power_w_per_air_water_f=0.0,
            power_domain_air_f=power.air_f or c.power_domain_air_f,
            power_domain_water_f=power.water_f or c.power_domain_water_f,
        )
        if power.fan_high is not None:
            if c.fan_high_below_air_f is None or power.fan_recorded:
                c = replace(c, fan_high_below_air_f=power.fan_below_f)
            elif power.fan_below_f not in (None, c.fan_high_below_air_f):
                raise ValueError(
                    f"a fan's step fitted under {power.fan_below_f:g} °F "
                    f"cannot go with the fan's air {c.fan_high_below_air_f:g}"
                )
            c = replace(c, fan_high_w=power.fan_high)
    return c


@dataclass(frozen=True)
class HeatPumpFit:
    """The heat pump's parameters fitted on ``Evidence``, each None
    where it had too little to go on: the heat's and the power's planes
    and the overshoot at the stop; how many of each they were fitted
    on; and the in-sample errors (``heat_map_error``,
    ``power_map_error``). ``heat_violations`` and ``power_violations``:
    what each plane, with the other it is applied with, claims that no
    heat pump does (``violations``), in which case it is not applied;
    ``violations`` is either's."""

    heat: Plane | None
    power: Plane | None
    overshoot_f: float | None
    n_heat: int
    n_power: int
    n_runs: int
    heat_error: float | None
    power_error: float | None
    heat_violations: tuple[str, ...] = ()
    power_violations: tuple[str, ...] = ()

    @property
    def violations(self) -> tuple[str, ...]:
        return tuple(sorted({*self.heat_violations, *self.power_violations}))


def _stepped(plane: Plane | None) -> Plane | None:
    """``plane`` if it was fitted with a fan's step, else None."""
    return plane if plane is not None and plane.fan_high is not None else None


def fit_heat_pump(
    found: Evidence,
    base: CompressorParams,
    air_f: tuple[float, float] = ControllerParams().hp_air_range_f,
    water_f: tuple[float, float] = ControllerParams().hp_water_range_f,
    *,
    base_fitted: bool = False,
) -> HeatPumpFit:
    """Every part of the heat pump fitted on ``found``, over ``base``,
    its claims checked where it runs, the air ``air_f`` and the water
    ``water_f`` (``violations``). Where ``found`` has the fan's
    recorded speed at both, the air it runs high under is fitted on it
    (``fan_air``) and the power's plane with that air and those speeds;
    where the speeds recorded place no such air (all one speed, as from
    a fan's entity held at one value), they are not read. With
    ``base_fitted`` (its heat fitted on this heater, not
    ``HeaterParams.unfitted``) and too few climbs in warmer air to
    place a plane, the base's plane is kept and the cold air's step
    placed over it (``fit_cold_air_step``), or with too few there too,
    no heat is fitted: the base's stays."""
    # The heat's step is the cold air's, under the base's air for it or
    # the heater's own; with no stretch under it, a plane through all.
    # With too few climbs in warmer air to place a plane, a fitted
    # base's plane stays and the cold air's climbs place the step over
    # it.
    cold = base.cold_air_heat_below_f
    below = COLD_AIR_HEAT_BELOW_F if cold is None else cold
    heat = fit_heat_map(found.heat, below)
    if heat is None and base_fitted:
        heat = fit_cold_air_step(found.heat, base, below)
    elif cold is None and _stepped(heat) is None:
        heat = fit_heat_map(found.heat)
    fan = base.fan_high_below_air_f
    recorded = fan_air(found.power)
    if recorded is not None:
        # The record says which speed each block ran at, and so the air
        # the fan changes at, whatever the base names.
        power = fit_power_map(found.power, recorded, recorded=True)
        if power is not None:
            power = replace(power, fan_recorded=True)
    elif fan is None:
        # A base naming no air for the fan takes the heater's own
        # where the evidence reaches under it; else the plane runs
        # through all of it.
        power = _stepped(fit_power_map(found.power, FAN_HIGH_BELOW_AIR_F))
        if power is None:
            power = fit_power_map(found.power)
    else:
        power = fit_power_map(found.power, fan)
    planes = with_planes(base, heat, power)
    found_claims = violations(planes, air_f, water_f)
    return HeatPumpFit(
        heat=heat,
        power=power,
        overshoot_f=fit_overshoot(found.runs),
        n_heat=len(found.heat),
        n_power=len(found.power),
        n_runs=len(found.runs),
        heat_error=None if heat is None else heat_map_error(found.heat, planes),
        power_error=(
            None if power is None else power_map_error(found.power, planes)
        ),
        heat_violations=found_claims if heat is not None else (),
        power_violations=found_claims if power is not None else (),
    )


def with_heat_pump(params: HeaterParams, fit: HeatPumpFit) -> HeaterParams:
    """``params`` with ``fit``'s values where it has them; the planes
    only when they claim nothing no heat pump does."""
    c = params.compressor
    if not fit.violations:
        c = with_planes(c, fit.heat, fit.power)
    controller = params.controller
    if fit.overshoot_f is not None:
        controller = replace(controller, hp_stop_overshoot_f=fit.overshoot_f)
    return replace(params, compressor=c, controller=controller)
