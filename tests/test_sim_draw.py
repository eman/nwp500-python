"""The mixing valve: what it delivers, and the share of a delivered
gallon the tank gives up."""

import pytest

from nwp500.sim.physics.draw import (
    DEFAULT_TMV_DELIVERY_INTERCEPT_F,
    DEFAULT_TMV_DELIVERY_SLOPE,
    delivery_temp_f,
    hot_fraction,
    withdrawn_gal,
)
from nwp500.sim.physics.water import heat_f

DELIVERY = 128.0
#: The installation's mixing valve the delivery line was measured at.
SITE = (DEFAULT_TMV_DELIVERY_INTERCEPT_F, DEFAULT_TMV_DELIVERY_SLOPE)
COLD = 60.0


class TestHotFraction:
    def test_a_hotter_tank_gives_up_less_water(self) -> None:
        """The valve blends more cold in, so the same shower costs the
        tank fewer gallons."""
        assert hot_fraction(140.0, DELIVERY, COLD) < hot_fraction(
            132.0, DELIVERY, COLD
        )

    def test_at_the_setpoint_the_valve_stops_blending(self) -> None:
        assert hot_fraction(DELIVERY, DELIVERY, COLD) == 1.0
        assert hot_fraction(DELIVERY - 10, DELIVERY, COLD) == 1.0

    def test_it_matches_the_mixing_identity(self) -> None:
        """V_hot·h(T_up) + V_cold·h(T_cold) = V_del·h(T_del), the heat
        each gallon holds (``physics.water``), checked rather than
        asserted from the rearranged form the module uses: a hot gallon
        holds less, so it takes a little more of the tank than the
        temperatures alone say."""
        t_upper = 145.0
        frac = hot_fraction(t_upper, DELIVERY, COLD)
        delivered = frac * heat_f(t_upper) + (1 - frac) * heat_f(COLD)
        assert delivered == pytest.approx(heat_f(DELIVERY))
        assert frac > (DELIVERY - COLD) / (t_upper - COLD)

    def test_a_tank_at_or_below_the_inlet_delivers_nothing(self) -> None:
        assert hot_fraction(COLD, DELIVERY, COLD) == 0.0
        assert hot_fraction(COLD - 5, DELIVERY, COLD) == 0.0

    def test_the_withdrawn_gallons_are_the_hot_share(self) -> None:
        assert withdrawn_gal(10.0, 140.0, DELIVERY, COLD) == pytest.approx(
            10.0 * hot_fraction(140.0, DELIVERY, COLD)
        )
        assert withdrawn_gal(0.0, 140.0, DELIVERY, COLD) == 0.0


class TestTheValve:
    def test_the_line_reproduces_the_gauge_plateaus(self) -> None:
        """The long draws' plateaus at the gauge cam, 2026-09-16..12-08,
        binned by 5 °F of tank: each bin's median tank and median
        plateau (7, 11, 32, 25, 58 and 8 draws), within 1 °F."""
        for t_upper, plateau in (
            (117.1, 115.2),
            (123.6, 115.6),
            (127.9, 116.1),
            (132.8, 117.3),
            (137.8, 118.1),
            (140.5, 118.8),
        ):
            delivered = min(t_upper, delivery_temp_f(t_upper, *SITE))
            assert delivered == pytest.approx(plateau, abs=1.0)

    def test_no_valve_delivers_the_tank(self) -> None:
        assert delivery_temp_f(131.0) == 131.0
