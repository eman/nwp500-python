"""The default parameters by tank size (``nwp500.sim.default_params``)."""

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from nwp500.sim.defaults import (
    NO_VALVE,
    RATING_INLET_F,
    SITE_CIRCULATION,
    SITE_CLIMATE,
    SITE_METER_READS_SINCE,
    SITE_RUNNING_PROBES_WARM_F,
    SITE_UNDILUTED_GPM,
    SITE_UNDILUTED_SHARE,
    SITE_VALVE,
    default_params,
    site_example_params,
    sized,
    tank_column_in,
    with_valve,
)
from nwp500.sim.params import (
    DEFAULT,
    FITTED,
    HEATER,
    INSTALLATION,
    INSTALLATION_TERMS,
    MEASURED,
    Scope,
    note_of,
    params_from_document,
    params_to_document,
    provenance_of,
    scope_of,
    unknown_fields,
)


def test_the_65_round_trips_as_a_document() -> None:
    p = default_params()
    assert params_from_document(params_to_document(p)) == p


def test_the_layer_count_is_the_one_the_terms_were_fitted_at() -> None:
    """The tank's terms are fitted at 12 layers. Another count moves the
    answers with them held, and 24 refitted scored no better: see
    docs/explanation/simulator-tried.rst before changing it, and refit
    the terms with it if you do."""
    assert default_params().tank.layers == 12


@pytest.mark.parametrize(
    ("code", "gal", "column", "ua", "inlet"),
    [
        # Narrower than the 65 and as tall: less wall, less water in a
        # length of the column.
        (1, 45.2, (17.70, 42.41), 3.545, 10.10),
        # As wide and taller: more wall, the same cross-section.
        (3, 76.1, (21.00, 50.73), 4.741, 14.22),
    ],
)
def test_other_sizes_resize_the_tank(
    code: int,
    gal: float,
    column: tuple[float, float],
    ua: float,
    inlet: float,
) -> None:
    """The tank takes the model's rated storage and its column from the
    manual's outside dimensions; the losses, the axial conductance, the
    probes' spreads and the inlet zone follow the walls and the
    cross-section. Nothing but the tank and its loss moves."""
    base, other = default_params(2), default_params(code)
    assert other.tank.volume_gal == pytest.approx(gal)
    assert tank_column_in(code) == pytest.approx(column, abs=0.01)
    loss = other.loss
    total = (
        loss.ua_side_btu_hr_f + loss.ua_bottom_btu_hr_f + loss.ua_top_btu_hr_f
    )
    assert total == pytest.approx(ua, abs=1e-3)
    assert loss.ua_top_btu_hr_f == base.loss.ua_top_btu_hr_f
    assert other.tank.inlet_mix_gal == pytest.approx(inlet, abs=0.01)
    # A length of the column holds the cross-section's water; the
    # column's conductance is the cross-section over its height.
    (inner, height), (inner65, height65) = column, (21.00, 42.13)
    area = (inner / inner65) ** 2
    for spread in ("upper_probe_spread_gal", "lower_probe_spread_gal"):
        assert getattr(other.tank, spread) == pytest.approx(
            getattr(base.tank, spread) * area, rel=2e-3
        )
    assert other.tank.conductance_btu_hr_f == pytest.approx(
        base.tank.conductance_btu_hr_f * area * height65 / height, rel=2e-3
    )
    assert replace(other, tank=base.tank, loss=base.loss) == base
    kept = replace(
        other.tank,
        volume_gal=base.tank.volume_gal,
        upper_probe_spread_gal=base.tank.upper_probe_spread_gal,
        lower_probe_spread_gal=base.tank.lower_probe_spread_gal,
        inlet_mix_gal=base.tank.inlet_mix_gal,
        conductance_btu_hr_f=base.tank.conductance_btu_hr_f,
    )
    assert kept == base.tank


def test_the_column_closes_on_the_65() -> None:
    """The wall the 65 and the 80 give, taken on the 50, makes the 50 as
    tall as the 65 within 0.3 in: both stand 63 in outside."""
    (_, h50), (_, h65) = tank_column_in(1), tank_column_in(2)
    assert abs(h50 - h65) < 0.3
    assert sized(default_params(2), 2) == default_params(2)


def test_an_unknown_size_is_refused() -> None:
    with pytest.raises(ValueError, match="volume_code"):
        default_params(4)


def test_the_constants_say_where_they_came_from() -> None:
    p = default_params()
    assert provenance_of(p.compressor, "heat_btu_h") == FITTED
    assert provenance_of(p.controller, "restart_lockout_s") == MEASURED
    assert provenance_of(p.compressor, "heat_btu_h_per_air_water_f") == DEFAULT
    assert p.controller.restart_lockout_s == 330.0
    assert p.controller.tou_cap_f == 3.6


def test_the_65_is_ready_to_simulate() -> None:
    p = default_params()
    assert p.compressor.heat_btu_h > 0.0 and p.compressor.power_w > 0.0
    assert p.loss.ua_side_btu_hr_f > 0.0
    assert "tank" not in p.unfitted


