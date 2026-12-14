"""Linear terms around a walk, for a caller choosing a heater program by
linear or mixed-integer programming over slots (``api.linearize``).

A walk is a chain of steps, each a function of the tank at its start
(``TankPhysics.step``, under what heated it there,
``Simulation.running``): what heats over a step, the draws at its
start and the flows over it are the walk's, whatever the tank. Heat
added to, or withheld from, the tank in a slot is walked through those
steps from the walk's own layers, with the heater's runs held as
walked, spread evenly over the slot's steps and put in as its source
puts it in: the condenser's over the layers it wraps, an element's in
its layer (the upper one's by its plume). The heater does not answer
it here: a program the solver chooses is walked again, and the terms
taken again around that walk.

A slope is the walk of ``PROBE_KWH`` added, not a sum of each layer's:
the layers turn over where a warmer one lies under a cooler, so heat
under a mixed block spreads through all of it, and how the tank moves
depends on where the heat goes. ``breakpoints_kwh`` walks more heat
added, or some withheld, in each slot to every read after it: the
response over a range, which a slope cannot see where it is one-sided
or flat, as at a window the walk has run out by.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Literal

from nwp500.sim.params import HeaterParams
from nwp500.sim.physics import stratified as st
from nwp500.sim.physics.heat_pump import heat_btu_h, power_w
from nwp500.sim.result import SimulationResult
from nwp500.sim.tank_physics import Running, TankPhysics
from nwp500.sim.units import BTU_PER_WH

#: What heat can be added by: the compressor (its condenser) and each
#: element, by zone.
Source = Literal["compressor", "upper_element", "lower_element"]
SOURCES: tuple[Source, ...] = ("compressor", "upper_element", "lower_element")
#: The heat a slope is walked with, kWh.
PROBE_KWH = 0.01

_BTU_PER_KWH = BTU_PER_WH * 1000.0

_Op = Callable[[st.TankState], tuple[st.TankState, st.Books]]


@dataclass(frozen=True)
class SlotTerms:
    """One slot's terms, ``start`` to ``end``."""

    start: datetime
    end: datetime
    #: What each source puts into the tank running the whole slot, kWh,
    #: and the electricity it takes: the compressor's map at the air
    #: and the condenser's water at the slot's start, as the walk reads
    #: it (held to the map's envelope), no start's hold; an element its
    #: rating.
    heat_kwh: Mapping[str, float]
    input_kwh: Mapping[str, float]
    #: The walk's standby loss over the slot, kWh.
    loss_kwh: float
    #: The slot's loss more for each kWh more in the tank at its start,
    #: put in by each source (kWh per kWh).
    dloss_dheat: Mapping[str, float]
    #: The tank's heat at the slot's start, kWh, from where the water's
    #: heat reads 0 °F (``stratified.energy_btu``).
    heat_kwh_total: float


@dataclass(frozen=True)
class ReadTerms:
    """The tank at a read instant ``at``, and what heat added before it
    makes of it."""

    at: datetime
    #: As walked: the deliverable gallons (``stratified.deliverable_gal``,
    #: not rounded; ``math.inf`` where the tank never drains) and the
    #: water leaving the top, °F.
    deliverable_gal: float
    top_f: float
    #: Their change for each kWh added by each source in each slot,
    #: ``slots``' order (``PROBE_KWH`` walked); 0 for a slot at or after
    #: the read, and where the gallons are unlimited.
    d_deliverable_gal: Mapping[str, tuple[float, ...]]
    d_top_f: Mapping[str, tuple[float, ...]]
    #: Walked with each of ``Linearization.breakpoints_kwh`` added by
    #: each source in each slot: ``response_gal[source][slot][k]``.
    response_gal: Mapping[str, tuple[tuple[float, ...], ...]]
    response_top_f: Mapping[str, tuple[tuple[float, ...], ...]]


