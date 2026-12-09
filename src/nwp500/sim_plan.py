"""A plan of segments as the heater's reservation entries, and what the
heater did with each.

A plan is a list of segments, each from its ``start``: a mode (a
profile's mode name, ``power_off`` among them; none keeps the mode
before it) and a setpoint. ``plan_entries`` lays the segments out as
reservation entries for a walk (``Commands.reservations``), one each at
its start's minute; ``segment_results`` reads the walk's answer back
segment by segment, through the ids the walk gives what an entry causes
(``Write.serves``, ``ModeWrite.serves``: ``reservation-<index>``).

Nothing else is applied: no merging of like segments, no budget of
entries and no horizon. The entries are weekly, so a plan spans less
than a week.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from nwp500.heater import HeaterProfile
from nwp500.sim.engine import ModeWrite, Write
from nwp500.sim.inputs import ENTRY_POWER_OFF, Instant, ReservationEntry
from nwp500.sim.result import SimulationResult
from nwp500.sim.schedules import reservation_firings, week_bit

#: A plan's name for Power Off: an entry that powers the heater off and
#: keeps its own setpoint.
POWER_OFF = "power_off"
#: The span weekly entries can lay a plan out over.
WEEK = timedelta(days=7)

#: Why a segment was given no entry: its setpoint is outside the
#: profile's range, its mode is not one an entry can write, or its
#: entry, a weekday, hour and minute on the local clock, would fire in
#: the walk other than at the segment's minute: the second pass of a
#: minute the clock repeats (it fires at the first), or a minute a
#: spring change skips a week before (it fires there, shifted through
#: the gap).
RejectionReason = Literal[
    "out_of_bounds", "mode_not_allowed", "not_representable"
]
#: What became of a segment (``SegmentResult``).
SegmentStatus = Literal["fired", "skipped", "pending", "superseded", "rejected"]


class PlanSegment(BaseModel):
    """One segment of a plan, in force from ``start``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start: Instant
    #: A profile's mode name (``HeaterProfile.modes``), or ``power_off``.
    #: None: the mode of the segment before it.
    mode: str | None = None
    #: The setpoint, °F. A Power Off segment's is not written (the
    #: heater keeps its own); any other segment needs one.
    setpoint_f: float | None = None


@dataclass(frozen=True)
class SegmentRejection:
    """A segment given no entry: its index in the plan, and why."""

    segment: int
    reason: RejectionReason


@dataclass(frozen=True)
class PlanEntries:
    """A plan laid out as reservation entries (``plan_entries``)."""

    #: The entries, for ``Commands.reservations``.
    entries: tuple[ReservationEntry, ...]
    #: The segments given no entry.
    rejections: tuple[SegmentRejection, ...]
    #: Each segment's entry, by its index in the plan: its index in
    #: ``entries``, or None for one rejected or superseded.
    entry_of: tuple[int | None, ...]
    #: Each segment that started before the walk and gave way to a later
    #: one that did too.
    superseded: frozenset[int]


@dataclass(frozen=True)
class SegmentResult:
    """What the heater did with one segment (``segment_results``)."""

    #: ``fired`` in its minute, ``skipped`` (it came in Vacation),
    #: ``pending`` (at or after the walk's end), ``superseded`` (a later
    #: segment before the walk took its place) or ``rejected``.
    status: SegmentStatus
    #: When its entry fired; None unless ``fired``.
    fired_at: datetime | None = None
    #: When the heater dropped the mode it wrote, as a TOU window's
    #: opening drops an element mode; None if it kept it.
    mode_dropped_at: datetime | None = None


def _entry_modes(profile: HeaterProfile) -> dict[str, int]:
    """Each mode an entry can write, by name: the operation modes by the
    code entries share with them, Power Off by its own. Vacation has no
    entry."""
    out = {m.name: m.code for m in profile.modes if m.modelled}
    if any(m.name == POWER_OFF for m in profile.modes):
        out[POWER_OFF] = ENTRY_POWER_OFF
    return out


def _half_c(setpoint_f: float) -> int:
    """``setpoint_f`` as the device holds it, half degrees Celsius."""
    return math.floor((setpoint_f - 32.0) / 1.8 * 2.0 + 0.5)


def _first_minute(at: datetime) -> datetime:
    """The first whole minute at or after ``at``: an entry earlier in
    ``at``'s minute is not one the walk fires."""
    floor = at.replace(second=0, microsecond=0)
    return floor if floor == at else floor + timedelta(minutes=1)


