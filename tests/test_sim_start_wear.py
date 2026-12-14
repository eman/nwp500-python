"""Starts priced as wear (``CompressorParams.start_wear_usd``,
``ElementParams.start_wear_usd``)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nwp500.sim import (
    Commands,
    ElementStart,
    Environment,
    HeaterState,
    Scenario,
    Settings,
    Write,
    api,
    codec,
    site_example_params,
    start_wear_usd,
)
from nwp500.sim.params import (
    INSTALLATION,
    CompressorParams,
    ElementParams,
    HeaterParams,
    note_of,
    params_from_document,
    params_to_document,
    scope_of,
)

T0 = datetime(2026, 12, 1, 4, 0, tzinfo=UTC)
EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "simulator"
    / "scenario.json"
)


def _priced(params: HeaterParams, usd: float | None) -> HeaterParams:
    return replace(
        params, compressor=replace(params.compressor, start_wear_usd=usd)
    )


def _scenario(state: HeaterState, writes: tuple[Write, ...] = ()) -> Scenario:
    return Scenario(
        start=T0,
        horizon=timedelta(hours=12),
        tz="America/Los_Angeles",
        state=state,
        settings=Settings(setpoint_f=130.0, mode=1, hp_lower_on_f=105.0),
        environment=Environment(ambient_f=65.0, inlet_f=55.0),
        commands=Commands(writes=writes),
    )


@pytest.mark.parametrize(
    ("per_day", "usd"), [(1.5, 0.73), (2.0, 0.55), (3.0, 0.37)]
)
def test_the_figure_from_a_replacement_cost(per_day: float, usd: float) -> None:
    got = start_wear_usd(8000.0, 20.0, per_day)
    assert got == pytest.approx(8000.0 / (20 * 365 * per_day))
    assert round(got, 2) == usd


@pytest.mark.parametrize(
    "args", [(0.0, 20.0, 2.0), (8000.0, -1.0, 2.0), (8000.0, 20.0, 0.0)]
)
def test_the_figure_needs_positive_estimates(
    args: tuple[float, float, float],
) -> None:
    with pytest.raises(ValueError, match="not positive"):
        start_wear_usd(*args)


def test_the_parameter_is_an_installations_estimate() -> None:
    assert CompressorParams().start_wear_usd is None
    part = CompressorParams(start_wear_usd=0.55)
    assert scope_of(part, "start_wear_usd") is INSTALLATION
    assert "estimate" in (note_of(part, "start_wear_usd") or "")
    with pytest.raises(ValueError, match="start_wear_usd"):
        CompressorParams(start_wear_usd=-0.1)
    params = _priced(site_example_params(), 0.55)
    back = params_from_document(params_to_document(params))
    assert back.compressor.start_wear_usd == 0.55


def test_a_walk_prices_the_starts_it_made() -> None:
    params = site_example_params()
    scenario = codec.scenario_from_document(EXAMPLE.read_text())[0]
    unpriced = api.simulate(scenario, params)
    starts = [
        h.start.at
        for h in unpriced.heating
        if h.source == "compressor" and h.start.cause != "running"
    ]
    assert starts
    assert unpriced.compressor_starts == tuple(starts)
    assert unpriced.start_wear_usd is None
    priced = api.simulate(scenario, _priced(params, 0.55))
    assert priced.compressor_starts == unpriced.compressor_starts
    assert priced.start_wear_usd == pytest.approx(0.55 * len(starts))
    # Pricing changes nothing else.
    assert priced.points == unpriced.points
    assert priced.input_wh == unpriced.input_wh
    doc = codec.result_to_document(priced)
    assert doc["start_wear_usd"] == pytest.approx(0.55 * len(starts))
    assert doc["compressor_starts"] == [t.isoformat() for t in starts]
    assert codec.result_to_document(unpriced)["start_wear_usd"] is None


def test_a_run_under_way_at_the_start_is_not_a_start() -> None:
    """The run under way stopped by a write and started again by
    another: one start, the second."""
    params = _priced(site_example_params(), 0.5)
    again = T0 + timedelta(hours=2)
    got = api.simulate(
        _scenario(
            HeaterState(upper_f=118.0, lower_f=100.0, compressor_running=True),
            (
                Write(at=T0 + timedelta(minutes=30), mode=6),
                Write(at=again, mode=1),
            ),
        ),
        params,
    )
    causes = [(h.source, h.start.cause) for h in got.heating]
    assert causes[0] == ("compressor", "running")
    assert ("compressor", "write") in causes
    assert got.compressor_starts == tuple(
        h.start.at
        for h in got.heating
        if h.source == "compressor" and h.start.cause == "write"
    )
    assert len(got.compressor_starts) == 1
    assert got.compressor_starts[0] >= again
    assert got.start_wear_usd == pytest.approx(0.5)


def test_a_run_started_at_the_walks_start_is_a_start() -> None:
    params = _priced(site_example_params(), 0.5)
    state = HeaterState(upper_f=118.0, lower_f=100.0, compressor_running=True)
    scenario = _scenario(state)
    under_way = api.simulate(scenario, params)
    assert under_way.compressor_starts == ()
    started = api.simulate(scenario, params, running_starts=True)
    assert started.heating[0].start.cause == "running"
    assert started.compressor_starts == (T0,)
    assert started.start_wear_usd == pytest.approx(0.5)
    # As ``running_start`` gives it for a run started at the walk's start.
    given = api.running_start(scenario, params, T0)
    assert given.running_starts
    assert api.simulate(
        scenario, params, **given.kwargs()
    ).compressor_starts == (T0,)


def test_a_walk_resumed_does_not_start_its_run_again() -> None:
    params = _priced(site_example_params(), 0.5)
    first = api.simulate(
        _scenario(HeaterState(upper_f=118.0, lower_f=100.0)).model_copy(
            update={"horizon": timedelta(minutes=30)}
        ),
        params,
    )
    assert first.compressor_starts == (T0,)
    assert first.end_state is not None and first.end_state.compressor_running
    assert first.end_history is not None and first.end_settings is not None
    then = _scenario(first.end_state).model_copy(
        update={
            "start": first.until,
            "history": first.end_history,
            "settings": first.end_settings,
        }
    )
    second = api.simulate(then, params)
    assert second.heating[0].start.at == T0
    assert second.compressor_starts == ()
    assert second.start_wear_usd == 0.0


def test_linearize_carries_the_figure() -> None:
    state = HeaterState(upper_f=124.0, lower_f=112.0)
    params = site_example_params()
    assert api.linearize(_scenario(state), params).start_wear_usd is None
    priced = api.linearize(_scenario(state), _priced(params, 0.55))
    assert priced.start_wear_usd == 0.55


def _element_priced(params: HeaterParams, usd: float | None) -> HeaterParams:
    return replace(params, element=replace(params.element, start_wear_usd=usd))


def _electric(state: HeaterState) -> Scenario:
    scenario = _scenario(state)
    return scenario.model_copy(
        update={"settings": scenario.settings.model_copy(update={"mode": 2})}
    )


def test_the_element_parameter_is_an_installations_estimate() -> None:
    assert ElementParams().start_wear_usd is None
    part = ElementParams(start_wear_usd=0.55)
    assert scope_of(part, "start_wear_usd") is INSTALLATION
    assert "estimate" in (note_of(part, "start_wear_usd") or "")
    with pytest.raises(ValueError, match="start_wear_usd"):
        ElementParams(start_wear_usd=-0.1)
    params = _element_priced(site_example_params(), 0.55)
    back = params_from_document(params_to_document(params))
    assert back.element.start_wear_usd == 0.55


def test_a_walk_prices_its_element_starts() -> None:
    scenario = _electric(HeaterState(upper_f=110.0, lower_f=95.0))
    unpriced = api.simulate(scenario, site_example_params())
    starts = tuple(
        ElementStart(h.start.at, h.zone)
        for h in unpriced.heating
        if h.source == "element" and h.zone is not None
    )
    assert {e.zone for e in starts} == {"upper", "lower"}
    assert unpriced.element_starts == starts
    assert unpriced.compressor_starts == ()
    assert unpriced.start_wear_usd is None
    elements = api.simulate(
        scenario, _element_priced(site_example_params(), 0.55)
    )
    assert elements.start_wear_usd == pytest.approx(0.55 * len(starts))
    # The compressor priced alone prices no element start.
    compressor = api.simulate(scenario, _priced(site_example_params(), 0.55))
    assert compressor.start_wear_usd == 0.0
    doc = codec.result_to_document(elements)
    assert doc["element_starts"] == [
        {"at": e.at.isoformat(), "zone": e.zone} for e in starts
    ]
    assert doc["start_wear_usd"] == pytest.approx(0.55 * len(starts))


def test_both_sources_priced_add() -> None:
    params = _element_priced(_priced(site_example_params(), 0.5), 0.25)
    scenario = _scenario(HeaterState(upper_f=110.0, lower_f=95.0))
    hybrid = scenario.model_copy(
        update={"settings": scenario.settings.model_copy(update={"mode": 4})}
    )
    got = api.simulate(hybrid, params)
    assert got.compressor_starts and got.element_starts
    assert got.start_wear_usd == pytest.approx(
        0.5 * len(got.compressor_starts) + 0.25 * len(got.element_starts)
    )


def test_an_element_under_way_at_the_start_is_not_a_start() -> None:
    params = _element_priced(site_example_params(), 0.5)
    state = HeaterState(upper_f=110.0, lower_f=95.0, element_running=True)
    got = api.simulate(_electric(state), params)
    first = got.heating[0]
    assert (first.source, first.start.cause) == ("element", "running")
    assert first.start.at not in {e.at for e in got.element_starts}
    assert got.start_wear_usd == pytest.approx(0.5 * len(got.element_starts))


def test_a_walk_resumed_does_not_start_its_element_again() -> None:
    params = _element_priced(site_example_params(), 0.5)
    first = api.simulate(
        _electric(HeaterState(upper_f=110.0, lower_f=95.0)).model_copy(
            update={"horizon": timedelta(minutes=5)}
        ),
        params,
    )
    assert [e.zone for e in first.element_starts] == ["upper"]
    assert first.end_state is not None and first.end_state.element_running
    assert first.end_history is not None and first.end_settings is not None
    then = _electric(first.end_state).model_copy(
        update={
            "start": first.until,
            "history": first.end_history,
            "settings": first.end_settings,
        }
    )
    second = api.simulate(then, params)
    carried = second.heating[0]
    assert (carried.source, carried.zone) == ("element", "upper")
    assert carried.start.at == T0
    assert all(e.at >= first.until for e in second.element_starts)
    assert second.start_wear_usd == pytest.approx(
        0.5 * len(second.element_starts)
    )


def test_linearize_carries_the_element_figure() -> None:
    state = HeaterState(upper_f=124.0, lower_f=112.0)
    params = site_example_params()
    assert (
        api.linearize(_scenario(state), params).element_start_wear_usd is None
    )
    priced = api.linearize(_scenario(state), _element_priced(params, 0.55))
    assert priced.element_start_wear_usd == 0.55
    assert priced.start_wear_usd is None
