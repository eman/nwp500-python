"""The tank's coast read for the instants it crosses a threshold, and
the air at the heater as a function of the clock.

``threshold_crossing`` finds where the lower zone first falls below a
threshold on a walked path, its draws' drops landing at their own
instants (``Impulse``); ``AmbientSampler`` reads the air where the
heater stands at any instant. Every input arrives as a value.
"""

import math
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import NamedTuple, cast

import numpy as np
import pandas as pd

from nwp500.sim.units import DEFAULT_AMBIENT_F


class Impulse(NamedTuple):
    """A step change in the lower zone: an extraction's drop.

    ``at`` is the instant the drop is accounted at: a draw's is its onset,
    which need not be a trajectory instant. ``lower_before`` is the lower
    zone just before the drop, ``lower_after`` just after; ``None`` means
    the trajectory's own value at ``at``, which is only meaningful for a
    drop that sits on a trajectory instant.

    ``gradual``: no step change but a step's cooling by circulation,
    from ``lower_before`` to ``lower_after`` over the step ending at
    ``at``. The lower zone crosses a threshold on the way, as it does
    on a coast.
    """

    at: datetime
    lower_before: float
    lower_after: float | None = None
    gradual: bool = False


def threshold_crossing(
    trajectory: list[tuple[datetime, float, float]],
    threshold: float,
    impulses: Iterable[Impulse] | None = None,
) -> datetime | None:
    """When ``t_lower`` first falls below ``threshold``.

    Linearly interpolated inside the coast segment that contains the
    crossing, so the answer is not quantised to the trajectory's
    sample interval. Without that it could run a whole step late,
    which is more than the scheduler's use of it can absorb.

    **The curve between two trajectory points is a slide with drops in it.**
    The tank coasts continuously, circulation's cooling with it
    (``Impulse.gradual``), and each draw lands as a step change at its
    onset, so the path is coast, drop, coast, drop, coast. The walk follows
    it in that order: a crossing that lies on a coast segment is
    interpolated over that segment, between the drops on either side of it,
    and a crossing a drop caused is reported at the drop and nowhere else.
    Interpolating through a drop would report a crossing minutes before
    anything happened; rounding a coast crossing up to the next grid point
    would report it up to a step late, which the scheduler cannot absorb.

    A start already below the threshold returns the starting instant,
    which is also what makes the degenerate single-point projection
    answer correctly rather than returning ``None``.

    Returns ``None`` when the tank stays above the threshold for the
    whole projection.
    """
    if not trajectory:
        return None
    if trajectory[0][2] < threshold:
        return trajectory[0][0]

    drops = sorted(
        (i for i in impulses or () if not i.gradual), key=lambda i: i.at
    )
    ats = [d.at for d in drops]

    def interpolate(
        t0: datetime, lower0: float, t1: datetime, lower1: float
    ) -> datetime:
        span = lower0 - lower1
        if span <= 0:
            return t1
        return t0 + (t1 - t0) * ((lower0 - threshold) / span)

    for (t0, _, lower0), (t1, _, lower1) in pairwise(trajectory):
        cur_t, cur_lower = t0, lower0
        # A drop on the segment's start instant belongs to it (a draw
        # at a grid point is charged before the coast that follows),
        # and one on its end instant ends its coast.
        # A drop already walked from the previous segment's end is
        # seen again here with nothing left to cross, harmlessly.
        # The drops in ``[t0, t1]``, in order: one slice of them.
        for drop in drops[bisect_left(ats, t0) : bisect_right(ats, t1)]:
            if drop.lower_before < threshold:
                return interpolate(cur_t, cur_lower, drop.at, drop.lower_before)
            after = drop.lower_after
            if after is None:
                after = lower1 if drop.at == t1 else drop.lower_before
            if after < threshold:
                return drop.at
            cur_t, cur_lower = drop.at, after
        if lower1 < threshold:
            return interpolate(cur_t, cur_lower, t1, lower1)
    return None


#: Before and after any series: the ends ``first_under`` holds flat.
_DAWN = datetime.min.replace(tzinfo=UTC)
_DUSK = datetime.max.replace(tzinfo=UTC)


