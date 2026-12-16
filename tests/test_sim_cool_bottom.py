"""The water under the lower probe in a tank made of its two probes
(``stratified.estimate``): cool toward the mains, less so once the
compressor has heated it."""

import itertools
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as hy

from nwp500 import sim
from nwp500.sim.inputs import PowerCommand
from nwp500.sim.physics import stratified as st
from nwp500.sim.physics.water import temp_f

P = sim.site_example_params()
T0 = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)
COLD = 60.0


def _params(layers: int) -> sim.HeaterParams:
    return replace(P, tank=replace(P.tank, layers=layers))


@given(
    lower=hy.floats(70.0, 140.0),
    gap=hy.floats(0.0, 60.0),
    heated=hy.floats(0.0, 1.0),
    layers=hy.sampled_from([8, 12, 24]),
)
def test_the_probes_read_back(
    lower: float, gap: float, heated: float, layers: int
) -> None:
    lay = st.layout(_params(layers))
    got = st.estimate(lay, lower + gap, lower, COLD, heated)
    assert st.observe(lay, got) == pytest.approx((lower + gap, lower), abs=1e-6)


@given(lower=hy.floats(70.0, 140.0), gap=hy.floats(1.0, 60.0))
def test_it_is_cool_toward_the_mains_and_rises(
    lower: float, gap: float
) -> None:
    lay = st.layout(P)
    got = st.estimate(lay, lower + gap, lower, COLD).layers_f
    level = st.estimate(lay, lower + gap, lower).layers_f
    assert COLD < got[0] < level[0]
    assert all(b >= a - 1e-9 for a, b in itertools.pairwise(got))


def test_a_probe_at_the_mains_is_level_below() -> None:
    lay = st.layout(P)
    felt = COLD + P.tank.lower_probe_offset_f
    assert st.estimate(lay, 120.0, felt, COLD) == st.estimate(lay, 120.0, felt)


def test_the_compressor_leaves_it_cool_under_the_condenser_alone() -> None:
    lay = st.layout(P)
    idle = st.estimate(lay, 130.0, 120.0, COLD).layers_f
    ran = st.estimate(lay, 130.0, 120.0, COLD, 1.0).layers_f
    assert ran[0] < 80.0
    assert all(t == pytest.approx(ran[4], abs=1.0) for t in ran[2:5])
    assert all(a > b + 5.0 for a, b in zip(ran[2:4], idle[2:4], strict=True))