#: A document a retrain wrote from a fitted model (heater-params/2),
#: byte for byte as it was written.
FITTED_DOC = (
    Path(__file__).with_name("fixtures") / "sim" / "heater_params_fitted.json"
)
#: The heat pump's terms refitted on 2026-12-08, after the document's
#: fit (``defaults._fitted_65``).
HEAT_PUMP_REFIT = (
    "heat_btu_h",
    "heat_btu_h_per_air_f",
    "heat_btu_h_per_water_f",
    "power_w",
    "power_w_per_air_f",
    "power_w_per_water_f",
    "fan_high_below_air_f",
    "fan_high_w",
    "heat_domain_air_f",
    "power_domain_air_f",
    "power_domain_water_f",
)


#: What the document carries that the parameters no longer have: the
#: element-mode planner's rates, the layers' element heat in their place.
REMOVED = {"element.upper_f_per_min", "element.lower_f_per_min"}


def test_a_fitted_document_reads_to_its_values_bit_for_bit() -> None:
    doc = json.loads(FITTED_DOC.read_text())
    p = params_from_document(doc)
    for part, values in doc.items():
        if part == "schema":
            continue
        for name, value in values.items():
            if f"{part}.{name}" in REMOVED:
                continue
            got = getattr(getattr(p, part), name)
            # A document holds a tuple as a list.
            if isinstance(got, tuple):
                got = list(got)  # pyright: ignore[reportUnknownArgumentType]
            assert got == value and repr(got) == repr(value), (part, name)
    assert set(unknown_fields(doc)) == REMOVED


def test_a_fitted_document_writes_back_as_it_was() -> None:
    """What it carries is written back unchanged, but for the fields
    removed since; the parts and fields added since it was written are
    their defaults."""
    doc = json.loads(FITTED_DOC.read_text())
    written = json.loads(
        json.dumps(params_to_document(params_from_document(doc)))
    )
    assert {
        part: (
            {
                k: written[part][k]
                for k in values
                if f"{part}.{k}" not in REMOVED
            }
            if isinstance(values, dict)
            else written[part]
        )
        for part, values in doc.items()
    } == {
        part: (
            {k: v for k, v in values.items() if f"{part}.{k}" not in REMOVED}
            if isinstance(values, dict)
            else values
        )
        for part, values in doc.items()
    }
    assert params_from_document(written) == params_from_document(doc)


def test_the_site_example_is_that_fitted_model() -> None:
    """The document carries no circulation (its bundle keeps that
    apart), no climate (a weather station's, not the heater's record)
    and no flow its draws took the tank's water whole from nor share of
    a slower draw's cold side (the draws', not the fit's) nor the probes'
    warmth while the compressor heats (measured apart), and its mixing
    valve is the one measured before the fit; the site example adds the
    installation's, its valve and its heat pump refitted since."""
    site = site_example_params()
    fitted = params_from_document(json.loads(FITTED_DOC.read_text()))
    assert fitted == (
        replace(
            site,
            circulation=None,
            draw=replace(
                site.draw,
                climate_f=None,
                undiluted_gpm=None,
                undiluted_share=0.0,
                meter_reads_since=(),
                delivery_intercept_f=fitted.draw.delivery_intercept_f,
                delivery_slope=fitted.draw.delivery_slope,
            ),
            compressor=replace(
                site.compressor,
                running_probes_warm_f=(0, 0),
                **{
                    name: getattr(fitted.compressor, name)
                    for name in HEAT_PUMP_REFIT
                },
            ),
        )
    )
    # The refit of 2026-12-08, fitted under the water's heat and stated
    # against the constant: restated, the fit's own terms come back.
    c = site.compressor
    assert (
        c.heat_btu_h,
        c.heat_btu_h_per_air_f,
        c.heat_btu_h_per_water_f,
    ) == pytest.approx((4602.300, 46.365, -22.220), abs=1e-3)
    assert (c.power_w, c.power_w_per_air_f, c.power_w_per_water_f) == (
        pytest.approx((405.066, 1.273, 2.679), abs=1e-3)
    )
    assert c.fan_high_below_air_f == 59.0
    assert c.fan_high_w == pytest.approx(32.981, abs=1e-3)
    assert c.heat_domain_air_f == (50.0, 89.0)
    assert c.power_domain_air_f == (48.0, 90.0)
    assert (site.draw.delivery_intercept_f, site.draw.delivery_slope) == (
        SITE_VALVE
    )
    assert site.circulation == SITE_CIRCULATION
    assert site.compressor.running_probes_warm_f == SITE_RUNNING_PROBES_WARM_F
    assert site.draw.climate_f == SITE_CLIMATE
    assert site.draw.undiluted_gpm == SITE_UNDILUTED_GPM
    assert site.draw.undiluted_share == SITE_UNDILUTED_SHARE
    assert site.draw.meter_reads_since == SITE_METER_READS_SINCE
    step = SITE_METER_READS_SINCE[0][0]
    assert site.draw.reads_at(step - timedelta(minutes=1)) == 1.0
    assert site.draw.reads_at(step) == 0.85


