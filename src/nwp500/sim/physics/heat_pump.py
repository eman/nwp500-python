"""The heat pump as a performance map: the heat it puts into the tank and
the electricity it draws, each a plane in the air at the heater and the
lower tank's water about ``params.MAP_REF_AIR_F`` and
``params.MAP_REF_WATER_F``, each with the evaporator fan's high speed
added in cold air (``CompressorParams.fan_high_w``,
``fan_high_heat_btu_h``). Each is
read along its plane wherever the heat pump runs (the walk holds its
reads to the controller's envelope, ``stratified.Layout.map_air_f`` and
``map_water_f``), past the span it was fitted on (``CompressorParams``'
domains) as within it: held at the span's edge, a plane would give the
heat a 41 °F air does at 61 °F, and the heat and the power, fitted over
different water, a COP neither measured. A fit's slopes take the sign
the cycle gives them (``heat_pump_fit.HEAT_SLOPE_SIGNS``,
``POWER_SLOPE_SIGNS``), so the plane carried past its evidence moves the
way the heat pump does.

Energy is conserved by construction: what the condenser gives the tank
is what the evaporator takes from the air plus the electricity
(``evaporator_btu_h``). ``refrigerant_carnot_cop`` bounds what a fit may
claim over the envelope the heat pump runs in; it is not part of the
model.
"""

from bisect import bisect_right
from collections.abc import Callable
from datetime import datetime

from nwp500.sim.params import MAP_REF_AIR_F, MAP_REF_WATER_F, CompressorParams
from nwp500.sim.units import BTU_PER_WH

#: °F to °R.
_RANKINE = 459.67
#: How far under the air the evaporator's coil runs, at the least, °F:
#: the coil read at least this far under the heater's air in 90 % of
#: the steady running minutes on one NWP500-65's record (145,286 minutes
#: of 416 runs, 15 minutes or more into a run with the elements off and
#: no draw, 2026-04-16 to 10-26; median 24.5 °F, widening 0.39 °F per °F
#: of air).
EVAPORATOR_APPROACH_F = 20.5


def _plane(
    air_f: float,
    water_f: float,
    level: float,
    per_air: float,
    per_water: float,
    per_both: float,
) -> float:
    a = air_f - MAP_REF_AIR_F
    w = water_f - MAP_REF_WATER_F
    return level + per_air * a + per_water * w + per_both * a * w


def _fan_high(c: CompressorParams, air_f: float, fan_high: bool | None) -> bool:
    """Whether a map is read with the fan at its high speed: as
    ``fan_high`` says, or from the air there alone (None), and never
    with no air set for it (``fan_high_below_air_f``)."""
    if c.fan_high_below_air_f is None:
        return False
    if fan_high is None:
        return air_f < c.fan_high_below_air_f
    return fan_high


def heat_btu_h(
    c: CompressorParams,
    air_f: float,
    water_f: float,
    *,
    fan_high: bool | None = None,
) -> float:
    """The heat into the tank with the air at ``air_f`` and the lower
    tank at ``water_f``, BTU/h: the plane, and with the fan at its high
    speed ``CompressorParams.fan_high_heat_btu_h``. ``fan_high`` as
    ``power_w`` takes it."""
    q = _plane(
        air_f,
        water_f,
        c.heat_btu_h,
        c.heat_btu_h_per_air_f,
        c.heat_btu_h_per_water_f,
        c.heat_btu_h_per_air_water_f,
    )
    if _fan_high(c, air_f, fan_high):
        q += c.fan_high_heat_btu_h
    return q


def power_w(
    c: CompressorParams,
    air_f: float,
    water_f: float,
    *,
    fan_high: bool | None = None,
) -> float:
    """The electricity it draws there, W: the plane, and with the fan
    at its high speed ``CompressorParams.fan_high_w``. ``fan_high``
    says whether it is (a walk's run holds it from the air first under
    ``fan_high_below_air_f`` to the run's end, ``fan_high_from``);
    None reads it from the air there alone."""
    w = _plane(
        air_f,
        water_f,
        c.power_w,
        c.power_w_per_air_f,
        c.power_w_per_water_f,
        c.power_w_per_air_water_f,
    )
    if _fan_high(c, air_f, fan_high):
        w += c.fan_high_w
    return w