class AmbientSampler:
    """Ambient temperature (the air at the heater) as a function of
    the clock.

    Built once per series: the index is validated, cleaned and
    converted to seconds a single time, and every lookup after that is
    one bisection.  ``on_grid`` builds one from values already on an
    even grid, with no frame to clean.

    **Ambient is a function of the clock, not of the step grid.**  The
    lookup used to return the *nearest* sample, and the step grid is
    anchored to the projection's own ``now``, so cutting a chain at a
    different instant moved every step start, moved which sample each
    step snapped to, and moved the answer.  That lookup was the
    dominant term in the chained-versus-single disagreement, ahead of
    the flowing charge.  Interpolating makes a split invisible to
    ambient for the same reason elapsed-portion pricing made it
    invisible to the flowing term.

    Ends are **clamped, never extrapolated**: a projection reaching past
    the last sample holds it flat rather than running a 26 °F daily
    swing off the end of the data, which is the failure mode that would
    matter and the one no test would catch at a flat ambient.
    """

    __slots__ = ("_at", "_base", "_cold")

    def __init__(self, series: pd.DataFrame) -> None:
        #: The samples' seconds from the first (``_base``), and their
        #: values: lists, which bisect one at a time faster than arrays
        #: search. None with no usable reading.
        self._at: tuple[list[float], list[float]] | None = None
        #: ``first_under``'s spans of air under each level asked, with
        #: their ends: found once over the whole series.
        self._cold: dict[
            float, tuple[list[tuple[datetime, datetime]], list[datetime]]
        ] = {}
        # An absent column is a caller's mistake, not a missing reading:
        # it would coast every projection at the default air unannounced.
        if "ambient_f" not in series.columns:
            raise ValueError(
                "the ambient series has no 'ambient_f' column: pass the "
                "air at the heater, °F, or an empty frame with the column"
            )
        if series.empty:
            return

        # DatetimeIndex, not the bare Index the attribute is typed as:
        # subtracting a datetime from the latter has no defined result
        # type. Indexing one returns the bare type again, hence the
        # rewraps below.
        idx = pd.DatetimeIndex(series.index)
        values = series["ambient_f"].to_numpy(dtype=float)

        # Drop unusable rows rather than interpolating through them.  A
        # single NaN sample used to poison one nearest-neighbour cell;
        # it would now poison *both* bracketing intervals, and `nan`
        # flows straight through `t_bulk` into the trajectory and out
        # of the end state, and past any downstream guard whose `<=`
        # and `>=` are both False against it, so duration caps
        # silently stop arming.  `NaT` in the index does the same
        # through `searchsorted`.
        usable = np.isfinite(values) & ~pd.isna(idx)
        if not usable.all():
            idx, values = pd.DatetimeIndex(idx[usable]), values[usable]
            if len(idx) == 0:
                return

        if idx.tz is None:
            # Assumed UTC, matching every reader of these series.
            # Earlier this raised instead, so a caller handing back
            # *local* naive timestamps now reads ambient up to eight
            # hours out of phase (several °F on a 26 °F swing),
            # silently rather than loudly.  Guarded below rather than
            # left implicit.
            idx = idx.tz_localize(UTC)
        # In UTC: two instants in one local zone subtract by the wall
        # clock, an hour out across a daylight-saving change.
        idx = idx.tz_convert(UTC)

        # `searchsorted` is only meaningful on a sorted index, and a
        # reader that changes its sort order would otherwise silently
        # corrupt every lookup rather than failing.
        if not idx.is_monotonic_increasing:
            # Stable, so duplicate timestamps keep their input order
            # and the tie below resolves the same way twice.
            order = np.argsort(idx.to_numpy(), kind="stable")
            idx, values = pd.DatetimeIndex(idx[order]), values[order]

        # Seconds from the first sample, never raw integer timestamps.
        # `DatetimeIndex.asi8` is *resolution-dependent*: pandas 2
        # gives a `datetime64[us]` index here and `Timestamp.value` is
        # always nanoseconds, so mixing them is a silent factor of 1000
        # that clamps every lookup to the last sample.  Subtraction
        # carries the units for us.
        # A plain datetime, not a Timestamp: `at` subtracts from it on
        # every call and that is now the projection's hot path.
        self._base = idx[0].to_pydatetime()  # pyright: ignore[reportAttributeAccessIssue]
        stamps = np.asarray(
            (idx - idx[0]) / pd.Timedelta(seconds=1), dtype=float
        )
        self._at = (stamps.tolist(), values.tolist())

    @classmethod
    def on_grid(
        cls, start: datetime, step: timedelta, values: list[float]
    ) -> AmbientSampler:
        """The sampler of ``values``, finite, every ``step`` from
        ``start`` (aware): what the frame of them makes."""
        air = cls.__new__(cls)
        seconds = step.total_seconds()
        air._base = start.astimezone(UTC)
        stamps = [i * seconds for i in range(len(values))]
        air._at = (stamps, values) if values else None
        air._cold = {}
        return air

    @property
    def defaulted(self) -> bool:
        """Whether no usable reading was given (none, or all missing),
        so every lookup is ``DEFAULT_AMBIENT_F``."""
        return self._at is None

    def mean(self, start: datetime, end: datetime) -> float | None:
        """The mean of the samples in ``[start, end]``; None with none
        there."""
        if self._at is None:
            return None
        stamps, values = self._at
        lo = bisect_left(stamps, (start - self._base).total_seconds())
        hi = bisect_right(stamps, (end - self._base).total_seconds())
        return float(np.mean(values[lo:hi])) if hi > lo else None

    def at(self, target: datetime) -> float:
        """Ambient temperature at ``target``, linearly interpolated."""
        if self._at is None:
            # Fallback to a reasonable ambient default
            return DEFAULT_AMBIENT_F
        stamps, values = self._at

        # Ensure target is tz-aware
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        want = (target - self._base).total_seconds()

        pos = bisect_left(stamps, want)
        if pos <= 0:
            return values[0]
        if pos >= len(stamps):
            return values[-1]

        lo, hi = pos - 1, pos
        span = stamps[hi] - stamps[lo]
        if span <= 0:  # duplicate timestamps
            return values[hi]
        weight = (want - stamps[lo]) / span
        return values[lo] + weight * (values[hi] - values[lo])

    def first_under(
        self, start: datetime, end: datetime | None, low: float
    ) -> datetime | None:
        """The first instant of ``[start, end)`` (None: on past the
        series) with the air under ``low``, None with none: exact on the
        interpolated series, flat past its ends. The spans under each
        level are found once, so each answer is a bisection."""
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        if end is not None and end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        if self._at is None:
            return start if low > DEFAULT_AMBIENT_F else None
        if low not in self._cold:
            stamps, values = self._at
            first = cast(datetime, self._base)
            last = first + timedelta(seconds=stamps[-1])
            spans = (
                self.outside(first, last, low, math.inf) if last > first else []
            )
            # Flat past the ends: under the level there for all time.
            if values[0] < low:
                if spans and spans[0][0] == first:
                    spans[0] = (_DAWN, spans[0][1])
                else:
                    spans.insert(0, (_DAWN, first))
            if values[-1] < low:
                if spans and spans[-1][1] == last:
                    spans[-1] = (spans[-1][0], _DUSK)
                else:
                    spans.append((last, _DUSK))
            self._cold[low] = (spans, [b for _, b in spans])
        spans, ends = self._cold[low]
        i = bisect_right(ends, start)
        if i >= len(spans):
            return None
        at = max(spans[i][0], start)
        return None if end is not None and at >= end else at

    def outside(
        self, start: datetime, end: datetime, low: float, high: float
    ) -> list[tuple[datetime, datetime]]:
        """The spans of ``[start, end)`` with the air below ``low`` or at
        ``high`` and above, in time order: exact on the interpolated
        series, which is linear between its samples and flat past its
        ends."""
        if end <= start:
            return []
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        cuts = [start, end]
        if self._at is not None:
            # The samples inside the span, and one either side of it
            # for the comparison below to decide.
            stamps = self._at[0]
            first = bisect_left(stamps, (start - self._base).total_seconds())
            last = bisect_left(stamps, (end - self._base).total_seconds())
            for x in stamps[max(0, first - 1) : last + 1]:
                at = self._base + timedelta(seconds=float(x))
                if start < at < end:
                    cuts.append(at)
        cuts.sort()
        out: list[tuple[datetime, datetime]] = []

        def add(a: datetime, b: datetime) -> None:
            if b <= a:
                return
            if out and out[-1][1] == a:
                out[-1] = (out[-1][0], b)
            else:
                out.append((a, b))

        for a, b in pairwise(cuts):
            va, vb = self.at(a), self.at(b)
            pieces = [a, b]
            for level in (low, high):
                if (va - level) * (vb - level) < 0.0:
                    f = (level - va) / (vb - va)
                    pieces.append(a + (b - a) * f)
            pieces.sort()
            for p0, p1 in pairwise(pieces):
                mid = self.at(p0 + (p1 - p0) / 2)
                if mid < low or mid >= high:
                    add(p0, p1)
        return out


def compute_start_time(
    target_time: datetime,
    duration_minutes: float,
) -> datetime:
    """Compute when the compressor must start.

    start_at = target_time − duration_minutes.
    """
    return target_time - timedelta(minutes=duration_minutes)
