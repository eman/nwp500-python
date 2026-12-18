"""The heater's firmware, as a state machine.

Every rule that decides when this heater's compressor and elements start
and stop, which mode is in force and which setpoint, is a transition
here: ``transition(state, event, settings, params)`` gives the state
after an event and the actions the heater takes, and nothing else. It
performs no I/O, reads no clock and keeps no state between calls. The
engine (``sim/engine.py``) is the event walk: it finds the next
event, moves the tank to it with the physics, applies ``transition``
and carries out the actions.

**The state** (``State``):

- the compressor (``Compressor.phase``): ``idle``; ``locked_out`` for
  the restart lockout after a stop; ``holding`` its start's hold;
  ``heating``; ``capped``, stopped short of its target by the TOU cap
  until the window closes. A start waiting out its lag or the lockout
  is ``pending``;
- the elements (``Element.phase``): ``off``; ``dead_time`` from an
  upper element's on-edge; ``heating``, in the ``upper`` or ``lower``
  zone;
- the mode (``ModeState``): the one in force, the one last written,
  and a write ``held`` until its window closes;
- the setpoint in force.

The timed phases (the lockout, the start's hold, an element's dead
time) end at their instants; ``transition`` moves them on at the first
event at or after it, which is how they are observed.

**The events** (``Event``): the walk begins (``Begins``,
``ElementWasOn``); a reservation entry fires (``EntryFires``); a direct
setpoint or mode write (``RawWrites``, ``SetpointWrite``,
``ModeWrite``), a Power Off among the modes (``POWER_OFF``); a TOU
window opens or closes (``WindowOpens``, ``WindowCloses``); the heater's
own trigger, the lower zone through ``hp_lower_on`` or the upper zone
short at a window (``HeaterTrigger``, and ``TriggerDeferred`` for one
inside the lockout); the upper zone at ``he_upper_on`` (``UpperRead``,
``UpperOnCrossed``); a recovery or an element run reaching its target
(``RecoveryDone``, ``ElementCheck``); a start coming due (``StartDue``);
the lockout, the start's hold or the dead time ending (``LockoutEnds``,
``StartHoldEnds``, ``DeadTimeEnds``); the heat pump leaving or
re-entering its operating range (``HeatPumpAvailability``); the walk's
end (``Horizon``).

**The rules**, each a function below named for it, with its measurement:

- **Its own triggers** (``sim/tou_triggers.py``): the lower zone
  reaching ``hp_lower_on``, held over a TOU window to its close, and the
  upper zone far short of the setpoint inside a window. In
  ``heat_pump`` the lower trigger waits while the upper zone is
  ``lower_hold_margin_f`` or more above the setpoint (a device test,
  2026-10-03; ``ControllerParams``). A trigger inside the restart
  lockout starts the compressor when the lockout ends.
- **Starts caused by writes.** Outside a TOU window, a setpoint
  write leaving the upper zone below the new setpoint started the
  compressor in 118 of 120 writes, ``write_start_lag_s`` later
  (``ControllerParams``); mode writes by rules of their own.
- **Reservation entries** fire in their minute whatever runs,
  setting the setpoint, then the mode; skipped in Vacation. Powered
  off, one fires and turns the heater on (a device test, 2026-09-24),
  judged as a mode write out of power-off. On a heater that is on, one
  repeating its state starts nothing.
- **Power Off**, an entry's or a direct write's, powers the heater off
  at its instant (``_power_off``): what runs stops, the restart lockout
  counting from there, and nothing starts until an entry or a direct
  mode write turns it on again. A Power Off entry keeps the heater's
  own setpoint, not the entry's (a device test).
- **The TOU cap**, judged at the recovery's end
  (``judge_cap``): one ending inside a window stops ``tou_cap_f``
  short of its target.
- **Mode writes** are held inside a TOU window (an entry's,
  whatever the mode; a direct write's, an element mode's), landing at
  the window's end unless withdrawn, and charged a start; a running
  element mode is dropped at a window's start.
- **The elements:** on entry to a mode at the mode's deficit, later in
  a stint as the upper zone reaches Energy Saver's ``he_upper_on`` or
  falls High Demand's re-engagement short of the setpoint, and on a
  setpoint raise; each runs to its off point (Energy Saver's upper
  element 1.62 °F short of the setpoint), Electric's lower element
  after its upper.
- **The operating range** (the user's manual, 3.13.1 and 3.13.4): the
  heat pump runs only with the air at 41-113 °F and the tank's water at
  50-149 °F (``ControllerParams``). Outside them a running compressor
  stops, every mode heats as Electric does (``heats_as``), and a start
  goes to the elements (``_fallback``); back inside, a recovery the
  elements were carrying returns to the compressor (``_availability``).
  None of it is on the record.

How the tank moves between events, and how far a recovery or an element
lifts it, is the physics': the controller reads the tank at each event
(``Tank``) and the predicted path where a rule is judged along it
(``trigger_ahead``, ``upper_on_crossing``, ``judge_cap``).
"""

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import pairwise
from types import MappingProxyType
from typing import Any, Final, Literal

from nwp500.sim.decay import Impulse
from nwp500.sim.params import ControllerParams, ElementParams
from nwp500.sim.physics.element import (
    DEVICE_MODE,
    ElementMode,
    HeaterMode,
    entry_bracket_f,
    entry_deficit_f,
    upper_off_deficit_f,
)
from nwp500.sim.tank_physics import Point, point_at
from nwp500.sim.tou_triggers import (
    LOWER_TRIGGER_HELD,
    Trigger,
    Window,
    heater_start,
    hold_in_doubt,
)

# ── Vocabulary ──────────────────────────────────────────────────────

#: The least step past an instant: "just after" it.
_INSTANT = timedelta(microseconds=1)

#: The heater's modes, by the names the simulation speaks.
HEAT_PUMP: Final = "heat_pump"
ENERGY_SAVER: Final = "energy_saver"
HIGH_DEMAND: Final = "high_demand"
ELECTRIC: Final = "electric"
ELEMENT_MODES: frozenset[str] = frozenset({ENERGY_SAVER, HIGH_DEMAND, ELECTRIC})
COMPRESSOR_MODES: frozenset[str] = frozenset(
    {HEAT_PUMP, ENERGY_SAVER, HIGH_DEMAND}
)
#: A write into these out of ``electric`` started the compressor
#: whatever the tank (4 of 4; flagged, the sample is small;
#: ``ControllerParams``).
ELECTRIC_EXIT: frozenset[str] = frozenset({ENERGY_SAVER, HIGH_DEMAND})

#: An element whose zone is this close to its target has finished: the
#: walk does not chase the last fraction of a degree a coast's loss
#: leaves.
ELEMENT_DONE_F = 0.05

#: A Power Off write or reservation entry, by the name the walk's
#: records give it: not a mode the heater heats in, but the heater
#: turned off (``_power_off``).
POWER_OFF: Final = "power_off"
#: What a write or an entry names: a mode, or Power Off.
WrittenMode = HeaterMode | Literal["power_off"]

#: The reason a recovery capped short of its target carries.
TOU_CAP_PROJECTED = "tou_cap_projected"
#: A reservation entry turned a powered-off heater on: seen in two device
#: runs, with what follows judged as a mode write (``_entry_fires``).
POWERED_ON_BY_ENTRY = "powered_on_by_entry"
#: A Power Off took effect inside a TOU window, at its instant: the
#: window holds an entry's mode to its close, and nothing has shown
#: whether it holds a Power Off (``_power_off``).
POWER_OFF_IN_WINDOW_UNOBSERVED = "power_off_in_window_unobserved"
#: A direct mode write turned a powered-off heater on, judged as an
#: entry's (``_mode_write``): out of Power Off the heater starts afresh
#: (``ControllerParams``), as an entry measured it.
POWERED_ON_BY_WRITE = "powered_on_by_write"
#: The heat pump was outside its operating range
#: (``ControllerParams.hp_air_range_f``, ``hp_water_range_f``) in the walk.
HEAT_PUMP_UNAVAILABLE = "heat_pump_unavailable"
#: Electric's element started later in a stint: by the heater's own
#: triggers and High Demand's upper rule, as the elements heat in the
#: heat pump's place. One mid-stint start is on the record.
ELECTRIC_LATER_STARTS_UNVERIFIED = "electric_later_starts_unverified"
#: ``hp_lower_on_f`` is at or over the setpoint, so the compressor's
#: lower trigger reads at the setpoint (``lower_trigger_f``): the record
#: holds the trigger at 104.9 °F for setpoints of 106.7-149 °F and none
#: under it.
LOWER_TRIGGER_AT_SETPOINT = "lower_trigger_at_setpoint"
#: A mode write held in a TOU window, landing at its close.
MODE_WRITE_HELD_PROJECTED = "mode_write_held_projected"
#: The elements heated in its place, by the manual's rule alone
#: (``_fallback``): no such takeover is on the record.
ENVELOPE_FALLBACK_UNVERIFIED = "envelope_fallback_unverified"

StartCause = Literal["heater", "write", "running"]
Source = Literal["compressor", "element"]
#: What started an element, when the heater did: Energy Saver's upper
#: zone reaching ``he_upper_on`` later in a stint; High Demand's upper
#: zone falling ``upper_reengages_below_setpoint_f`` short later in a
#: stint; Electric's lower element taking over from the upper; a
#: dropped element mode's re-evaluation (a compressor start).
ElementTrigger = Literal[
    "energy_saver_upper_on",
    "high_demand_upper_short",
    "electric_upper_short",
    "electric_lower_after_upper",
    "mode_dropped",
    "heat_pump_unavailable",
    "heat_pump_available",
]
StopReason = Literal[
    "target",
    "cap",
    "write",
    "mode",
    "power",
    "heat_pump",
    "envelope",
    "horizon",
]
#: How a mode interval ended: a write, the heater dropping the mode at a
#: window, or the horizon.
ModeEnd = Literal["write", "dropped", "horizon"]
#: Who made a write: the entries under evaluation (``plan``), or ``raw``
#: for a write replayed as made.
Owner = Literal["plan", "raw"]
Zone = Literal["upper", "lower"]
CompressorPhase = Literal["idle", "locked_out", "holding", "heating", "capped"]
ElementPhase = Literal["off", "dead_time", "heating"]