def fan_high_from(
    c: CompressorParams,
    on_at: datetime,
    off_at: datetime | None,
    first_under: Callable[[datetime, datetime | None, float], datetime | None],
) -> datetime | None:
    """When a run from ``on_at`` to ``off_at`` (None: on past what is
    known) puts its fan at the high speed, None if it does not: the
    first instant the air is under ``CompressorParams.
    fan_high_below_air_f`` (``first_under``, ``decay.AmbientSampler.
    first_under``), held from there to the run's end. On one NWP500-65
    the fan went to its high speed inside a run as the heater's air
    fell and back to its low only at the stop (127 of 128 within 3
    min)."""
    if c.fan_high_below_air_f is None:
        return None
    return first_under(on_at, off_at, c.fan_high_below_air_f)


def cop(
    c: CompressorParams,
    air_f: float,
    water_f: float,
    *,
    fan_high: bool | None = None,
) -> float:
    """The heat over the electricity there, the fan's speed as the maps
    take it (``power_w``)."""
    return heat_btu_h(c, air_f, water_f, fan_high=fan_high) / (
        power_w(c, air_f, water_f, fan_high=fan_high) * BTU_PER_WH
    )


def evaporator_btu_h(
    c: CompressorParams,
    air_f: float,
    water_f: float,
    *,
    fan_high: bool | None = None,
) -> float:
    """The heat it takes from the air there, BTU/h: the heat less the
    electricity, the fan's speed as the maps take it (``power_w``)."""
    return heat_btu_h(c, air_f, water_f, fan_high=fan_high) - power_w(
        c, air_f, water_f, fan_high=fan_high
    ) * (BTU_PER_WH)


def start_hold_min(c: CompressorParams, minutes_off: float | None) -> float:
    """The hold at a start after ``minutes_off`` with the compressor
    off, minutes: the band's (``CompressorParams.start_hold_min``), the
    last for a stop not known (None)."""
    if minutes_off is None:
        return c.start_hold_min[-1]
    return c.start_hold_min[
        bisect_right(c.start_hold_after_min, max(0.0, minutes_off))
    ]


#: The reason a recovery carries whose air is outside the heat map's
#: fitted span (``CompressorParams.heat_domain_air_f``), or whose
#: probes' mean over its heating, the water the map was fitted against
#: on mixed climbs, is outside its water span (``heat_domain_water_f``,
#: ``stratified.Books.compressor_mean_f_h``): its heat is the plane
#: carried past the record, not a reading's.
HEAT_MAP_OUT_OF_DOMAIN = "heat_map_out_of_domain"


def heat_air_outside(c: CompressorParams, air_f: float) -> bool:
    """Whether ``air_f`` is outside the heat map's fitted air span."""
    low, high = c.heat_domain_air_f
    return not low <= air_f <= high


def heat_water_outside(c: CompressorParams, water_f: float) -> bool:
    """Whether ``water_f``, a recovery's probes' mean over its heating,
    is outside the heat map's fitted water span."""
    low, high = c.heat_domain_water_f
    return not low <= water_f <= high


def carnot_cop(air_f: float, water_f: float) -> float:
    """The ideal heat pump's COP lifting heat from ``air_f`` to
    ``water_f``: infinite with the water no warmer than the air."""
    lift = water_f - air_f
    if lift <= 0.0:
        return float("inf")
    return (water_f + _RANKINE) / lift


def refrigerant_carnot_cop(air_f: float, water_f: float) -> float:
    """The ideal heat pump's COP between the evaporator's coil, at
    ``EVAPORATOR_APPROACH_F`` under the air, and the water: the
    refrigerant boils colder than the air and condenses no colder than
    the water, so no cycle between them does better. On the record the
    map's COP ran a steady 0.43 of the ideal between the coil as read
    and the water from 60 to 100 °F air, never over 0.46."""
    return carnot_cop(air_f - EVAPORATOR_APPROACH_F, water_f)
