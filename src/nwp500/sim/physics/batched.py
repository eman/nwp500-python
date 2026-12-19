"""One record walked by many trial tanks at once, in arrays: the
stratified tank (``stratified``) for a fit, which walks the same events
again for every trial of its terms.

What a walk does at each step, when it ends, the air, the hours the
condenser heats, the draws, does not depend on the tank, so an event's
``Schedule`` is made once (``stratified.plan``) and every trial's tank
goes through it. ``errors`` walks each trial through each event, a row
each, all in step: the condenser's heat, the jacket's loss, conduction
and the turnover in arrays, and the few steps with a draw, an element, a
flow or the compressor's stir by ``stratified``'s own operators, a row
at a time.

Each array operator does what its ``stratified`` namesake does to each
row (one tank, its layers the bottom first), in the same order of
arithmetic: the same to the last bit for ``heat``, ``temp``, ``lose``
and ``conduct``, and to a few parts in 1e13 for ``mix``, which pools by
means, not by running sums. A row's arithmetic does not depend on the
rows beside it.

Arrays pay only over many tanks. On one tank's 12 layers an elementwise
operation takes about three times what plain Python does, so ``walk``
stays scalar.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from nwp500.sim.params import CompressorParams, HeaterParams
from nwp500.sim.physics import stratified as st
from nwp500.sim.physics import water
from nwp500.sim.physics.heat_pump import MAP_REF_AIR_F, MAP_REF_WATER_F
from nwp500.sim.units import WATER_BTU_PER_GAL_F

_C0, _C1, _C2, _C3, _C4 = water.BTU_PER_GAL_COEFFS
_, _H1, _H2, _H3, _H4, _H5 = water.HEAT_COEFFS
_A0, _A1, _A2, _A3, _A4, _A5 = water.TEMP_START_COEFFS
_LOW_F, _HIGH_F = water.TEMP_START_SPAN_F
_OFFSET_F = water.HEAT_OFFSET_F
#: ``stratified.conduct``'s share of a gap each explicit step closes.
_CONDUCT_SHARE = 0.5


@dataclass(frozen=True)
class Tanks:
    """Each row's ``Layout``, as the operators read it: each layer's
    loss, BTU/hr·°F (the sides' share, the bottom's and the top's
    added at the ends, as ``stratified.lose`` adds them), the column's
    conductance, BTU/hr·°F, and a layer's gallons and heat per °F."""

    ua: np.ndarray
    conductance: np.ndarray
    layer_gal: np.ndarray
    layer_btu_f: np.ndarray

    @classmethod
    def of(cls, lays: Sequence[st.Layout]) -> Tanks:
        n = {lay.layers for lay in lays}
        if len(n) > 1:
            raise ValueError(f"the tanks' layers differ: {sorted(n)}")
        rows: list[list[float]] = []
        for lay in lays:
            side = lay.ua_btu_hr_f / lay.layers
            ua = [side] * lay.layers
            ua[0] = side + lay.ua_bottom_btu_hr_f
            ua[-1] = side + lay.ua_top_btu_hr_f
            rows.append(ua)
        return cls(
            np.array(rows),
            np.array([lay.conductance_btu_hr_f for lay in lays]),
            np.array([lay.layer_gal for lay in lays]),
            np.array([lay.layer_btu_f for lay in lays]),
        )

    def take(self, rows: np.ndarray) -> Tanks:
        """The tanks of ``rows``, in their order."""
        return Tanks(
            self.ua[rows],
            self.conductance[rows],
            self.layer_gal[rows],
            self.layer_btu_f[rows],
        )


def btu_per_gal(t: np.ndarray) -> np.ndarray:
    """``water.btu_per_gal_f`` of each."""
    return _C0 + t * (_C1 + t * (_C2 + t * (_C3 + t * _C4)))


def heat(t: np.ndarray) -> np.ndarray:
    """``water.heat_f`` of each."""
    return _OFFSET_F + t * (_H1 + t * (_H2 + t * (_H3 + t * (_H4 + t * _H5))))