@dataclass(frozen=True)
class Start:
    """A start: when, what caused it, and what it serves."""

    at: datetime
    cause: StartCause
    #: The heater's own trigger, when ``cause`` is ``heater``.
    trigger: Trigger | ElementTrigger | None = None
    #: The entry or raw write whose write caused it (its ``id``),
    #: when ``cause`` is ``write``.
    serves: str | None = None
    #: What started: the compressor or an element.
    source: Source = "compressor"


@dataclass(frozen=True)
class Tank:
    """The probes at an event: the upper and the lower zone, °F."""

    upper_f: float
    lower_f: float


# ── State ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Compressor:
    """The compressor's state (``phase`` and the instants it keeps)."""

    phase: CompressorPhase = "idle"
    #: The start of the run in progress; None while it is off.
    start: Start | None = None
    #: When the start's hold ends (``holding``): the firmware's clock,
    #: from the start. Draws that hold the climb longer are the
    #: physics' (the recovery's path), not a state of the firmware.
    hold_until: datetime | None = None
    #: When it last stopped, which the restart lockout counts from.
    last_stop: datetime | None = None
    #: When a recovery last reached its end: a trigger cannot read the
    #: tank it left at that same instant.
    finished_at: datetime | None = None
    #: The close of the window a capped stop came in (``capped``).
    capped_until: datetime | None = None
    #: A start waiting out its lag or the lockout.
    pending: Start | None = None

    @property
    def running(self) -> bool:
        return self.start is not None


@dataclass(frozen=True)
class Element:
    """The elements' state: the phase and the zone heating."""

    phase: ElementPhase = "off"
    zone: Zone | None = None
    #: When its zone starts to rise: the on-edge plus the dead time for
    #: an upper element; the on-edge itself for the lower element.
    live_at: datetime | None = None
    #: Started in the heat pump's place, outside its operating range.
    in_place: bool = False
    #: Started by Electric's later rules, or the lower element after an
    #: upper one that was (``ELECTRIC_LATER_STARTS_UNVERIFIED``).
    later: bool = False
    #: In the heat pump's place, which came back with too little left
    #: for it: the elements finish the recovery (``_availability``).
    finishes: bool = False

    @property
    def running(self) -> bool:
        return self.phase != "off"


@dataclass(frozen=True)
class Held:
    """A mode write held inside a TOU window."""

    mode: HeaterMode
    serves: str | None
    #: The window's close, where it lands unless withdrawn.
    until: datetime
    #: Its place among the mode writes recorded (``RecordModeWrite``).
    ref: int


@dataclass(frozen=True)
class ModeState:
    """The mode in force, the one last written, and a held write."""

    #: The mode in force.
    in_force: HeaterMode
    #: The one last written, which a held write makes differ from it.
    commanded: HeaterMode
    held: Held | None = None
    #: How many mode writes were recorded: the next one's ``ref``.
    recorded: int = 0


@dataclass(frozen=True)
class State:
    """The heater's state between events."""

    setpoint_f: float
    mode: ModeState
    compressor: Compressor = field(default_factory=Compressor)
    element: Element = field(default_factory=Element)
    #: A powered-off heater an entry has turned on (``_entry_fires``).
    powered_on: bool = False
    #: Powered off partway through the walk, by a Power Off write or
    #: entry (``_power_off``), until an entry or a direct mode write
    #: turns it on again.
    powered_off: bool = False
    #: The heat pump inside its operating range
    #: (``HeatPumpAvailability``): outside it, it does not run.
    hp_available: bool = True


@dataclass(frozen=True)
class Settings:
    """The heater's own settings and what the caller supplies of it."""

    #: The lower zone's turn-on setting; None when unreadable, which
    #: disables the lower trigger.
    hp_lower_on_f: float | None
    #: The TOU windows in force: the device's, while its switch is on.
    tou_windows: tuple[Window, ...] = ()
    #: VACATION or POWER_OFF at the walk's start: nothing starts. In
    #: Vacation the device skips each entry as its minute passes, and
    #: does not run it late (a device test, 2026-09-24); powered off
    #: (``powered_off``) an entry fires and turns the heater on (the
    #: same test, two runs). A Power Off later in the walk is the
    #: state's (``State.powered_off``).
    heating_disabled: bool = False
    #: The heater is powered off at the walk's start, which is why
    #: heating is disabled.
    powered_off: bool = False
    #: The elements' thresholds and dead time.
    element: ElementParams = field(default_factory=ElementParams)
    #: The hold a compressor start begins with, minutes, by the minutes
    #: since it last stopped (None when not known): a fitted function
    #: the caller supplies. None holds none.
    start_hold: Callable[[float | None], float] | None = None


def initial_state(
    *,
    at: datetime,
    setpoint_f: float,
    mode: HeaterMode,
    running: bool,
    stopped_at: datetime | None,
    params: ControllerParams,
    hp_available: bool = True,
) -> State:
    """The heater at the walk's start. The compressor's last stop is the
    record's off-edge before the start (one stopped a minute before is
    still locked out); one running has no stop in force. A running
    compressor starts with ``Begins``. ``hp_available``: the heat pump
    inside its operating range then."""
    last = (
        None if running or stopped_at is None or stopped_at > at else stopped_at
    )
    c = Compressor(last_stop=last)
    return State(
        setpoint_f,
        ModeState(mode, mode),
        replace(c, phase=_off_phase(c, at, params)),
        Element(),
        hp_available=hp_available,
    )


# ── Events ──────────────────────────────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class Event:
    """Something that happens at ``at``, for ``transition`` to apply."""

    at: datetime
    #: The probes at ``at``; the engine fills it for an event it is
    #: handed back (``Then``).
    tank: Tank | None = None


@dataclass(frozen=True, kw_only=True)
class Begins(Event):
    """The walk begins: the compressor running, and what is left of its
    start's hold, minutes."""

    running: bool = False
    running_hold: float = 0.0
    #: An element on then too (``ElementWasOn`` follows).
    element_on: bool = False


@dataclass(frozen=True, kw_only=True)
class ElementWasOn(Event):
    """An element was on at the walk's start; ``since`` its on-edge,
    when known."""

    since: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class EntryFires(Event):
    """A reservation entry fires in its minute. ``ref`` is the
    caller's handle for it, carried to ``EntryFired``/``EntrySkipped``."""

    setpoint_f: float | None
    mode: WrittenMode | None
    serves: str | None = None
    ref: int = 0


@dataclass(frozen=True)
class Written:
    """A direct write as it was made: a setpoint, a mode (Power Off
    among them), or both."""

    setpoint_f: float | None
    mode: WrittenMode | None
    serves: str | None = None


@dataclass(frozen=True, kw_only=True)
class RawWrites(Event):
    """Every direct write made at one instant."""

    writes: tuple[Written, ...]


@dataclass(frozen=True, kw_only=True)
class SetpointWrite(Event):
    """A direct setpoint write. ``mode_follows``: a mode write at the
    same instant changes the mode, whose own rules then decide the
    elements. ``mode`` is what the write carried, for its record."""

    setpoint_f: float
    serves: str | None = None
    mode_follows: bool = False
    mode: WrittenMode | None = None


@dataclass(frozen=True, kw_only=True)
class ModeWrite(Event):
    """A direct mode write, or an entry's (``owner``); Power Off among
    them (``POWER_OFF``)."""

    mode: WrittenMode
    owner: Owner
    serves: str | None = None


@dataclass(frozen=True, kw_only=True)
class WindowOpens(Event):
    """A TOU window opens."""


@dataclass(frozen=True, kw_only=True)
class WindowCloses(Event):
    """A TOU window closes."""


@dataclass(frozen=True, kw_only=True)
class HeaterTrigger(Event):
    """The heater's own trigger starts the compressor now: found
    on the coast by ``trigger_ahead``, the lockout already waited."""

    trigger: Trigger | None


@dataclass(frozen=True, kw_only=True)
class TriggerDeferred(Event):
    """A trigger on the coast ahead starts the heater at ``starts_at``,
    beyond where this coast stops: when the restart lockout ends, or at
    a TOU window's close for a lower crossing inside it. It waits as a
    pending start, past the walk's end too, as the heater keeps it for
    a walk that goes on from there."""

    starts_at: datetime
    trigger: Trigger | None


@dataclass(frozen=True, kw_only=True)
class StartDue(Event):
    """A pending start's instant."""


@dataclass(frozen=True, kw_only=True)
class UpperRead(Event):
    """The upper zone read at an instant, for a later element start in
    Energy Saver or High Demand."""


@dataclass(frozen=True, kw_only=True)
class UpperOnCrossed(Event):
    """A coast took the upper zone down to where the mode's element
    starts later in a stint (found by ``upper_on_crossing``)."""


@dataclass(frozen=True, kw_only=True)
class ElementCheck(Event):
    """The running element's zone read: at its off point, it stops."""


@dataclass(frozen=True, kw_only=True)
class RecoveryDone(Event):
    """A recovery reached the end of its path: its target, or the cap's
    level (``capped``, judged by ``judge_cap``)."""

    capped: bool = False


@dataclass(frozen=True, kw_only=True)
class LockoutEnds(Event):
    """The restart lockout ends."""


@dataclass(frozen=True, kw_only=True)
class StartHoldEnds(Event):
    """The start's hold ends: the compressor heats."""


@dataclass(frozen=True, kw_only=True)
class DeadTimeEnds(Event):
    """The upper element's dead time ends: its zone rises."""


@dataclass(frozen=True, kw_only=True)
class HeatPumpAvailability(Event):
    """The heat pump enters or leaves its operating range: the air at
    the heater or the water in the tank (``ControllerParams``)."""

    available: bool