def test_the_default_is_the_site_without_its_mixing_valve() -> None:
    d, site = default_params(), site_example_params()
    assert (d.draw.delivery_intercept_f, d.draw.delivery_slope) == NO_VALVE
    site_draw = site.draw
    assert (site_draw.delivery_intercept_f, site_draw.delivery_slope) == (
        SITE_VALVE
    )
    assert d.circulation is None
    rated = replace(
        site.draw,
        inlet_temp_f=RATING_INLET_F,
        inlet_from_probe=False,
        climate_f=None,
        meter_reads_since=(),
    )
    assert d.draw.meter_reads == 1.0 and d.draw.meter_reads_since == ()
    assert with_valve(d, SITE_VALVE) == replace(
        site, draw=rated, circulation=None, unfitted=INSTALLATION_TERMS
    )


def test_a_valve_set_to_a_temperature_delivers_it_flat() -> None:
    """A valve set to deliver 120 degF: that temperature from any warmer
    tank, the tank's own water from a cooler one."""
    from nwp500.sim.delivery import delivery_f

    d = default_params()
    valved = with_valve(d, 120)
    draw = valved.draw
    assert (draw.delivery_intercept_f, draw.delivery_slope) == (120.0, 0.0)
    assert valved == with_valve(d, (120.0, 0.0))
    assert replace(valved, draw=d.draw) == d
    assert delivery_f(valved, 140.0) == 120.0
    assert delivery_f(valved, 110.0) == 110.0
    with pytest.raises(ValueError, match="temperature"):
        with_valve(d, float("nan"))
    # A pair loaded from JSON is a list.
    assert with_valve(d, [120.0, 0.0]) == valved
    assert with_valve(d, list(SITE_VALVE)) == with_valve(d, SITE_VALVE)
    with pytest.raises(ValueError, match="temperature"):
        with_valve(d, True)  # type: ignore[arg-type]
    for bad in ([120.0], [120.0, True], (1.0, 2.0, 3.0)):
        with pytest.raises(ValueError, match="intercept_f, slope"):
            with_valve(d, bad)


@pytest.mark.parametrize("inlet", [120.0, 125.0])
def test_a_valve_set_to_the_mains_or_under_delivers_without_end(
    inlet: float,
) -> None:
    """A 140 degF tank behind a valve set to 120 degF, the mains at or
    above it: the valve takes nothing from the tank, and the tap never
    runs under the line."""
    from nwp500 import sim

    params = with_valve(default_params(), 120.0)
    state = sim.HeaterState(upper_f=140.0, lower_f=140.0)
    settings = sim.Settings(setpoint_f=140.0)
    assert sim.readiness(state, settings, params, inlet_f=inlet).gal == (
        float("inf")
    )


def test_another_installations_mains_are_the_rating_tests_all_year() -> None:
    """No climate, so the rating's 58 degF on any day; the site's move
    with its own climate's season."""
    d, site = default_params().draw, site_example_params().draw
    assert {d.mains_on(date(2026, m, 1)) for m in (2, 8)} == {RATING_INLET_F}
    winter, summer = (site.mains_on(date(2026, m, 1)) for m in (2, 8))
    assert winter < 63.0 < 72.0 < summer


def test_the_defaults_installation_terms_are_named_unfitted() -> None:
    """One installation's draw terms stand in for another's, and every
    answer they reach says so; the site's own example is its fit."""
    assert default_params().unfitted == INSTALLATION_TERMS
    assert site_example_params().unfitted == ()


def test_without_a_valve_every_gallon_is_tank_water() -> None:
    """The same tank delivers fewer gallons through no valve: each one is
    all tank water."""
    from nwp500.sim import HeaterState, Settings, readiness

    state, settings = (
        HeaterState(upper_f=140.5, lower_f=139.6),
        Settings(setpoint_f=140.9),
    )
    gal = {}
    for name, p in (
        ("none", default_params()),
        ("site", site_example_params()),
    ):
        gal[name] = readiness(state, settings, p).gal
    assert 0.0 < gal["none"] < gal["site"] / 1.2


@pytest.mark.parametrize(
    ("part", "name", "scope"),
    [
        ("tank", "volume_gal", HEATER),
        ("controller", "restart_lockout_s", HEATER),
        ("element", "upper_dead_time_min", HEATER),
        ("draw", "delivery_intercept_f", INSTALLATION),
        ("draw", "inlet_temp_f", INSTALLATION),
        ("draw", "delivery_slope", INSTALLATION),
        ("draw", "draw_gpm", INSTALLATION),
        ("readiness", "line_f", INSTALLATION),
    ],
)
def test_each_parameter_says_what_it_describes(
    part: str, name: str, scope: Scope
) -> None:
    p = default_params()
    assert scope_of(getattr(p, part), name) == scope


def test_the_fitted_frames_are_noted() -> None:
    p = default_params()
    assert "where the heater stands" in (
        note_of(p.loss, "ua_side_btu_hr_f") or ""
    )
    assert "climbs" in (note_of(p.compressor, "heat_btu_h") or "")
    assert "mixing valve" in (note_of(p.draw, "delivery_slope") or "")
    assert note_of(p.tank, "volume_gal") is None