def plan_entries(
    segments: Sequence[PlanSegment | Mapping[str, Any]],
    start: datetime,
    until: datetime,
    tz: str | ZoneInfo,
    profile: HeaterProfile,
    *,
    mode: str | None = None,
) -> PlanEntries:
    """``segments`` (``PlanSegment``s or their mappings) as reservation
    entries for a walk from ``start`` to ``until`` in ``tz``, each at
    its start's minute in ``tz``, truncated, carrying its whole state:
    the mode and the setpoint, quantised to the device's half degree
    Celsius, or Power Off, which keeps the heater's setpoint.

    - A segment with no mode takes the mode of the last segment before
      it that was not rejected, else ``mode`` (the heater's at the
      start; the profile's default when None).
    - Of the segments starting before ``start``, the last fires at the
      walk's start (its first whole minute) and the earlier ones are
      ``superseded``.
    - A segment whose mode is not one an entry writes (Vacation, or a
      name the profile does not list) is rejected ``mode_not_allowed``,
      and one whose setpoint is outside the profile's range
      ``out_of_bounds``. One whose entry would fire in the walk other
      than at its minute, across a daylight-saving change, is
      ``not_representable``.

    Raises ``ValueError`` for a segment with no setpoint that is not
    Power Off, a walk of more than a week, or a segment a week or more
    after ``start``, elapsed or on the clock in ``tz`` (seven local days
    are an hour short of a week across a spring daylight-saving
    change): weekly entries would fire it again, or a week early."""
    zone = ZoneInfo(tz) if isinstance(tz, str) else tz
    start, until = start.astimezone(UTC), until.astimezone(UTC)

    def span(t0: datetime, t1: datetime) -> timedelta:
        """The longer of the elapsed time and the wall clock's in
        ``zone``: entries repeat each seven local days."""
        wall = t1.astimezone(zone).replace(tzinfo=None) - t0.astimezone(
            zone
        ).replace(tzinfo=None)
        return max(t1 - t0, wall)

    if span(start, until) > WEEK:
        raise ValueError(
            f"a walk of {until - start} is longer than the week weekly "
            "entries lay a plan out over"
        )
    plan = [PlanSegment.model_validate(s) for s in segments]
    modes = _entry_modes(profile)
    low, high = profile.setpoint_min_f, profile.setpoint_max_f
    previous = profile.default_mode if mode is None else mode
    # Each segment not rejected, in time order: its mode's code and its
    # setpoint (None for Power Off).
    accepted: list[tuple[int, int, int | None]] = []
    rejections: list[SegmentRejection] = []
    first = _first_minute(start)
    starts: list[datetime] = [s.start for s in plan]
    for k in sorted(range(len(plan)), key=starts.__getitem__):
        s = plan[k]
        if span(start, s.start) >= WEEK:
            raise ValueError(
                f"segment {k} starts {s.start.isoformat()}, a week or more "
                f"after the walk's start {start.isoformat()}"
            )
        at = max(s.start.replace(second=0, microsecond=0), first)
        if not _fires_as_meant(at, zone, start, until):
            rejections.append(SegmentRejection(k, "not_representable"))
            continue
        name = previous if s.mode is None else s.mode
        if name not in modes:
            rejections.append(SegmentRejection(k, "mode_not_allowed"))
            continue
        half_c = None
        if name != POWER_OFF:
            if s.setpoint_f is None:
                raise ValueError(f"segment {k} has no setpoint")
            if not low - 1e-6 <= s.setpoint_f <= high + 1e-6:
                rejections.append(SegmentRejection(k, "out_of_bounds"))
                continue
            half_c = _half_c(s.setpoint_f)
        previous = name
        accepted.append((k, modes[name], half_c))
    before = [k for k, _, _ in accepted if plan[k].start < start]
    superseded = frozenset(before[:-1])
    entries: list[ReservationEntry] = []
    entry_of: list[int | None] = [None] * len(plan)
    held = _half_c(low)
    for k, code, half_c in accepted:
        # A Power Off entry writes no setpoint; it carries the last one.
        held = held if half_c is None else half_c
        if k in superseded:
            continue
        local = max(plan[k].start.replace(second=0, microsecond=0), first)
        local = local.astimezone(zone)
        entry_of[k] = len(entries)
        entries.append(
            ReservationEntry(
                week=week_bit(local.date()),
                hour=local.hour,
                minute=local.minute,
                mode=code,
                setpoint_half_c=held,
            )
        )
    return PlanEntries(
        entries=tuple(entries),
        rejections=tuple(sorted(rejections, key=lambda r: r.segment)),
        entry_of=tuple(entry_of),
        superseded=superseded,
    )


def _serves(index: int) -> str:
    """The id the walk gives what entry ``index`` causes
    (``api._entries``)."""
    return f"reservation-{index}"