def test_the_layer_count_does_not_move_the_water() -> None:
    def low_half(layers: int) -> float:
        tank = st.estimate(st.layout(_params(layers)), 135.0, 130.0, COLD)
        heats = tank.heats_f[: layers // 2]
        return temp_f(sum(heats) / len(heats))

    assert low_half(24) == pytest.approx(low_half(12), abs=1.5)


def test_heated_share_grows_in_a_run_and_fades_after_it() -> None:
    def ran(minutes: float, **kw: datetime) -> float:
        since = T0 - timedelta(minutes=minutes)
        return st.heated_share(T0, running=True, since=since, **kw)

    def stopped(minutes: float) -> float:
        at = T0 - timedelta(minutes=minutes)
        return st.heated_share(T0, running=False, stopped_at=at)

    assert (ran(0), ran(20), ran(40), ran(300)) == (0.0, 0.5, 1.0, 1.0)
    assert st.heated_share(T0, running=True) == 1.0
    assert st.heated_share(T0, running=False) == 0.0
    assert stopped(0) == 1.0
    assert 1.0 > stopped(30) > stopped(90) > stopped(600) > 0.0
    # A restart keeps what the run before it left.
    assert ran(1, stopped_at=T0 - timedelta(minutes=5)) == stopped(5)


def _walk(
    at_f: tuple[float, float], loads: sim.Loads, running: bool = False
) -> sim.Scenario:
    return sim.Scenario(
        start=T0,
        horizon=timedelta(hours=2),
        tz="UTC",
        state=sim.HeaterState(
            upper_f=at_f[0], lower_f=at_f[1], compressor_running=running
        ),
        settings=sim.Settings(setpoint_f=140.0, hp_lower_on_f=100.0),
        environment=sim.Environment(ambient_f=62.0, inlet_f=COLD),
        loads=loads,
    )


def test_a_draw_brings_the_cool_water_to_the_lower_probe() -> None:
    """Ten gallons from a tank whose probes agree: the lower probe falls
    several degrees, as recorded, where a tank hot to its bottom hides
    the draw from it."""
    loads = sim.Loads(
        draws=(sim.Draw(at=T0 + timedelta(minutes=5), gallons=10.0),)
    )
    s = _walk((135.0, 135.0), loads)
    level = st.estimate(st.layout(P), 135.0, 135.0).layers_f
    hot = s.model_copy(
        update={"state": s.state.model_copy(update={"layers_f": level})}
    )
    fell = 135.0 - sim.simulate(s, P).points[-1].lower_f
    hid = 135.0 - sim.simulate(hot, P).points[-1].lower_f
    assert fell > hid + 4.0


def test_a_run_just_started_warms_the_probes_later() -> None:
    """The tank a minute into a run is still cool under the lower probe;
    ``running_start`` tells the walk so."""
    s = _walk((125.0, 115.0), sim.Loads(), running=True)
    young = sim.running_start(s, P, T0 - timedelta(minutes=1)).kwargs()
    half = T0 + timedelta(minutes=30)

    def rise(result: sim.SimulationResult) -> float:
        p = min(result.points, key=lambda p: abs(p.at - half))
        return p.lower_f - 115.0

    assert rise(sim.simulate(s, P, **young)) < rise(sim.simulate(s, P)) - 1.0
    given = s.model_copy(
        update={
            "state": s.state.model_copy(
                update={"compressor_running_since": T0 - timedelta(minutes=1)}
            )
        }
    )
    assert sim.simulate(given, P).points == sim.simulate(s, P, **young).points


def _young(minutes: float) -> sim.Scenario:
    s = _walk((125.0, 115.0), sim.Loads(), running=True)
    since = T0 - timedelta(minutes=minutes)
    return s.model_copy(
        update={
            "state": s.state.model_copy(
                update={"compressor_running_since": since}
            )
        }
    )


def test_power_off_adds_no_heat_to_a_run_just_started() -> None:
    s = _young(1.0)
    off = s.model_copy(
        update={"commands": sim.Commands(power=PowerCommand(on=False))}
    )
    on = sim.simulate(s, P).points[0].layers_f
    assert on is not None
    assert sim.simulate(off, P).points[0].layers_f == pytest.approx(on)


def test_the_runs_start_given_is_the_end_states() -> None:
    s = _walk((125.0, 115.0), sim.Loads(), running=True)
    since = T0 - timedelta(minutes=1)
    end = sim.simulate(s, P, running_since=since).end_state
    assert end is not None
    assert end.compressor_running
    assert end.compressor_running_since == since


def test_the_recovery_forecast_reads_the_runs_start() -> None:
    young = sim.next_recovery(_young(1.0), P)
    old = sim.next_recovery(_young(300.0), P)
    assert young.points[-1][0] > old.points[-1][0] + timedelta(minutes=5)


def test_no_water_lies_under_a_probe_at_the_bottom() -> None:
    lay = replace(st.layout(P), lower_probe=0.0)
    assert st.estimate(lay, 130.0, 120.0, COLD).layers_f == pytest.approx(
        st.estimate(lay, 130.0, 120.0).layers_f
    )


def test_readiness_reads_how_long_the_run_has_heated() -> None:
    def gal(minutes: float | None, at: datetime | None) -> float:
        state = (_walk((130.0, 112.0), sim.Loads(), running=True)).state
        if minutes is not None:
            since = T0 - timedelta(minutes=minutes)
            state = state.model_copy(update={"compressor_running_since": since})
        settings = sim.Settings(setpoint_f=140.0)
        return sim.readiness(state, settings, P, at=at).gal

    assert gal(1.0, T0) < gal(300.0, T0) - 5.0
    assert gal(300.0, T0) == gal(None, T0) == gal(1.0, None)


def test_stored_heat_reads_how_far_the_run_has_heated() -> None:
    state = sim.HeaterState(
        upper_f=130.0, lower_f=125.0, compressor_running=True
    )
    young = sim.stored_kwh(P, state, heated=0.0)
    assert (
        young < sim.stored_kwh(P, state) == sim.stored_kwh(P, state, heated=1.0)
    )


def test_a_hold_is_not_heating() -> None:
    """A run 31 min old that held for 30 has heated for one."""
    s = _young(31.0)

    def first(hold: float) -> tuple[float, ...] | None:
        walk = sim.simulate(s, P, start_hold=lambda _off: hold)
        assert walk.end_state is not None
        assert walk.end_state.compressor_running_since == T0 - timedelta(
            minutes=31
        )
        return walk.points[0].layers_f

    assert first(30.0) == pytest.approx(
        sim.simulate(_young(1.0), P).points[0].layers_f
    )
    assert first(0.0) != pytest.approx(first(30.0))
