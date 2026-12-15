"""What a ``simulate`` call makes before it walks: made once for the
calls that share it, and the same as made for each alone."""

import json
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import pytest

from nwp500 import sim
from nwp500.sim import api
from nwp500.sim.decay import AmbientSampler
from nwp500.sim.engine import Resume
from nwp500.sim.params import params_from_document, params_to_document
from nwp500.sim.physics import stratified as st

P = sim.site_example_params()
T0 = datetime(2026, 11, 14, 8, tzinfo=UTC)
LINK = timedelta(minutes=30)


def _air(
    n: int = 60, *, step: float = 30.0, warmer: float = 0.0
) -> tuple[tuple[datetime, float], ...]:
    """Readings from two hours before ``T0``, off the 10-minute marks."""
    return tuple(
        (
            T0 - timedelta(hours=2) + timedelta(minutes=step * i, seconds=17),
            58.0 + warmer + (i * 7 % 11) * 0.73,
        )
        for i in range(n)
    )


def _scenario(air: Any, *, lower: float = 139.0) -> sim.Scenario:
    return sim.Scenario(
        start=T0,
        horizon=LINK,
        tz="UTC",
        state=sim.HeaterState(upper_f=lower + 3.0, lower_f=lower),
        settings=sim.Settings(setpoint_f=140.0, hp_lower_on_f=126.0, mode=1),
        environment=sim.Environment(ambient_f=air),
    )


def _next(s: sim.Scenario, r: sim.SimulationResult) -> sim.Scenario:
    assert r.end_state is not None
    assert r.end_history is not None
    assert r.end_settings is not None
    return s.model_copy(
        update={
            "start": r.until,
            "state": r.end_state,
            "history": r.end_history,
            "settings": r.end_settings,
        }
    )


def _framed(
    given: tuple[tuple[datetime, float], ...], start: datetime, until: datetime
) -> AmbientSampler:
    """The air over a span made for it alone, as a frame."""
    read = AmbientSampler(
        pd.DataFrame(
            {"ambient_f": [v for _, v in given]},
            index=pd.DatetimeIndex([t for t, _ in given]),
        )
    )
    marks = pd.date_range(
        pd.Timestamp(start - timedelta(hours=1)).floor("10min"),
        until + timedelta(hours=12),
        freq="10min",
    )
    return AmbientSampler(
        pd.DataFrame(
            {"ambient_f": [read.at(t.to_pydatetime()) for t in marks]},
            index=marks,
        )
    )


@pytest.mark.parametrize(
    "given",
    [
        _air(),
        _air(5),
        _air(1),
        _air(200, step=7.0),
        ((T0, math.nan), *_air(20)),
        ((T0, math.nan),),
    ],
    ids=["long", "ends inside", "one", "close", "one missing", "all missing"],
)
def test_the_air_shared_is_the_air_made_for_each_span(
    given: tuple[tuple[datetime, float], ...],
) -> None:
    environment = sim.Environment(ambient_f=given)
    # Out of order and off the marks: what one span read does not move
    # what another does.
    for minutes, seconds in ((300, 0), (0, 0), (47, 13.123457), (290, 59)):
        start = T0 + timedelta(minutes=minutes, seconds=seconds)
        until = start + timedelta(minutes=17)
        got = api._ambient(environment, start, until)
        want = _framed(given, start, until)
        # From before its first mark to past its last, both held flat.
        for k in range(-30, 340):
            at = start + timedelta(minutes=3 * k, seconds=1.7 * k)
            assert got.at(at) == want.at(at)
        for low in (55.0, 59.0, 62.0, 70.0):
            assert got.first_under(start, None, low) == want.first_under(
                start, None, low
            )
            later = start + timedelta(hours=14)
            assert got.outside(start, later, low, 64.0) == want.outside(
                start, later, low, 64.0
            )
        assert got.mean(start, start + timedelta(hours=2)) == want.mean(
            start, start + timedelta(hours=2)
        )


def test_one_value_is_the_air_everywhere() -> None:
    for given, air in ((61.0, 61.0), (math.nan, 65.0)):
        got = api._ambient(sim.Environment(ambient_f=given), T0, T0 + LINK)
        assert got.at(T0) == got.at(T0 + timedelta(days=2)) == air


def test_the_mean_takes_the_samples_from_the_start_to_the_end() -> None:
    air = AmbientSampler.on_grid(
        T0, timedelta(minutes=10), [60.0, 62.0, 67.0, 50.0]
    )
    ten = timedelta(minutes=10)
    assert air.mean(T0, T0 + 2 * ten) == 63.0
    assert air.mean(T0 + ten / 2, T0 + ten) == 62.0
    assert air.mean(T0 + ten / 4, T0 + ten / 2) is None
    assert air.mean(T0 + 4 * ten, T0 + 9 * ten) is None


@pytest.mark.parametrize("lower", [139.0, 100.0], ids=["coasts", "heats"])
def test_calls_that_share_their_inputs_make_them_once(
    monkeypatch: pytest.MonkeyPatch, lower: float
) -> None:
    s = _scenario(_air(), lower=lower)
    s = _next(s, sim.simulate(s, P))
    made: list[str] = []
    for cls, name in (
        (AmbientSampler, "__init__"),
        (st.Layout, "__post_init__"),
    ):
        whole = getattr(cls, name)

        def counted(
            self: Any, *args: Any, _whole: Any = whole, _of: str = cls.__name__
        ) -> None:
            made.append(_of)
            _whole(self, *args)

        monkeypatch.setattr(cls, name, counted)
    for _ in range(4):
        # The same readings and parameters, built again by the caller.
        s = s.model_copy(
            update={"environment": sim.Environment(ambient_f=_air())}
        )
        s = _next(s, sim.simulate(s, replace(P)))
    assert made == []


def test_other_air_and_other_terms_are_not_shared() -> None:
    cold = sim.simulate(_scenario(_air()), P)
    warm = sim.simulate(_scenario(_air(warmer=20.0)), P)
    leaky = replace(
        P, loss=replace(P.loss, ua_side_btu_hr_f=2 * P.loss.ua_side_btu_hr_f)
    )
    lost = sim.simulate(_scenario(_air()), leaky)
    assert lost.points[-1].lower_f < cold.points[-1].lower_f
    assert cold.points[-1].lower_f < warm.points[-1].lower_f
    # And back again, as before them.
    assert sim.simulate(_scenario(_air()), P) == cold


def test_the_layout_is_one_for_parameters_read_back() -> None:
    read = params_from_document(json.loads(json.dumps(params_to_document(P))))
    assert st.layout(read) is st.layout(P)


def test_a_resume_reads_back_what_was_written() -> None:
    r = sim.simulate(_scenario(_air(), lower=100.0), P)
    assert r.end_state is not None
    assert r.end_state.resume is not None
    doc = json.loads(r.end_state.resume)
    assert doc["cycle"] is not None
    assert Resume.from_document(doc).to_document() == doc
