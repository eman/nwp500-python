"""A start the upper zone's cooling releases stays where it is when a
draw follows it in the same idle step, walked whole or resumed there."""

import math
from datetime import UTC, datetime, timedelta

import pytest
from sim_cases import peak

from nwp500 import sim

P = sim.default_params(3)
T = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
STEP = timedelta(minutes=10)


def _starts(*walks: sim.SimulationResult) -> list[datetime]:
    return sorted({h.start.at for w in walks for h in w.heating})


def _scenario(
    upper_f: float, lower_f: float, mode: int = 1, tou: bool = False
) -> sim.Scenario:
    return sim.Scenario(
        start=T,
        horizon=timedelta(hours=4),
        tz="UTC",
        state=sim.HeaterState(upper_f=upper_f, lower_f=lower_f),
        settings=sim.Settings(setpoint_f=105.0, mode=mode, hp_lower_on_f=105.0),
        environment=sim.Environment(ambient_f=60.0, inlet_f=60.0),
        schedules=peak(9, 13) if tou else sim.Schedules(),
    )


@pytest.mark.parametrize(
    ("upper_f", "lower_f", "mode", "tou"),
    [
        (114.8, 70.0, 1, False),
        (115.2, 85.0, 1, False),
        (114.6, 95.0, 3, False),
        # Inside a window: the upper zone 14.4 °F under the setpoint.
        (91.0, 80.0, 1, True),
    ],
)
def test_a_draw_after_the_release_leaves_the_start(
    upper_f: float, lower_f: float, mode: int, tou: bool
) -> None:
    s = _scenario(upper_f, lower_f, mode, tou)
    alone = _starts(sim.simulate(s, P))[0]
    assert alone > T
    draw_at = T + STEP * math.ceil((alone - T) / STEP)
    assert alone < draw_at
    drawn = s.model_copy(
        update={"loads": sim.Loads(draws=(sim.Draw(at=draw_at, gallons=0.05),))}
    )
    whole = sim.simulate(drawn, P)
    assert _starts(whole)[0] == alone

    cut = sim.simulate(drawn.model_copy(update={"horizon": draw_at - T}), P)
    rest = sim.simulate(
        drawn.model_copy(
            update={
                "start": cut.until,
                "horizon": T + s.horizon - cut.until,
                "state": cut.end_state,
                "history": cut.end_history,
                "settings": cut.end_settings,
            }
        ),
        P,
    )
    assert _starts(cut, rest) == _starts(whole)