@dataclass(frozen=True, kw_only=True)
class Horizon(Event):
    """The walk's end: whatever runs is cut there."""


# ── Actions ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Note:
    """A reason the projection carries."""

    reason: str


@dataclass(frozen=True)
class SetpointSet:
    """The setpoint in force changed."""

    at: datetime
    setpoint_f: float


@dataclass(frozen=True)
class StartCompressor:
    """The compressor starts."""

    start: Start
    #: A start from off, charged its start-up; False for one running at
    #: the walk's start.
    startup: bool
    #: Its hold, minutes.
    hold_min: float


@dataclass(frozen=True)
class StopCompressor:
    """The compressor stops, and why."""

    at: datetime
    reason: StopReason


@dataclass(frozen=True)
class Retarget:
    """The running recovery's target moved: place it again."""

    at: datetime


@dataclass(frozen=True)
class StartElement:
    """An element starts in ``zone``; its zone rises from ``live_at``."""

    start: Start
    zone: Zone
    live_at: datetime
    #: Minutes it has run by ``start.at``, from its on-edge.
    credited_min: float


@dataclass(frozen=True)
class ElementRetarget:
    """The running element runs on to ``off_f`` in its zone."""

    off_f: float


@dataclass(frozen=True)
class StopElement:
    """The running element stops, and why."""

    at: datetime
    reason: StopReason
    #: The mode whose upper element stopped short of the setpoint, so
    #: its zone coasts on with the heat in transit; None when it does
    #: not.
    coast_mode: ElementMode | None = None


@dataclass(frozen=True)
class ModeSet:
    """The mode in force changed, and how the last one ended."""

    at: datetime
    mode: HeaterMode
    ended_by: ModeEnd


@dataclass(frozen=True)
class RecordModeWrite:
    """A mode write to record, whether or not it took: Power Off among
    them."""

    at: datetime
    mode: WrittenMode
    owner: Owner
    serves: str | None


@dataclass(frozen=True)
class ModeHeld:
    """Mode write ``ref`` is held to its window's close."""

    ref: int


@dataclass(frozen=True)
class ModeTook:
    """Mode write ``ref`` took effect."""

    ref: int
    at: datetime


@dataclass(frozen=True)
class ModeWithdrawn:
    """Held mode write ``ref`` was withdrawn by a later one."""

    ref: int
    at: datetime


@dataclass(frozen=True)
class Dropped:
    """The heater dropped element mode ``mode`` at a window's start."""

    at: datetime
    mode: HeaterMode


@dataclass(frozen=True)
class EntryFired:
    """Reservation entry ``ref`` fired."""

    ref: int


@dataclass(frozen=True)
class EntrySkipped:
    """Reservation entry ``ref`` was skipped, heating disabled
    (``disabled``)."""

    ref: int


@dataclass(frozen=True)
class RecordWrite:
    """A direct setpoint write that applied."""

    at: datetime
    setpoint_f: float
    mode: WrittenMode | None
    serves: str | None


@dataclass(frozen=True)
class Then:
    """Hand ``event`` back once the actions before it are carried out,
    with the tank as they leave it."""

    event: Event


Action = (
    Note
    | SetpointSet
    | StartCompressor
    | StopCompressor
    | Retarget
    | StartElement
    | ElementRetarget
    | StopElement
    | ModeSet
    | RecordModeWrite
    | ModeHeld
    | ModeTook
    | ModeWithdrawn
    | Dropped
    | EntryFired
    | EntrySkipped
    | RecordWrite
    | Then
)


# ── The transition ──────────────────────────────────────────────────


def heats_as(state: State) -> HeaterMode:
    """The mode the heater heats as: the one in force, or ``electric``
    while the heat pump is outside its operating range, when every mode
    heats with the elements (the user's manual, 3.13.4)."""
    return state.mode.in_force if state.hp_available else ELECTRIC


def powered_off(state: State, settings: Settings) -> bool:
    """Whether the heater is powered off now: by a Power Off in the walk
    (``State.powered_off``), or from the walk's start with no entry
    having turned it on since."""
    return state.powered_off or (settings.powered_off and not state.powered_on)


def disabled(state: State, settings: Settings) -> bool:
    """Whether heating is disabled now: Vacation, or powered off
    (``powered_off``)."""
    return powered_off(state, settings) or (
        settings.heating_disabled and not settings.powered_off
    )


class _Step:
    """One transition under way: the state as the rules move it, and
    the actions they take, in order."""

    def __init__(
        self,
        state: State,
        event: Event,
        settings: Settings,
        params: ControllerParams,
    ) -> None:
        self.state = state
        self.at = event.at
        self.tank = event.tank
        self.settings = settings
        self.params = params
        self.actions: list[Action] = []

    @property
    def upper(self) -> float:
        assert self.tank is not None
        return self.tank.upper_f

    @property
    def lower(self) -> float:
        assert self.tank is not None
        return self.tank.lower_f

    @property
    def sp(self) -> float:
        return self.state.setpoint_f

    @property
    def mode(self) -> HeaterMode:
        return self.state.mode.in_force

    @property
    def heats_as(self) -> HeaterMode:
        return heats_as(self.state)

    @property
    def disabled(self) -> bool:
        return disabled(self.state, self.settings)

    def act(self, action: Action) -> None:
        self.actions.append(action)

    def note(self, reason: str) -> None:
        self.actions.append(Note(reason))

    def compressor(self, **kw: Any) -> None:
        self.state = replace(
            self.state, compressor=replace(self.state.compressor, **kw)
        )

    def modes(self, **kw: Any) -> None:
        self.state = replace(self.state, mode=replace(self.state.mode, **kw))

    def pend(self, start: Start | None) -> None:
        self.compressor(pending=start)

    def in_tou(self) -> bool:
        return window_at(self.at, self.settings.tou_windows) is not None


def transition(
    state: State,
    event: Event,
    settings: Settings,
    params: ControllerParams,
) -> tuple[State, tuple[Action, ...]]:
    """The heater's state after ``event``, and the actions it takes, in
    the order it takes them."""
    s = _Step(_advance(state, event.at, params), event, settings, params)
    _HANDLERS[type(event)](s, event)
    return s.state, tuple(s.actions)


def _advance(state: State, at: datetime, params: ControllerParams) -> State:
    """The timed phases at ``at``: the lockout over, the start's hold
    over, the window a capped stop came in closed, the dead time
    over."""
    c = state.compressor
    if c.running:
        if (
            c.phase == "holding"
            and c.hold_until is not None
            and at >= c.hold_until
        ):
            c = replace(c, phase="heating")
    else:
        c = replace(c, phase=_off_phase(c, at, params))
    e = state.element
    if e.phase == "dead_time" and e.live_at is not None and at >= e.live_at:
        e = replace(e, phase="heating")
    if c is state.compressor and e is state.element:
        return state
    return replace(state, compressor=c, element=e)


def _off_phase(
    c: Compressor, at: datetime, params: ControllerParams
) -> CompressorPhase:
    if c.capped_until is not None and at < c.capped_until:
        return "capped"
    if c.last_stop is not None and at < c.last_stop + params.restart_lockout:
        return "locked_out"
    return "idle"


# ── The compressor ──


def not_before(
    state: State, params: ControllerParams, at: datetime
) -> datetime:
    """``at``, or the end of the restart lockout if that is later: after
    it stops, the compressor does not start again for
    ``restart_lockout_s`` (two device-run restarts on 2026-09-23 came
    5 min 28 s and 5 min 31 s after the stop)."""
    last = state.compressor.last_stop
    if last is None:
        return at
    return max(at, last + params.restart_lockout)


def _start_compressor(
    s: _Step,
    start: Start,
    *,
    startup: bool = True,
    hold: float | None = None,
) -> None:
    """The compressor starts. A start holds before the lower zone
    climbs, the longer the longer the compressor was off;
    one already running at the walk's start holds for what is left of
    its own. Then the element's later start reads the upper zone, as at
    any instant of a stint (``_read_upper``); not for one running at the
    walk's start, which the walk reads once an element on then is
    restored (``ElementWasOn``). With the heat pump outside its
    operating range the elements heat instead (``_fallback``)."""
    if s.mode == ELECTRIC:
        _electric_start(s, start)
        return
    if not s.state.hp_available:
        _fallback(s, start)
        return
    e = s.state.element
    if (
        e.running
        and e.in_place
        and (s.mode not in ELEMENT_MODES or e.zone == "lower")
    ):
        # An element heating in the heat pump's place, which this mode
        # would not run: the heat pump takes the recovery back.
        _stop_element(s, "heat_pump")
    c = s.state.compressor
    if hold is None:
        hold = 0.0
    if startup and s.settings.start_hold is not None:
        gap = (
            None
            if c.last_stop is None
            else (s.at - c.last_stop).total_seconds() / 60.0
        )
        hold = s.settings.start_hold(gap)
    s.compressor(
        phase="holding" if hold > 0.0 else "heating",
        start=start,
        hold_until=s.at + timedelta(minutes=hold),
        capped_until=None,
    )
    s.act(StartCompressor(start, startup, hold))
    if start.cause != "running":
        _read_upper(s)


def _stop_compressor(s: _Step, reason: StopReason) -> None:
    """The compressor stops, and the restart lockout counts from here;
    stopped by the cap, it is ``capped`` until the window closes."""
    window = (
        window_at(s.at, s.settings.tou_windows) if reason == "cap" else None
    )
    c = replace(
        s.state.compressor,
        start=None,
        hold_until=None,
        last_stop=s.at,
        finished_at=s.at,
        capped_until=None if window is None else window[1],
    )
    s.state = replace(
        s.state, compressor=replace(c, phase=_off_phase(c, s.at, s.params))
    )
    s.act(StopCompressor(s.at, reason))