def _newton(t: np.ndarray, h: np.ndarray) -> np.ndarray:
    at = _OFFSET_F + t * (_H1 + t * (_H2 + t * (_H3 + t * (_H4 + t * _H5))))
    per_f = _C0 + t * (_C1 + t * (_C2 + t * (_C3 + t * _C4)))
    return t - (at - h) * WATER_BTU_PER_GAL_F / per_f


def temp(h: np.ndarray) -> np.ndarray:
    """``water.temp_f`` of each: one Newton step from the fitted start
    inside its span, three outside it."""
    t = _A0 + h * (_A1 + h * (_A2 + h * (_A3 + h * (_A4 + h * _A5))))
    outside = (t < _LOW_F) | (t > _HIGH_F)
    t = _newton(t, h)
    if outside.any():
        for _ in range(2):
            t = np.where(outside, _newton(t, h), t)
    return t


def lose(
    tanks: Tanks, t: np.ndarray, air_f: np.ndarray, hours: np.ndarray
) -> np.ndarray:
    """``stratified.lose``'s layers of each row, its own air and
    hours."""
    mass = tanks.layer_gal[:, None] * btu_per_gal(t)
    a = air_f[:, None]
    out = a + (t - a) * np.exp(-tanks.ua * hours[:, None] / mass)
    return np.where((hours > 0.0)[:, None], out, t)


def conduct(tanks: Tanks, t: np.ndarray, hours: np.ndarray) -> np.ndarray:
    """``stratified.conduct`` of each row over its own hours."""
    n = t.shape[1]
    g = tanks.conductance
    lightest = tanks.layer_gal * np.minimum(
        btu_per_gal(t.max(axis=1)), btu_per_gal(t.min(axis=1))
    )
    rate = g * n / lightest
    steps = np.maximum(1, np.ceil(rate * hours / _CONDUCT_SHARE))
    steps = np.where((hours > 0.0) & (g > 0.0), steps, 0).astype(np.int64)
    k = (g * n * hours / np.maximum(steps, 1))[:, None]
    per_f = tanks.layer_btu_f[:, None]
    h = heat(t)
    zero = np.zeros((len(t), 1))
    for s in range(int(steps.max(initial=0))):
        q = k * (t[:, 1:] - t[:, :-1]) / per_f
        moved = h + np.hstack((q, zero)) - np.hstack((zero, q))
        on = (s < steps)[:, None]
        h = np.where(on, moved, h)
        t = np.where(on, temp(moved), t)
    return t