@dataclass(frozen=True)
class Linearization:
    """A walk's linear terms (``api.linearize``)."""

    slot: timedelta
    sources: tuple[str, ...]
    breakpoints_kwh: tuple[float, ...]
    slots: tuple[SlotTerms, ...]
    reads: tuple[ReadTerms, ...]
    #: What a compressor start costs in wear, USD
    #: (``CompressorParams.start_wear_usd``), for a program to charge on
    #: each start it decides; None: not priced.
    start_wear_usd: float | None
    #: The same for an element start (``ElementParams.start_wear_usd``).
    element_start_wear_usd: float | None
    #: The walk they were taken around.
    result: SimulationResult = field(repr=False, compare=False)


def inject(
    lay: st.Layout, state: st.TankState, source: str, btu: float
) -> st.TankState:
    """``state`` with ``btu`` put in by ``source`` (taken out, less
    than 0), as the walk puts its heat in: the condenser's over the
    layers it wraps, an element's into its layer, the upper element's
    by its plume (``stratified.rise``)."""
    if source == "compressor":
        return st.add_heat(lay, state, st.condenser_heat(lay, btu))
    zone: st.Zone = "upper" if source == "upper_element" else "lower"
    if zone == "upper" and btu > 0.0 and lay.upper_plume_excess_f > 0.0:
        return st.rise(
            lay, state, zone, btu, st.plume_gal(lay, state, zone, btu)
        )
    return st.add_heat(lay, state, st.element_heat(lay, zone, btu))


def _within(value: float, bounds: tuple[float, float] | None) -> float:
    if bounds is None:
        return value
    return min(max(value, bounds[0]), bounds[1])


def _index(times: Sequence[datetime], at: datetime) -> int:
    """The path's element in force at ``at``, before anything taken
    there: the first at that instant, else the last before it."""
    k = bisect_left(times, at)
    if k < len(times) and times[k] == at:
        return k
    return k - 1


@dataclass(frozen=True)
class _Walk:
    """A walk as steps: its tanks, each step as a function of the tank
    (``ops[k]`` from ``tanks[k]`` to ``tanks[k + 1]``), and the
    instants they start at."""

    tanks: list[st.TankState]
    ops: list[_Op]
    times: list[datetime]

    @classmethod
    def of(
        cls,
        result: SimulationResult,
        physics: TankPhysics,
        draws: Sequence[tuple[datetime, float, bool]],
        cuts: Sequence[datetime] = (),
    ) -> _Walk:
        """``result``'s steps on ``physics``: each from a point to the
        next under what heated the tank there, the draws at an instant
        taken by the first step from it, and a step with one of
        ``cuts`` inside it walked as two, the tank between them walked
        to it. The tanks are the steps walked in turn from the walk's
        first: the walk's own, where nothing is cut, and on a chain
        with a step cut, the chain's."""
        sim = result.simulation
        points = sim.points
        if len(sim.running) != len(points):
            raise ValueError(
                "the result does not carry its steps: walk it with api.simulate"
            )
        if any(p.layers_f is None for p in points):
            raise ValueError("the walk's points carry no layers")
        marks = sorted(set(cuts))
        tanks = [st.TankState(tuple(points[0].layers_f or ()))]
        ops: list[_Op] = []
        times: list[datetime] = []
        for k in range(len(points) - 1):
            a, b = points[k].at, points[k + 1].at
            first = k == 0 or points[k - 1].at != a
            running = sim.running[k + 1] or Running()
            inside = marks[bisect_right(marks, a) : bisect_left(marks, b)]
            ends = [a, *inside, b]
            for j in range(len(ends) - 1):
                op = physics.step(
                    ends[j],
                    ends[j + 1],
                    running,
                    draws if first and j == 0 else (),
                )
                times.append(ends[j])
                ops.append(op)
                tanks.append(op(tanks[-1])[0])
        times.append(points[-1].at)
        return cls(tanks, ops, times)


