"""Linear terms around a walk (``api.linearize``, ``sim.linear``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sim_cases import level_state

from nwp500.sim import (
    Commands,
    Draw,
    DrawWindow,
    Environment,
    Loads,
    Scenario,
    Settings,
    SimulationResult,
    Write,
    api,
    codec,
    site_example_params,
)
from nwp500.sim.circulation import Circulation
from nwp500.sim.linear import PROBE_KWH, SOURCES, _Walk
from nwp500.sim.params import HeaterParams
from nwp500.sim.physics import stratified as st
from nwp500.sim.physics.heat_pump import heat_btu_h, power_w
from nwp500.sim.units import BTU_PER_WH

T0 = datetime(2026, 12, 1, 4, 0, tzinfo=UTC)
READ = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
KWH = BTU_PER_WH * 1000.0
EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "simulator"
    / "scenario.json"
)


@pytest.fixture(scope="module")
def params() -> HeaterParams:
    return site_example_params()


def _night(
    writes: tuple[Write, ...] = (), upper: float = 124.0, lower: float = 112.0
) -> Scenario:
    """Powered off from 20:00 to 07:00 Pacific, a draw at 21:00 and a
    window at 07:00."""
    return Scenario(
        start=T0,
        horizon=timedelta(hours=14),
        tz="America/Los_Angeles",
        state=level_state(site_example_params(), upper, lower),
        settings=Settings(setpoint_f=130.0, mode=6, hp_lower_on_f=105.0),
        environment=Environment(ambient_f=58.0, inlet_f=55.0),
        loads=Loads(
            draws=(
                Draw(at=T0 + timedelta(hours=1), gallons=15.0),
                Draw(at=READ, gallons=12.0),
            ),
            windows=(
                DrawWindow(
                    start=READ,
                    end=READ + timedelta(minutes=20),
                    expected_gal=20.0,
                ),
            ),
        ),
        commands=Commands(writes=writes),
    )


def _example(hours: float = 48.0) -> Scenario:
    doc = EXAMPLE.read_text()
    scenario = codec.scenario_from_document(doc)[0]
    return scenario.model_copy(update={"horizon": timedelta(hours=hours)})


def _walk(s: Scenario, params: HeaterParams) -> tuple[SimulationResult, _Walk]:
    r = api.simulate(s, params)
    physics = api._physics(
        params,
        s.environment,
        s.start,
        s.until,
        draws_on=bool(s.loads.draws),
        model=None,
        defaults=[],
        circulation=Circulation.of(s.loads, params),
    )
    return r, _Walk.of(r, physics, api._pieces(s.loads.draws, params))


def test_the_walks_steps_are_the_walk(params: HeaterParams) -> None:
    """Each step, walked again from the walk's own layers under what
    heated it there, is the walk's next point exactly: the draws taken
    once, the heat pump's runs and the element's."""
    r, walk = _walk(_example(), params)
    assert len(r.simulation.running) == len(r.simulation.points)
    assert any(x is not None for x in r.simulation.running)
    points = r.simulation.points
    assert len(walk.tanks) == len(points)
    for tank, point in zip(walk.tanks, points, strict=True):
        assert tank.layers_f == pytest.approx(point.layers_f, abs=1e-9)
    # The steps stay out of the result's document.
    doc = codec.result_to_document(r)
    assert "running" not in doc and "running" not in doc["points"][0]


def test_a_slots_heat_and_electricity_are_the_walks_map(
    params: HeaterParams,
) -> None:
    s = _example(24)
    got = api.linearize(s, params, sources=SOURCES)
    lay = st.layout(params)
    first = got.slots[0]
    assert first.end - first.start == timedelta(minutes=10)
    tank = st.TankState(tuple(got.result.simulation.points[0].layers_f or ()))
    water = st.condenser_water_f(lay, tank)
    air = 58.0
    hours = 10 / 60
    c = params.compressor
    assert first.heat_kwh["compressor"] == pytest.approx(
        heat_btu_h(c, air, water) * hours / KWH
    )
    assert first.input_kwh["compressor"] == pytest.approx(
        power_w(c, air, water) * hours / 1000.0
    )
    for zone in ("upper_element", "lower_element"):
        assert first.heat_kwh[zone] == pytest.approx(
            params.element.element_w * hours / 1000.0
        )
    assert first.heat_kwh_total == pytest.approx(st.energy_btu(lay, tank) / KWH)
    # The slots' loss is the walk's, and heat at the top is lost faster
    # than the condenser's at the bottom.
    assert all(x.loss_kwh > 0.0 for x in got.slots)
    assert first.dloss_dheat["upper_element"] > first.dloss_dheat["compressor"]
    assert first.dloss_dheat["compressor"] > 0.0
    # The last slot is the rest of the walk.
    assert got.slots[-1].end == s.until
    assert len(got.slots) == 24 * 6


def test_the_reads_are_the_windows_and_their_slopes_the_probes(
    params: HeaterParams,
) -> None:
    s = _example(24)
    got = api.linearize(
        s,
        params,
        slot=timedelta(hours=1),
        breakpoints_kwh=(-2.0, 0.0, PROBE_KWH, 2.0),
    )
    (read,) = got.reads
    (window,) = got.result.windows
    assert read.at == window.start
    assert read.deliverable_gal == pytest.approx(
        window.deliverable_gal, abs=0.05
    )
    slopes = read.d_deliverable_gal["compressor"]
    walked = read.response_gal["compressor"]
    assert len(slopes) == len(walked) == len(got.slots)
    for i, slot in enumerate(got.slots):
        at_zero = walked[i][1]
        assert at_zero == read.deliverable_gal
        assert read.response_top_f["compressor"][i][1] == read.top_f
        # The slope is the probe's heat walked.
        assert walked[i][2] == pytest.approx(
            read.deliverable_gal + slopes[i] * PROBE_KWH, abs=1e-9
        )
        if slot.start >= read.at:
            # Heat added at or after the read does not reach it.
            assert slopes[i] == 0.0 and read.d_top_f["compressor"][i] == 0.0
            assert set(walked[i]) == {read.deliverable_gal}
    before = [i for i, x in enumerate(got.slots) if x.end <= read.at]
    # Heat added before the window gives it more water, withheld less.
    assert all(
        walked[i][3] > read.deliverable_gal > walked[i][0] for i in before
    )


def test_a_run_added_is_its_response(params: HeaterParams) -> None:
    """An hour's heat-pump run in a night powered off, before the
    morning's window: the walk with the run is the response at the heat
    it put in, where the slope, flat while the heat stays under the
    line in the cold bottom, sees none of it."""
    held = _night()
    on = READ - timedelta(hours=1)
    with_run = _night(
        (
            Write(at=on, mode=1, setpoint_f=140.0),
            Write(at=on + timedelta(hours=1), mode=6),
        )
    )
    r, _ = _walk(held, params)
    assert not r.simulation.heating
    rb, walk_b = _walk(with_run, params)
    assert len(rb.simulation.heating) == 1
    added = (
        sum(op(x)[1].compressor_btu for op, x in zip(walk_b.ops, walk_b.tanks))
        / KWH
    )
    got = api.linearize(
        held,
        params,
        result=r,
        slot=timedelta(hours=1),
        reads=[READ],
        breakpoints_kwh=(added,),
    )
    i = int((on - T0) / timedelta(hours=1))
    (read,) = got.reads
    lay = st.layout(params)
    k = [p.at for p in rb.simulation.points].index(READ)
    tank = st.mix(st.TankState(tuple(rb.simulation.points[k].layers_f or ())))
    d = params.draw
    rewalked = st.deliverable_gal(
        lay,
        tank,
        params.readiness.line_f,
        55.0,
        (d.delivery_intercept_f, d.delivery_slope),
        d.undiluted_share,
    )
    assert read.response_gal["compressor"][i][0] == pytest.approx(
        rewalked, abs=0.5
    )
    assert read.response_top_f["compressor"][i][0] == pytest.approx(
        tank.layers_f[-1], abs=0.2
    )
    assert rewalked > read.deliverable_gal + 10.0
    assert read.d_deliverable_gal["compressor"][i] == pytest.approx(0.0)


def test_a_step_crossing_a_slots_edge_is_shared(params: HeaterParams) -> None:
    """Five-minute slots on a night's ten-minute steps: each slot has its
    share of the loss, and its heat reaches the read."""
    s = _night()
    every = api.linearize(
        s, params, slot=timedelta(minutes=5), sources=("upper_element",)
    )
    tens = api.linearize(
        s, params, result=every.result, sources=("upper_element",)
    )
    (read,) = every.reads
    before = [i for i, x in enumerate(every.slots) if x.end <= read.at]
    assert all(every.slots[i].loss_kwh > 0.0 for i in before)
    assert all(read.d_top_f["upper_element"][i] > 0.0 for i in before)
    # Two halves of a ten-minute slot lose what it does, the second
    # from the tank cooled over the first.
    assert every.slots[0].loss_kwh + every.slots[1].loss_kwh == pytest.approx(
        tens.slots[0].loss_kwh, rel=1e-3
    )
    assert every.slots[1].heat_kwh_total < every.slots[0].heat_kwh_total
    assert every.slots[1].heat_kwh_total == pytest.approx(
        every.slots[0].heat_kwh_total - every.slots[0].loss_kwh, abs=1e-6
    )


def test_a_read_inside_a_step_walks_to_it(params: HeaterParams) -> None:
    """A read five minutes into a ten-minute step is the tank walked to
    it, not the step's start, and heat added before it reaches it."""
    s = _night()
    at = T0 + timedelta(hours=2, minutes=5)
    got = api.linearize(
        s,
        params,
        slot=timedelta(minutes=5),
        sources=("upper_element",),
        reads=[at],
    )
    (read,) = got.reads
    points = got.result.simulation.points
    assert at not in [p.at for p in points]
    before = [p for p in points if p.at < at][-1]
    after = next(p for p in points if p.at > at)
    assert after.layers_f is not None and before.layers_f is not None
    assert after.layers_f[-1] < read.top_f < before.layers_f[-1]
    i = int((at - T0) / timedelta(minutes=5)) - 1
    assert read.d_top_f["upper_element"][i] > 0.0
    assert read.d_top_f["upper_element"][i + 1] == 0.0
    # In a ten-minute slot, the read five minutes in has half its heat
    # (the two chains cut at other instants before it, apart by a few
    # thousandths of a degree).
    whole = api.linearize(
        s,
        params,
        result=got.result,
        sources=("upper_element",),
        reads=[at],
        breakpoints_kwh=(1.0,),
    )
    halves = api.linearize(
        s,
        params,
        result=got.result,
        slot=timedelta(minutes=5),
        sources=("upper_element",),
        reads=[at],
        breakpoints_kwh=(0.5,),
    )
    assert whole.reads[0].response_top_f["upper_element"][i // 2] == (
        pytest.approx(
            halves.reads[0].response_top_f["upper_element"][i], abs=0.01
        )
    )


def test_a_window_open_at_the_start_is_read_there(params: HeaterParams) -> None:
    s = _night().model_copy(
        update={
            "loads": Loads(
                windows=(
                    DrawWindow(
                        start=T0 - timedelta(minutes=10),
                        end=T0 + timedelta(minutes=20),
                    ),
                )
            )
        }
    )
    (read,) = api.linearize(s, params).reads
    assert read.at == T0


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"slot": timedelta(0)}, "slot"),
        ({"sources": ("boiler",)}, "sources"),
        ({"sources": ()}, "sources"),
        ({"reads": [T0 - timedelta(hours=1)]}, "outside"),
    ],
)
def test_what_it_refuses(
    params: HeaterParams, kwargs: dict[str, object], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        api.linearize(_night(), params, **kwargs)  # type: ignore[arg-type]


def test_a_walk_of_another_scenario_is_refused(params: HeaterParams) -> None:
    other = api.simulate(_example(24), params)
    with pytest.raises(ValueError, match="scenario's walk"):
        api.linearize(_night(), params, result=other)