def mix(t: np.ndarray, h: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """``stratified.mix`` of each row: every inversion pooled to its
    mean heat. The pools are the least squares rise from the bottom
    (``mix``'s pool-adjacent-violators), each layer's the largest, over
    the pools' feet at or below it, of the smallest mean up from that
    foot to a top at or above it. A layer left alone keeps its
    temperature and heat exactly."""
    unstable = (t[:, 1:] < t[:, :-1]).any(axis=1)
    if not unstable.any():
        return t, h
    rows = np.flatnonzero(unstable)
    x = h[rows]
    n = x.shape[1]
    sums = np.concatenate((np.zeros((len(rows), 1)), np.cumsum(x, axis=1)), 1)
    a: np.ndarray = np.arange(n)
    width: np.ndarray = (a[None, :] - a[:, None] + 1).astype(np.float64)
    # means[r, a, b]: the mean heat of layers a to b, b at or above a.
    means = (sums[:, None, 1:] - sums[:, :-1, None]) / np.where(
        width > 0, width, 1.0
    )
    means[:, a, a] = x
    means = np.where(width > 0, means, np.inf)
    # The smallest mean from each foot a to a top at or above each b.
    low = np.minimum.accumulate(means[:, :, ::-1], axis=2)[:, :, ::-1]
    low = np.where(width > 0, low, -np.inf)
    pooled = low.max(axis=1)
    alone = pooled == x
    temps = np.where(alone, t[rows], temp(pooled))
    heats = np.where(alone, x, heat(temps))
    t = t.copy()
    h = h.copy()
    t[rows] = temps
    h[rows] = heats
    return t, h


def reheat(
    t: np.ndarray, h0: np.ndarray, h: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """``stratified._reheated`` of each row: the layers' heats moved
    from ``h0`` to ``h``, each no cooler (warmer) than it was where its
    heat rose (fell), then mixed."""
    moved = temp(h)
    moved = np.where(h > h0, np.maximum(moved, t), np.minimum(moved, t))
    temps = np.where(h == h0, t, moved)
    heats = np.where(h == h0, h0, heat(temps))
    return mix(temps, heats)


def add_heat(
    tanks: Tanks, t: np.ndarray, btu: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """``stratified.add_heat`` of each row, its own heat by layer, BTU."""
    h0 = heat(t)
    return reheat(t, h0, h0 + btu / tanks.layer_btu_f[:, None])


def settle(
    tanks: Tanks, t: np.ndarray, air_f: np.ndarray, hours: np.ndarray
) -> np.ndarray:
    """The end of each of ``stratified.walk``'s steps, each row's own:
    the jacket's loss, conduction, then any inversion turned over."""
    t = conduct(tanks, lose(tanks, t, air_f, hours), hours)
    t, _ = mix(t, heat(t))
    if not np.isfinite(t).all():
        raise ValueError("layers must be finite")
    return t


def heat_btu_h(
    c: CompressorParams, air_f: np.ndarray, water_f: np.ndarray
) -> np.ndarray:
    """``heat_pump.heat_btu_h`` of each."""
    a, w = air_f - MAP_REF_AIR_F, water_f - MAP_REF_WATER_F
    q = (
        c.heat_btu_h
        + c.heat_btu_h_per_air_f * a
        + c.heat_btu_h_per_water_f * w
        + c.heat_btu_h_per_air_water_f * a * w
    )
    if c.cold_air_heat_below_f is None:
        return q
    return np.where(
        air_f < c.cold_air_heat_below_f, q + c.cold_air_heat_btu_h, q
    )


# ── an event's schedule, and the trials walked through it ──


@dataclass(frozen=True, kw_only=True, eq=False)
class Schedule:
    """An event as every trial's tank goes through it: the probes'
    readings it begins from, its ``steps``, and what it is read
    against."""

    #: The upper and the lower probe's, and the mains under them
    #: (``stratified.estimate``'s ``cold_f``).
    begin: tuple[float, float, float | None]
    hours: np.ndarray
    air_f: np.ndarray
    heat_h: np.ndarray
    #: The steps ``stratified``'s own operators take part in, by place:
    #: before the condenser's heat (a draw, the stir) and after it (an
    #: element, a flow).
    before: Mapping[int, st.Planned]
    after: Mapping[int, st.Planned]
    #: The probes' readings the tank is corrected to before a step, in
    #: turn (``stratified.assimilate``).
    fixes: Mapping[int, tuple[tuple[float, float], ...]]
    #: The step the event starts at, its replay's before it.
    first: int
    #: Each observation's place among the event's step ends (the start
    #: the first), how far on to the next, and the probes' readings.
    place: np.ndarray
    onward: np.ndarray
    observed: np.ndarray
    valve: tuple[float, float]
    undiluted_share: float

    def __len__(self) -> int:
        return len(self.hours)

    @classmethod
    def of(
        cls,
        *,
        begin: tuple[float, float, float | None],
        steps: Sequence[st.Planned],
        fixes: Mapping[int, tuple[tuple[float, float], ...]],
        first: int,
        start: datetime,
        observed: Sequence[tuple[datetime, float, float]],
        valve: tuple[float, float],
        undiluted_share: float,
    ) -> Schedule:
        """The schedule of ``steps``, the event's own from ``first`` on,
        at ``start``; its ``observed`` read linearly between the steps'
        ends."""
        path = [start, *(s.end for s in steps[first:])]
        place: list[int] = []
        onward: list[float] = []
        for t, _, _ in observed:
            k = min(max(bisect_right(path, t) - 1, 0), len(path) - 2)
            f = (t - path[k]) / (path[k + 1] - path[k])
            place.append(k)
            onward.append(min(max(f, 0.0), 1.0))
        return cls(
            begin=begin,
            hours=np.array([s.hours for s in steps]),
            air_f=np.array([s.air_f for s in steps]),
            heat_h=np.array([s.heat_h for s in steps]),
            before={k: s for k, s in enumerate(steps) if s.draws or s.stirs},
            after={k: s for k, s in enumerate(steps) if s.elements or s.flows},
            fixes=dict(fixes),
            first=first,
            place=np.array(place),
            onward=np.array(onward),
            observed=np.array([(u, lo) for _, u, lo in observed]),
            valve=valve,
            undiluted_share=undiluted_share,
        )

    def enter(
        self, lay: st.Layout, state: st.TankState, step: st.Planned
    ) -> st.TankState:
        """``state`` after the draws ``step`` starts with and the
        compressor's stir."""
        for d in step.draws:
            valve = st.NO_VALVE if d.undiluted else self.valve
            state = st.draw(
                lay, state, d.gal, d.inflow_f, valve, self.undiluted_share
            ).state
        return st.stir(lay, state) if step.stirs else state


def _rises(lay: st.Layout, zone: st.Zone) -> bool:
    """Whether the ``zone`` element's heat goes up as a plume
    (``stratified.rise``), not into its layer."""
    return zone == "upper" and lay.upper_plume_excess_f > 0.0


def _through(
    lay: st.Layout, state: st.TankState, step: st.Planned
) -> st.TankState:
    """``state`` after ``step``'s plumes and its flows."""
    for zone, q in step.elements:
        if _rises(lay, zone):
            gal = st.plume_gal(lay, state, zone, q)
            state = st.rise(lay, state, zone, q, gal)
    for f, gal in step.flows:
        state = st.flow(lay, state, gal, f.inflow_at(state.layers_f[-1])).state
    return state


class _Probes:
    """Each row's probes: ``stratified.observe`` and ``assimilate``."""

    def __init__(self, lays: Sequence[st.Layout]) -> None:
        self.upper = np.array([lay.upper_weights for lay in lays])
        self.lower = np.array([lay.lower_weights for lay in lays])
        self.offset = np.array([lay.lower_probe_offset_f for lay in lays])
        self.lean = np.array([st.lean(lay) for lay in lays])

    def read(self, t: np.ndarray, rows: np.ndarray) -> np.ndarray:
        """What each of ``rows``' two probes read off ``t``."""
        at = t[rows]
        upper = (self.upper[rows] * at).sum(axis=1)
        lower = (self.lower[rows] * at).sum(axis=1) + self.offset[rows]
        return np.stack((upper, lower), axis=1)

    def correct(
        self, t: np.ndarray, rows: np.ndarray, to: np.ndarray
    ) -> np.ndarray:
        """``rows`` of ``t`` corrected to the readings ``to``, mixed."""
        off = to - self.read(t, rows)
        upper, lower = off[:, :1], off[:, 1:]
        moved = t[rows] + lower + (upper - lower) * self.lean[rows]
        return mix(moved, heat(moved))[0]


def errors(
    trials: Sequence[HeaterParams], events: Sequence[Schedule]
) -> list[list[tuple[tuple[float, ...], tuple[float, ...]]]]:
    """Each trial's errors on each event, predicted less observed, the
    upper probe's and the lower's: ``tank_fit.errors``' to rounding.
    ``trials`` differ in their ``tank`` and ``loss`` alone."""
    if not trials or not events:
        return [[] for _ in trials]
    lays = [st.layout(p) for p in trials]
    n_events = len(events)
    # A row is an event of a trial: the trials' events in turn.
    row_lay = [lay for lay in lays for _ in events]
    event = np.tile(np.arange(n_events), len(lays))
    n_rows = len(event)
    tanks, probes = Tanks.of(row_lay), _Probes(row_lay)
    weights = np.array([lay.condenser_weights for lay in row_lay])
    c = trials[0].compressor
    water_lo, water_hi = lays[0].map_water_f or (-np.inf, np.inf)
    lengths = np.array([len(e) for e in events])
    first = np.array([e.first for e in events])
    last = int(lengths.max())

    def padded(of: Sequence[np.ndarray]) -> np.ndarray:
        out = np.zeros((n_events, last))
        for row, a in zip(out, of, strict=True):
            row[: len(a)] = a
        return out

    hours = padded([e.hours for e in events])
    air = padded([e.air_f for e in events])
    heat_h = padded([e.heat_h for e in events])
    map_air = np.clip(air, *(lays[0].map_air_f or (-np.inf, np.inf)))
    t = np.array(
        [
            st.mix(st.estimate(lay, *events[e].begin)).layers_f
            for lay, e in zip(row_lay, event.tolist(), strict=True)
        ]
    )
    # What the probes read at each end of the event's own steps.
    seen = np.zeros((n_rows, int((lengths - first).max()) + 1, 2))
    for k in range(last + 1):
        for j, e in enumerate(events):
            for to in e.fixes.get(k, ()):
                rows = np.arange(j, n_rows, n_events)
                t[rows] = probes.correct(t, rows, np.array([to]))
        ends = np.flatnonzero((first[event] <= k) & (k <= lengths[event]))
        if len(ends):
            seen[ends, k - first[event[ends]]] = probes.read(t, ends)
        live = np.flatnonzero(lengths[event] > k)
        if not len(live):
            break
        for j, e in enumerate(events):
            if (step := e.before.get(k)) is not None:
                for r in range(j, n_rows, n_events):
                    state = st.TankState(tuple(t[r].tolist()))
                    t[r] = e.enter(row_lay[r], state, step).layers_f
        # The heat into the layers goes in at once, then mixes: the
        # condenser's and that of the elements with no plume.
        btu = np.zeros_like(t)
        on = live[heat_h[event[live], k] != 0.0]
        if len(on):
            at = event[on]
            w = weights[on]
            water_f = np.clip((w * t[on]).sum(axis=1), water_lo, water_hi)
            q = heat_btu_h(c, map_air[at, k], water_f) * heat_h[at, k]
            btu[on] = q[:, None] * w
        for j, e in enumerate(events):
            if (step := e.after.get(k)) is not None:
                for zone, heated in step.elements:
                    for r in range(j, n_rows, n_events):
                        if not _rises(row_lay[r], zone):
                            btu[r] += st.element_heat(row_lay[r], zone, heated)
        on = np.flatnonzero(btu.any(axis=1))
        if len(on):
            t[on], _ = add_heat(tanks.take(on), t[on], btu[on])
        for j, e in enumerate(events):
            if (step := e.after.get(k)) is not None:
                for r in range(j, n_rows, n_events):
                    state = st.TankState(tuple(t[r].tolist()))
                    t[r] = _through(row_lay[r], state, step).layers_f
        at = event[live]
        t[live] = settle(tanks.take(live), t[live], air[at, k], hours[at, k])
    out: list[list[tuple[tuple[float, ...], tuple[float, ...]]]] = []
    for i in range(len(lays)):
        found: list[tuple[tuple[float, ...], tuple[float, ...]]] = []
        for j, e in enumerate(events):
            path = seen[i * n_events + j]
            a, b = path[e.place], path[e.place + 1]
            off = a + (b - a) * e.onward[:, None] - e.observed
            found.append((tuple(off[:, 0].tolist()), tuple(off[:, 1].tolist())))
        out.append(found)
    return out
