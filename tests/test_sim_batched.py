"""The tank fit's array walk (``physics.batched``) against the scalar one
(``stratified``, ``tank_fit.errors``): operator by operator, and over
events with every kind of step in them."""

import pickle
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as hst

from nwp500.sim import default_params
from nwp500.sim import tank_fit as tf
from nwp500.sim.defaults import site_example_params
from nwp500.sim.params import LossParams, TankParams
from nwp500.sim.physics import batched
from nwp500.sim.physics import stratified as st
from nwp500.sim.physics.heat_pump import heat_btu_h

T0 = datetime(2026, 3, 2, 0, 0, tzinfo=UTC)
PARAMS = replace(
    default_params(),
    tank=TankParams(),
    loss=LossParams(),
    circulation=site_example_params().circulation,
)
#: Trials a fit could ask for: each term of the tank's moved.
TRIALS = [
    PARAMS,
    tf.with_terms(PARAMS, (2.0, 3.0, 1.5, 0.6, 0.3, 4.0, 0.5, 0.8, 3.0, 4.0)),
    tf.with_terms(PARAMS, (6.0, 0.0, 9.0, 8.0, 0.1, 0.0, -2.0, 0.9, 0.0, 0.0)),
    tf.with_terms(PARAMS, (0.2, 0.9), tf.CONDENSER_TERMS),
]
MINUTES = 40 * 60

layers = hst.lists(
    hst.floats(35.0, 170.0), min_size=PARAMS.tank.layers, max_size=12
)


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _record() -> tf.TankRecord:
    """Two compressor runs, one in air cold enough for its fan and heat
    to change, both elements, circulation, draws and a probe gap."""
    m = np.arange(MINUTES)
    upper = 133.0 + 5.0 * np.sin(m / 300.0)
    lower = 118.0 + 12.0 * np.sin(m / 240.0)
    lower[500:540] = np.nan
    return tf.TankRecord(
        start=T0,
        upper_f=upper,
        lower_f=lower,
        air_f=58.0 + 12.0 * np.cos(m / 200.0),
        compressor=((610, 745), (751, 800), (1500, 1653)),
        # The first run overlaps the compressor's.
        element=((640, 671), (900, 931), (1700, 1722)),
        lower_element=((655, 671), (912, 931)),
        circulating=((300, 317), (1005, 1010), (1600, 1633)),
        draws=(
            (_at(6.21), 11.0),
            (_at(10.4), 3.0),
            (_at(10.4), 1.5),
            (_at(26.0), 25.0),
        ),
    )


def _coasts() -> list[tf.Coast]:
    def coast(a: float, b: float, **acts: object) -> tf.Coast:
        return tf.Coast(
            start=_at(a),
            end=_at(b),
            upper_f=136.0,
            lower_f=112.0,
            air=((_at(a), 66.0), (_at(a + 0.6), 47.0)),
            observed=tuple(
                (_at(a + (b - a) * f), 130.0, 110.0)
                for f in (0.013, 0.2, 0.55, 0.999, 1.0)
            ),
            **acts,  # type: ignore[arg-type]
        )

    return [
        coast(13.0, 17.5),
        coast(30.0, 33.0, draws=((_at(30.0), 6.0), (_at(31.13), 9.0))),
        coast(27.0, 29.0, compressor=(_at(27.0), _at(27.06), _at(28.7))),
        coast(
            36.1,
            38.0,
            flowing=(
                st.Flowing(
                    start=_at(36.5), end=_at(36.9), gpm=2.0, inflow_f=None
                ),
                st.Flowing(
                    start=_at(37.0), end=_at(37.2), gpm=1.0, inflow_f=90.0
                ),
            ),
        ),
        # Before the record's first hours: nothing to replay.
        coast(-5.0, -3.0),
    ]


def _worst(a: list[list[tf.Found]], b: list[list[tf.Found]]) -> float:
    return max(
        abs(x - y)
        for of_a, of_b in zip(a, b, strict=True)
        for ea, eb in zip(of_a, of_b, strict=True)
        for pa, pb in zip(ea, eb, strict=True)
        for x, y in zip(pa, pb, strict=True)
    )


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("plume", [0.0, None])
def test_the_trials_errors_are_the_scalar_walks(
    recorded: bool, plume: float | None
) -> None:
    trials = TRIALS
    if plume is not None:
        trials = [
            replace(p, tank=replace(p.tank, upper_plume_excess_f=plume))
            for p in TRIALS
        ]
    record = _record() if recorded else None
    coasts = _coasts()
    events = [tf.schedule(trials[0], record, c) for c in coasts]
    if recorded:
        kinds = [s for e in events for s in (*e.before.values(),)]
        assert any(s.draws for s in kinds) and any(s.stirs for s in kinds)
        zones = {
            z for e in events for s in e.after.values() for z, _ in s.elements
        }
        assert zones == {"upper", "lower"}
        both = {
            z
            for e in events
            for k, s in e.after.items()
            if e.heat_h[k]
            for z, _ in s.elements
        }
        assert both == {"upper", "lower"}
    want = [[tf.errors(p, record, c) for c in coasts] for p in trials]
    assert _worst(batched.errors(trials, events), want) < 1e-9


