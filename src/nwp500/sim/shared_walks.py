"""The tank stepped once for the walks that step it alike.

Alternatives from one start (``api.simulate_many``) mostly walk the same
tank: what one writes often changes nothing, or nothing until some
instant. ``SharedTank`` is the physics they share. Each alternative runs
the engine in full, so its firmware state, its writes and its end are
its own; only the tank's steps under them are shared
(``physics.stratified.walk``'s ``kept``). A step depends on its span,
the tank it begins from, what heats, and what flows or is drawn, so one
equal in those is the same step, and no rule of the heater's comes into
it.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from nwp500.sim.physics import stratified as st
from nwp500.sim.tank_physics import Running, TankPhysics, TankState


class SharedTank(TankPhysics):
    """``TankPhysics`` keeping the steps it makes, for the walks of one
    ``simulate_many`` over one span. A tank is known by its identity:
    the start's is made once for equal probes or layers, and each later
    one comes of a step or a draw kept here."""

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self._steps: dict[Running, st.Kept] = {}
        #: The tanks made outside a walk, by how, each beside the tank
        #: it was made from, held so that one's ``id`` stays its own.
        self._tanks: dict[tuple[Any, ...], tuple[TankState, st.TankState]] = {}

    def _kept(self, running: Running) -> st.Kept:
        return self._steps.setdefault(running, {})

    def estimate(
        self,
        upper_f: float,
        lower_f: float,
        at: datetime | None = None,
        heated: float = 0.0,
    ) -> st.TankState:
        key = ("estimate", upper_f, lower_f, at, heated)
        if key not in self._tanks:
            made = super().estimate(upper_f, lower_f, at, heated)
            self._tanks[key] = (None, made)
        return self._tanks[key][1]

    def layers(self, layers_f: Sequence[float]) -> st.TankState:
        key = ("layers", *layers_f)
        if key not in self._tanks:
            self._tanks[key] = (None, super().layers(layers_f))
        return self._tanks[key][1]

    def at_probes(
        self, state: TankState, upper_f: float, lower_f: float
    ) -> st.TankState:
        key = ("at_probes", id(state), upper_f, lower_f)
        if key not in self._tanks:
            made = super().at_probes(state, upper_f, lower_f)
            self._tanks[key] = (state, made)
        return self._tanks[key][1]

    def draw(
        self,
        at: datetime,
        state: TankState,
        gal: float,
        undiluted: bool = False,
    ) -> st.TankState:
        key = ("draw", at, id(state), gal, undiluted)
        if key not in self._tanks:
            made = super().draw(at, state, gal, undiluted)
            self._tanks[key] = (state, made)
        return self._tanks[key][1]