def _would_stop(s: _Step, value: float, previous: float) -> bool:
    """Whether a setpoint of ``value``, replacing ``previous``, ends the
    running recovery. A lowering to at or below the upper zone ends the
    call for heat (19 of 25 on the record, and both device runs of
    2026-09-23). A raise does not: the recovery was running with the
    setpoint lower still, so the call was the lower zone's, which a
    raise does not end. And the lower zone already at the new setpoint,
    which is the cap's level inside a TOU window, is a finished
    recovery."""
    cap = s.params.tou_cap_f if s.in_tou() else 0.0
    lowered = value < previous and value <= s.upper
    return lowered or s.lower >= value - cap


def _write_starts(s: _Step, value: float, previous: float) -> bool:
    """Whether a write of ``value`` over ``previous`` starts the
    compressor: outside a TOU window when it leaves the upper zone
    short of the new setpoint (118 of 120); inside one when it leaves it
    more than ``window_write_starts_f`` short (16 of 17). The cases the
    record is thin on are flagged: outside a window a raise that leaves
    the tank at or above the setpoint (n = 1, and it started), and
    inside one a write 0-4 °F short (3 of 15). A lowering that leaves
    the tank at or above the setpoint is not flagged: 0 of 15 started
    (the hold-off of the 2026-10-03 device test among them)."""
    if s.disabled or s.mode == ELECTRIC:
        return False
    short = value - s.upper
    if not s.in_tou():
        if short <= 0 and value >= previous:
            s.note("write_start_uncertain")
        return short > 0
    if 0 < short <= s.params.window_write_starts_f:
        s.note("write_start_uncertain")
    return short > s.params.window_write_starts_f


def _write_start(s: _Step, serves: str | None) -> Start:
    """A write's start: ``write_start_lag_s`` after it (a median 30 s),
    or when the lockout ends."""
    return Start(
        not_before(s.state, s.params, s.at + s.params.write_start_lag),
        "write",
        serves=serves,
    )


def _mode_write_starts(
    s: _Step,
    mode: str,
    previous: str,
    *,
    note: bool = True,
    afresh: bool = False,
) -> bool:
    """Whether ``mode`` taking effect, out of ``previous``, starts the
    compressor (``ControllerParams``' record of 91 mode writes).
    Inside a window a change to ``heat_pump`` (a dropped element mode)
    is judged as a setpoint write is there (``window_write_starts_f``):
    the one device run, a drop 9.5 °F short, started it 21-32 s later
    (2026-09-20 01:35 UTC). A lower zone short of the setpoint
    (``mode_write_lower_starts_f``) starts it out of an element mode,
    whatever the upper zone, and otherwise only with the upper zone
    short too: Energy Saver landing out of ``heat_pump`` at a window's
    close, the upper zone 18.7 °F above the setpoint and the lower
    20.9 °F under it, started nothing (2026-09-21 04:00 UTC). A
    power-on (``afresh``) is judged as a write out of an element mode:
    the heater keeps no held lower trigger across it, and with the
    lower zone less short, into ``heat_pump`` it starts as a setpoint
    write does, on the upper zone short at all. Outside a window,
    power-ons with the upper zone 1.44 and 1.80 °F short started it
    31 s later, the lower zone 1.62 and 1.26 °F short (2026-12-10 01:30
    and 12-12 21:51 UTC), and one at the setpoint started it once in
    two (2026-09-24). The two that started nothing with the lower zone
    1.6 and 2.0 °F short were inside a window (2026-12-04 and 05). The
    thin cases are flagged."""
    if s.disabled or mode not in COMPRESSOR_MODES:
        return False
    p = s.params
    short = s.sp - s.upper
    if s.in_tou():
        if short <= p.window_write_starts_f and note:
            s.note("write_start_uncertain")
        return short > p.window_write_starts_f
    lower_short = s.sp - s.lower >= p.mode_write_lower_starts_f - 1e-9
    if lower_short and (short > 0.0 or previous in ELEMENT_MODES or afresh):
        return True
    if afresh and mode == HEAT_PUMP:
        starts = short > 0.0
        if note and not starts and s.sp - s.lower > p.power_on_no_start_seen_f:
            s.note("write_start_uncertain")
        return starts
    if mode == HEAT_PUMP:
        if short <= p.mode_write_starts_f and note:
            s.note("write_start_uncertain")
        return short > p.mode_write_starts_f
    if note and (
        short < p.energy_saver_write_seen_f
        or mode == HIGH_DEMAND
        or previous == ELECTRIC
    ):
        s.note("write_start_uncertain")
    return short > 0.0 or (previous == ELECTRIC and mode in ELECTRIC_EXIT)


# ── The elements ──


def _upper_off_deficit(state: State, settings: Settings) -> float:
    """How far short of the setpoint the upper element switches off:
    Energy Saver's ``upper_off_deficit_f`` (1.62 °F, n = 21 off-edges on
    15 days), else 0."""
    h = heats_as(state)
    if h in ELEMENT_MODES:
        mode: ElementMode = DEVICE_MODE[h]  # type: ignore[assignment]
        return upper_off_deficit_f(mode, settings.element)
    return 0.0


def _off_deficit(s: _Step, zone: Zone | None) -> float:
    """How far short of the setpoint an element in ``zone`` switches
    off (``_upper_off_deficit``; the lower element at the setpoint)."""
    if zone == "upper":
        return _upper_off_deficit(s.state, s.settings)
    return 0.0


def _start_element(
    s: _Step,
    start: Start,
    zone: Zone,
    since: datetime | None = None,
    *,
    later: bool = False,
    finishes: bool = False,
) -> None:
    """An element starts; ``later`` by Electric's later rules, and
    ``finishes`` the recovery the heat pump left it (``_availability``).
    The
    upper zone does not move for the dead time after an on-edge
    (1.21 min, 2026-10-02); the lower zone's rate spans its own. One
    already running at the walk's start has the rest of its dead time
    left when its on-edge (``since``) is known, and is taken to be past
    it, with a whole dead time's heat in transit, when it is not. A zone
    already at its off point stops it at once (``_check_element``)."""
    # Electric's rule in the heat pump's place (``heats_as``).
    in_place = not s.state.hp_available and s.mode != ELECTRIC
    ep = s.settings.element
    dead = ep.upper_dead_time_min if zone == "upper" else 0.0
    on_edge = start.at
    if start.cause == "running":
        on_edge = (
            since
            if since is not None and since <= start.at
            else start.at - timedelta(minutes=dead)
        )
    live_at = on_edge + timedelta(minutes=dead)
    s.state = replace(
        s.state,
        element=Element(
            "dead_time" if live_at > s.at else "heating",
            zone,
            live_at,
            in_place,
            later,
            finishes,
        ),
    )
    s.act(
        StartElement(
            start, zone, live_at, (start.at - on_edge).total_seconds() / 60.0
        )
    )
    for note in element_notes(zone, in_place, later):
        s.note(note)
    _check_element(s)


def held_notes(mode: HeaterMode, *, entry: bool) -> tuple[str, ...]:
    """What a mode write held in a TOU window rests on: a held
    ``heat_pump`` entry on the documented rule alone (``_mode_write``)."""
    if entry and mode == HEAT_PUMP:
        return ("heat_pump_entry_held_spec_only", MODE_WRITE_HELD_PROJECTED)
    return (MODE_WRITE_HELD_PROJECTED,)


def element_notes(
    zone: Zone, in_place: bool, later: bool = False
) -> tuple[str, ...]:
    """What an element's heat rests on: in the heat pump's place, the
    fallback's; started by Electric's later rules, theirs; then the
    model's, and the lower element's own."""
    notes: tuple[str, ...] = (
        (HEAT_PUMP_UNAVAILABLE, ENVELOPE_FALLBACK_UNVERIFIED)
        if in_place
        else ()
    )
    if later:
        notes += (ELECTRIC_LATER_STARTS_UNVERIFIED,)
    notes += ("element_model_small_n",)
    if zone == "lower":
        notes += (
            "lower_element_nine_runs",
            "upper_zone_dips_during_the_lower_phase",
        )
    return notes


def _check_element(
    s: _Step, reason: StopReason = "target", *, mode_follows: bool = False
) -> None:
    """A running element that has reached its off point stops, for
    ``reason`` (``_stop_element``); otherwise it runs on to it."""
    e = s.state.element
    if not e.running:
        return
    temp = s.upper if e.zone == "upper" else s.lower
    off = s.sp - _off_deficit(s, e.zone)
    if temp >= off - ELEMENT_DONE_F:
        _stop_element(s, reason, mode_follows=mode_follows)
    else:
        s.act(ElementRetarget(off))


def _stop_element(
    s: _Step, reason: StopReason, *, mode_follows: bool = False
) -> None:
    """An element stops. At its off point short of the setpoint (Energy
    Saver's upper element), the element's own or one a lowered setpoint
    brought to the zone, the zone coasts on with the heat in transit.
    In Electric the upper element hands over to the lower, at its own
    off point or a lowered setpoint's, unless a mode write at the same
    instant changes the mode at once (``mode_follows``; not one held to
    a window's end): the new mode's rule decides then."""
    e = s.state.element
    zone, later, finishes = e.zone, e.later, e.finishes
    coast: ElementMode | None = None
    if reason in ("target", "write") and _off_deficit(s, zone) > 0.0:
        coast = DEVICE_MODE[s.heats_as]  # type: ignore[assignment]
    s.state = replace(s.state, element=Element())
    s.act(StopElement(s.at, reason, coast))
    # A lowered setpoint brings the upper zone to its off point as the
    # element's own run does: the lower takes over either way.
    if (
        reason in ("target", "write")
        and not mode_follows
        and zone == "upper"
        and s.heats_as == ELECTRIC
        and s.lower < s.sp - ELEMENT_DONE_F
    ):
        _start_element(
            s,
            Start(
                s.at,
                "heater",
                trigger="electric_lower_after_upper",
                source="element",
            ),
            "lower",
            later=later,
            finishes=finishes,
        )


