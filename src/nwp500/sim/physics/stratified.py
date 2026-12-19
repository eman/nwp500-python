"""The tank as stacked layers of water, the bottom first, each mixed
within itself: the stratified tank of HPWHsim, in scalar Python.

A ``TankState`` is the layers' temperatures; a ``Layout`` is the tank
they fill (``layout`` reads it from ``HeaterParams``): its volume,
where the probes read, where the elements and the condenser heat, and
its losses. Heights are shares of the volume from the bottom.

Every operator conserves energy, to rounding, and none takes a layer
past what drives it:

- ``mix``: an inversion (a layer warmer than the one above) turns over
  at once, pooling the layers to their mean (pool-adjacent-violators);
- ``lose``: each layer relaxes toward the air, exactly, through its
  share of the sides' UA, the bottom layer through the bottom's too and
  the top layer through the top's, so nothing cools below the air;
- ``conduct``: conduction and the slow mixing between neighbours, sub-
  stepped so no layer passes its neighbours (the maximum principle);
- ``add_heat``: heat into layers, then ``mix``, so heat put in low
  rises to where it belongs;
- ``rise``: the upper element's heat as its plume: the water it heats
  leaves the element's layer and rises to where the column is as warm,
  and the water between sinks to take its place. ``plume_gal`` gives
  the plume as much water as still reaches the top a set excess warmer
  than the warmest water above the element: over a zone as warm
  throughout, a few gallons a minute that fill it from the top; under
  a warmer top, as a draw leaves the water at the element, a thinner,
  hotter plume, so a short run heats a hot top instead of the whole
  zone;
- ``stir``: the compressor's start: the condenser's convection pools
  the water it wraps with the water below it (``Layout.stir_weights``)
  to their mean, so the lower probe dips to the cold bottom's share
  and holds until the condenser has heated the pool back past its
  reading, the longer the colder the bottom has grown;
- ``flow``: water in at the bottom pushes the column up and out of the
  top as a plug, through an inlet zone of ``inlet_mix_gal`` that mixes
  it in as it comes, solved exactly and remapped onto the layers by
  exact integrals; a circulation's water warmer than the inlet zone
  rises past it instead, to where the column is as warm, and pushes
  only the water above that up and out;
- ``draw``: a delivered draw through the mixing valve
  (``physics.draw.delivery_temp_f``, ``hot_fraction``), the tank water
  it takes solved from the water leaving the top in turn.

The probes are observations of the layers (``observe``): each reads
the layers around its height, weighted by distance over its spread, and
the lower one reads its offset above them. A profile can be built from
them (``estimate``) or corrected toward them (``assimilate``).
``deliverable_gal`` is how much the tap gets at the line before it runs
under. ``walk`` steps the tank through time with the heat sources,
flows and draws given, on a grid anchored to the clock, and cuts it
exactly where a stop says; its ``Books`` close the energy.

The layers are fixed, so a flow is remapped onto them: water moving a
fraction of a layer carries each layer's water as a line through its
mean, limited so it never passes a neighbour's (``_slope``). A front
inside a layer is then that line, not the front: two draws are one of
both to about a degree at the probes on a smooth profile, and to 2 % of
the step on a sharp one (2.4 °F from 160 °F to 35 °F mains). A draw
walked a minute at a time is near the limit of many pieces: 9 gal from
a 141 °F tank leaves the lower probe at 95.6 °F at once, 99.2 °F in
nine pieces and 99.4 °F in 36. A flow that leaves an inversion turns
it over at its end (``mix``), so where such a flow is cut matters.

A layer's heat is its volume's at its temperature: water holds 8.34
BTU per gallon per °F at the mains and 8.20 at 140 °F
(``physics.water``). Every operator moves heat as the water's
``heat_f``, in which a layer's energy is linear, so energy is
conserved to rounding; what drives the heat, the air, a neighbour, the
condenser, reads the temperature.
"""

import math
from bisect import bisect_right
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cached_property
from operator import le, mul
from typing import Literal

from nwp500.sim.circulation import steady_share
from nwp500.sim.params import CompressorParams, HeaterParams
from nwp500.sim.physics.draw import delivery_temp_f, hot_fraction
from nwp500.sim.physics.heat_pump import heat_btu_h, power_w
from nwp500.sim.physics.water import btu_per_gal_f, heat_f, temp_f
from nwp500.sim.units import BTU_PER_WH, WATER_BTU_PER_GAL_F

Zone = Literal["upper", "lower"]

#: The walk's steps: ten minutes with nothing heating or flowing, one
#: while something is.
IDLE_STEP = timedelta(minutes=10)
ACTIVE_STEP = timedelta(minutes=1)
#: How closely ``walk`` finds the instant a stop holds.
CUT_RESOLUTION = timedelta(seconds=1)
#: No valve: the tap gets the tank's own water (intercept, slope).
NO_VALVE = (0.0, 1.0)

#: The largest share of a layer's gap to a neighbour ``conduct`` closes
#: in one sub-step: at most a half, so no layer passes its neighbours.
_CONDUCT_SHARE = 0.5
#: The pieces the inlet zone's outflow is taken in where it reaches the
#: top (``draw``, ``deliverable_gal``), gal.
_TAIL_GAL = 0.25
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
#: The pieces each layer's water leaves the top in (``_Column.plug``).
_PIECES = 4


def _slope(below: float, above: float) -> float:
    """A layer's rise across it from its rises from the layer below and
    to the layer above (monotonized central): none at a peak or a
    trough, else the central difference, held to twice the smaller, so
    the line's ends stay within the neighbours' means."""
    if below * above <= 0.0:
        return 0.0
    mag = min(abs(below + above) / 2.0, 2.0 * abs(below), 2.0 * abs(above))
    return math.copysign(mag, below)


@dataclass(frozen=True)
class TankState:
    """The layers' temperatures, °F, the bottom first."""

    layers_f: tuple[float, ...]

    def __post_init__(self) -> None:
        if len(self.layers_f) < 2:
            raise ValueError("a stratified tank has at least two layers")
        if not all(math.isfinite(t) for t in self.layers_f):
            raise ValueError(f"layers must be finite: {self.layers_f}")

    @classmethod
    def uniform(cls, layers: int, temp_f: float) -> TankState:
        """A mixed tank of ``layers`` layers at ``temp_f``."""
        return cls((float(temp_f),) * layers)

    @cached_property
    def heats_f(self) -> tuple[float, ...]:
        """The layers' heats (``physics.water.heat_f``), °F."""
        return tuple(heat_f(t) for t in self.layers_f)

    @classmethod
    def of_heats(
        cls, heats: Sequence[float], temps: Sequence[float] | None = None
    ) -> TankState:
        """The state whose layers' heats are ``heats``, ``temps`` their
        temperatures where the caller has them. A state is its
        temperatures alone, its heats read from them, so one rebuilt
        from its ``layers_f`` (a walk resumed from another's end) is it
        exactly; the heats keep to rounding (3e-13 of a layer's)."""
        return cls(
            tuple(temp_f(h) for h in heats) if temps is None else tuple(temps)
        )


def _made(
    temps: tuple[float, ...], heats: tuple[float, ...] | None = None
) -> TankState:
    """The state an operator makes of a checked one, its layers
    ``temps``: not checked again here (a walk checks each step's end).
    ``heats`` are ``heat_f`` of those very temperatures where the
    operator has them, so the state is still its temperatures alone."""
    state = object.__new__(TankState)
    state.__dict__["layers_f"] = temps
    if heats is not None:
        state.__dict__["heats_f"] = heats
    return state


def _checked(state: TankState) -> TankState:
    if not all(map(math.isfinite, state.layers_f)):
        raise ValueError(f"layers must be finite: {state.layers_f}")
    return state


#: The steps and draws some walks have made (``walk``'s ``kept``): by
#: the span, the tank they began from (its ``id``, the tank held beside
#: the answer so the ``id`` stays its own) and the flows or the draws
#: that act in it.
type Kept = dict[
    tuple[datetime, datetime, int, tuple[object, ...]],
    tuple[TankState, tuple[TankState, Books]],
]


def _share(name: str, value: float) -> None:
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"{name} is a share of the volume: {value}")


