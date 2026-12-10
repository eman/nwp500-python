"""What a draw delivered through a mixing valve takes from the tank.

A draw takes hot water off the top and lets water in at the bottom, at
the draw's **inflow temperature**: the inlet's (the mains) unless the
draw says otherwise. How the layers take it is
``physics.stratified.draw``'s; this module is the valve.

**The metered volume is not the withdrawn volume.** A thermostatic
mixing valve sits immediately after the heater's hot outlet, and the
house's flow meter is inline downstream of it, so what is published
as a draw's volume is *blended water delivered* to the
fixture. The tank gave up less than that, and how much less depends on
how hot it is.

Mixing to a delivery temperature gives the hot fraction::

    V_hot / V_del = (h(T_del) − h(T_cold)) / (h(T_upper) − h(T_cold)),
                                                         capped at 1

with ``h`` the water's heat per gallon (``physics.water.heat_f``): a
gallon of hot water holds less heat per degree than a cold one

and the tank loses that hot water while taking cold back in at the
bottom.

**`T_del` is not a constant.** A gauge cam on the valve outlet, over
151 long draws of 2026-09-16..12-08, reads about 115 °F with a 120 °F
tank and about 119 °F with a 140 °F tank: about a fifth of a degree of
delivery per degree of upper zone. :func:`delivery_temp_f` carries
that as a line in `T_upper`. A hotter tank gives up proportionally
less water for the same shower, but not in full: with the measured
slope, a hotter tank makes a draw cost somewhat more heat. Below
`T_del` the valve has nothing to blend with and passes tank water
straight through; on the measured line that is below about 114 °F.
"""

from nwp500.sim.physics.water import heat_f

#: One installation's September mains, °F (``site_example_params``'
#: ``draw.inlet_temp_f``; its climate places them by the day, and the
#: defaults for another take the rating test's): the median plateau of
#: the cold-supply probe's long draws over 2026-09-19..26, seven draws,
#: 71.3-73.1, bootstrap CI on the median [71.8, 73.0]. A September
#: value: the plateaus fell to 69.3-69.6 °F by 2026-10-20, and the
#: lower probe's 68.0 and 69.4 °F in January and February bound the
#: winter mains below that.
DEFAULT_INLET_TEMP_F = 72.4

#: Mixing-valve delivery, ``T_del = intercept + slope · T_upper``, °F.
#:
#: Fitted, never above the tank, through the plateaus of 151 long draws
#: (5 min or more) the gauge cam recorded at the valve's outlet over
#: 2026-09-16..12-08: each draw's median reading from 3 min after its
#: onset to its end, against the upper probe over the same span, tank
#: 104-141 °F, a soft-L1 loss. Mean absolute error 1.38 °F; the
#: five-plateau line it replaces (53.56 + 0.485 · T_upper, 2026-09-16/17)
#: was 2.02 °F off, too warm by up to 3 °F at the hot end. The slope's
#: bootstrap 95 % CI is [0.154, 0.266].
#:
#: At the same tank the delivery falls through the autumn, about 3.5 °F
#: from mid-September to late November at a 134-141 °F tank. It follows
#: the air beside the heater, 0.19 ± 0.06 °F per °F, and not the cold
#: supply once the air is in the fit (-0.09 ± 0.10). The line is the
#: season's average: about 0.3 °F cool in September, 1.1 °F warm in
#: December.
DEFAULT_TMV_DELIVERY_INTERCEPT_F = 93.07
DEFAULT_TMV_DELIVERY_SLOPE = 0.183

#: No mixing valve: the tap gets the tank's own water, the one delivery
#: with no fitted numbers in it, and every function's default here. The
#: line above is one installation's valve, set through ``DrawParams``.
NO_VALVE_INTERCEPT_F = 0.0
NO_VALVE_SLOPE = 1.0


def delivery_temp_f(
    t_upper_f: float,
    intercept_f: float = NO_VALVE_INTERCEPT_F,
    slope: float = NO_VALVE_SLOPE,
) -> float:
    """What the mixing valve delivers with the upper zone at ``t_upper_f``.

    Linear in tank temperature, per the gauge-cam plateaus at the
    installation the ``DEFAULT_TMV_*`` line comes from. ``slope = 0``
    gives the constant ``intercept_f``, which is how the older constant
    128 °F is expressed; the default, intercept 0 and slope 1, is no
    valve.
    """
    return intercept_f + slope * t_upper_f


def hot_fraction(
    t_upper_f: float,
    t_delivery_f: float,
    t_cold_f: float,
    undiluted_share: float = 0.0,
    *,
    cold_heat_f: float | None = None,
) -> float:
    """Share of a delivered gallon that came out of the tank.

    1.0 once the upper zone is at or below the delivery setpoint: the
    valve has nothing to blend with and passes tank water straight
    through. Never above 1.0 and never below 0.0: a tank at or under
    the inlet temperature delivers nothing, and the degenerate
    ``T_upper <= T_cold`` case is guarded rather than dividing.
    ``undiluted_share`` of the valve's cold side comes from the tank as
    well (``DrawParams.undiluted_share``): none by default.
    ``cold_heat_f`` is ``heat_f(t_cold_f)``, from a caller taking many
    shares against one cold side.
    """
    if t_upper_f <= t_cold_f:
        return 0.0
    if t_upper_f <= t_delivery_f:
        return 1.0
    # The valve mixes heat: a gallon holds less of it hot than cold.
    hot, delivered, cold = (
        heat_f(t_upper_f),
        heat_f(t_delivery_f),
        heat_f(t_cold_f) if cold_heat_f is None else cold_heat_f,
    )
    share = min(1.0, max(0.0, (delivered - cold) / (hot - cold)))
    if share <= 0.0:
        return 0.0
    return share + undiluted_share * (1.0 - share)


def withdrawn_gal(
    volume_delivered_gal: float,
    t_upper_f: float,
    t_delivery_f: float,
    t_cold_f: float,
    undiluted_share: float = 0.0,
) -> float:
    """Hot water taken from the tank, in gallons.

    The water let in at the bottom equals the hot water that left the
    top (``physics.stratified.draw``).
    """
    if volume_delivered_gal <= 0.0:
        return 0.0
    return volume_delivered_gal * hot_fraction(
        t_upper_f, t_delivery_f, t_cold_f, undiluted_share
    )