def later_upper_on(
    mode: HeaterMode, setpoint_f: float, element: ElementParams
) -> tuple[float, ElementTrigger] | None:
    """Where the upper element starts later in a stint, and why: in
    Energy Saver as the upper zone reaches ``he_upper_on``, an absolute
    104.9 °F (23 mid-stint starts a median 0.36 °F below it; a device run
    of 2026-09-21 13:54 UTC at a 107.6 °F setpoint engaged at 103.64,
    where a setpoint-relative rule said 71.6); in High Demand as it falls
    ``upper_reengages_below_setpoint_f`` short of the setpoint (4.1 °F,
    12 starts; the four of 2026-04-26/27 at 3.78-4.14). None in the other
    modes: Electric's is not measured (``later_start``)."""
    if mode == ENERGY_SAVER:
        return element.energy_saver_reengages_at_f, "energy_saver_upper_on"
    if mode == HIGH_DEMAND:
        return (
            setpoint_f - element.upper_reengages_below_setpoint_f,
            "high_demand_upper_short",
        )
    return None


def later_start(
    state: State, element: ElementParams
) -> tuple[float, ElementTrigger] | None:
    """Where the upper element starts later in a stint in the mode in
    force (``later_upper_on``). In Electric, as in High Demand, whose
    entry deficit is one probe step from Electric's: Electric's own is
    not measured (``ELECTRIC_LATER_STARTS_UNVERIFIED``). The elements
    in the heat pump's place keep to its triggers (``_fallback``)."""
    if state.mode.in_force == ELECTRIC:
        return (
            state.setpoint_f - element.upper_reengages_below_setpoint_f,
            "electric_upper_short",
        )
    return later_upper_on(heats_as(state), state.setpoint_f, element)


def later_on(
    state: State, settings: Settings
) -> tuple[float, ElementTrigger] | None:
    """Where the upper element starts later in a stint, and why: at the
    mode's level (``later_start``), short of where it stops
    (``_check_element``), so it never starts only to stop at once.
    Energy Saver's 104.9 °F is at or over the off point of a setpoint
    under 106.6 °F: there it starts as High Demand's does, 4.1 °F short
    of the setpoint (``upper_reengages_below_setpoint_f``), as Electric's
    does. Neither is measured there."""
    later = later_start(state, settings.element)
    if later is None:
        return None
    off = state.setpoint_f - _upper_off_deficit(state, settings)
    if later[0] < off - ELEMENT_DONE_F:
        return later
    element = settings.element
    return (
        state.setpoint_f - element.upper_reengages_below_setpoint_f,
        later[1],
    )


def _read_upper(s: _Step) -> None:
    """The upper element later in a stint (``later_on``): on with the
    upper zone at or under its level, short of its off point."""
    later = later_on(s.state, s.settings)
    off = s.sp - _off_deficit(s, "upper")
    if (
        later is None
        or s.disabled
        or s.state.element.running
        or s.upper >= off - ELEMENT_DONE_F
        or s.upper > later[0]
    ):
        return
    _start_element(
        s,
        Start(s.at, "heater", trigger=later[1], source="element"),
        "upper",
        later=s.mode == ELECTRIC,
    )


def _element_entry(s: _Step, start: Start, *, later: bool = False) -> None:
    """A mode taking effect: its upper element starts at once when the
    upper zone is at least the mode's entry deficit short (device runs
    of 2026-09-20/21: Energy Saver 1.8 °F, High Demand 0.72, Electric
    0.54, each bracketed on both sides); Electric's lower element when
    the upper has nothing to do (``sim/physics/element.py``)."""
    if s.disabled or s.heats_as not in ELEMENT_MODES or s.state.element.running:
        return
    mode: ElementMode = DEVICE_MODE[s.heats_as]  # type: ignore[assignment]
    ep = s.settings.element
    need = entry_deficit_f(mode, ep)
    low, high = entry_bracket_f(mode, ep)
    deficit = s.sp - s.upper
    if low < deficit < high:
        s.note("deficit_inside_the_start_threshold_bracket")
    if deficit > 0.0 and deficit >= need - 1e-9:
        _start_element(s, start, "upper", later=later)
    elif s.heats_as == ELECTRIC and s.lower < s.sp - ELEMENT_DONE_F:
        _start_element(s, start, "lower", later=later)


# ── Writes ──


def _setpoint(
    s: _Step,
    value: float,
    serves: str | None,
    *,
    mode_follows: bool,
    powering_on: bool = False,
) -> None:
    """The setpoint becomes ``value``, whoever wrote it, and the heater
    responds.

    A running element's off point follows the setpoint, and it stops
    once that is at or below its zone. In Energy Saver a raise leaving
    the upper zone the entry deficit short starts the element (n = 1),
    unless a mode write at the same instant changes the mode at once
    (not one held to a window's end): the new mode's entry rule decides
    then.

    A running recovery moves its target or stops (``_would_stop``);
    otherwise the write may start one (``_write_starts``). Each write
    decides afresh: a later one that does not start the heater cancels
    a start an earlier write had set going. The heater's own, waiting
    out the lockout, stands; one waiting for a TOU window's close is
    dropped by a change of setpoint before the close, and the coast from
    here finds it again if the tank still calls for it under the new
    one. That is *assumed*: no setpoint change has landed inside a
    window with a start waiting (measured to 2026-12-17); it keeps what
    a walk did before it carried the start on. Past the close the start
    waits on the lockout alone, and stands. It decides afresh whether
    the heat pump takes back a recovery the elements were finishing
    (``_unlatch``).
    An entry that powers the heater on in a mode taking now is judged
    as a power-on, with its setpoint (``_mode_write_starts``): the
    setpoint alone starts nothing then."""
    previous = s.sp
    s.state = replace(s.state, setpoint_f=value)
    s.act(SetpointSet(s.at, value))
    _unlatch(s)
    if s.state.element.running:
        _check_element(s, "write", mode_follows=mode_follows)
    elif (
        s.heats_as == ENERGY_SAVER
        and value > previous
        and not mode_follows
        and not s.disabled
        and s.upper
        <= value - entry_deficit_f("ENERGY_SAVER", s.settings.element) + 1e-9
    ):
        s.note("element_start_on_setpoint_raise_n1")
        _start_element(
            s, Start(s.at, "write", serves=serves, source="element"), "upper"
        )
    if s.state.compressor.running:
        if _would_stop(s, value, previous):
            _stop_compressor(s, "write")
        else:
            s.act(Retarget(s.at))
        return
    if powering_on:
        return
    pending = s.state.compressor.pending
    if _write_starts(s, value, previous):
        s.pend(_write_start(s, serves))
    elif pending is not None and (
        pending.cause == "write"
        or (
            pending.trigger == "lower_at_tou_close"
            and value != previous
            and s.in_tou()
        )
    ):
        s.pend(None)


def _holds(s: _Step, mode: WrittenMode, owner: Owner) -> bool:
    """Whether a write of ``mode`` now is held to the window's end
    (``_mode_write``): inside a TOU window, a mode not in force that an
    entry writes, or an element mode a direct write names. A Power Off
    is not (``_power_off``)."""
    return (
        mode != POWER_OFF
        and mode != s.mode
        and (owner != "raw" or mode in ELEMENT_MODES)
        and s.in_tou()
    )


def _takes(s: _Step, mode: WrittenMode, owner: Owner) -> bool:
    """Whether a write of ``mode`` now changes the mode in force at
    once: not to the mode in force, not held, not while heating is
    disabled. A Power Off takes whenever heating is not disabled."""
    return not s.disabled and mode != s.mode and not _holds(s, mode, owner)


def _mode_write(
    s: _Step,
    mode: HeaterMode,
    owner: Owner,
    serves: str | None,
    *,
    afresh: bool = False,
) -> None:
    """``mode`` is written to the heater: an entry's, or a direct write.

    A write over a held one withdraws it (a device run, 2026-09-21
    23:24 UTC). Inside a TOU window a mode that is not the one in force
    is **held** (landing at the window's end unless withdrawn: a device
    run of 2026-09-20 02:15 UTC, and a device test whose entry landed as
    its window ended) when

    - **an entry** writes it, whatever the mode
      (``docs/how-to/schedule-operation.rst``: an entry's mode does not
      take effect while a TOU window is in force; only its temperature
      does). The device test measured an element mode's entry only, so
      a held ``heat_pump`` entry rests on that documented rule and is
      flagged ``heat_pump_entry_held_spec_only``;
    - **a direct write** names an element mode: four in-window direct
      writes of Energy Saver did not take (device runs of 2026-09-20 at
      01:17, 01:26 and 02:15 UTC and 2026-09-21 at 23:24 UTC). A direct
      ``heat_pump`` takes at once: on 2026-04-16 21:23-22:14 UTC, TOU on
      and inside a window, five direct Electric to Heat Pump writes each
      took at once (the in-window High Demand or Electric to Heat Pump
      case of a write-response measurement: 1 of 1).

    A held write into a mode that heats with the compressor starts it as
    a write inside a window does (``window_write_starts_f``): two held
    Energy Saver writes with the compressor off, one leaving the upper
    zone 27.5 °F above the setpoint and one 2.4 °F short of it, started
    nothing for hours (2026-09-21 00:48 and 23:24 UTC).

    In Vacation the simulation holds no rule for a write that leaves
    it: it is recorded, and takes nothing. Powered off, a direct write
    turns the heater on in its mode, as an entry does
    (``POWERED_ON_BY_WRITE``). ``afresh`` is the heater turned on so:
    it re-evaluates even in the mode it had (out of ``power_off`` it
    starts afresh, 38 of 39 writes, ``ControllerParams``)."""
    ref = s.state.mode.recorded
    s.modes(recorded=ref + 1)
    s.act(RecordModeWrite(s.at, mode, owner, serves))
    if s.disabled:
        if owner != "raw" or not powered_off(s.state, s.settings):
            return
        s.state = replace(s.state, powered_on=True, powered_off=False)
        s.note(POWERED_ON_BY_WRITE)
        afresh = True
    held = s.state.mode.held
    s.modes(commanded=mode, held=None)
    if held is not None:
        s.act(ModeWithdrawn(held.ref, s.at))
    entry = owner != "raw"
    if _holds(s, mode, owner):
        s.act(ModeHeld(ref))
        window = window_at(s.at, s.settings.tou_windows)
        assert window is not None
        s.modes(held=Held(mode, serves, window[1], ref))
        for note in held_notes(mode, entry=entry):
            s.note(note)
        if (
            not s.state.compressor.running
            and s.mode != ELECTRIC
            and _mode_write_starts(s, mode, s.mode)
        ):
            s.note("mode_write_start_projected")
            s.pend(_write_start(s, serves))
        return
    _apply_mode(s, ref, mode, serves, afresh=afresh)