@dataclass(frozen=True, kw_only=True)
class Layout:
    """The tank the layers fill (``layout``)."""

    volume_gal: float
    layers: int
    upper_probe: float
    lower_probe: float
    upper_element: float
    lower_element: float
    condenser_span: tuple[float, float]
    inlet_mix_gal: float
    #: The sides' UA, the whole tank's, BTU/hr·°F, shared equally by
    #: the layers.
    ua_btu_hr_f: float
    #: The bottom's, from the bottom layer alone, and the top's, from
    #: the top layer.
    ua_bottom_btu_hr_f: float
    ua_top_btu_hr_f: float = 0.0
    #: How far along the column each probe feels the water, gal
    #: (``TankParams.upper_probe_spread_gal``): 0 reads the point.
    upper_probe_spread_gal: float = 0.0
    lower_probe_spread_gal: float = 0.0
    #: What the lower probe reads above the water it feels, °F.
    lower_probe_offset_f: float = 0.0
    #: Where the probes' lean stops (``TankParams.correction_top_height``),
    #: a share of the volume; None, or above the upper probe: the upper
    #: probe's height.
    correction_top: float | None = None
    #: The column's axial conductance, end to end, BTU/hr·°F.
    conductance_btu_hr_f: float
    #: How much warmer than the warmest water above it the upper
    #: element's plume reaches the top, °F
    #: (``TankParams.upper_plume_excess_f``, ``plume_gal``); 0 puts its
    #: heat in its layer, which turns over into the cooler ones above,
    #: as the lower element's always does.
    upper_plume_excess_f: float = 0.0
    #: The air and the condenser's water the heat pump's maps are read
    #: over, °F: the controller's envelope (``hp_air_range_f``,
    #: ``hp_water_range_f``), where a fit is checked
    #: (``heat_pump_fit.violations``). The controller judges the water
    #: at the lower probe, and a cold bottom can leave the condenser's
    #: below it while the compressor runs; a read past either edge is
    #: the edge's. None: read along the planes wherever.
    map_air_f: tuple[float, float] | None = None
    map_water_f: tuple[float, float] | None = None
    #: Each layer's volume, gal, and its heat capacity, BTU/°F.
    layer_gal: float = field(init=False, repr=False)
    layer_btu_f: float = field(init=False, repr=False)
    #: Each layer's middle, as a share of the volume.
    centers: tuple[float, ...] = field(init=False, repr=False)
    #: The share of the condenser's heat each layer takes: its overlap
    #: with ``condenser_span``.
    condenser_weights: tuple[float, ...] = field(init=False, repr=False)
    #: How much of each layer a compressor start stirs into the pool
    #: (``stir``): all of every layer below the condenser's top, the
    #: share of the layer its top lies in, none above.
    stir_weights: tuple[float, ...] = field(init=False, repr=False)
    #: What each layer weighs in each probe's reading, summing to 1.
    upper_weights: tuple[float, ...] = field(init=False, repr=False)
    lower_weights: tuple[float, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.layers < 2:
            raise ValueError(f"layers must be at least 2: {self.layers}")
        if self.volume_gal <= 0.0:
            raise ValueError(f"volume_gal must be positive: {self.volume_gal}")
        for name in (
            "upper_probe",
            "lower_probe",
            "upper_element",
            "lower_element",
        ):
            _share(name, getattr(self, name))
        if not self.lower_probe < self.upper_probe:
            raise ValueError("the lower probe reads below the upper")
        if self.correction_top is not None:
            _share("correction_top", self.correction_top)
            if not self.lower_probe < self.correction_top:
                raise ValueError(
                    "the probes' correction tops out above the lower probe"
                )
        low, high = self.condenser_span
        _share("condenser_span", low)
        _share("condenser_span", high)
        if not low < high:
            raise ValueError(f"condenser_span is empty: {self.condenser_span}")
        for name in (
            "inlet_mix_gal",
            "ua_btu_hr_f",
            "ua_bottom_btu_hr_f",
            "ua_top_btu_hr_f",
            "conductance_btu_hr_f",
            "upper_plume_excess_f",
            "upper_probe_spread_gal",
            "lower_probe_spread_gal",
        ):
            value = getattr(self, name)
            if not (math.isfinite(value) and value >= 0.0):
                raise ValueError(f"{name} must be finite, not negative")
        if not math.isfinite(self.volume_gal):
            raise ValueError("volume_gal must be finite")
        if not math.isfinite(self.lower_probe_offset_f):
            raise ValueError("lower_probe_offset_f must be finite")
        for name in ("upper_probe_spread_gal", "lower_probe_spread_gal"):
            if getattr(self, name) > self.volume_gal:
                raise ValueError(f"{name} is more than the tank")
        n = self.layers
        gal = self.volume_gal / n
        set_ = object.__setattr__
        set_(self, "layer_gal", gal)
        set_(self, "layer_btu_f", gal * WATER_BTU_PER_GAL_F)
        set_(self, "centers", tuple((i + 0.5) / n for i in range(n)))
        if self.upper_probe <= self.centers[0] or (
            self.lower_probe >= self.centers[-1]
        ):
            # Both would read the same end layer: they could not tell a
            # profile's lean (``estimate``).
            raise ValueError("the probes read the same end layer")
        overlap = [
            max(0.0, min(high, (i + 1) / n) - max(low, i / n)) for i in range(n)
        ]
        total = sum(overlap)
        set_(self, "condenser_weights", tuple(w / total for w in overlap))
        set_(
            self,
            "stir_weights",
            tuple(
                min(1.0, max(0.0, (high - i / self.layers) * self.layers))
                for i in range(self.layers)
            ),
        )
        set_(
            self,
            "upper_weights",
            _weights(self, self.upper_probe, self.upper_probe_spread_gal),
        )
        set_(
            self,
            "lower_weights",
            _weights(self, self.lower_probe, self.lower_probe_spread_gal),
        )
        s = _point_shape(self)
        if not _dot(self.upper_weights, s) - _dot(self.lower_weights, s) > 1e-6:
            # Spread so far the probes read alike: they could not tell
            # a profile's lean either.
            raise ValueError("the probes' spreads leave them reading alike")

    def element_layer(self, zone: Zone) -> int:
        """The layer the ``zone`` element heats: the one at its height."""
        h = self.upper_element if zone == "upper" else self.lower_element
        return min(self.layers - 1, int(h * self.layers))


def _point(lay: Layout, height: float) -> list[float]:
    """The weights of the layers at ``height``: linear between the
    layers' middles, the end layer's beyond them."""
    n = lay.layers
    w = [0.0] * n
    c = lay.centers
    if height <= c[0]:
        w[0] = 1.0
    elif height >= c[-1]:
        w[-1] = 1.0
    else:
        i = min(n - 2, int(height * n - 0.5))
        f = (height - c[i]) / (c[i + 1] - c[i])
        w[i], w[i + 1] = 1.0 - f, f
    return w


def _weights(
    lay: Layout, height: float, spread_gal: float
) -> tuple[float, ...]:
    """The weights a probe at ``height`` reads the layers with: the
    point's, or, with a spread, the points' along the column weighted
    by ``exp(-distance / spread)`` from its height, in gallons (sampled
    every eighth of a layer to six spreads, the tank's ends held), so a
    vanishing spread reads the point."""
    if spread_gal <= 0.0:
        return tuple(_point(lay, height))
    step = 1.0 / (8 * lay.layers)
    reach = math.ceil(6.0 * spread_gal / (step * lay.volume_gal))
    total = [0.0] * lay.layers
    mass = 0.0
    for k in range(-reach, reach + 1):
        w = math.exp(-abs(k) * step * lay.volume_gal / spread_gal)
        at = min(1.0, max(0.0, height + k * step))
        for i, v in enumerate(_point(lay, at)):
            total[i] += w * v
        mass += w
    return tuple(t / mass for t in total)


def _dot(weights: Sequence[float], layers: Sequence[float]) -> float:
    return math.fsum(map(mul, weights, layers, strict=True))


def _point_shape(lay: Layout) -> tuple[float, ...]:
    """The lean ``estimate`` builds on: flat below the lower probe's
    height and above ``Layout.correction_top`` (the upper probe's, if
    lower or unset), linear between, 0 to 1."""
    lo = lay.lower_probe
    hi = lay.upper_probe
    if lay.correction_top is not None:
        hi = min(hi, lay.correction_top)
    return tuple(min(1.0, max(0.0, (c - lo) / (hi - lo))) for c in lay.centers)


def layout(params: HeaterParams) -> Layout:
    """The stratified tank ``params`` describe. Its probe weights take
    longer to make than a step of the walk, so it is made once for
    ``params`` and kept on them."""
    kept = params.__dict__.get("_layout")
    if kept is not None:
        return kept
    t, loss = params.tank, params.loss
    lay = Layout(
        volume_gal=t.volume_gal,
        layers=t.layers,
        upper_probe=t.upper_probe_height,
        lower_probe=t.lower_probe_height,
        upper_element=t.upper_element_height,
        lower_element=t.lower_element_height,
        condenser_span=t.condenser_span,
        inlet_mix_gal=t.inlet_mix_gal,
        ua_btu_hr_f=loss.ua_side_btu_hr_f,
        ua_bottom_btu_hr_f=loss.ua_bottom_btu_hr_f,
        ua_top_btu_hr_f=loss.ua_top_btu_hr_f,
        conductance_btu_hr_f=t.conductance_btu_hr_f,
        upper_plume_excess_f=t.upper_plume_excess_f,
        upper_probe_spread_gal=t.upper_probe_spread_gal,
        lower_probe_spread_gal=t.lower_probe_spread_gal,
        lower_probe_offset_f=t.lower_probe_offset_f,
        correction_top=t.correction_top_height,
        map_air_f=params.controller.hp_air_range_f,
        map_water_f=params.controller.hp_water_range_f,
    )
    params.__dict__["_layout"] = lay
    return lay


def _layers(lay: Layout, state: TankState) -> tuple[float, ...]:
    if len(state.layers_f) != lay.layers:
        raise ValueError(
            f"the state has {len(state.layers_f)} layers, "
            f"the layout {lay.layers}"
        )
    return state.layers_f


def energy_btu(lay: Layout, state: TankState) -> float:
    """The tank's heat, BTU, from where ``heat_f`` reads 0 °F."""
    _layers(lay, state)
    return lay.layer_btu_f * sum(state.heats_f)


# ── operators ──


def mix(state: TankState) -> TankState:
    """``state`` with every inversion turned over: adjacent layers whose
    lower is warmer pool to their mean (pool-adjacent-violators), so the
    result rises from the bottom and holds the same heat. A stable
    state is returned as it is."""
    layers = state.layers_f
    if all(map(le, layers, layers[1:], strict=False)):
        return state
    heats = state.heats_f
    # The pools' heats and their layers, side by side.
    totals: list[float] = []
    counts: list[int] = []
    for t in heats:
        total, count = t, 1
        while totals and totals[-1] * count > total * counts[-1]:
            total += totals.pop()
            count += counts.pop()
        totals.append(total)
        counts.append(count)
    out: list[float] = []
    made: list[float] = []
    for total, count in zip(totals, counts, strict=True):
        # A layer left alone keeps its temperature exactly.
        if count == 1:
            made.append(heats[len(out)])
            out.append(layers[len(out)])
        else:
            pooled = temp_f(total / count)
            made.extend([heat_f(pooled)] * count)
            out.extend([pooled] * count)
    return _made(tuple(out), tuple(made))


def _reheated(state: TankState, heats: Sequence[float]) -> TankState:
    """``state`` with its layers' heats moved to ``heats``, then mixed. A
    layer whose heat is as it was (none put in, or too little to move
    it) keeps its temperature exactly, and one whose heat rose (fell)
    reads no cooler (warmer) than it was: ``temp_f`` of a heat moved by
    less than its rounding can land on the other side, an inversion
    ``mix`` would level into the layers below."""
    temps: list[float] = []
    made: list[float] = []
    for h, h0, t in zip(heats, state.heats_f, state.layers_f, strict=True):
        if h == h0:
            temps.append(t)
            made.append(h0)
        else:
            moved = max(temp_f(h), t) if h > h0 else min(temp_f(h), t)
            temps.append(moved)
            made.append(heat_f(moved))
    return mix(_made(tuple(temps), tuple(made)))


def lose(
    lay: Layout, state: TankState, air_f: float, hours: float
) -> tuple[TankState, float]:
    """``state`` after ``hours`` losing heat to ``air_f``, and the heat
    lost, BTU: each layer relaxes toward the air exactly, through its
    share of the sides' UA, the bottom layer through the bottom's too
    and the top layer through the top's."""
    layers = _layers(lay, state)
    if hours <= 0.0:
        return state, 0.0
    side = lay.ua_btu_hr_f / lay.layers
    top = lay.layers - 1
    out: list[float] = []
    for i, t in enumerate(layers):
        ua = side
        if i == 0:
            ua += lay.ua_bottom_btu_hr_f
        if i == top:
            ua += lay.ua_top_btu_hr_f
        # The layer's heat per °F where it starts: the relaxation is
        # exact for it, and never passes the air.
        mass = lay.layer_gal * btu_per_gal_f(t)
        out.append(air_f + (t - air_f) * math.exp(-ua * hours / mass))
    heats = tuple(heat_f(t) for t in out)
    lost = lay.layer_btu_f * (sum(state.heats_f) - sum(heats))
    return _made(tuple(out), heats), lost


def conduct(lay: Layout, state: TankState, hours: float) -> TankState:
    """``state`` after ``hours`` of conduction between neighbouring
    layers (``Layout.conductance_btu_hr_f``), none through the ends:
    explicit steps, each closing at most half of a gap, so no layer
    passes its neighbours and the heat is the same."""
    layers = _layers(lay, state)
    if hours <= 0.0 or lay.conductance_btu_hr_f <= 0.0:
        return state
    # Layers in series: each interface conducts the column's
    # conductance times their number. The heat moves on the
    # temperatures' gaps, into the layers' heat; the step is sized on
    # the lightest layer's heat per °F.
    # The heat per °F falls with the temperature over the tank's span
    # and rises again below freezing: the lightest is an end's.
    lightest = lay.layer_gal * min(
        btu_per_gal_f(max(layers)), btu_per_gal_f(min(layers))
    )
    rate = lay.conductance_btu_hr_f * lay.layers / lightest
    steps = max(1, math.ceil(rate * hours / _CONDUCT_SHARE))
    k = lay.conductance_btu_hr_f * lay.layers * hours / steps
    t = list(layers)
    h = list(state.heats_f)
    n = len(t)
    for _ in range(steps):
        q = [k * (t[i + 1] - t[i]) / lay.layer_btu_f for i in range(n - 1)]
        h = [
            h[i] + (q[i] if i < n - 1 else 0.0) - (q[i - 1] if i > 0 else 0.0)
            for i in range(n)
        ]
        t = [temp_f(x) for x in h]
    return _made(tuple(t))


def add_heat(lay: Layout, state: TankState, btu: Sequence[float]) -> TankState:
    """``state`` with ``btu`` put into each layer, then mixed: heat put
    in below warmer water rises through it."""
    if len(btu) != len(_layers(lay, state)):
        raise ValueError("one heat per layer")
    return _reheated(
        state,
        [
            h + q / lay.layer_btu_f
            for h, q in zip(state.heats_f, btu, strict=True)
        ],
    )


def stir(lay: Layout, state: TankState) -> TankState:
    """``state`` as a compressor start leaves it: the water the
    condenser wraps and the water below it, each layer by its
    ``Layout.stir_weights`` share, pooled to their mean, then mixed. The
    same heat; the lower probe reads the pool, below what it read with
    the cold bottom left alone."""
    _layers(lay, state)
    heats = state.heats_f
    w = lay.stir_weights
    # About the bottom's, so a pool of equal heats is exactly theirs.
    base = heats[0]
    pool = base + sum(
        a * (h - base) for a, h in zip(w, heats, strict=True)
    ) / sum(w)
    return _reheated(
        state,
        [
            h + a * (pool - h) if a and h != pool else h
            for a, h in zip(w, heats, strict=True)
        ],
    )


def condenser_water_f(lay: Layout, state: TankState) -> float:
    """The water the condenser heats, °F: the layers over its span,
    weighted by how much of each it wraps."""
    return sum(
        w * t
        for w, t in zip(lay.condenser_weights, _layers(lay, state), strict=True)
    )


def condenser_heat(lay: Layout, btu: float) -> tuple[float, ...]:
    """``btu`` of the condenser's spread over the layers it wraps."""
    return tuple(btu * w for w in lay.condenser_weights)


def element_heat(lay: Layout, zone: Zone, btu: float) -> tuple[float, ...]:
    """``btu`` of the ``zone`` element's, into its layer."""
    at = lay.element_layer(zone)
    return tuple(btu if i == at else 0.0 for i in range(lay.layers))


def rise(
    lay: Layout, state: TankState, zone: Zone, btu: float, gal: float
) -> TankState:
    """``state`` with ``btu`` of the ``zone`` element's carried up by
    its plume, ``gal`` of water: the plume leaves the element's layer
    that much hotter and rises through the layers cooler than it, into
    the first that is not (or the top), mixing in there, while the water
    between sinks by its volume to take its place. The same heat. With
    no water to carry it, or none cooler above, the heat stays in the
    element's layer (``element_heat``), and so does a plume of the
    whole zone above the element or more, which turns it over. A plume
    of more than a layer is taken a layer at a time, each rising to its
    own height."""
    _layers(lay, state)
    if btu == 0.0:
        return state
    at = lay.element_layer(zone)
    if not 0.0 < gal < (lay.layers - at) * lay.layer_gal:
        return add_heat(lay, state, element_heat(lay, zone, btu))
    pieces = max(1, math.ceil(gal / lay.layer_gal))
    share = gal / pieces / lay.layer_gal
    # Each piece's heat, as a layer's (``heat_f``), and the plume's lift
    # over the water it leaves.
    q = btu / pieces / lay.layer_btu_f
    lift = q / share if share > 0.0 else math.inf
    heats = list(state.heats_f)
    for _ in range(pieces):
        plume = heats[at] + lift
        top = at
        while top + 1 < lay.layers and heats[top + 1] < plume:
            top += 1
        out = heats[:]
        for i in range(at, top):
            out[i] = heats[i] + share * (heats[i + 1] - heats[i])
        out[top] = heats[top] + share * (heats[at] - heats[top]) + q
        heats = out
    return _reheated(state, heats)


def plume_gal(lay: Layout, state: TankState, zone: Zone, btu: float) -> float:
    """The water ``btu`` of the ``zone`` element's plume carries up
    (``rise``): as much as reaches the top
    ``Layout.upper_plume_excess_f`` warmer than the warmest water above
    the element. Over water as warm as the element's layer, its lift
    is the excess alone; the more the water above is stratified, the
    thinner and hotter the plume. 0 with no excess (the layer's heat
    turned over) or no layer above."""
    at = lay.element_layer(zone)
    excess = lay.upper_plume_excess_f
    if excess <= 0.0 or btu <= 0.0 or at + 1 >= lay.layers:
        return 0.0
    heats = state.heats_f
    lift = max(0.0, max(heats[at + 1 :]) - heats[at]) + excess
    return btu / (WATER_BTU_PER_GAL_F * lift)


# ── flow ──


@dataclass(frozen=True)
class _Column:
    """The water leaving the top, and the column after, for a flow in at
    ``inflow_f`` from ``state``: the inlet zone, the bottom
    ``inlet_mix_gal``, mixes the inflow in as a well-mixed zone would
    (its mean) while its own unevenness decays on the same scale, and
    passes its mean up into a plug above it, which leaves at the
    top. Its layers and inflow are the water's heats (``heat_f``), in
    which the mixing is linear: so are what it gives back, "°F" below
    reading as such."""

    lay: Layout
    layers: tuple[float, ...]
    inflow_f: float
    #: Each layer's water as a line through its mean, °F per gallon up,
    #: limited so no layer's edge passes a neighbour's mean (``_slope``):
    #: a front inside a layer moves on sharp, not smeared over it.
    slopes: tuple[float, ...] = field(init=False, repr=False)
    #: The layers integrated from the bottom to each layer's foot.
    feet: tuple[float, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        h, t = self.lay.layer_gal, self.layers
        slopes = [0.0] * len(t)
        for i in range(1, len(t) - 1):
            slopes[i] = _slope(t[i] - t[i - 1], t[i + 1] - t[i]) / h
        feet = [0.0]
        for x in t[:-1]:
            feet.append(feet[-1] + h * x)
        object.__setattr__(self, "slopes", tuple(slopes))
        object.__setattr__(self, "feet", tuple(feet))

    def at(self, i: int, v: float) -> float:
        """Layer ``i``'s water ``v`` gallons up the column, °F."""
        return self.layers[i] + self.slopes[i] * (
            v - (i + 0.5) * self.lay.layer_gal
        )

    @property
    def mix_gal(self) -> float:
        return min(self.lay.inlet_mix_gal, self.lay.volume_gal)

    @property
    def plug_gal(self) -> float:
        return self.lay.volume_gal - self.mix_gal

    def integral(self, v: float) -> float:
        """The layers' temperature integrated from the bottom to ``v``
        gallons up, gal·°F."""
        h = self.lay.layer_gal
        v = min(max(v, 0.0), self.lay.volume_gal)
        i = min(self.lay.layers - 1, int(v / h))
        # The line's integral from the layer's foot to ``v``.
        return (
            self.feet[i]
            + (v - i * h) * (self.at(i, v) + self.at(i, i * h)) / 2.0
        )

    @property
    def mix_start_f(self) -> float:
        """The inlet zone's temperature as the flow starts: its water,
        mixed."""
        if self.mix_gal <= 0.0:
            return self.inflow_f
        return self.integral(self.mix_gal) / self.mix_gal

    def mix_f(self, gal: float) -> float:
        """The inlet zone's temperature after ``gal`` in."""
        if self.mix_gal <= 0.0:
            return self.inflow_f
        return self.inflow_f + (self.mix_start_f - self.inflow_f) * math.exp(
            -gal / self.mix_gal
        )

    def mix_out(self, a: float, b: float) -> float:
        """What the inlet zone passed up between ``a`` and ``b`` gallons
        in, integrated, gal·°F."""
        if self.mix_gal <= 0.0:
            return (b - a) * self.inflow_f
        return (b - a) * self.inflow_f + (
            self.mix_start_f - self.inflow_f
        ) * self.mix_gal * (
            math.exp(-a / self.mix_gal) - math.exp(-b / self.mix_gal)
        )

    def after(self, gal: float, a: float, b: float) -> float:
        """The column ``gal`` in, integrated from ``a`` to ``b`` gallons
        up, gal·°F: the inlet zone at its mean then, with what it held
        apart from its mean decayed as the mean was (``e^(−gal / zone)``),
        above it what it passed up (the latest lowest), and above that the
        plug that was, moved up by ``gal``. A vanishing flow moves
        nothing; the zone's unevenness, summing to nothing, carries no
        heat."""
        m = self.mix_gal
        total = 0.0
        lo, hi = max(a, 0.0), min(b, m)
        if hi > lo:
            uneven = (
                self.integral(hi)
                - self.integral(lo)
                - (hi - lo) * self.mix_start_f
            )
            total += (hi - lo) * self.mix_f(gal) + uneven * math.exp(-gal / m)
        lo, hi = max(a, m), min(b, m + min(gal, self.plug_gal))
        if hi > lo:
            # Water at ``v`` left the inlet zone ``gal - (v - m)`` in.
            total += self.mix_out(gal - (hi - m), gal - (lo - m))
        lo, hi = max(a, m + gal), min(b, self.lay.volume_gal)
        if hi > lo:
            total += self.integral(hi - gal) - self.integral(lo - gal)
        return total

    def plug(self) -> Iterator[tuple[float, float]]:
        """The plug's water leaving the top in turn, as (gal, °F): each
        layer's, down to the inlet zone, in ``_PIECES`` along its line."""
        lay, m = self.lay, self.mix_gal
        h = lay.layer_gal
        for i in reversed(range(lay.layers)):
            foot, top = max(i * h, m), (i + 1) * h
            if top <= foot:
                return
            gal = (top - foot) / _PIECES
            for k in range(_PIECES):
                yield gal, self.at(i, top - (k + 0.5) * gal)

    def leaving(self) -> Iterator[tuple[float, float]]:
        """The water leaving the top in turn, as (gal, °F): the plug's,
        then what the inlet zone passes up, in pieces of ``_TAIL_GAL``
        (all of it at the inflow's temperature with no inlet zone)."""
        yield from self.plug()
        m = self.mix_gal
        if m <= 0.0:
            yield math.inf, self.inflow_f
            return
        x = 0.0
        while True:
            yield _TAIL_GAL, self.mix_f(x + _TAIL_GAL / 2.0)
            x += _TAIL_GAL


@dataclass(frozen=True)
class Flowed:
    """A flow's result: the tank after, and the heat the tank lost to
    it (what left less what came in), BTU."""

    state: TankState
    heat_btu: float


def _settles_at(col: _Column) -> float:
    """Where water at ``col.inflow_f`` settles, gallons up: the foot of
    the column above which all of it is at least as warm, along each
    layer's line."""
    h, t = col.lay.layer_gal, col.inflow_f
    for i in reversed(range(col.lay.layers)):
        lo, hi = col.at(i, i * h), col.at(i, (i + 1) * h)
        if lo >= t:
            continue
        if hi >= t:
            return i * h + h * (t - lo) / (hi - lo)
        return (i + 1) * h
    return 0.0


def _risen(col: _Column, gal: float, a: float, b: float) -> float:
    """The column after ``gal`` in that rose to where it settles
    (``_settles_at``), integrated from ``a`` to ``b`` gallons up, gal·°F:
    the water below as it was, the inflow above it, and the water that
    was above moved up by as much, the top's leaving."""
    v = _settles_at(col)
    g = min(gal, col.lay.volume_gal - v)
    t = col.inflow_f

    def total(x: float) -> float:
        if x <= v:
            return col.integral(x)
        if x <= v + g:
            return col.integral(v) + (x - v) * t
        return g * t + col.integral(x - g)

    return total(b) - total(a)


def flow(
    lay: Layout,
    state: TankState,
    gal: float,
    inflow_f: float,
    *,
    rises: bool = True,
) -> Flowed:
    """``gal`` gallons in at the bottom at ``inflow_f``, and as much out
    at the top: through the inlet zone, then as a plug (``_Column``);
    or, with ``rises`` and warmer than the inlet zone (than the bottom
    layer with none), risen past it to where it settles (``_risen``).
    Solved exactly, remapped onto the layers by exact integrals, then
    mixed. A delivered draw (``draw``) keeps to the plug, which its
    outlet is solved along."""
    _layers(lay, state)
    if gal <= 0.0:
        return Flowed(state, 0.0)
    heats = state.heats_f
    col = _Column(lay, heats, heat_f(inflow_f))
    h = lay.layer_gal
    n = lay.layers
    bottom = col.mix_start_f if col.mix_gal > 0.0 else heats[0]
    column = _risen if rises and col.inflow_f > bottom else _Column.after
    after = tuple(
        column(col, gal, i * h, lay.volume_gal if i == n - 1 else (i + 1) * h)
        / h
        for i in range(n)
    )
    new = mix(_made(tuple(temp_f(x) for x in after)))
    return Flowed(new, lay.layer_btu_f * (sum(heats) - sum(new.heats_f)))


# ── draws through the valve ──


def _tank_share(
    temp_f: float,
    inflow_f: float,
    valve: tuple[float, float],
    undiluted_share: float = 0.0,
    inflow_heat_f: float | None = None,
) -> float:
    """The share of a delivered gallon the tank gives with ``temp_f``
    leaving its top (``physics.draw.hot_fraction``, ``undiluted_share``
    of the cold side's as well): all of it when it is no warmer than
    the cold side, which the valve then has nothing to temper.
    ``inflow_heat_f`` is ``heat_f(inflow_f)``, from a caller with many
    shares to take against one inflow."""
    if temp_f <= inflow_f:
        return 1.0
    return hot_fraction(
        temp_f,
        delivery_temp_f(temp_f, *valve),
        inflow_f,
        undiluted_share,
        cold_heat_f=inflow_heat_f,
    )


@dataclass(frozen=True)
class Drawn:
    """A delivered draw's result: the tank after, the tank water it
    took, gal, the heat the tank lost, BTU, and the last water out of
    the top, °F."""

    state: TankState
    withdrawn_gal: float
    heat_btu: float
    last_f: float


def draw(
    lay: Layout,
    state: TankState,
    delivered_gal: float,
    inflow_f: float,
    valve: tuple[float, float] = NO_VALVE,
    undiluted_share: float = 0.0,
) -> Drawn:
    """``delivered_gal`` gallons at the tap through the mixing valve
    ``valve`` (intercept, slope: ``physics.draw.delivery_temp_f``), the
    tank giving ``undiluted_share`` of its cold side's share as well
    (``DrawParams.undiluted_share``), the
    mains at ``inflow_f`` on its cold side and refilling the tank. The
    tank water it takes is solved from the water leaving the top in
    turn, each gallon of it delivering ``1 / hot_fraction`` at the tap;
    the tank then flows that much (``flow``)."""
    layers = _layers(lay, state)
    if delivered_gal <= 0.0:
        return Drawn(state, 0.0, 0.0, layers[-1])
    col = _Column(lay, state.heats_f, heat_f(inflow_f))
    remaining, withdrawn, last = delivered_gal, 0.0, layers[-1]
    for gal, heat in col.leaving():
        last = temp_f(heat)
        share = _tank_share(
            last, inflow_f, valve, undiluted_share, col.inflow_f
        )
        if share <= 0.0:
            # The valve takes nothing from the tank: the cold side
            # delivers the rest.
            break
        if gal / share >= remaining:
            withdrawn += remaining * share
            break
        withdrawn += gal
        remaining -= gal / share
    flowed = flow(lay, state, withdrawn, inflow_f, rises=False)
    # Checked here: a draw is taken outside a step too.
    return Drawn(_checked(flowed.state), withdrawn, flowed.heat_btu, last)


def deliverable_gal(
    lay: Layout,
    state: TankState,
    line_f: float,
    inflow_f: float,
    valve: tuple[float, float] = NO_VALVE,
    undiluted_share: float = 0.0,
) -> float:
    """The gallons the tap gets at ``line_f`` or warmer before it runs
    under, the mains at ``inflow_f``: the delivered water is the tank's
    tempered by the valve, never warmer than the tank's, each gallon
    taking ``undiluted_share`` of its cold side's share from the tank
    as well (``draw``). Summed over the
    water leaving the top in turn, to the first that delivers under the
    line; the inlet zone's passes to where its temperature reaches the
    line's (``line_f``, or the tank temperature the valve delivers it
    from), in closed form. Unlimited (``math.inf``) when water at the
    line or warmer reaches the top with the valve taking none of it, its
    setting no warmer than the mains: the tank never drains."""
    _layers(lay, state)
    intercept, slope = valve
    if slope > 0.0:
        need = max(line_f, (line_f - intercept) / slope)
    elif intercept >= line_f:
        need = line_f
    else:
        return 0.0
    col = _Column(lay, state.heats_f, heat_f(inflow_f))
    line = heat_f(need)
    cold = col.inflow_f

    def share_of(temp: float) -> float:
        # ``_tank_share`` on this reading's valve and mains, written
        # out: it is taken for every piece of the column.
        if temp <= inflow_f:
            return 1.0
        delivered = intercept + slope * temp
        if temp <= delivered:
            return 1.0
        share = min(
            1.0, max(0.0, (heat_f(delivered) - cold) / (heat_f(temp) - cold))
        )
        if share <= 0.0:
            return 0.0
        return share + undiluted_share * (1.0 - share)

    total = 0.0
    for gal, heat in col.plug():
        if heat < line:
            return total
        share = share_of(temp_f(heat))
        if share <= 0.0:
            # The valve takes none of it: the tap never runs under.
            return math.inf
        total += gal / share
    m, start = col.mix_gal, col.mix_start_f
    if m > 0.0 and start < line:
        # The inlet zone's water passes up under the line first.
        return total
    if inflow_f >= need:
        # What comes in is at the line already.
        return math.inf
    if m <= 0.0:
        return total
    # The inlet zone's water reaches the top: it passes the line or
    # warmer for ``m · ln((start − in) / (line − in))`` gallons, in the
    # water's heats.
    span = m * math.log((start - col.inflow_f) / (line - col.inflow_f))
    pieces = 64
    dx = span / pieces
    for k in range(pieces):
        share = share_of(temp_f(col.mix_f((k + 0.5) * dx)))
        if share <= 0.0:
            return math.inf
        total += dx / share
    return total


# ── the probes ──


def observe(lay: Layout, state: TankState) -> tuple[float, float]:
    """What the upper and the lower probes read, °F: the layers through
    each probe's weights, the lower's offset on it."""
    # Kept on the state: a step, its stop and its point each read it.
    kept = state.__dict__.get("_seen")
    if kept is not None and kept[0] is lay:
        return kept[1]
    layers = _layers(lay, state)
    seen = (
        _dot(lay.upper_weights, layers),
        _dot(lay.lower_weights, layers) + lay.lower_probe_offset_f,
    )
    state.__dict__["_seen"] = (lay, seen)
    return seen


def lean(lay: Layout) -> tuple[float, ...]:
    """The profile ``estimate`` builds from, as a share of the way from
    what the lower probe feels to what the upper does: flat below the
    lower probe's height and above the lean's top (``_point_shape``),
    linear between, scaled so the probes' weights read 0 and 1
    exactly."""
    s = _point_shape(lay)
    a, b = _dot(lay.lower_weights, s), _dot(lay.upper_weights, s)
    return tuple((v - a) / (b - a) for v in s)


#: The cool water under the lower probe (``estimate``): how far each
#: height is from what the lower probe feels toward the mains, 0 to 1.
#: The heights are shares of the lower probe's. The condenser heats from
#: about a third of that up, so the water under it stays cool in a tank
#: whose probes agree. Medians of one heater's layers, replayed through
#: its recorded heating, draws and circulation (``tank_fit.replay``)
#: every 3 h from 2026-09-25 to 12-16, 503 of them idle and 153 heating.
#: Estimated so from the part before 2026-11-01, the six hours before 50
#: later recoveries ended a median 0.3 degF under the record's probes,
#: against 2.5 over with the water level under the lower probe.
COOL_HEIGHTS = (0.085, 0.255, 0.425, 0.595, 0.765, 0.935)
#: An idle tank's, by how far the lower probe is from the upper's
#: reading toward the mains (the rows' first column).
COOL_IDLE: tuple[tuple[float, tuple[float, ...]], ...] = (
    (0.006, (0.62, 0.46, 0.21, 0.06, 0.01, 0.0)),
    (0.086, (0.67, 0.59, 0.49, 0.33, 0.15, 0.02)),
    (0.164, (0.70, 0.66, 0.60, 0.46, 0.26, 0.05)),
    (0.270, (0.77, 0.74, 0.66, 0.51, 0.30, 0.07)),
    (0.368, (0.78, 0.75, 0.70, 0.57, 0.38, 0.11)),
)
#: A tank's the compressor has heated for ``COOL_HEATED`` or longer: cool
#: under the condenser alone, whatever the probes read.
COOL_RUNNING = (0.82, 0.63, 0.0, 0.0, 0.0, 0.0)
#: How long a run takes to heat the idle tank's cool water above the
#: condenser's foot, and the time constant on which it comes back after
#: the run, on the same replays.
COOL_HEATED = timedelta(minutes=40)
COOL_RETURNS = timedelta(minutes=90)


def heated_share(
    at: datetime,
    *,
    running: bool,
    since: datetime | None = None,
    stopped_at: datetime | None = None,
) -> float:
    """How far the tank at ``at`` is from an idle one's cool water under
    the lower probe (0) to a heated one's (1): what the last run left of
    it by how long ago it stopped (``stopped_at``; None, long ago), and
    with the compressor ``running`` no less than it has made of it
    ``since`` (None, unknown, all of it)."""
    left = 0.0
    if stopped_at is not None and stopped_at <= at:
        left = math.exp(-((at - stopped_at) / COOL_RETURNS))
    if not running:
        return left
    return (
        1.0 if since is None else max(left, _unit((at - since) / COOL_HEATED))
    )


def _unit(x: float) -> float:
    return min(1.0, max(0.0, x))


def _along(x: float, xs: Sequence[float], ys: Sequence[float]) -> float:
    """``ys`` at ``x``, linear between ``xs``, level past their ends."""
    k = bisect_right(xs, x)
    if k == 0:
        return ys[0]
    if k == len(xs):
        return ys[-1]
    f = (x - xs[k - 1]) / (xs[k] - xs[k - 1])
    return ys[k - 1] + (ys[k] - ys[k - 1]) * f


def _cool(lay: Layout, gap: float, heated: float) -> list[float]:
    """Each layer's share of the way from the water level under the
    lower probe to the mains, none at or over the probe's height."""
    if lay.lower_probe <= 0.0:
        # No water lies under a probe at the bottom.
        return [0.0] * lay.layers
    gaps = [g for g, _ in COOL_IDLE]
    at_gap = [
        _along(gap, gaps, [row[k] for _, row in COOL_IDLE])
        for k in range(len(COOL_HEIGHTS))
    ]
    shares = [
        idle + (ran - idle) * heated
        for idle, ran in zip(at_gap, COOL_RUNNING, strict=True)
    ]
    heights = (*COOL_HEIGHTS, 1.0)
    return [
        _along(c / lay.lower_probe, heights, (*shares, 0.0))
        for c in lay.centers
    ]


def estimate(
    lay: Layout,
    upper_f: float,
    lower_f: float,
    cold_f: float | None = None,
    heated: float = 0.0,
) -> TankState:
    """A profile the probes read as ``upper_f`` and ``lower_f``
    (``observe``): above the lower probe linear to the lean's top
    (``Layout.correction_top``) and level over it; below, cooler toward
    the mains at ``cold_f`` by the gap between the probes and how far the
    compressor has ``heated`` it (``heated_share``). None for ``cold_f``,
    or a lower probe no warmer than it: level below the lower probe.
    Where its cool water reaches the lower probe's weights the rest is
    moved for it, so it may not be mixed: that is the caller's."""
    felt = lower_f - lay.lower_probe_offset_f
    level = TankState(tuple(felt + (upper_f - felt) * s for s in lean(lay)))
    if cold_f is None or felt <= cold_f:
        return level
    gap = (upper_f - felt) / (upper_f - cold_f) if upper_f > felt else 0.0
    cooled = TankState(
        tuple(
            t - max(0.0, t - cold_f) * f
            for t, f in zip(
                level.layers_f, _cool(lay, gap, heated), strict=True
            )
        )
    )
    return assimilate(lay, cooled, upper_f, lower_f)


def assimilate(
    lay: Layout,
    state: TankState,
    upper_f: float,
    lower_f: float,
    gain: float = 1.0,
) -> TankState:
    """``state`` corrected toward the probes' readings: ``gain`` of what
    they read off it laid over it in ``estimate``'s shape, so at a gain
    of 1 the probes read ``upper_f`` and ``lower_f`` exactly. Not mixed:
    a correction that inverts the profile is the caller's to mix."""
    layers = _layers(lay, state)
    u, lo = observe(lay, state)
    du, dl = gain * (upper_f - u), gain * (lower_f - lo)
    return TankState(
        tuple(
            t + dl + (du - dl) * s
            for t, s in zip(layers, lean(lay), strict=True)
        )
    )


# ── the walk ──


@dataclass(frozen=True, kw_only=True)
class Compressor:
    """The compressor running: drawing its map's power from ``on_at``,
    heating from ``heats_at`` (after any hold a caller imposes), both to
    ``off_at`` (None: past the walk's end). As its heating begins the
    tank is stirred (``stir``), where a walk starts at or steps over
    ``heats_at`` before ``off_at``. Its map reads the condenser's water
    (``condenser_water_f``)."""

    params: CompressorParams
    on_at: datetime
    heats_at: datetime
    off_at: datetime | None = None
    #: Its map's heat scaled by this (a recovery model's correction).
    scale: float = 1.0
    #: Its heating begins at ``heats_at``, with the start's stir; False
    #: for a run under way at the walk's start, already heating.
    stirs: bool = True
    #: Its fan at the high speed from this instant to ``off_at``
    #: (``heat_pump.fan_high_from``), when ``fan_held``; else the speed
    #: is read from the air at each step (``heat_pump.power_w``).
    fan_high_at: datetime | None = None
    fan_held: bool = False


@dataclass(frozen=True, kw_only=True)
class Element:
    """An element running from ``on_at`` to ``off_at`` (None: past the
    walk's end), drawing ``watts``. Its heat reaches the water ``lag``
    later (the dead time), all of it."""

    zone: Zone
    watts: float
    on_at: datetime
    off_at: datetime | None = None
    lag: timedelta = timedelta(0)


@dataclass(frozen=True, kw_only=True)
class Heating:
    """What heats the tank over a walk. Not ``credited``, each source
    draws its electricity and the tank gets none of its heat (a
    withheld draw window's)."""

    compressor: Compressor | None = None
    elements: tuple[Element, ...] = ()
    credited: bool = True


@dataclass(frozen=True, kw_only=True)
class Flowing:
    """Water flowing through the tank from ``start`` to ``end`` at
    ``gpm``, coming in at ``inflow_f``; None, the water leaving the top
    coming back (a circulation run's own): at ``rest_f`` plus the share
    of the top layer's lift over it a pipe of ``pipe_ua_btu_hr_f`` keeps
    as each step starts (``circulation.steady_share``), so at the top
    layer's temperature with the default of none."""

    start: datetime
    end: datetime
    gpm: float
    inflow_f: float | None
    rest_f: float = 0.0
    pipe_ua_btu_hr_f: float = 0.0

    def inflow_at(self, top_f: float) -> float:
        """What comes in with the top layer at ``top_f``, °F."""
        if self.inflow_f is not None:
            return self.inflow_f
        share = steady_share(self.pipe_ua_btu_hr_f, self.gpm, top_f)
        return self.rest_f + share * (top_f - self.rest_f)


@dataclass(frozen=True, kw_only=True)
class Delivered:
    """A delivered draw at ``at`` (``draw``): through the walk's valve
    or, ``undiluted``, the tank's water whole (``NO_VALVE``)."""

    at: datetime
    gal: float
    inflow_f: float
    undiluted: bool = False


@dataclass(frozen=True)
class Books:
    """Where a walk's heat went, BTU, and its electricity, Wh. The
    tank's heat moves by ``compressor_btu + element_btu - loss_btu -
    flowing_btu - drawn_btu``."""

    loss_btu: float = 0.0
    compressor_btu: float = 0.0
    compressor_wh: float = 0.0
    #: The hours the compressor drew its map's power, and the
    #: condenser's water the map was read at times those hours, °F·h.
    compressor_h: float = 0.0
    compressor_water_f_h: float = 0.0
    #: The hours the condenser's heat went into the tank (from the
    #: start's hold, credited), and the probes' mean times those hours,
    #: °F·h: the water the heat's map was fitted against, on mixed
    #: climbs (``CompressorParams.heat_domain_water_f``). The map is read
    #: at the condenser's water, under that mean in a layered tank.
    compressor_heat_h: float = 0.0
    compressor_mean_f_h: float = 0.0
    element_btu: float = 0.0
    element_wh: float = 0.0
    flowing_btu: float = 0.0
    drawn_btu: float = 0.0
    #: The tank water the delivered draws took, gal.
    withdrawn_gal: float = 0.0

    def __add__(self, other: Books) -> Books:
        # Field by field: a walk adds books at every step.
        return Books(
            loss_btu=self.loss_btu + other.loss_btu,
            compressor_btu=self.compressor_btu + other.compressor_btu,
            compressor_wh=self.compressor_wh + other.compressor_wh,
            compressor_h=self.compressor_h + other.compressor_h,
            compressor_water_f_h=self.compressor_water_f_h
            + other.compressor_water_f_h,
            compressor_heat_h=self.compressor_heat_h + other.compressor_heat_h,
            compressor_mean_f_h=self.compressor_mean_f_h
            + other.compressor_mean_f_h,
            element_btu=self.element_btu + other.element_btu,
            element_wh=self.element_wh + other.element_wh,
            flowing_btu=self.flowing_btu + other.flowing_btu,
            drawn_btu=self.drawn_btu + other.drawn_btu,
            withdrawn_gal=self.withdrawn_gal + other.withdrawn_gal,
        )

    @property
    def net_btu(self) -> float:
        """The heat the tank gained."""
        return (
            self.compressor_btu
            + self.element_btu
            - self.loss_btu
            - self.flowing_btu
            - self.drawn_btu
        )


@dataclass(frozen=True)
class Walked:
    """A walk's result: the tank where it ended, ``end`` (the stop's
    instant when ``stopped``), its books, the tank at each step's end,
    the start's first, and each step's books, the first step's first
    (one fewer than ``path``)."""

    state: TankState
    end: datetime
    stopped: bool
    books: Books
    path: tuple[tuple[datetime, TankState], ...]
    steps: tuple[Books, ...] = ()
    #: The tank just before and just after the delivered draws at each
    #: instant some were taken.
    drops: tuple[tuple[datetime, TankState, TankState], ...] = ()


def _within(value: float, bounds: tuple[float, float] | None) -> float:
    if bounds is None:
        return value
    return min(max(value, bounds[0]), bounds[1])


def _overlap_h(
    a: datetime, b: datetime, start: datetime, end: datetime | None
) -> float:
    lo = max(a, start)
    hi = b if end is None else min(b, end)
    return max(0.0, (hi - lo).total_seconds() / 3600.0)


def _grid_after(t: datetime, step: timedelta) -> datetime:
    """The first instant after ``t`` on the clock's ``step`` grid."""
    k = math.floor((t - _EPOCH) / step) + 1
    return _EPOCH + step * k


@dataclass(frozen=True)
class _Walk:
    lay: Layout
    air_f: Callable[[datetime], float]
    heating: Heating
    flowing: tuple[Flowing, ...]
    draws: tuple[Delivered, ...]
    valve: tuple[float, float]
    undiluted_share: float = 0.0
    #: The steps and draws made so far, by ``walk``'s ``kept``.
    kept: Kept | None = field(default=None, repr=False, compare=False)
    #: The draws at each instant some are, in order of size.
    at: dict[datetime, tuple[Delivered, ...]] = field(
        init=False, repr=False, compare=False
    )
    #: ``flowing``'s indices by start, their starts, and the latest end
    #: of each and those before it: the flows over a span are found by
    #: bisection, not by a pass over every flow at every step.
    _by_start: tuple[int, ...] = field(init=False, repr=False, compare=False)
    _starts: tuple[datetime, ...] = field(init=False, repr=False, compare=False)
    _ends_by: tuple[datetime, ...] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        at: dict[datetime, list[Delivered]] = {}
        for d in self.draws:
            at.setdefault(d.at, []).append(d)
        object.__setattr__(
            self,
            "at",
            {t: tuple(sorted(ds, key=lambda d: d.gal)) for t, ds in at.items()},
        )
        order = sorted(
            range(len(self.flowing)), key=lambda i: self.flowing[i].start
        )
        ends: list[datetime] = []
        for i in order:
            end = self.flowing[i].end
            ends.append(end if not ends else max(ends[-1], end))
        object.__setattr__(self, "_by_start", tuple(order))
        object.__setattr__(
            self, "_starts", tuple(self.flowing[i].start for i in order)
        )
        object.__setattr__(self, "_ends_by", tuple(ends))

    def flows_over(self, a: datetime, b: datetime) -> list[Flowing]:
        """The flows that may run in ``[a, b]``, in ``flowing``'s order:
        every one starting by ``b`` and ending after ``a``."""
        lo = bisect_right(self._ends_by, a)
        hi = bisect_right(self._starts, b)
        return [
            self.flowing[i]
            for i in sorted(self._by_start[lo:hi])
            if self.flowing[i].end > a
        ]

    def instants(self, start: datetime, end: datetime) -> list[datetime]:
        """Where a step must end: wherever what acts on the tank
        changes."""
        out: set[datetime] = set()
        c = self.heating.compressor
        if c is not None:
            out.update(
                x for x in (c.on_at, c.heats_at, c.off_at, c.fan_high_at) if x
            )
        for e in self.heating.elements:
            out.update((e.on_at, e.on_at + e.lag))
            if e.off_at is not None:
                out.update((e.off_at, e.off_at + e.lag))
        for f in self.flowing:
            out.update((f.start, f.end))
        out.update(d.at for d in self.draws)
        return sorted(x for x in out if start < x < end)

    def active(self, t: datetime) -> bool:
        """Whether anything heats or flows from ``t``."""

        def on(a: datetime, b: datetime | None) -> bool:
            return a <= t and (b is None or t < b)

        c = self.heating.compressor
        if c is not None and on(c.on_at, c.off_at):
            return True
        for e in self.heating.elements:
            off = None if e.off_at is None else e.off_at + e.lag
            if on(e.on_at, off):
                return True
        return any(on(f.start, f.end) for f in self.flows_over(t, t))

    def next_end(
        self,
        t: datetime,
        end: datetime,
        instants: Sequence[datetime],
        idle_step: timedelta,
        active_step: timedelta,
    ) -> datetime:
        """Where the step from ``t`` ends: on the clock's grid, at the
        next of ``instants`` or at ``end``, the first."""
        step = active_step if self.active(t) else idle_step
        k = bisect_right(instants, t)
        return min([_grid_after(t, step), end, *instants[k : k + 1]])

    def drawn(self, t: datetime, state: TankState) -> tuple[TankState, Books]:
        """The draws at ``t`` taken, in order of size."""
        if self.kept is None:
            return self._drawn(t, state)
        key = (t, t, id(state), self.at.get(t, ()))
        if key not in self.kept:
            self.kept[key] = (state, self._drawn(t, state))
        return self.kept[key][1]

    def _drawn(self, t: datetime, state: TankState) -> tuple[TankState, Books]:
        heat = gal = 0.0
        for d in self.at.get(t, ()):
            out = draw(
                self.lay,
                state,
                d.gal,
                d.inflow_f,
                NO_VALVE if d.undiluted else self.valve,
                self.undiluted_share,
            )
            state = out.state
            heat += out.heat_btu
            gal += out.withdrawn_gal
        return state, Books(drawn_btu=heat, withdrawn_gal=gal)

    def step(
        self, a: datetime, b: datetime, state: TankState
    ) -> tuple[TankState, Books]:
        """The tank from ``a`` (the draws there taken) to ``b``: the
        compressor's start stir where its heating begins at ``a`` (it
        still running), the
        heat in (the upper element's by its plume, ``rise``), the
        flows, the jacket, conduction, then any inversion turned
        over."""
        flows = self.flows_over(a, b)
        if self.kept is None:
            return self._step(a, b, state, flows)
        key = (a, b, id(state), tuple(flows))
        if key not in self.kept:
            self.kept[key] = (state, self._step(a, b, state, flows))
        return self.kept[key][1]

    def _step(
        self, a: datetime, b: datetime, state: TankState, flows: list[Flowing]
    ) -> tuple[TankState, Books]:
        lay = self.lay
        hours = (b - a).total_seconds() / 3600.0
        air = self.air_f(a)
        heat = [0.0] * lay.layers
        # The step's books, summed here and made once at its end.
        c_btu = c_wh = c_h = c_water = c_heat_h = c_mean = 0.0
        e_btu = e_wh = flowing = 0.0
        c = self.heating.compressor
        credit = 1.0 if self.heating.credited else 0.0
        if c is not None:
            if (
                c.stirs
                and a == c.heats_at
                and (c.off_at is None or a < c.off_at)
                and self.heating.credited
            ):
                state = stir(lay, state)
            water = _within(condenser_water_f(lay, state), lay.map_water_f)
            read_air = _within(air, lay.map_air_f)
            fan = (
                c.fan_high_at is not None and a >= c.fan_high_at
                if c.fan_held
                else None
            )
            q = (
                credit
                * c.scale
                * heat_btu_h(c.params, read_air, water)
                * _overlap_h(a, b, c.heats_at, c.off_at)
            )
            on_h = _overlap_h(a, b, c.on_at, c.off_at)
            wh = power_w(c.params, read_air, water, fan_high=fan) * on_h
            # ``condenser_heat`` on layers holding none yet.
            heat = [0.0 + q * w for w in lay.condenser_weights]
            heat_h = credit * _overlap_h(a, b, c.heats_at, c.off_at)
            c_btu += q
            c_wh += wh
            c_h += on_h
            c_water += water * on_h
            c_heat_h += heat_h
            if heat_h:
                c_mean += sum(observe(lay, state)) / 2.0 * heat_h
        plumes: list[tuple[Zone, float]] = []
        for e in self.heating.elements:
            off = None if e.off_at is None else e.off_at + e.lag
            heating_h = _overlap_h(a, b, e.on_at + e.lag, off)
            q = credit * e.watts * BTU_PER_WH * heating_h
            wh = e.watts * _overlap_h(a, b, e.on_at, e.off_at)
            if e.zone == "upper" and lay.upper_plume_excess_f > 0.0:
                plumes.append((e.zone, q))
            else:
                heat = [
                    x + y
                    for x, y in zip(
                        heat, element_heat(lay, e.zone, q), strict=True
                    )
                ]
            e_btu += q
            e_wh += wh
        if any(heat):
            state = add_heat(lay, state, heat)
        for zone, q in plumes:
            state = rise(lay, state, zone, q, plume_gal(lay, state, zone, q))
        for f in flows:
            gal = f.gpm * 60.0 * _overlap_h(a, b, f.start, f.end)
            if gal > 0.0:
                out = flow(lay, state, gal, f.inflow_at(state.layers_f[-1]))
                state = out.state
                flowing += out.heat_btu
        state, lost = lose(lay, state, air, hours)
        _checked(state)
        state = _checked(mix(conduct(lay, state, hours)))
        return state, Books(
            loss_btu=0.0 + lost,
            compressor_btu=c_btu,
            compressor_wh=c_wh,
            compressor_h=c_h,
            compressor_water_f_h=c_water,
            compressor_heat_h=c_heat_h,
            compressor_mean_f_h=c_mean,
            element_btu=e_btu,
            element_wh=e_wh,
            flowing_btu=flowing,
        )


def walk(
    lay: Layout,
    state: TankState,
    start: datetime,
    end: datetime,
    *,
    air_f: Callable[[datetime], float],
    heating: Heating = Heating(),
    flowing: Sequence[Flowing] = (),
    draws: Sequence[Delivered] = (),
    valve: tuple[float, float] = NO_VALVE,
    undiluted_share: float = 0.0,
    stop: Callable[[TankState], bool] | None = None,
    idle_step: timedelta = IDLE_STEP,
    active_step: timedelta = ACTIVE_STEP,
    kept: Kept | None = None,
) -> Walked:
    """The tank from ``start`` to ``end`` under ``heating``, the
    ``flowing`` draws and the delivered ``draws`` (those in ``[start,
    end)``, through ``valve``, ``undiluted_share`` of a gallon's cold
    side from the tank as well: ``draw``), the air ``air_f`` reads.

    Steps end on the clock's grid, every ``idle_step`` with nothing
    heating or flowing and every ``active_step`` while something is, and
    wherever what acts changes, so a walk split at a step's end is the
    walk whole. Within a step the draws at its start are taken, the
    compressor's start stirs the bottom where its heating begins there
    (``stir``), then the heat goes in (the condenser's by its map at the
    air and the water at the step's start, held to the envelope
    ``Layout.map_air_f`` and ``map_water_f``; then the upper element's,
    by its plume, ``rise``), the water flows, the jacket
    loses, the layers conduct, and inversions turn over. ``stop``, read
    after each step,
    ends the walk at the first instant it holds, to
    ``CUT_RESOLUTION``.

    ``kept`` is for walks of one tank, air and ``heating`` that share
    what they walk alike: each step is looked up there before it is
    made, and kept there after."""
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("the walk's instants are aware")
    if idle_step <= timedelta(0) or active_step <= timedelta(0):
        raise ValueError("the walk's steps are positive")
    _layers(lay, state)
    w = _Walk(
        lay,
        air_f,
        heating,
        tuple(flowing),
        tuple(d for d in draws if start <= d.at < end),
        valve,
        undiluted_share,
        kept,
    )
    instants = w.instants(start, end)
    books = Books()
    path: list[tuple[datetime, TankState]] = [(start, state)]
    steps: list[Books] = []
    drops: list[tuple[datetime, TankState, TankState]] = []
    t = start
    if stop is not None and stop(state):
        return Walked(state, t, True, books, tuple(path))
    while t < end:
        nxt = w.next_end(t, end, instants, idle_step, active_step)
        took: tuple[TankState, Books] | None = None
        if t in w.at:
            # Taken once, for the step and any cut of it below.
            took = taken, b = w.drawn(t, state)
            drops.append((t, state, taken))
            if stop is not None and stop(taken):
                # A draw here meets it.
                path.append((t, taken))
                steps.append(b)
                return Walked(
                    taken,
                    t,
                    True,
                    books + b,
                    tuple(path),
                    tuple(steps),
                    tuple(drops),
                )
        new, b = _step(w, t, nxt, state, took)
        if stop is not None and stop(new):
            at, new, b = _cut(w, t, nxt, state, stop, took)
            path.append((at, new))
            steps.append(b)
            return Walked(
                new,
                at,
                True,
                books + b,
                tuple(path),
                tuple(steps),
                tuple(drops),
            )
        books += b
        state, t = new, nxt
        path.append((t, state))
        steps.append(b)
    return Walked(
        state, t, False, books, tuple(path), tuple(steps), tuple(drops)
    )


@dataclass(frozen=True, kw_only=True)
class Planned:
    """One of ``walk``'s steps before any tank is walked through it:
    its end, its hours, the air it reads, and what acts in it, none of
    which the tank changes."""

    end: datetime
    hours: float
    air_f: float
    draws: tuple[Delivered, ...]
    #: The compressor's start stirs the tank as it begins (``stir``).
    stirs: bool
    #: The hours the condenser heats, times the run's ``scale``.
    heat_h: float
    #: Each element's heat into the water, BTU.
    elements: tuple[tuple[Zone, float], ...]
    #: Each flow and its gallons.
    flows: tuple[tuple[Flowing, float], ...]


def plan(
    lay: Layout,
    start: datetime,
    end: datetime,
    *,
    air_f: Callable[[datetime], float],
    heating: Heating = Heating(),
    flowing: Sequence[Flowing] = (),
    draws: Sequence[Delivered] = (),
) -> list[Planned]:
    """``walk``'s steps from ``start`` to ``end`` with no ``stop``, for
    a caller that walks many tanks through the same ones
    (``physics.batched``)."""
    w = _Walk(
        lay,
        air_f,
        heating,
        tuple(flowing),
        tuple(d for d in draws if start <= d.at < end),
        NO_VALVE,
    )
    instants = w.instants(start, end)
    c = heating.compressor
    credit = 1.0 if heating.credited else 0.0
    out: list[Planned] = []
    t = start
    while t < end:
        b = w.next_end(t, end, instants, IDLE_STEP, ACTIVE_STEP)
        elements: list[tuple[Zone, float]] = []
        for e in heating.elements:
            off = None if e.off_at is None else e.off_at + e.lag
            q = credit * e.watts * BTU_PER_WH
            q *= _overlap_h(t, b, e.on_at + e.lag, off)
            if q:
                elements.append((e.zone, q))
        flows = [
            (f, f.gpm * 60.0 * _overlap_h(t, b, f.start, f.end))
            for f in w.flows_over(t, b)
        ]
        out.append(
            Planned(
                end=b,
                hours=(b - t).total_seconds() / 3600.0,
                air_f=air_f(t),
                draws=w.at.get(t, ()),
                stirs=c is not None
                and c.stirs
                and t == c.heats_at
                and (c.off_at is None or t < c.off_at)
                and heating.credited,
                heat_h=0.0
                if c is None
                else credit * c.scale * _overlap_h(t, b, c.heats_at, c.off_at),
                elements=tuple(elements),
                flows=tuple(x for x in flows if x[1] > 0.0),
            )
        )
        t = b
    return out


def step_of(
    lay: Layout,
    start: datetime,
    end: datetime,
    *,
    air_f: Callable[[datetime], float],
    heating: Heating = Heating(),
    flowing: Sequence[Flowing] = (),
    draws: Sequence[Delivered] = (),
    valve: tuple[float, float] = NO_VALVE,
    undiluted_share: float = 0.0,
) -> Callable[[TankState], tuple[TankState, Books]]:
    """One of ``walk``'s steps, from ``start`` to ``end``, as a
    function of the tank at ``start``: the draws at ``start`` taken
    first, then the step, with ``end`` equal to ``start`` the draws
    alone. A step's span is the walk's, whatever the tank (``walk``), so
    a walk is these functions in turn."""
    w = _Walk(
        lay,
        air_f,
        heating,
        tuple(flowing),
        tuple(d for d in draws if d.at == start),
        valve,
        undiluted_share,
    )
    if end == start:
        return lambda state: w.drawn(start, state)
    return lambda state: _step(w, start, end, state)


def _step(
    w: _Walk,
    a: datetime,
    b: datetime,
    state: TankState,
    took: tuple[TankState, Books] | None = None,
) -> tuple[TankState, Books]:
    """The tank from ``a`` to ``b``, the draws at ``a`` taken first:
    ``took`` is their result (``_Walk.drawn``) where the caller has
    it."""
    if a not in w.at:
        # No draw's books to add: the step's are the whole.
        return w.step(a, b, state)
    taken, drawn = w.drawn(a, state) if took is None else took
    new, books = w.step(a, b, taken)
    return new, drawn + books


def _cut(
    w: _Walk,
    a: datetime,
    b: datetime,
    state: TankState,
    stop: Callable[[TankState], bool],
    took: tuple[TankState, Books] | None = None,
) -> tuple[datetime, TankState, Books]:
    """The first instant in ``(a, b]`` ``stop`` holds, to
    ``CUT_RESOLUTION``, and the tank and the books from ``a`` to it.
    ``took`` is the draws at ``a`` taken (``_step``)."""
    lo, hi = a, b
    while hi - lo > CUT_RESOLUTION:
        mid = lo + (hi - lo) / 2
        if stop(_step(w, a, mid, state, took)[0]):
            hi = mid
        else:
            lo = mid
    new, books = _step(w, a, hi, state, took)
    return hi, new, books