def test_a_row_does_not_read_the_rows_beside_it() -> None:
    events = [tf.schedule(PARAMS, _record(), c) for c in _coasts()]
    whole = batched.errors(TRIALS, events)
    for i, p in enumerate(TRIALS):
        for j, e in enumerate(events):
            assert _worst([[whole[i][j]]], batched.errors([p], [e])) < 1e-11


def test_a_schedule_is_the_same_for_every_trial() -> None:
    record, coast = _record(), _coasts()[2]
    a, b = (tf.schedule(p, record, coast) for p in TRIALS[:2])
    assert (a.begin, a.fixes, a.first) == (b.begin, b.fixes, b.first)
    assert (a.before, a.after) == (b.before, b.after)
    for name in ("hours", "air_f", "heat_h", "place", "onward"):
        assert np.array_equal(getattr(a, name), getattr(b, name)), name


def test_a_pool_gives_what_one_batch_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Events split among workers come back in their order, and a worker
    process can take them."""
    monkeypatch.setattr(tf, "_WORKER_ROWS", 4)
    monkeypatch.setattr(tf.os, "process_cpu_count", lambda: 3)
    events = [tf.schedule(PARAMS, _record(), c) for c in _coasts()]
    sent = pickle.loads(pickle.dumps(events))  # noqa: S301
    with ThreadPoolExecutor(3) as pool:
        got = tf._walked(pool.map, TRIALS, sent)
    assert _worst(got, batched.errors(TRIALS, events)) < 1e-11


def test_a_fit_starts_from_inside_its_bounds() -> None:
    """A start outside a term's bounds is moved onto them before
    anything reads it."""
    start = replace(PARAMS, loss=replace(PARAMS.loss, ua_side_btu_hr_f=-1.0))
    got = tf.fit(start, None, _coasts()[:1], max_evaluations=1)
    assert got.terms["ua_side_btu_hr_f"] >= 0.0


def test_a_fit_takes_only_the_tanks_terms() -> None:
    with pytest.raises(ValueError, match="terms"):
        tf.fit(
            PARAMS,
            None,
            _coasts(),
            terms=(("compressor", "heat_btu_h", 0.0, 9e3, 1.0),),
        )


@given(hst.lists(layers, min_size=1, max_size=5))
def test_mix_pools_as_the_scalar_does(rows: list[list[float]]) -> None:
    t = np.array(rows)
    got, heats = batched.mix(t, batched.heat(t))
    want = [st.mix(st.TankState(tuple(r))).layers_f for r in rows]
    assert np.abs(got - np.array(want)).max() < 1e-10
    assert np.abs(heats - batched.heat(got)).max() < 1e-10


@given(layers, hst.floats(20.0, 110.0), hst.floats(0.0, 2.0))
def test_a_step_ends_as_the_scalar_does(
    row: list[float], air: float, hours: float
) -> None:
    lays = [st.layout(p) for p in TRIALS]
    t = np.array([row] * len(lays))
    n = len(lays)
    got = batched.settle(
        batched.Tanks.of(lays), t, np.full(n, air), np.full(n, hours)
    )
    for lay, out in zip(lays, got, strict=True):
        state, _ = st.lose(lay, st.TankState(tuple(row)), air, hours)
        want = st.mix(st.conduct(lay, state, hours)).layers_f
        assert np.abs(out - np.array(want)).max() < 1e-9


@given(hst.floats(20.0, 110.0), hst.floats(40.0, 150.0))
def test_the_heat_map_is_the_scalar_one(air: float, water: float) -> None:
    c = PARAMS.compressor
    for c in (c, replace(c, cold_air_heat_below_f=59.0)):
        got = batched.heat_btu_h(c, np.array([air]), np.array([water]))
        assert got[0] == pytest.approx(heat_btu_h(c, air, water), rel=1e-12)