def _power_off(s: _Step, owner: Owner, serves: str | None) -> None:
    """A Power Off, an entry's or a direct write's: the heater powers
    off at once. On the heater tested, a Power Off entry powered it off
    at its minute, it kept its own setpoint rather than the entry's, and
    the next entry turned it on again (``_entry_fires``). Inside a TOU
    window it is taken at its instant too, which nothing has shown
    (``POWER_OFF_IN_WINDOW_UNOBSERVED``).

    A running compressor stops, the restart lockout counting from here
    as it does from a walk that starts powered off; a running element
    stops, its heat already on its way still reaching the water; a
    start pending is dropped, and a mode write held in a window is
    withdrawn. The tank coasts on, losing heat at the standby rate, and
    nothing starts while it is off (``disabled``), nor does a window's
    opening or close change its mode (``_window_opens``).

    In Vacation it is recorded and takes nothing, as any write out of
    Vacation; powered off already, it takes and changes nothing."""
    ref = s.state.mode.recorded
    s.modes(recorded=ref + 1)
    s.act(RecordModeWrite(s.at, POWER_OFF, owner, serves))
    off = powered_off(s.state, s.settings)
    if s.disabled and not off:
        return
    s.act(ModeTook(ref, s.at))
    if off:
        return
    if s.in_tou():
        s.note(POWER_OFF_IN_WINDOW_UNOBSERVED)
    s.pend(None)
    held = s.state.mode.held
    if held is not None:
        s.modes(held=None)
        s.act(ModeWithdrawn(held.ref, s.at))
    if s.state.compressor.running:
        _stop_compressor(s, "power")
    if s.state.element.running:
        _stop_element(s, "power")
    s.state = replace(s.state, powered_off=True)


def _apply_mode(
    s: _Step,
    ref: int,
    mode: HeaterMode,
    serves: str | None,
    *,
    afresh: bool = False,
) -> None:
    """A written mode takes effect: the heater re-evaluates, and an
    element mode's entry rule runs. Electric runs no heat pump (0 of 6),
    so it ends a recovery."""
    s.act(ModeTook(ref, s.at))
    previous = s.mode
    if mode == previous and not afresh:
        return
    if mode != previous:
        _set_mode(s, mode, "write")
    if s.state.compressor.running:
        if mode == ELECTRIC:
            _stop_compressor(s, "mode")
    elif _mode_write_starts(s, mode, previous, afresh=afresh):
        s.pend(_write_start(s, serves))
    _element_entry(s, Start(s.at, "write", serves=serves, source="element"))


def _unlatch(s: _Step) -> None:
    """A write calls for heat anew: the elements no longer finish what
    the heat pump left them (``Element.finishes``), and the heat pump's
    return is judged again at the next check, against the new call."""
    e = s.state.element
    if e.finishes:
        s.state = replace(s.state, element=replace(e, finishes=False))


def _set_mode(s: _Step, mode: HeaterMode, ended_by: ModeEnd) -> None:
    s.modes(in_force=mode)
    s.act(ModeSet(s.at, mode, ended_by))
    _unlatch(s)
    if mode == ELECTRIC:
        # No heat pump in Electric: a start a write set going is off.
        s.pend(None)
    if s.state.element.running and s.heats_as not in ELEMENT_MODES:
        _stop_element(s, "mode")
    if not s.state.hp_available and not s.disabled and mode != ELECTRIC:
        s.note(HEAT_PUMP_UNAVAILABLE)
    e = s.state.element
    in_place = not s.state.hp_available and mode != ELECTRIC
    if e.running and e.in_place != in_place:
        # A running element is now in the heat pump's place, or now
        # Electric's own (``_start_compressor``).
        if in_place:
            s.note(ENVELOPE_FALLBACK_UNVERIFIED)
        s.state = replace(s.state, element=replace(e, in_place=in_place))


# ── Handlers, one per event ──


def _begins(s: _Step, ev: Begins) -> None:
    """The walk begins. A compressor running then, outside Electric and
    with heating enabled, runs on, holding for what is left of its
    start's hold."""
    if ev.running and not s.disabled and s.mode != ELECTRIC:
        if not s.state.hp_available and ev.element_on:
            # The element on carries the recovery (``ElementWasOn``).
            s.note(HEAT_PUMP_UNAVAILABLE)
            return
        _start_compressor(
            s, Start(s.at, "running"), startup=False, hold=ev.running_hold
        )


def _element_was_on(s: _Step, ev: ElementWasOn) -> None:
    """An element on at the walk's start runs on, in an element mode
    (or with the heat pump outside its range): the upper while the upper
    zone is short, else the lower."""
    if s.disabled or s.heats_as not in ELEMENT_MODES or s.state.element.running:
        return
    zone: Zone = "upper" if s.upper < s.sp - ELEMENT_DONE_F else "lower"
    _start_element(
        s, Start(s.at, "running", source="element"), zone, since=ev.since
    )


def _entry_fires(s: _Step, ev: EntryFires) -> None:
    """The device fires an entry in its minute, whatever runs, setting its
    whole state: the setpoint first, so the mode's own rules judge the
    new setpoint, then the mode. On a heater that is on, a setpoint or
    mode equal to the heater's is no change and starts nothing
    (measured: 0 of 4, a device test). In Vacation the device skips it,
    and does not run it late (a device test, 2026-09-24). Powered off it
    fires and turns the heater on, in the entry's mode (the same test,
    two runs): a mode write out of ``power_off``, the entry's or, with
    none, the heater's, judged with the entry's setpoint as a write out
    of an element mode is (``_mode_write_starts``): the lower trigger
    the heater held while on is not held across a power-on, and its own
    triggers (``trigger_ahead``) take over after. Inside a TOU window,
    where the entry's mode is held, the setpoint is judged as a write
    there is. That is so whether the walk began powered off or a Power
    Off came in it. What a
    powered-off heater does with an entry that names no mode, or inside
    a TOU window, is unobserved.

    A Power Off entry powers the heater off and keeps its setpoint
    (``_power_off``); on a heater powered off already it fires and
    changes nothing."""
    off = powered_off(s.state, s.settings)
    if s.disabled and not off:
        s.act(EntrySkipped(ev.ref))
        return
    s.act(EntryFired(ev.ref))
    mode = ev.mode
    if mode == POWER_OFF:
        _power_off(s, "plan", ev.serves)
        return
    powering_on = off
    if powering_on:
        s.state = replace(s.state, powered_on=True, powered_off=False)
        s.note(POWERED_ON_BY_ENTRY)
    changes_mode = powering_on or (
        mode is not None and mode != s.state.mode.commanded
    )
    # The new mode decides only when it takes now: a power-on's mode
    # held in a window leaves the mode in force to judge the setpoint.
    decides = powering_on and not _holds(
        s, mode or s.state.mode.commanded, "plan"
    )
    follows = decides or (mode is not None and _takes(s, mode, "plan"))
    value = ev.setpoint_f
    if value is not None and abs(value - s.sp) > 1e-6:
        _setpoint(
            s,
            value,
            ev.serves,
            mode_follows=follows,
            powering_on=decides,
        )
    if changes_mode:
        _mode_write(
            s,
            mode or s.state.mode.commanded,
            "plan",
            ev.serves,
            afresh=powering_on,
        )


def _raw_writes(s: _Step, ev: RawWrites) -> None:
    """Direct writes made at one instant, each answered as an entry's
    is: every setpoint first, then every mode, whether one write carries
    both or they were listed apart in any order (the entry's order). The
    device's own order at one instant is unmeasured (no mode and
    setpoint write on the record share an instant; the three pairs
    17-67 ms apart come in either order). A Power Off among the modes
    comes last, so the heater ends the instant off (``_power_off``); on
    a heater powered off another mode turns it on (``_mode_write``)."""
    # A mode the writes change at once decides, as does one turning a
    # powered-off heater on; a held one does not.
    off = powered_off(s.state, s.settings)
    follows = any(
        w.mode is not None
        and (_takes(s, w.mode, "raw") or (off and w.mode != POWER_OFF))
        for w in ev.writes
    )
    for w in ev.writes:
        if w.setpoint_f is not None:
            s.act(
                Then(
                    SetpointWrite(
                        at=s.at,
                        setpoint_f=w.setpoint_f,
                        serves=w.serves,
                        mode_follows=follows,
                        mode=w.mode,
                    )
                )
            )
    # A Power Off last: at one instant it wins, whatever the order.
    modes = sorted(
        (w for w in ev.writes if w.mode is not None),
        key=lambda w: w.mode == POWER_OFF,
    )
    for w in modes:
        assert w.mode is not None
        s.act(
            Then(ModeWrite(at=s.at, mode=w.mode, owner="raw", serves=w.serves))
        )


def _setpoint_write(s: _Step, ev: SetpointWrite) -> None:
    """A direct setpoint write. One repeating the setpoint in force is
    no write."""
    if abs(ev.setpoint_f - s.sp) <= 1e-6:
        return
    s.act(RecordWrite(s.at, ev.setpoint_f, ev.mode, ev.serves))
    _setpoint(s, ev.setpoint_f, ev.serves, mode_follows=ev.mode_follows)