def linearize(
    result: SimulationResult,
    physics: TankPhysics,
    params: HeaterParams,
    draws: Sequence[tuple[datetime, float, bool]],
    inlet_on: Callable[[datetime], float],
    *,
    slot: timedelta,
    sources: Sequence[str],
    reads: Sequence[datetime] | None,
    breakpoints_kwh: Sequence[float],
) -> Linearization:
    """``result``'s terms (``api.linearize``) on the ``physics`` it was
    walked on, the draws as it took them (``(at, gal, undiluted)``) and
    the mains at each read (``inlet_on``)."""
    if slot <= timedelta(0):
        raise ValueError(f"a slot is longer than nothing: {slot}")
    unknown = [s for s in sources if s not in SOURCES]
    if unknown or not sources:
        raise ValueError(f"sources are some of {SOURCES}: {list(sources)}")
    srcs = tuple(dict.fromkeys(sources))
    lay = physics.layout
    instants = (
        [max(w.start, result.start) for w in result.windows]
        if reads is None
        else list(reads)
    )
    for at in instants:
        if not result.start <= at <= result.until:
            raise ValueError(
                f"a read at {at.isoformat()} is outside the walk "
                f"({result.start.isoformat()} to {result.until.isoformat()})"
            )
    # The slots; the walk's steps cut at their edges and at the reads,
    # so each step is in one slot and each read at a step's start.
    edges: list[tuple[datetime, datetime]] = []
    t = result.start
    while t < result.until:
        edges.append((t, min(t + slot, result.until)))
        t += slot
    walk = _Walk.of(
        result, physics, draws, [a for a, _ in edges] + list(instants)
    )
    times = walk.times
    n = len(walk.ops)
    d = params.draw
    valve = (d.delivery_intercept_f, d.delivery_slope)

    def read(state: st.TankState, inlet_f: float) -> tuple[float, float]:
        mixed = st.mix(state)
        gal = st.deliverable_gal(
            lay,
            mixed,
            params.readiness.line_f,
            inlet_f,
            valve,
            d.undiluted_share,
        )
        return gal, mixed.layers_f[-1]

    # The steps starting in each slot, each's share of the slot's heat
    # by the time it spans.
    steps: list[list[int]] = [[] for _ in edges]
    for k in range(n):
        i = int((times[k] - result.start) / slot)
        if 0 <= i < len(edges):
            steps[i].append(k)
    shares: list[dict[int, float]] = []
    for ks in steps:
        span = {k: (times[k + 1] - times[k]).total_seconds() for k in ks}
        total = sum(span.values())
        shares.append(
            {k: x / total for k, x in span.items() if x > 0.0}
            if total > 0.0
            else {}
        )

    at_index = [_index(times, at) for at in instants]
    inlets = [inlet_on(at) for at in instants]
    walked = [
        read(walk.tanks[k], f) for k, f in zip(at_index, inlets, strict=True)
    ]
    by_index: dict[int, list[int]] = {}
    for r, k in enumerate(at_index):
        by_index.setdefault(k, []).append(r)
    last = max(at_index, default=0)

    def added(i: int, source: str, kwh: float) -> list[tuple[float, float]]:
        """The reads walked with ``kwh`` added by ``source`` in slot
        ``i``: a read at or before the slot's first step as walked."""
        got = list(walked)
        share = shares[i]
        if kwh == 0.0 or not share:
            return got
        k0 = steps[i][0]
        state = walk.tanks[k0]
        for k in range(k0, last):
            part = share.get(k)
            if part is not None:
                state = inject(lay, state, source, kwh * part * _BTU_PER_KWH)
            state = walk.ops[k](state)[0]
            for r in by_index.get(k + 1, ()):
                got[r] = read(state, inlets[r])
        return got

    slot_terms: list[SlotTerms] = []
    for (start, end), ks in zip(edges, steps, strict=True):
        x = walk.tanks[ks[0] if ks else max(_index(times, start), 0)]
        hours = (end - start).total_seconds() / 3600.0
        air = _within(physics.ambient.at(start), lay.map_air_f)
        water = _within(st.condenser_water_f(lay, x), lay.map_water_f)
        loss = 0.0
        for k in ks:
            loss += walk.ops[k](walk.tanks[k])[1].loss_btu
        heat: dict[str, float] = {}
        taken: dict[str, float] = {}
        dloss: dict[str, float] = {}
        for s in srcs:
            if s == "compressor":
                heat[s] = (
                    heat_btu_h(params.compressor, air, water)
                    * hours
                    / _BTU_PER_KWH
                )
                taken[s] = (
                    power_w(params.compressor, air, water) * hours / 1000.0
                )
            else:
                heat[s] = taken[s] = params.element.element_w * hours / 1000.0
            # The slot walked with the probe's heat in at its start.
            state = inject(lay, x, s, PROBE_KWH * _BTU_PER_KWH)
            more = 0.0
            for k in ks:
                state, books = walk.ops[k](state)
                more += books.loss_btu
            dloss[s] = (more - loss) / _BTU_PER_KWH / PROBE_KWH
        slot_terms.append(
            SlotTerms(
                start=start,
                end=end,
                heat_kwh=MappingProxyType(heat),
                input_kwh=MappingProxyType(taken),
                loss_kwh=loss / _BTU_PER_KWH,
                dloss_dheat=MappingProxyType(dloss),
                heat_kwh_total=st.energy_btu(lay, x) / _BTU_PER_KWH,
            )
        )

    points_kwh = tuple(float(b) for b in breakpoints_kwh)
    # Per read, source and slot: the slope's pair, and each breakpoint's.
    slopes: list[dict[str, list[tuple[float, float]]]] = [
        {s: [] for s in srcs} for _ in instants
    ]
    walks: list[dict[str, list[list[tuple[float, float]]]]] = [
        {s: [] for s in srcs} for _ in instants
    ]
    for i, (start, _) in enumerate(edges):
        for s in srcs:
            probe = added(i, s, PROBE_KWH)
            at_points = [added(i, s, b) for b in points_kwh]
            for r, (gal, top) in enumerate(walked):
                if start >= instants[r]:
                    # Heat added at or after the read does not reach it,
                    # though the step it shares began before.
                    probe[r] = walked[r]
                    for one in at_points:
                        one[r] = walked[r]
                pg, pt = probe[r]
                both = math.isfinite(pg) and math.isfinite(gal)
                slope_gal = (pg - gal) / PROBE_KWH if both else 0.0
                slopes[r][s].append((slope_gal, (pt - top) / PROBE_KWH))
                walks[r][s].append([one[r] for one in at_points])

    out: list[ReadTerms] = []
    for r, at in enumerate(instants):
        out.append(
            ReadTerms(
                at=at,
                deliverable_gal=walked[r][0],
                top_f=walked[r][1],
                d_deliverable_gal=MappingProxyType(
                    {s: tuple(g for g, _ in slopes[r][s]) for s in srcs}
                ),
                d_top_f=MappingProxyType(
                    {s: tuple(f for _, f in slopes[r][s]) for s in srcs}
                ),
                response_gal=MappingProxyType(
                    {
                        s: tuple(tuple(g for g, _ in bs) for bs in walks[r][s])
                        for s in srcs
                    }
                ),
                response_top_f=MappingProxyType(
                    {
                        s: tuple(tuple(f for _, f in bs) for bs in walks[r][s])
                        for s in srcs
                    }
                ),
            )
        )
    return Linearization(
        slot=slot,
        sources=srcs,
        breakpoints_kwh=points_kwh,
        slots=tuple(slot_terms),
        reads=tuple(out),
        start_wear_usd=params.compressor.start_wear_usd,
        element_start_wear_usd=params.element.start_wear_usd,
        result=result,
    )
