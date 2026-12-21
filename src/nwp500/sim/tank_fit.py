"""The stratified tank (``physics.stratified``) fitted to a recorded
history.

Two probes do not say where the water below the lower one is: a tank
that coasts after a draw and one that coasts after a recovery read
alike and behave apart. So each event is started from the layers the
history before it leaves (``replay``): the tank walked through the
recorded heating, draws and circulation, corrected to the probes every
``ASSIMILATE_EVERY``, the probes' own readings at the event laid over
it (``start_state``).

``fit`` then fits the tank's terms (``TERMS``) by robust least squares
on the probes' errors over the record's quiet coasts and the hours
after its draws (``Coast``), each event weighted alike. A fit walks
every event at every trial, so the trials of a step are walked together
in arrays (``physics.batched``), and ``map_`` can spread the events: the
builtin ``map`` by default, an executor's ``map`` to use more cores.

Where a frame says which element heats (``lower_element_on``), the
lower element's minutes are heated in its layer; the rest of an element
run, and every run of a frame that does not say, are the upper's, where
the heater runs its elements first.

Nothing here reads a file, the network or the clock.
"""

import inspect
import math
import os
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple, cast

import numpy as np
import pandas as pd

from nwp500.sim.circulation import cooled_share, steady_share
from nwp500.sim.history import REPLAY, true_runs
from nwp500.sim.params import HeaterParams
from nwp500.sim.physics import batched
from nwp500.sim.physics import stratified as st
from nwp500.sim.physics.heat_pump import start_hold_min

__author__ = "Emmanuel Levijarvi"
__copyright__ = "Emmanuel Levijarvi"
__license__ = "MIT"

#: A reading: an instant and a value.
Reading = tuple[datetime, float]
#: A pair of probe readings at an instant: (instant, upper, lower).
Observed = tuple[datetime, float, float]
#: A run of something on: its first and its last-plus-one minute.
Run = tuple[int, int]
#: A walk's step: its start, its end and its books.
Step = tuple[datetime, datetime, st.Books]

#: The record's grid.
MINUTE = timedelta(minutes=1)
#: How often ``replay`` corrects the layers to the probes.
ASSIMILATE_EVERY = timedelta(minutes=10)
#: The draw detector's spans closer than this are one draw's: it drops
#: out for moments while a shower runs.
DRAW_SPAN_JOIN = timedelta(minutes=3)
#: How far a meter's onset may fall after the end of the detector's
#: span that times it, and before its start; on the site's record the
#: detector came on 2-6 min after the meter's onset.
DRAW_SPAN_LATE = timedelta(minutes=2)
DRAW_SPAN_EARLY = timedelta(minutes=10)
#: A span longer than this times no draw: the detector's silence is
#: held as drawing. On the site's record 99 % of the draws of 4 gal or
#: more ran 30 min or less, and 10 of 1791 spans ran past an hour.
DRAW_SPAN_MAX = timedelta(minutes=60)
#: How far before a record's part its element runs are kept: an
#: element's heat lags it by its dead time, under this.
_LAG_REACH = timedelta(hours=1)

#: The terms ``fit`` fits: (the params group, the field, its lower and
#: upper bounds, its typical step). The probe heights are shares of the
#: volume; the spreads and the inlet zone gallons.
TERMS: tuple[tuple[str, str, float, float, float], ...] = (
    ("loss", "ua_side_btu_hr_f", 0.0, 10.0, 0.5),
    ("loss", "ua_bottom_btu_hr_f", 0.0, 10.0, 1.0),
    ("loss", "ua_top_btu_hr_f", 0.0, 10.0, 0.5),
    ("tank", "conductance_btu_hr_f", 0.01, 10.0, 0.3),
    ("tank", "lower_probe_height", 0.05, 0.5, 0.05),
    ("tank", "lower_probe_spread_gal", 0.0, 20.0, 3.0),
    ("tank", "lower_probe_offset_f", -3.0, 3.0, 0.5),
    ("tank", "upper_probe_height", 0.6, 0.98, 0.05),
    ("tank", "upper_probe_spread_gal", 0.0, 20.0, 2.0),
    ("tank", "inlet_mix_gal", 0.0, 30.0, 2.0),
)
#: Where the condenser heats, fitted on recoveries (``fit``'s
#: ``terms``): ``TankParams.condenser_span`` as its low end and its
#: width, its top at most the tank's, so every point inside the bounds is
#: a span.
CONDENSER_TERMS: tuple[tuple[str, str, float, float, float], ...] = (
    ("tank", "condenser_low", 0.0, 0.5, 0.05),
    ("tank", "condenser_width", 0.1, 1.0, 0.05),
)
#: How far under ``TankParams.correction_top_height`` the lower probe's
#: height is fitted to at most.
_TOP_MARGIN = 0.01
#: The condenser span as ``CONDENSER_TERMS`` name it.
_SPAN = ("condenser_low", "condenser_width")