def _mode_write_event(s: _Step, ev: ModeWrite) -> None:
    mode = ev.mode
    if mode == POWER_OFF:
        _power_off(s, ev.owner, ev.serves)
        return
    _mode_write(s, mode, ev.owner, ev.serves)


def _window_opens(s: _Step, ev: WindowOpens) -> None:
    """The heater drops a running element mode at a window's start:
    back to the heat pump. On the record it did so at all 18 openings
    with an element mode in force (15 window starts at 14:00 or 15:00
    and 3 TOU switch-ons inside a window, 2026-01-01 to 10-02, each
    within 2 s), and within 11 s in a device run (2026-09-20 01:35
    UTC). Crossing a price-band boundary is untested. It re-evaluates,
    as that run's compressor start 21-32 s later shows. The mode
    returns only when a later write sets it again. A heater powered off
    runs no mode to drop: a window opening then, unobserved, changes
    nothing (``POWER_OFF_IN_WINDOW_UNOBSERVED``)."""
    if powered_off(s.state, s.settings):
        if s.mode in ELEMENT_MODES:
            s.note(POWER_OFF_IN_WINDOW_UNOBSERVED)
        return
    if s.mode not in ELEMENT_MODES:
        return
    s.note("element_mode_dropped_projected")
    previous = s.mode
    s.act(Dropped(s.at, previous))
    _set_mode(s, HEAT_PUMP, "dropped")
    s.modes(commanded=HEAT_PUMP)
    if not s.state.compressor.running and _mode_write_starts(
        s, HEAT_PUMP, previous
    ):
        s.pend(
            Start(
                not_before(s.state, s.params, s.at + s.params.write_start_lag),
                "heater",
                trigger="mode_dropped",
            )
        )


def _window_closes(s: _Step, ev: WindowCloses) -> None:
    """A mode write held in the window lands as it closes (a device
    test's entry landed as its window ended)."""
    held = s.state.mode.held
    if held is None or s.at != held.until:
        return
    s.modes(held=None)
    _apply_mode(s, held.ref, held.mode, held.serves)


def _heater_trigger(s: _Step, ev: HeaterTrigger) -> None:
    """The heater's own trigger starts the compressor; whatever
    start was pending is its."""
    s.pend(None)
    _start_compressor(s, Start(s.at, "heater", trigger=ev.trigger))


def _trigger_deferred(s: _Step, ev: TriggerDeferred) -> None:
    """A trigger inside the restart lockout starts the compressor when
    the lockout ends (the 2026-09-23 restarts, 5 min 28 s and 5 min 31 s
    after the stop), and a lower crossing inside a TOU window at its
    close: carried as a pending start, the earliest kept."""
    pending = s.state.compressor.pending
    if pending is None or ev.starts_at < pending.at:
        s.pend(Start(ev.starts_at, "heater", trigger=ev.trigger))


def _start_due(s: _Step, ev: StartDue) -> None:
    """A pending start comes due: the compressor starts, unless it is
    running already."""
    start = s.state.compressor.pending
    s.pend(None)
    if start is not None and not s.state.compressor.running:
        _start_compressor(s, start)


def _upper_read(s: _Step, ev: UpperRead) -> None:
    _read_upper(s)


def _upper_on_crossed(s: _Step, ev: UpperOnCrossed) -> None:
    """A coast took the upper zone to the element's later start
    (``later_on``): the element starts there (``_read_upper``'s rule,
    met on the path)."""
    later = later_on(s.state, s.settings)
    if later is None:
        return
    _start_element(
        s,
        Start(s.at, "heater", trigger=later[1], source="element"),
        "upper",
        later=s.mode == ELECTRIC,
    )


def _element_check(s: _Step, ev: ElementCheck) -> None:
    _check_element(s)


def _recovery_done(s: _Step, ev: RecoveryDone) -> None:
    """A recovery reaches its end: its target, or the TOU cap's level
    short of it, judged at its end."""
    if s.state.compressor.running:
        _stop_compressor(s, "cap" if ev.capped else "target")


def _timer(s: _Step, ev: Event) -> None:
    """The lockout, the start's hold or the dead time ends
    (``_advance``)."""


def electric_entry(
    setpoint_f: float, upper_f: float, lower_f: float, element: ElementParams
) -> Zone | None:
    """The element Electric's entry rule starts (``_element_entry``):
    the upper when its zone is the entry deficit short, else the lower
    while its zone is short; None when neither is."""
    deficit = setpoint_f - upper_f
    need = entry_deficit_f(DEVICE_MODE[ELECTRIC], element)  # type: ignore[arg-type]
    if deficit > 0.0 and deficit >= need - 1e-9:
        return "upper"
    if lower_f < setpoint_f - ELEMENT_DONE_F:
        return "lower"
    return None


def _fallback(s: _Step, start: Start) -> None:
    """A start the heat pump cannot make, outside its operating range:
    the elements heat in its place, by Electric's entry rule, the upper
    element then the lower (the user's manual, 3.13.4: "If the
    heat pump cannot operate, the electric heater will be used to heat
    the tank"). Nothing on the record shows it, nor what ends it."""
    if s.disabled:
        return
    s.note(HEAT_PUMP_UNAVAILABLE)
    if s.state.element.running:
        return
    if start.cause == "running":
        start = Start(s.at, "heater", trigger="heat_pump_unavailable")
    _element_entry(s, replace(start, source="element"))


def _electric_start(s: _Step, start: Start) -> None:
    """The heater's own trigger in Electric: its elements answer, by its
    entry rule, the upper element then the lower, as they answer in the
    heat pump's place (``_fallback``). Electric's own later starts are
    not measured."""
    if s.disabled or s.state.element.running:
        return
    _element_entry(s, replace(start, source="element"), later=True)


def _availability(s: _Step, ev: HeatPumpAvailability) -> None:
    """The heat pump leaves or re-enters its operating range.

    Leaving it, a running compressor stops and the elements carry on
    its recovery (``_fallback``); a running element heats on to
    Electric's off point. Back in it with an element heating in its
    place (``Element.in_place``), the recovery returns to the heat pump
    (3.13.4: "until the problematic heat source returns to normal")
    when the compressor starts as it does out of Electric
    (``_mode_write_starts``) with room to heat before its top: it starts
    at once, or as a pending start when its lockout ends, and the
    element stops then if its mode would not run it
    (``_start_compressor``). With less left, the elements finish the
    recovery as Electric, and the heat pump is back once they stop:
    judged where it came back, not again at each event after
    (``Element.finishes``).
    Without one heating, nothing starts: the heater's own triggers
    decide. The record shows none of it."""
    if ev.available == s.state.hp_available:
        return
    e = s.state.element
    if not ev.available:
        s.state = replace(
            s.state, hp_available=False, element=replace(e, finishes=False)
        )
        if s.state.compressor.running:
            _stop_compressor(s, "envelope")
            _fallback(s, Start(s.at, "heater", trigger="heat_pump_unavailable"))
        elif not s.disabled and s.mode in COMPRESSOR_MODES:
            s.note(HEAT_PUMP_UNAVAILABLE)
        if s.state.element.running:
            _check_element(s)
        return
    carrying = (
        e.running
        and e.in_place
        and not s.disabled
        and s.mode in COMPRESSOR_MODES
        and not s.state.compressor.running
    )
    if carrying and (
        e.finishes
        or not (
            _mode_write_starts(s, s.mode, ELECTRIC, note=False)
            and s.lower
            <= s.params.hp_water_range_f[1] - s.params.mode_write_lower_starts_f
        )
    ):
        # Too little left for the heat pump: the elements finish it,
        # a start pending or not, as judged where it came back.
        s.state = replace(s.state, element=replace(e, finishes=True))
        return
    eligible = carrying and s.state.compressor.pending is None
    s.state = replace(s.state, hp_available=True)
    if not eligible:
        if e.running:
            _check_element(s)
        return
    s.note(ENVELOPE_FALLBACK_UNVERIFIED)
    start = Start(
        not_before(s.state, s.params, s.at),
        "heater",
        trigger="heat_pump_available",
    )
    if start.at <= s.at:
        _start_compressor(s, start)
    else:
        # The element heats on until it starts (``_start_compressor``).
        _check_element(s)
        s.pend(start)


def _horizon(s: _Step, ev: Horizon) -> None:
    if s.state.compressor.running:
        _stop_compressor(s, "horizon")
    if s.state.element.running:
        _stop_element(s, "horizon")


#: Read-only: the core holds no mutable module state.
_HANDLERS: Final[Mapping[type[Event], Callable[[_Step, Event], None]]] = (
    MappingProxyType(
        {
            Begins: _begins,  # type: ignore[dict-item]
            ElementWasOn: _element_was_on,  # type: ignore[dict-item]
            EntryFires: _entry_fires,  # type: ignore[dict-item]
            RawWrites: _raw_writes,  # type: ignore[dict-item]
            SetpointWrite: _setpoint_write,  # type: ignore[dict-item]
            ModeWrite: _mode_write_event,  # type: ignore[dict-item]
            WindowOpens: _window_opens,  # type: ignore[dict-item]
            WindowCloses: _window_closes,  # type: ignore[dict-item]
            HeaterTrigger: _heater_trigger,  # type: ignore[dict-item]
            TriggerDeferred: _trigger_deferred,  # type: ignore[dict-item]
            StartDue: _start_due,  # type: ignore[dict-item]
            UpperRead: _upper_read,  # type: ignore[dict-item]
            UpperOnCrossed: _upper_on_crossed,  # type: ignore[dict-item]
            ElementCheck: _element_check,  # type: ignore[dict-item]
            RecoveryDone: _recovery_done,  # type: ignore[dict-item]
            LockoutEnds: _timer,
            StartHoldEnds: _timer,
            DeadTimeEnds: _timer,
            HeatPumpAvailability: _availability,  # type: ignore[dict-item]
            Horizon: _horizon,  # type: ignore[dict-item]
        }
    )
)


