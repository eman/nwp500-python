"""``delivery.depletion`` over spans placed everywhere on a path: each
agrees with the delivery read point by point."""

import itertools
from datetime import UTC, datetime, timedelta

import pytest

from nwp500 import sim
from nwp500.sim import delivery as dl

P = sim.site_example_params()
T0 = datetime(2026, 12, 8, 6, tzinfo=UTC)
#: Hours from the start: before it, on a draw, inside a step, on the
#: end, past it, and of no length.
SPANS = [
    (-2.0, 1.0),
    (0.0, 0.5),
    (1.0, 2.0),
    (0.9, 1.3),
    (3.123, 3.456),
    (7.0, 7.0),
    (12.5, 13.0),
    (13.0, 13.4),
    (22.0, 24.0),
    (23.99, 24.0),
    (24.0, 25.0),
    (26.0, 27.0),
]


def _at(times: list[datetime], values: list[float], at: datetime) -> float:
    """The value at ``at``, before anything taken there."""
    if at <= times[0]:
        return values[0]
    for i in range(len(times) - 1):
        if times[i] <= at <= times[i + 1]:
            span = (times[i + 1] - times[i]).total_seconds()
            f = 1.0 if span <= 0 else (at - times[i]).total_seconds() / span
            return values[i] + (values[i + 1] - values[i]) * f
    return values[-1]


def _slow(
    times: list[datetime], values: list[float], a: datetime, b: datetime
) -> dl.Depletion:
    """``depletion`` by scanning the whole path."""
    line = P.readiness.line_f
    on = times[0] <= a <= times[-1]
    path = [(a, _at(times, values, a) if on else values[0])]
    path += [(t, v) for t, v in zip(times, values, strict=True) if a <= t < b]
    if b > a and times[0] <= b <= times[-1]:
        at_b = [v for t, v in zip(times, values, strict=True) if t == b]
        path.append((b, at_b[-1] if at_b else _at(times, values, b)))
    low = min(v for _, v in path)
    longest = timedelta(0)
    since = a if path[0][1] < line else None
    for (t0, u0), (t1, u1) in itertools.pairwise(path):
        if since is None and u1 < line:
            since = (
                t0
                if t1 == t0 or u0 <= u1
                else t0 + (t1 - t0) * ((u0 - line) / (u0 - u1))
            )
        elif since is not None and u1 >= line:
            up = (
                t1
                if t1 == t0 or u1 <= u0
                else t0 + (t1 - t0) * ((line - u0) / (u1 - u0))
            )
            longest = max(longest, up - since)
            since = None
    if since is not None:
        longest = max(longest, path[-1][0] - since)
    return dl.Depletion(low, longest.total_seconds() / 60.0, low < line)


@pytest.fixture(scope="module")
def walked() -> sim.SimulationResult:
    draws = tuple(
        sim.Draw(at=T0 + timedelta(hours=h), gallons=g)
        for h, g in [(0, 6), (1, 12), (7, 3), (12.5, 15), (13, 40), (20, 5)]
    )
    return sim.simulate(
        sim.Scenario(
            start=T0,
            horizon=timedelta(hours=24),
            tz="UTC",
            state=sim.HeaterState(
                upper_f=118.0, lower_f=96.0, compressor_running=True
            ),
            settings=sim.Settings(
                setpoint_f=140.0, hp_lower_on_f=105.0, hp_lower_off_f=135.0
            ),
            environment=sim.Environment(ambient_f=65.0, inlet_f=55.0),
            loads=sim.Loads(draws=draws),
        ),
        P,
    )


@pytest.mark.parametrize("span", SPANS)
@pytest.mark.parametrize("shift_s", [0, 37])
def test_a_span_is_judged_as_the_whole_path_reads(
    walked: sim.SimulationResult, span: tuple[float, float], shift_s: int
) -> None:
    points = walked.points
    times = [p.at for p in points]
    values = dl.delivery_along(points, P)
    a = T0 + timedelta(hours=span[0], seconds=shift_s)
    b = T0 + timedelta(hours=span[1], seconds=shift_s)
    want = _slow(times, values, a, b)
    assert dl.depletion(points, a, b, values, P.readiness) == want
    assert dl.depletion(points, a, b, values, P.readiness, times=times) == want


def test_some_span_runs_cold(walked: sim.SimulationResult) -> None:
    """The path is one the spans can tell apart: the large draw takes
    the delivery under the line."""
    values = dl.delivery_along(walked.points, P)
    a, b = T0 + timedelta(hours=13), T0 + timedelta(hours=13.4)
    assert dl.depletion(walked.points, a, b, values, P.readiness).depleted


def test_deliveries_match_the_points(walked: sim.SimulationResult) -> None:
    with pytest.raises(ValueError, match="deliveries given"):
        dl.depletion(walked.points, T0, T0 + timedelta(hours=1), [120.0])