@dataclass(frozen=True, eq=False)
class TankRecord:
    """A history on a one-minute grid from ``start``: the probes as of
    each minute (NaN unknown), the air (known throughout:
    ``tank_record`` holds it through its gaps), the runs of the
    compressor, the elements (either; ``lower_element`` the minutes of
    those the lower one ran, the rest the upper's) and the circulation,
    and the draws,
    ``(onset, delivered gallons)``, with how long the draw detector
    held each, s, by onset (``draw_durations``; one it does not time is
    not in it). Its arrays are read-only."""

    start: datetime
    upper_f: np.ndarray = field(repr=False)
    lower_f: np.ndarray = field(repr=False)
    air_f: np.ndarray = field(repr=False)
    compressor: tuple[Run, ...] = field(repr=False)
    element: tuple[Run, ...] = field(repr=False)
    circulating: tuple[Run, ...] = field(repr=False)
    draws: tuple[tuple[datetime, float], ...] = field(repr=False)
    draw_seconds: Mapping[datetime, float] = field(
        default_factory=dict[datetime, float], repr=False
    )
    lower_element: tuple[Run, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        # Its own copy, which a worker process can take.
        object.__setattr__(self, "draw_seconds", dict(self.draw_seconds))
        if self.start.tzinfo is None:
            raise ValueError("the record's start is aware")
        n = len(self.upper_f)
        for name in ("upper_f", "lower_f", "air_f"):
            a = np.array(getattr(self, name), dtype=float)
            if len(a) != n:
                raise ValueError(f"{name} is not the record's length")
            a.setflags(write=False)
            object.__setattr__(self, name, a)
        if not np.isfinite(self.air_f).all():
            raise ValueError("the record's air is known throughout")

    def __len__(self) -> int:
        return len(self.upper_f)

    def minute(self, at: datetime) -> int:
        """The minute ``at`` falls in."""
        return math.floor((at - self.start) / MINUTE)

    def instant(self, minute: int) -> datetime:
        return self.start + minute * MINUTE

    def air_at(self, at: datetime) -> float:
        """The air as of ``at``: the record's nearest minute inside it."""
        i = min(len(self) - 1, max(0, self.minute(at)))
        return float(self.air_f[i])

    def before(self, at: datetime, span: timedelta = REPLAY) -> TankRecord:
        """The part of the record ``replay`` reads for ``at``, which
        replays there as the whole does: from ``span`` before it, on
        the clock's grid, to it, reaching back to the start of a
        circulation or compressor run under way then (its fan holds
        the speed the air since its start set) and of an element run
        whose lagged heat is, with the compressor's and the
        circulation's run before those (their time off sets the next
        one's hold and cooled return). Small enough to hand to another
        process."""
        step = ASSIMILATE_EVERY // MINUTE
        i = max(0, self.minute(at - span))
        i -= (i - self.minute(datetime(1970, 1, 1, tzinfo=UTC))) % step
        i = max(0, i)
        j = min(len(self), max(i, self.minute(at) + 1))
        reach = i - _LAG_REACH // MINUTE
        first = i
        for of, frm in (
            (self.element, reach),
            (self.lower_element, reach),
            (self.circulating, i),
            (self.compressor, i),
        ):
            for k in _overlapping(of, frm, j):
                first = min(first, of[k][0])
        first = max(0, first)

        def runs(of: tuple[Run, ...], frm: int, prior: bool) -> tuple[Run, ...]:
            k = _overlapping(of, frm, j)
            lo = max(0, k.start - 1) if prior else k.start
            return tuple((a - first, b - first) for a, b in of[lo : k.stop])

        a, b = self.instant(first), self.instant(j)
        lo = bisect_left(self.draws, (a, -math.inf))
        hi = bisect_left(self.draws, (b, -math.inf))
        return TankRecord(
            start=a,
            upper_f=self.upper_f[first:j],
            lower_f=self.lower_f[first:j],
            air_f=self.air_f[first:j],
            compressor=runs(self.compressor, i, True),
            element=runs(self.element, reach, False),
            circulating=runs(self.circulating, i, True),
            draws=self.draws[lo:hi],
            lower_element=runs(self.lower_element, reach, False),
        )


def tank_record(
    frame: pd.DataFrame, draws: Iterable[tuple[datetime, float]] = ()
) -> TankRecord:
    """The record of a history frame (``sim_calibrate.prepare``): its
    ``upper_f``, ``lower_f``, ``air_f`` (held through its gaps),
    ``compressor_on``, ``element_on`` (either element; with
    ``lower_element_on``, which), and ``circulating`` as of each
    minute, and the ``draws`` from a meter, ``(onset, delivered
    gallons)``, each timed by the frame's draw detector
    (``draw_durations``)."""
    if frame.empty:
        raise ValueError("the frame is empty")
    metered = [(t, float(g)) for t, g in draws if g > 0.0]
    for name in ("upper_f", "lower_f", "air_f"):
        if name not in frame.columns:
            raise ValueError(f"the frame has no {name}")
    rows = frame[~frame.index.duplicated(keep="last")].sort_index()
    first = pd.Timestamp(rows.index[0]).ceil("1min")
    grid = pd.date_range(first, pd.Timestamp(rows.index[-1]), freq="1min")

    def column(name: str) -> pd.Series:
        return cast(pd.Series, rows[name])

    def held(name: str) -> np.ndarray:
        if name not in rows.columns:
            return np.zeros(len(grid), dtype=bool)
        on = column(name).astype("boolean").fillna(False).astype(bool)
        return on.reindex(grid, method="ffill").fillna(False).to_numpy()

    def value(name: str) -> pd.Series:
        return column(name).astype(float).reindex(grid, method="ffill")

    return TankRecord(
        start=cast(datetime, first.to_pydatetime()).astimezone(UTC),
        upper_f=value("upper_f").to_numpy(dtype=float),
        lower_f=value("lower_f").to_numpy(dtype=float),
        # The air holds through a gap in its readings, and before the
        # first, as the walk needs one.
        air_f=value("air_f").ffill().bfill().to_numpy(dtype=float),
        compressor=true_runs(held("compressor_on")),
        element=true_runs(held("element_on")),
        circulating=true_runs(held("circulating")),
        draws=tuple(sorted(metered)),
        draw_seconds={t: s for t, _, s in draw_durations(frame, metered) if s},
        lower_element=true_runs(held("lower_element_on")),
    )


def draw_spans(frame: pd.DataFrame) -> tuple[tuple[datetime, datetime], ...]:
    """The draw detector's spans in a history frame (its ``drawing``,
    on until the next sample), those less than ``DRAW_SPAN_JOIN``
    apart joined; none without the column, and none still on at the
    frame's end."""
    if "drawing" not in frame.columns or frame.empty:
        return ()
    rows = frame[~frame.index.duplicated(keep="last")].sort_index()
    on = cast(pd.Series, rows["drawing"]).astype("boolean").fillna(False)
    at = [
        cast(datetime, pd.Timestamp(t).to_pydatetime()).astimezone(UTC)
        for t in rows.index
    ]
    out: list[tuple[datetime, datetime]] = []
    start: datetime | None = None
    for t, v in zip(at, on.astype(bool).to_numpy(), strict=True):
        if v and start is None:
            start = t
        elif not v and start is not None:
            if out and start - out[-1][1] < DRAW_SPAN_JOIN:
                out[-1] = (out[-1][0], t)
            else:
                out.append((start, t))
            start = None
    if start is not None and out and start - out[-1][1] < DRAW_SPAN_JOIN:
        # The draw runs on past the frame: the span before its dropout
        # is the unfinished draw's, which times none.
        out.pop()
    return tuple(out)


def draw_durations(
    frame: pd.DataFrame, draws: Iterable[tuple[datetime, float]]
) -> tuple[tuple[datetime, float, float], ...]:
    """A meter's ``draws``, ``(onset, delivered gallons)``, sorted, each
    with how long it ran, s: the meter sizes a draw at its onset, and the
    draw detector (``draw_spans``) times it, by the span starting no
    more than ``DRAW_SPAN_EARLY`` after the onset, and before the next
    draw's (a span starting later is that draw's), and ending no more
    than ``DRAW_SPAN_LATE`` before it, the last such, cut short at the
    next draw's onset: the draw ran at least that fast. 0 for a draw
    with no span or one longer than ``DRAW_SPAN_MAX``."""
    spans = draw_spans(frame)
    starts = [a for a, _ in spans]
    ordered = sorted((t, float(g)) for t, g in draws if g > 0.0)
    out: list[tuple[datetime, float, float]] = []
    for k, (t, g) in enumerate(ordered):
        i = bisect_right(starts, t + DRAW_SPAN_EARLY) - 1
        if k + 1 < len(ordered):
            i = min(i, bisect_left(starts, ordered[k + 1][0]) - 1)
        seconds = 0.0
        if (
            i >= 0
            and spans[i][1] >= t - DRAW_SPAN_LATE
            and spans[i][1] - spans[i][0] <= DRAW_SPAN_MAX
        ):
            seconds = (spans[i][1] - spans[i][0]).total_seconds()
            if k + 1 < len(ordered):
                seconds = min(seconds, (ordered[k + 1][0] - t).total_seconds())
        out.append((t, g, seconds))
    return tuple(out)


# ── the replay ──


def _overlapping(runs: Sequence[Run], i: int, j: int) -> range:
    """The indices of the runs that overlap minutes ``[i, j)``."""
    k = bisect_right(runs, (i, math.inf))
    if k > 0 and runs[k - 1][1] > i:
        k -= 1
    m = k
    while m < len(runs) and runs[m][0] < j:
        m += 1
    return range(k, m)


def _zoned(
    record: TankRecord, i: int, j: int
) -> list[tuple[st.Zone, int, int]]:
    """The element runs overlapping minutes ``[i, j)``, each split into
    the lower element's minutes (``TankRecord.lower_element``) and the
    upper's, the rest of it, in order."""
    out: list[tuple[st.Zone, int, int]] = []
    lower = record.lower_element
    for k in _overlapping(record.element, i, j):
        a, b = record.element[k]
        at = a
        for m in _overlapping(lower, a, b):
            la, lb = max(a, lower[m][0]), min(b, lower[m][1])
            if la > at:
                out.append(("upper", at, la))
            out.append(("lower", la, lb))
            at = lb
        if b > at:
            out.append(("upper", at, b))
    return out


def _compressor(
    params: HeaterParams, record: TankRecord, run: Run, k: int
) -> st.Compressor:
    """The compressor run ``run`` (the ``k``-th): its hold by the time
    off before it, and its fan at the high speed from the first minute
    of the run with the air under
    ``CompressorParams.fan_high_below_air_f`` to its end, as a forecast
    holds it (``heat_pump.fan_high_from``)."""
    a, b = run
    off = float(a - record.compressor[k - 1][1]) if k > 0 else None
    hold = start_hold_min(params.compressor, off)
    on_at = record.instant(a)
    fan = params.compressor.fan_high_below_air_f
    under = (
        np.flatnonzero(record.air_f[max(0, a) : b] < fan)
        if fan is not None
        else np.empty(0, dtype=int)
    )
    return st.Compressor(
        params=params.compressor,
        on_at=on_at,
        heats_at=on_at + timedelta(minutes=hold),
        off_at=record.instant(b),
        fan_high_at=record.instant(max(0, a) + int(under[0]))
        if len(under)
        else None,
        fan_held=True,
    )


def _flows(
    params: HeaterParams, record: TankRecord, i: int, j: int
) -> list[st.Flowing]:
    """The circulation runs over minutes ``[i, j)``: the water the
    circuit's pipe cooled comes back first, at the return's rest
    (``CirculationParams.return_rest_offset_f`` above the air), as much
    as the pipe cooled since the last run (``circulation.cooled_share``);
    then the run's own water, back at the rest plus its
    ``circulation.steady_share`` of the upper probe's lift over it."""
    c = params.circulation
    if c is None or c.flow_gpm <= 0.0:
        return []
    runs = record.circulating
    out: list[st.Flowing] = []
    for k in _overlapping(runs, i, j):
        a, b = runs[k]
        rest = (a - runs[k - 1][1]) / 60.0 if k > 0 else None
        cooled = c.displaced_gal * cooled_share(rest, c.return_cool_tau_h)
        turn = record.instant(a) + timedelta(minutes=cooled / c.flow_gpm)
        lo, hi = record.instant(max(a, i)), record.instant(min(b, j))
        rest_f = float(record.air_f[a]) + c.return_rest_offset_f
        if lo < min(turn, hi):
            out.append(
                st.Flowing(
                    start=lo, end=min(turn, hi), gpm=c.flow_gpm, inflow_f=rest_f
                )
            )
        if max(turn, lo) < hi:
            m = max(record.minute(max(turn, lo)), 0)
            up = float(record.upper_f[m])
            share = steady_share(c.pipe_ua_btu_hr_f, c.flow_gpm, up)
            out.append(
                st.Flowing(
                    start=max(turn, lo),
                    end=hi,
                    gpm=c.flow_gpm,
                    inflow_f=(
                        rest_f + share * (up - rest_f)
                        if math.isfinite(up)
                        else rest_f
                    ),
                )
            )
    return out


def flows(
    params: HeaterParams, record: TankRecord, start: datetime, end: datetime
) -> list[st.Flowing]:
    """The circulation's runs in the record from ``start`` to ``end``,
    as the water they move through the tank (``replay``'s)."""
    i = max(0, record.minute(start))
    j = min(len(record), record.minute(end) + 1)
    return [
        replace(f, start=max(f.start, start), end=min(f.end, end))
        for f in _flows(params, record, i, j)
        if f.end > start and f.start < end
    ]


class _Leg(NamedTuple):
    """A stretch one walk covers, and what acts in it."""

    start: datetime
    end: datetime
    air_f: Callable[[datetime], float]
    heating: st.Heating
    flowing: Sequence[st.Flowing]
    draws: Sequence[st.Delivered]

    def walk(
        self, lay: st.Layout, params: HeaterParams, state: st.TankState
    ) -> st.Walked:
        d = params.draw
        return st.walk(
            lay,
            state,
            self.start,
            self.end,
            air_f=self.air_f,
            heating=self.heating,
            flowing=self.flowing,
            draws=self.draws,
            valve=(d.delivery_intercept_f, d.delivery_slope),
            undiluted_share=d.undiluted_share,
        )

    def plan(self, lay: st.Layout) -> list[st.Planned]:
        return st.plan(
            lay,
            self.start,
            self.end,
            air_f=self.air_f,
            heating=self.heating,
            flowing=self.flowing,
            draws=self.draws,
        )


def _delivered(
    params: HeaterParams, draws: Iterable[tuple[datetime, float]]
) -> list[st.Delivered]:
    d = params.draw
    return [
        st.Delivered(at=t, gal=d.delivered_gal(g, t), inflow_f=d.mains_on(t))
        for t, g in draws
    ]


def _legs(
    params: HeaterParams, record: TankRecord, i: int, j: int
) -> list[_Leg]:
    """Minutes ``[i, j)`` of the record as walks: split where a second
    compressor run starts, so each has one."""
    runs = _overlapping(record.compressor, i, j)
    if len(runs) > 1:
        cut = record.compressor[runs[1]][0]
        return [
            *_legs(params, record, i, cut),
            *_legs(params, record, cut, j),
        ]
    compressor = (
        _compressor(params, record, record.compressor[runs[0]], runs[0])
        if runs
        else None
    )
    lag = min(timedelta(minutes=params.element.upper_dead_time_min), _LAG_REACH)
    reach = math.ceil(lag / MINUTE)
    elements = tuple(
        st.Element(
            zone=zone,
            watts=params.element.element_w,
            on_at=record.instant(a),
            off_at=record.instant(b),
            lag=lag if zone == "upper" else timedelta(0),
        )
        for zone, a, b in _zoned(record, i - reach, j)
    )
    start, end = record.instant(i), record.instant(j)
    lo = bisect_left(record.draws, (start, -math.inf))
    hi = bisect_left(record.draws, (end, -math.inf))
    return [
        _Leg(
            start,
            end,
            record.air_at,
            st.Heating(compressor=compressor, elements=elements),
            _flows(params, record, i, j),
            _delivered(params, record.draws[lo:hi]),
        )
    ]


def _span(
    lay: st.Layout,
    params: HeaterParams,
    record: TankRecord,
    state: st.TankState,
    i: int,
    j: int,
    steps: list[Step] | None = None,
) -> st.TankState:
    """``state`` walked over minutes ``[i, j)`` of the record
    (``_legs``). The walks' steps are added to ``steps`` where it is
    given."""
    for leg in _legs(params, record, i, j):
        walked = leg.walk(lay, params, state)
        if steps is not None:
            times = [t for t, _ in walked.path]
            steps.extend(zip(times[:-1], times[1:], walked.steps, strict=True))
        state = walked.state
    return state


def _known(record: TankRecord, i: int) -> bool:
    return bool(
        math.isfinite(record.upper_f[i])
        and math.isfinite(record.lower_f[i])
        and math.isfinite(record.air_f[i])
    )


def _first_known(record: TankRecord, first: int, end: int) -> int | None:
    """Where a replay from minute ``first`` to ``end`` starts: the first
    reading of both probes and the air on the clock's grid, as every
    walk is."""
    step = ASSIMILATE_EVERY // MINUTE
    i = max(0, first)
    i += (record.minute(datetime(1970, 1, 1, tzinfo=UTC)) - i) % step
    while i < end and not _known(record, i):
        i += step
    return i if i < end else None


def replay(
    lay: st.Layout,
    params: HeaterParams,
    record: TankRecord,
    until: datetime,
    *,
    span: timedelta = REPLAY,
    gain: float = 1.0,
) -> st.TankState | None:
    """The layers at ``until`` the record leaves: from ``estimate`` of
    the probes ``span`` before it, walked through the record's heating,
    draws and circulation, corrected to the probes by ``gain``
    (``stratified.assimilate``) every ``ASSIMILATE_EVERY`` they are
    read. None when the record does not reach back to a reading of both
    probes and the air before ``until``."""
    end = record.minute(until)
    if end <= 0 or end > len(record):
        return None
    return _replayed(
        lay, params, record, record.minute(until - span), end, gain=gain
    )


def _replayed(
    lay: st.Layout,
    params: HeaterParams,
    record: TankRecord,
    first: int,
    end: int,
    *,
    gain: float = 1.0,
    steps: list[Step] | None = None,
) -> st.TankState | None:
    """``replay``'s walk from minute ``first`` to ``end``, its walks'
    steps added to ``steps`` where it is given; None with no reading of
    both probes and the air before ``end``."""
    step = ASSIMILATE_EVERY // MINUTE
    at = _first_known(record, first, end)
    if at is None:
        return None
    i = at
    state = st.mix(
        st.estimate(lay, float(record.upper_f[i]), float(record.lower_f[i]))
    )
    while i < end:
        j = min(end, i + step)
        state = _span(lay, params, record, state, i, j, steps)
        if j < len(record) and _known(record, j):
            state = st.mix(
                st.assimilate(
                    lay,
                    state,
                    float(record.upper_f[j]),
                    float(record.lower_f[j]),
                    gain,
                )
            )
        i = j
    return state


def start_state(
    lay: st.Layout,
    params: HeaterParams,
    record: TankRecord | None,
    at: datetime,
    upper_f: float,
    lower_f: float,
) -> st.TankState:
    """The layers an event at ``at`` starts from: the ``replay`` there
    corrected to the probes' ``upper_f`` and ``lower_f`` exactly, or,
    with no record or none reaching back, ``estimate`` of them."""
    state = None if record is None else replay(lay, params, record, at)
    if state is None:
        return st.mix(
            st.estimate(lay, upper_f, lower_f, params.draw.mains_on(at.date()))
        )
    return st.mix(st.assimilate(lay, state, upper_f, lower_f))


def condenser_water(
    params: HeaterParams,
    record: TankRecord,
    spans: Sequence[tuple[datetime, datetime]],
) -> list[float]:
    """The water the condenser reads over each of ``spans``, °F: on one
    ``replay`` through the record, from ``REPLAY`` before the first span
    to the last's end, the water the walk read the power's map at
    (``stratified.Books.compressor_water_f_h``, after the draws and the
    start's stir), weighted by the hours it ran in the span; NaN for a
    span the compressor did not run in."""
    if not spans:
        return []
    lay = st.layout(params)
    first = min(a for a, _ in spans)
    end = min(len(record), record.minute(max(b for _, b in spans)) + 1)
    steps: list[Step] = []
    _replayed(
        lay, params, record, record.minute(first - REPLAY), end, steps=steps
    )
    starts = [a for a, _, _ in steps]
    out: list[float] = []
    for a, b in spans:
        hours = water = 0.0
        for k in range(max(0, bisect_right(starts, a) - 1), len(steps)):
            lo, hi, books = steps[k]
            if lo >= b:
                break
            share = _share(lo, hi, a, b)
            hours += share * books.compressor_h
            water += share * books.compressor_water_f_h
        out.append(water / hours if hours > 0.0 else math.nan)
    return out


def _share(lo: datetime, hi: datetime, a: datetime, b: datetime) -> float:
    """The share of the step ``[lo, hi)`` inside ``[a, b)``."""
    inside = (min(hi, b) - max(lo, a)) / (hi - lo)
    return max(0.0, inside)


# ── the events and their errors ──


@dataclass(frozen=True)
class Coast:
    """A stretch of the record: the probes at its start, the air
    through it (readings holding to the next), its draws ``(onset,
    delivered gallons)``, and the probes ``observed`` after its start.
    Nothing heats it but the ``compressor`` run given, ``(on, heating
    from, off)``, and the water ``flowing`` through it (the
    circulation's) is given too."""

    start: datetime
    end: datetime
    upper_f: float
    lower_f: float
    air: tuple[Reading, ...]
    observed: tuple[Observed, ...]
    draws: tuple[tuple[datetime, float], ...] = ()
    compressor: tuple[datetime, datetime, datetime] | None = None
    flowing: tuple[st.Flowing, ...] = ()

    def __post_init__(self) -> None:
        if not self.air:
            raise ValueError("a coast needs its air")
        if not self.observed:
            raise ValueError("a coast needs its observations")


def _held(readings: Sequence[Reading]) -> Callable[[datetime], float]:
    times = [t for t, _ in readings]

    def at(t: datetime) -> float:
        return readings[max(0, bisect_right(times, t) - 1)][1]

    return at


def _first_under(
    readings: Sequence[Reading], on: datetime, off: datetime, below_f: float
) -> datetime | None:
    """The first instant from ``on`` to before ``off`` that
    ``readings``, each held to the next (``_held``), are under
    ``below_f``; None if never."""
    if _held(readings)(on) < below_f:
        return on
    return next(
        (t for t, air in readings if on < t < off and air < below_f), None
    )


def _along(path: Sequence[tuple[datetime, float]], t: datetime) -> float:
    """``path`` at ``t``, linear between its points, its last beyond."""
    times = [p[0] for p in path]
    k = bisect_right(times, t) - 1
    if k < 0:
        return path[0][1]
    if k >= len(path) - 1:
        return path[-1][1]
    (t0, a), (t1, b) = path[k], path[k + 1]
    return a + (b - a) * ((t - t0) / (t1 - t0))


def _coast_leg(params: HeaterParams, coast: Coast) -> _Leg:
    """``coast`` as a walk."""
    run = coast.compressor
    fan = params.compressor.fan_high_below_air_f
    return _Leg(
        coast.start,
        max(coast.end, coast.observed[-1][0] + timedelta(seconds=1)),
        _held(coast.air),
        st.Heating(
            compressor=None
            if run is None
            else st.Compressor(
                params=params.compressor,
                on_at=run[0],
                heats_at=run[1],
                off_at=run[2],
                # Held to the run's end, as a forecast holds it.
                fan_high_at=None
                if fan is None
                else _first_under(coast.air, run[0], run[2], fan),
                fan_held=True,
            )
        ),
        coast.flowing,
        _delivered(params, coast.draws),
    )


#: Each probe's errors over an event: the upper's, the lower's.
type Found = tuple[tuple[float, ...], tuple[float, ...]]


def errors(
    params: HeaterParams, record: TankRecord | None, coast: Coast
) -> Found:
    """Each probe's error over ``coast``, predicted less observed at
    each observation: the tank ``params`` describe started from
    ``start_state`` and walked through the coast's air and draws."""
    lay = st.layout(params)
    state = start_state(
        lay, params, record, coast.start, coast.upper_f, coast.lower_f
    )
    walked = _coast_leg(params, coast).walk(lay, params, state)
    read = [(t, st.observe(lay, s)) for t, s in walked.path]
    upper = [(t, u) for t, (u, _) in read]
    lower = [(t, lo) for t, (_, lo) in read]
    return (
        tuple(_along(upper, t) - u for t, u, _ in coast.observed),
        tuple(_along(lower, t) - lo for t, _, lo in coast.observed),
    )


def schedule(
    params: HeaterParams, record: TankRecord | None, coast: Coast
) -> batched.Schedule:
    """What ``errors`` walks a tank through for ``coast``, its replay
    first: the steps, the probes' corrections between them and where
    the coast's observations fall. It is the same for every
    ``params.tank`` and ``params.loss``, so a fit of those makes it
    once for all its trials (``batched.errors``)."""
    lay = st.layout(params)
    steps: list[st.Planned] = []
    fixes: dict[int, tuple[tuple[float, float], ...]] = {}
    here = (coast.upper_f, coast.lower_f)
    end = 0 if record is None else record.minute(coast.start)
    at = (
        _first_known(record, record.minute(coast.start - REPLAY), end)
        if record is not None and 0 < end <= len(record)
        else None
    )
    if record is None or at is None:
        begin = (*here, params.draw.mains_on(coast.start.date()))
    else:
        begin = (float(record.upper_f[at]), float(record.lower_f[at]), None)
        while at < end:
            j = min(end, at + ASSIMILATE_EVERY // MINUTE)
            for leg in _legs(params, record, at, j):
                steps += leg.plan(lay)
            if j < len(record) and _known(record, j):
                fixes[len(steps)] = (
                    (float(record.upper_f[j]), float(record.lower_f[j])),
                )
            at = j
        fixes[len(steps)] = (*fixes.get(len(steps), ()), here)
    first = len(steps)
    steps += _coast_leg(params, coast).plan(lay)
    d = params.draw
    return batched.Schedule.of(
        begin=begin,
        steps=steps,
        fixes=fixes,
        first=first,
        start=coast.start,
        observed=coast.observed,
        valve=(d.delivery_intercept_f, d.delivery_slope),
        undiluted_share=d.undiluted_share,
    )


def rmse(values: Sequence[float]) -> float:
    return math.sqrt(math.fsum(v * v for v in values) / len(values))


# ── the fit ──


Terms = tuple[tuple[str, str, float, float, float], ...]


def term_values(
    params: HeaterParams, terms: Terms = TERMS
) -> tuple[float, ...]:
    """``params``' values of ``terms``."""
    out: list[float] = []
    for group, name, *_ in terms:
        if name in _SPAN:
            low, high = params.tank.condenser_span
            out.append(low if name == "condenser_low" else high - low)
        else:
            out.append(float(getattr(getattr(params, group), name)))
    return tuple(out)


def with_terms(
    params: HeaterParams, values: Sequence[float], terms: Terms = TERMS
) -> HeaterParams:
    """``params`` with ``terms`` set to ``values``."""
    if len(values) != len(terms):
        raise ValueError(f"{len(terms)} values, not {len(values)}")
    groups: dict[str, dict[str, Any]] = {}
    low, high = params.tank.condenser_span
    span = [low, high - low]
    for (group, name, *_), v in zip(terms, values, strict=True):
        if name in _SPAN:
            span[_SPAN.index(name)] = float(v)
            groups.setdefault("tank", {})["condenser_span"] = (
                span[0],
                min(span[0] + span[1], 1.0),
            )
        else:
            groups.setdefault(group, {})[name] = float(v)
    return replace(
        params,
        **{
            g: replace(getattr(params, g), **changes)
            for g, changes in groups.items()
        },
    )


@dataclass(frozen=True)
class TankFit:
    """``fit``'s result: the parameters with the terms fitted, each
    term's value (``TERMS``' names), those the fit left on a bound, the
    probes' RMSE at the start and at the end (``fit``'s: each event
    weighing alike, °F), and the trials it took."""

    params: HeaterParams
    terms: dict[str, float]
    on_bound: tuple[str, ...]
    rmse_before: float
    rmse_after: float
    evaluations: int


def _squares(found: Iterable[Sequence[Sequence[float]]]) -> list[float]:
    """Each event's mean square error over its steps and the two
    probes, °F²."""
    return [
        (math.fsum(e * e for e in du) + math.fsum(e * e for e in dl))
        / (2 * len(du))
        for du, dl in found
    ]


def _event_rmse(found: Iterable[Sequence[Sequence[float]]]) -> float:
    """The root mean square, over the events and the two probes, of each
    probe's RMSE over its event, °F."""
    squares = _squares(found)
    return math.sqrt(math.fsum(squares) / len(squares))


def event_rmse(
    params: HeaterParams,
    record: TankRecord | None,
    coasts: Sequence[Coast],
    *,
    map_: Callable[..., Iterable[Any]] = map,
) -> float | None:
    """``params``' error on ``coasts`` as ``fit`` measures it, each
    started from the ``record``'s replay: the root mean square, over
    the events and the two probes, of each probe's RMSE over its event,
    °F; None with no events."""
    if not coasts:
        return None
    events = [schedule(params, record, c) for c in coasts]
    return _event_rmse(_walked(map_, [params], events)[0])


def event_squares(
    params: HeaterParams,
    record: TankRecord | None,
    coasts: Sequence[Coast],
    *,
    map_: Callable[..., Iterable[Any]] = map,
) -> list[float]:
    """``params``' mean square error on each of ``coasts``, over its
    steps and the two probes, °F², in their order: ``event_rmse`` is
    the root of their mean."""
    events = [schedule(params, record, c) for c in coasts]
    return _squares(_walked(map_, [params], events)[0])


#: The fewest rows (a trial's event each) worth a worker of their own.
_WORKER_ROWS = 40


def _walked(
    map_: Callable[..., Iterable[Any]],
    trials: Sequence[HeaterParams],
    events: Sequence[batched.Schedule],
) -> list[list[Found]]:
    """``batched.errors``: in one batch with the builtin ``map``; with
    another (a pool's), the events split among as many as the machine has
    processors, each of ``_WORKER_ROWS`` or more."""
    n = len(events)
    k = len(trials) * n // _WORKER_ROWS
    k = 1 if map_ is map else max(1, min(k, n, os.process_cpu_count() or 1))
    if k == 1:
        return batched.errors(trials, events)
    # Every k-th event, so each worker has long and short ones alike.
    parts = list(
        map_(batched.errors, [trials] * k, [events[i::k] for i in range(k)])
    )
    return [
        [parts[e % k][t][e // k] for e in range(n)] for t in range(len(trials))
    ]


def _robust(error: float) -> float:
    """``error`` through the soft-L1 loss at 1 °F, as a residual: its
    square is ``2 (sqrt(1 + e²) - 1)``, quadratic small and linear
    large."""
    return math.copysign(
        math.sqrt(2.0 * (math.sqrt(1.0 + error * error) - 1.0)), error
    )


def _residuals(found: Sequence[Found]) -> np.ndarray:
    """A trial's errors as ``fit``'s residuals: robust (``_robust``),
    each event weighing alike."""
    out: list[float] = []
    for du, dl in found:
        w = 1.0 / math.sqrt(len(du))
        out.extend(w * _robust(e) for e in (*du, *dl))
    return np.array(out)


def fit(
    params: HeaterParams,
    record: TankRecord | None,
    coasts: Sequence[Coast],
    *,
    terms: Terms = TERMS,
    map_: Callable[..., Iterable[Any]] = map,
    max_evaluations: int = 200,
) -> TankFit:
    """``terms`` (``TERMS``, or ``CONDENSER_TERMS`` on recoveries)
    fitted on ``coasts`` from ``params``' values: a robust
    (soft-L1, 1 °F) least squares of each probe's error at each
    observation, each event weighing alike however long it was
    observed, the events started from the ``record``'s replay
    (``start_state``). ``terms`` are the tank's and its losses' alone.
    ``map_(function, a, b)`` maps over batches of the events
    (``_walked``). Its RMSE is the root mean square, over the events and the
    two probes, of each probe's RMSE over the event, °F."""
    # Only the fit uses scipy: a replay runs without loading it.
    from scipy.optimize import least_squares

    if not coasts:
        raise ValueError("no events to fit on")
    lo = np.array([t[2] for t in terms])
    hi = np.array([t[3] for t in terms])
    for i, t in enumerate(terms):
        if t[:2] == ("tank", "lower_probe_height"):
            # The probes' lean tops out above the lower probe
            # (``TankParams.correction_top_height``): a trial at or past
            # it is refused, so the fit stays under it.
            top = params.tank.correction_top_height - _TOP_MARGIN
            hi[i] = min(hi[i], top)
            if not lo[i] < hi[i]:
                raise ValueError(
                    "the probes' correction's top leaves the lower "
                    "probe's fitting range empty"
                )
    scale = np.array([t[4] for t in terms])
    x0 = np.clip(np.array(term_values(params, terms)), lo, hi)
    if not {t[0] for t in terms} <= {"tank", "loss"}:
        raise ValueError("a fit's terms are the tank's and its losses'")
    # A start outside the bounds may be no tank at all: the first trial is.
    inside = with_terms(params, x0.tolist(), terms)
    events = [schedule(inside, record, c) for c in coasts]

    def trials(xs: Iterable[np.ndarray]) -> list[list[Found]]:
        ps = [with_terms(params, x.tolist(), terms) for x in xs]
        return _walked(map_, ps, events)

    def trial(x: np.ndarray) -> list[Found]:
        return trials([x])[0]

    def residuals(x: np.ndarray) -> np.ndarray:
        return _residuals(trial(x))

    def together(
        _fun: Callable[[np.ndarray], np.ndarray], xs: Iterable[np.ndarray]
    ) -> list[np.ndarray]:
        """``map(residuals, xs)``, the trials of a Jacobian walked as
        one batch."""
        return [_residuals(found) for found in trials(xs)]

    before = _event_rmse(trial(x0))
    # ``least_squares`` takes a map for its finite differences from scipy
    # 1.16 on. Before it a Jacobian's trials are walked one by one.
    has_workers = "workers" in inspect.signature(least_squares).parameters
    batching: dict[str, Any] = {"workers": together} if has_workers else {}
    done = least_squares(
        residuals,
        x0,
        bounds=(lo, hi),
        x_scale=scale,
        diff_step=2e-2,
        max_nfev=max_evaluations,
        **batching,
    )
    x = done.x
    names = tuple(t[1] for t in terms)
    width = hi - lo
    edge = (x - lo < 1e-3 * width) | (hi - x < 1e-3 * width)
    return TankFit(
        params=with_terms(params, x.tolist(), terms),
        terms=dict(zip(names, x.tolist(), strict=True)),
        on_bound=tuple(k for k, e in zip(names, edge, strict=True) if e),
        rmse_before=before,
        rmse_after=_event_rmse(trial(x)),
        evaluations=int(done.nfev),
    )