# ── Judged along the path ───────────────────────────────────────────


def window_at(at: datetime, windows: Sequence[Window]) -> Window | None:
    """The window ``at`` falls in; None outside them."""
    return next((w for w in windows if w[0] <= at < w[1]), None)


def wake_times(state: State, settings: Settings) -> set[datetime]:
    """The instants the controller acts at next with nothing else
    happening: a pending start, an element's dead time ending, a held
    mode landing, and a window opening while an element mode is in
    force (to drop it)."""
    out: set[datetime] = set()
    if state.compressor.pending is not None:
        out.add(state.compressor.pending.at)
    if state.element.running and state.element.live_at is not None:
        out.add(state.element.live_at)
    if state.mode.in_force in ELEMENT_MODES:
        out.update(w[0] for w in settings.tou_windows)
    if state.mode.held is not None:
        out.add(state.mode.held.until)
    return out


@dataclass(frozen=True)
class Ahead:
    """The heater's own start on a coast: its trigger's instant, and
    when the compressor starts for it, the lockout waited."""

    trigger_at: datetime
    starts_at: datetime
    trigger: Trigger | None


def trigger_ahead(
    state: State,
    settings: Settings,
    params: ControllerParams,
    trajectory: Sequence[tuple[datetime, float, float]],
    impulses: Sequence[Impulse],
    now: datetime,
) -> tuple[Ahead | None, tuple[str, ...]]:
    """Where on a coast, from ``now``, the heater starts itself
    (``tou_triggers.heater_start``), and the reasons the search carries.

    Not at ``now`` on the lower trigger when a write's start is pending:
    a raise that releases a held lower trigger is answered as a write,
    as the 2026-10-03 device test's closing entry was (31.6 s after it
    landed, the lower zone 5.4 °F under the setting). Nor at the instant
    a recovery ended: the trigger reads the tank it left from just after
    it. A trigger inside the restart lockout starts when the lockout
    ends. A lower crossing inside a TOU window whose close lies past the
    coast is given at the close all the same: the walk carries it as a
    pending start, past its own end too, as the heater keeps it."""
    if disabled(state, settings):
        return None, ()
    # Electric, or the heat pump outside its range: the elements answer
    # the heater's own triggers.
    elements = heats_as(state) == ELECTRIC
    if elements and state.element.running:
        # The call for heat is being answered.
        return None, ()
    on = lower_trigger_f(
        settings.hp_lower_on_f,
        state.setpoint_f,
        settings.element,
        elements=elements,
    )
    at, trigger, held = heater_start(
        trajectory,
        on,
        impulses,
        windows=settings.tou_windows,
        setpoint_f=state.setpoint_f,
        mode=state.mode.in_force,
        hold_margin_f=params.lower_hold_margin_f,
        past_end=True,
    )
    # The lower trigger held by an upper zone well above the setpoint
    # rests on two days, its margin on a bracket: a start with the upper
    # zone inside the bracket is as uncertain as a hold.
    if not held:
        held = hold_in_doubt(
            trajectory,
            on,
            impulses,
            windows=settings.tou_windows,
            setpoint_f=state.setpoint_f,
            mode=state.mode.in_force,
            hold_margin_f=params.lower_hold_margin_f,
            past_end=True,
        )
    notes = (LOWER_TRIGGER_HELD,) if held else ()
    if (
        not elements
        and settings.hp_lower_on_f is not None
        and settings.hp_lower_on_f >= state.setpoint_f
    ):
        notes += (LOWER_TRIGGER_AT_SETPOINT,)
    pending = state.compressor.pending
    if (
        at is not None
        and at == now
        and trigger == "lower"
        and pending is not None
        and pending.cause == "write"
    ):
        at = None
    if at is not None and at == now and state.compressor.finished_at == now:
        # Read from just after, the tank as the stop (and a draw at it)
        # left it: a recovery stopped short of the trigger (by a write,
        # say) calls for heat again, after the lockout.
        left = [p for p in trajectory if p[0] <= now][-1]
        at, trigger, _ = heater_start(
            [
                (now + _INSTANT, left[1], left[2]),
                *(p for p in trajectory if p[0] > now + _INSTANT),
            ],
            on,
            [i for i in impulses if i.at > now],
            windows=settings.tou_windows,
            setpoint_f=state.setpoint_f,
            mode=state.mode.in_force,
            hold_margin_f=params.lower_hold_margin_f,
            past_end=True,
        )
    if at is not None and elements:
        # The elements answer the call, with no lockout to wait out,
        # from where Electric's entry rule starts one: a trigger at or
        # over the setpoint starts nothing.
        at = next(
            (
                t
                for t, upper, lower in [(at, *_tank_on(trajectory, at))]
                + [p for p in trajectory if p[0] >= at]
                if electric_entry(
                    state.setpoint_f, upper, lower, settings.element
                )
                is not None
            ),
            None,
        )
        if at is None:
            return None, notes
        return Ahead(at, at, trigger), notes
    if at is None:
        return None, notes
    return Ahead(at, not_before(state, params, at), trigger), notes


def lower_trigger_f(
    hp_lower_on_f: float | None,
    setpoint_f: float,
    element: ElementParams,
    *,
    elements: bool,
) -> float:
    """Where the heater's lower trigger reads (``heater_start``):
    ``hp_lower_on_f``, or nowhere without it (the upper zone's at a TOU
    window's opening does not read it). When the elements answer it
    (``elements``: Electric, or the heat pump outside its range), no
    nearer the setpoint than the upper element's restart
    (``later_start``): they stop at the setpoint, so a threshold at or
    near it would start them again at once. When the compressor does,
    no nearer than the setpoint, ``hp_stop_overshoot_f`` short of where
    a recovery stops: over it, the trigger would start a recovery that
    stops at once (``LOWER_TRIGGER_AT_SETPOINT``)."""
    on = -math.inf if hp_lower_on_f is None else hp_lower_on_f
    if elements:
        return min(on, setpoint_f - element.upper_reengages_below_setpoint_f)
    return min(on, setpoint_f)


def _tank_on(
    trajectory: Sequence[tuple[datetime, float, float]], at: datetime
) -> tuple[float, float]:
    """The upper and lower zones on ``trajectory`` at ``at``, between
    its points; held past its ends."""
    if at <= trajectory[0][0]:
        return trajectory[0][1], trajectory[0][2]
    for (t0, u0, l0), (t1, u1, l1) in pairwise(trajectory):
        if t0 <= at <= t1:
            f = 0.0 if t1 == t0 else (at - t0) / (t1 - t0)
            return u0 + (u1 - u0) * f, l0 + (l1 - l0) * f
    return trajectory[-1][1], trajectory[-1][2]


def upper_on_crossing(
    state: State, settings: Settings, points: Sequence[Point]
) -> datetime | None:
    """Where a coast takes the upper zone down to the element's later
    start (``later_on``) with no element running (``_read_upper``);
    None when it does not."""
    later = later_on(state, settings)
    if later is None or disabled(state, settings) or state.element.running:
        return None
    on = later[0]
    for p0, p1 in pairwise(points):
        if p0.upper_f > on >= p1.upper_f:
            f = (p0.upper_f - on) / (p0.upper_f - p1.upper_f)
            return p0.at + (p1.at - p0.at) * f
    return None


def cap_stop(
    points: Sequence[Point], level: float, windows: Sequence[Window]
) -> datetime | None:
    """The first instant on ``points`` inside a TOU window with the
    lower zone at ``level`` or above; None when there is none."""
    end = points[-1].at
    found: list[datetime] = []
    for w0, w1 in windows:
        lo = max(points[0].at, w0)
        if lo >= w1 or lo > end:
            continue
        if point_at(points, lo).lower_f >= level:
            found.append(lo)
            continue
        for p0, p1 in pairwise(points):
            if p1.at <= lo or p0.at >= w1:
                continue
            if p1.lower_f >= level > p0.lower_f:
                span = p1.lower_f - p0.lower_f
                at = p0.at + (p1.at - p0.at) * ((level - p0.lower_f) / span)
                if lo <= at < w1:
                    found.append(at)
                break
    return min(found) if found else None


@dataclass(frozen=True)
class Cap:
    """The TOU cap's judgement of a recovery's path: ``none``, it
    runs to its target; ``at_level``, it is at the cap's level inside
    the window already and does not heat; ``to_level``, ``cap_outcome``
    decides from the path to ``level``."""

    kind: Literal["none", "at_level", "to_level"]
    level: float = 0.0
    window: Window | None = None


def judge_cap(
    full: Sequence[Point],
    *,
    at: datetime,
    lower_f: float,
    target_f: float,
    windows: Sequence[Window],
    params: ControllerParams,
) -> Cap:
    """The TOU cap, judged at the recovery's end: a recovery
    stops at the first instant it is inside a window with the lower
    zone at the cap's level, the target less ``tou_cap_f``. Judging at
    the start caught 17 of 59 capped cycles against 43 at the end
    (``docs/explanation/tou-recovery-cap.rst``). ``full`` is its path
    to the target from ``at``."""
    level = target_f - params.tou_cap_f
    stop = cap_stop(full, level, windows)
    if stop is None:
        return Cap("none")
    window = window_at(stop, windows)
    assert window is not None
    if at >= window[0] and lower_f >= level:
        return Cap("at_level", level, window)
    return Cap("to_level", level, window)


def cap_outcome(
    reaches_level_at: datetime | None, window: Window
) -> Literal["until_open", "to_level", "full"]:
    """Where a recovery the cap may stop ends, from when its path
    reaches the cap's level (None: it is there now): at the level before
    the window opens, it runs on toward the full target and stops as the
    window opens; at the level inside the window, it stops there; only
    after the window closes, the full target applies again."""
    if reaches_level_at is None or reaches_level_at < window[0]:
        return "until_open"
    if reaches_level_at < window[1]:
        return "to_level"
    return "full"