def _commanding(result: SimulationResult, fired: Write) -> ModeWrite | None:
    """The mode write still to take that commanded ``fired``'s mode as
    it fired: the last before it, held to a later instant or withdrawn;
    None when the mode was in force."""
    last = None
    for m in result.mode_writes:
        if m.at > fired.fires_at:
            break
        last = m
    if last is None or last.mode != fired.mode:
        return None
    if last.took_at is not None and last.took_at <= fired.fires_at:
        return None
    return last


def _fires_as_meant(
    at: datetime, zone: ZoneInfo, start: datetime, until: datetime
) -> bool:
    """Whether an entry at ``at``'s local weekday, hour and minute fires
    in ``[start, until)`` at ``at`` alone, or not at all when ``at`` is
    at or after ``until``, as the walk lays entries out
    (``reservation_firings``)."""
    local = at.astimezone(zone)
    probe = ReservationEntry(
        week=week_bit(local.date()),
        hour=local.hour,
        minute=local.minute,
        mode=1,
        setpoint_half_c=0,
    )
    fired = [f.at for f in reservation_firings((probe,), zone, start, until)]
    return fired == ([at] if at < until else [])


#: A drop of the heater's: the stretch it ended (its place in
#: ``SimulationResult.modes``), or, one the walk records no stretch for,
#: the mode dropped as it took and the instant.
_DropKey = int | tuple[str, datetime]


def _drop(
    result: SimulationResult, fired: Write, written: ModeWrite | None
) -> tuple[_DropKey, datetime] | None:
    """The heater's drop of the mode entry ``fired`` carries, and when:
    the stretch of that mode it ran in, when that stretch ended
    ``dropped``. The mode took when its write did (``written``). An
    entry that keeps the mode commanded records no mode write: the mode
    took as it fired, or, held in a TOU window by the write before it,
    when that write took. One withdrawn before it took was never in
    force. An entry fires before a window opening in its minute, so a
    stretch dropped as the entry fires is its own. A mode that took
    with no stretch of it in force then was dropped as it took when the
    walk lists the drop (``Simulation.drops``), as a window open at the
    walk's start drops an element mode; otherwise a later entry in the
    minute replaced it."""
    if written is None:
        written = _commanding(result, fired)
    took = fired.fires_at if written is None else written.took_at
    if took is None or fired.mode is None or fired.mode == POWER_OFF:
        return None
    ran = [
        n
        for n, i in enumerate(result.modes)
        if i.mode == fired.mode and i.start <= took <= i.end
    ]
    if not ran:
        if (took, fired.mode) not in result.simulation.drops:
            return None
        return (fired.mode, took), took
    i = result.modes[ran[-1]]
    return (ran[-1], i.end) if i.ended_by == "dropped" else None


def segment_results(
    result: SimulationResult, plan: PlanEntries
) -> tuple[SegmentResult, ...]:
    """What the heater did with each of ``plan``'s segments, in the
    plan's order, on ``result``, a walk of ``plan.entries`` (its
    ``Commands.reservations``): its entry's firing as the walk recorded
    it (``SimulationResult.writes``, by ``serves``), ``pending`` for one
    that falls at or after the walk's end, and when the heater dropped
    the mode it carries (``SimulationResult.modes``: the stretch of that
    mode it ran in ended ``dropped``), whether it wrote the mode or
    found it in force. A stretch the mode of several segments ran in is
    the drop of the last of them to fire."""
    rejected = {r.segment for r in plan.rejections}
    writes = {w.serves: w for w in result.writes if w.purpose == "entry"}
    mode_writes = {m.serves: m for m in result.mode_writes}
    out: list[SegmentResult] = []
    fired: dict[int, tuple[int, Write, tuple[_DropKey, datetime] | None]] = {}
    for k, index in enumerate(plan.entry_of):
        if k in rejected:
            out.append(SegmentResult("rejected"))
            continue
        if k in plan.superseded or index is None:
            out.append(SegmentResult("superseded"))
            continue
        w = writes.get(_serves(index))
        if w is None or w.outcome != "fired":
            out.append(SegmentResult("pending" if w is None else w.outcome))
            continue
        drop = _drop(result, w, mode_writes.get(_serves(index)))
        fired[k] = (index, w, drop)
        out.append(SegmentResult("fired", w.fires_at))
    # Each drop is the last segment's to fire before it, by the walk's
    # order: its instant, then its place in the list.
    owner: dict[_DropKey, tuple[tuple[datetime, int], int, datetime]] = {}
    for k, (index, w, drop) in fired.items():
        if drop is None:
            continue
        key, at = drop
        order = (w.fires_at, index)
        held = owner.get(key)
        if held is None or order > held[0]:
            owner[key] = (order, k, at)
    for _, k, at in owner.values():
        out[k] = replace(out[k], mode_dropped_at=at)
    return tuple(out)
