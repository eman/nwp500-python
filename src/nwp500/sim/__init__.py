"""nwp500's heater simulator.

- ``simulate(scenario, params)``: walk a ``Scenario`` from its start to
  its end, and return a ``SimulationResult``.
- ``simulate_many(scenarios, params)``: ``simulate`` of each, walking
  once what alternatives from one start share.
- ``recovery(state, settings, environment, params, at=...)``: the first
  heating interval from an instant ("when will the tank be hot?").
- ``standby(state, environment, loads, params, start=..., until=...)``:
  the tank coasting with no heating.
- ``readiness(state, settings, params)``: how much hot water the tank
  can deliver now; ``time_to_ready(scenario, params)``: whether it can
  run a bath, when it can in each heating mode, and the showers it is
  ready for;
- ``element_mode(scenario, params, mode=...)``: a stint in an element
  mode, the scenario walked with the mode written at its start;
- ``carry_on(walks, tail, params)``: each walk's end walked on through
  one tail, so changes are weighed with what each leaves behind;
- ``default_params(volume_code)``: one NWP500-65's parameters with no
  mixing valve; ``site_example_params`` that installation whole, valve
  included (``with_valve`` sets one); the parameters of one NWP500-65,
  with the tank resized to the 50 and 80 gal models' (``defaults.sized``).

``nwp500.sim_adapters`` builds a scenario's parts from the library's
models; ``sim.codec`` reads and writes scenarios as JSON documents.
"""

from nwp500.sim.api import (
    RunningStart,
    Step,
    Walker,
    active_cycle,
    deliverable_along,
    element_mode,
    forecast,
    linearize,
    next_recovery,
    readiness,
    recovery,
    recovery_cop,
    running_start,
    simulate,
    simulate_many,
    standby,
    time_to_ready,
)
from nwp500.sim.carry import SETTLED_F, Carried, carry_on
from nwp500.sim.defaults import (
    NO_VALVE,
    SITE_UNDILUTED_GPM,
    SITE_UNDILUTED_SHARE,
    SITE_VALVE,
    default_params,
    site_example_params,
    with_valve,
)
from nwp500.sim.delivery import Deliverable, DrawWindowResult, stored_kwh
from nwp500.sim.inputs import (
    AntiLegionellaCommand,
    CirculationRun,
    Commands,
    DemandResponseCommand,
    Draw,
    DrawWindow,
    Environment,
    HeaterState,
    History,
    Loads,
    PowerCommand,
    ReservationEntry,
    Scenario,
    Schedules,
    Settings,
    TouPeriod,
    VacationCommand,
    Write,
)
from nwp500.sim.linear import Linearization, ReadTerms, SlotTerms
from nwp500.sim.margins import StartMargin, start_margins
from nwp500.sim.params import (
    CirculationParams,
    HeaterParams,
    ReadinessParams,
    start_wear_usd,
)
from nwp500.sim.ready import (
    BathReady,
    ModeReady,
    Readiness,
    ShowersReady,
    recovery_as_of,
)
from nwp500.sim.result import (
    ActiveCycle,
    ElementInterval,
    ElementModeResult,
    ElementStart,
    Forecast,
    Heating,
    RecoveryResult,
    SimulationResult,
    Trace,
)

__all__ = (
    "AntiLegionellaCommand",
    "CirculationParams",
    "CirculationRun",
    "NO_VALVE",
    "SITE_UNDILUTED_GPM",
    "SITE_UNDILUTED_SHARE",
    "SITE_VALVE",
    "SETTLED_F",
    "BathReady",
    "Carried",
    "Deliverable",
    "DemandResponseCommand",
    "Draw",
    "DrawWindow",
    "DrawWindowResult",
    "ElementInterval",
    "ElementModeResult",
    "ElementStart",
    "Environment",
    "HeaterParams",
    "HeaterState",
    "Heating",
    "History",
    "Linearization",
    "Loads",
    "ModeReady",
    "PowerCommand",
    "Commands",
    "Readiness",
    "ReadinessParams",
    "ActiveCycle",
    "Forecast",
    "ReadTerms",
    "RecoveryResult",
    "ReservationEntry",
    "RunningStart",
    "Scenario",
    "Schedules",
    "Settings",
    "ShowersReady",
    "SimulationResult",
    "SlotTerms",
    "StartMargin",
    "TouPeriod",
    "Trace",
    "VacationCommand",
    "Write",
    "carry_on",
    "default_params",
    "deliverable_along",
    "element_mode",
    "active_cycle",
    "forecast",
    "linearize",
    "next_recovery",
    "readiness",
    "recovery",
    "recovery_cop",
    "running_start",
    "simulate",
    "simulate_many",
    "start_wear_usd",
    "Step",
    "Walker",
    "site_example_params",
    "standby",
    "start_margins",
    "stored_kwh",
    "recovery_as_of",
    "time_to_ready",
    "with_valve",
)
