"""Water's heat per gallon, which falls as it warms.

A gallon of water holds 8.34 BTU per °F at the mains (58 °F) and 8.20 at
140 °F: it is lighter, by 1.6 %, and its heat capacity changes little.
``btu_per_gal_f`` is that, a quartic in °F fitted to Kell's (1975)
density and IAPWS-95's heat capacity at one atmosphere, 32-212 °F,
to 0.002 BTU per gallon per °F.

The tank's layers hold equal volumes, so its heat is not linear in its
temperatures. ``heat_f`` makes it so: the temperature water holding a
constant ``WATER_BTU_PER_GAL_F`` would have with the same heat per
gallon, equal to the temperature at ``_REF_F``. A layer's heat is
``WATER_BTU_PER_GAL_F`` per gallon per degree of it, so mixing, flows
and heat put in are linear in it and conserve energy; ``temp_f``
takes it back, to 3e-13 of the heat. It reads 0.4 °F under the temperature at
120 °F and 0.8 at 150.
"""

from nwp500.sim.units import WATER_BTU_PER_GAL_F

#: ``btu_per_gal_f``'s coefficients, the constant first (°F⁰ to °F⁴).
_C = (
    8.53848269,
    -5.28082242e-3,
    4.61765100e-5,
    -2.44058000e-7,
    4.38000000e-10,
)
#: Where ``heat_f`` is the temperature, °F.
_REF_F = 60.0
#: ``heat_f`` as one polynomial in °F, the constant first: the integral
#: of ``btu_per_gal_f`` over ``WATER_BTU_PER_GAL_F``.
_H = (
    0.0,
    *(c / (k + 1) / WATER_BTU_PER_GAL_F for k, c in enumerate(_C)),
)
#: Where Newton's method starts for ``temp_f``: a quintic in the heat
#: fitted on 20-220 °F, within 0.0006 °F there.
_T = (
    0.5935399495663974,
    0.976471515738717,
    0.0003132110929141318,
    -1.8366549817121586e-06,
    7.380084003243354e-09,
    -1.056034059727582e-11,
)
#: The span the start is fitted on, °F: one step from it is within
#: 1e-10 °F there, and outside it two more are taken.
_START_SPAN_F = (20.0, 220.0)


#: The coefficients as ``physics.batched`` reads them, for arrays.
BTU_PER_GAL_COEFFS = _C
HEAT_COEFFS = _H
TEMP_START_COEFFS = _T
TEMP_START_SPAN_F = _START_SPAN_F

# The coefficients by name: the functions below run for every layer of
# every step, and read a name faster than they unpack a tuple.
_C0, _C1, _C2, _C3, _C4 = _C
_, _H1, _H2, _H3, _H4, _H5 = _H
_A0, _A1, _A2, _A3, _A4, _A5 = _T
_LOW_F, _HIGH_F = _START_SPAN_F


def btu_per_gal_f(temp_f: float) -> float:
    """A gallon's heat per °F at ``temp_f``, BTU."""
    t = temp_f
    return _C0 + t * (_C1 + t * (_C2 + t * (_C3 + t * _C4)))


def _raw_heat_f(temp_f: float) -> float:
    t = temp_f
    return t * (_H1 + t * (_H2 + t * (_H3 + t * (_H4 + t * _H5))))


_OFFSET_F = _REF_F - _raw_heat_f(_REF_F)
#: ``heat_f``'s constant, so it reads ``_REF_F`` there.
HEAT_OFFSET_F = _OFFSET_F


def heat_f(temp_f: float) -> float:
    """Water at ``temp_f``'s heat, as the temperature water of a constant
    ``WATER_BTU_PER_GAL_F`` would have with it, °F."""
    t = temp_f
    return _OFFSET_F + t * (_H1 + t * (_H2 + t * (_H3 + t * (_H4 + t * _H5))))


def temp_f(heat: float) -> float:
    """The temperature whose ``heat_f`` is ``heat``, °F: Newton's
    method from a fitted start (``_T``)."""
    h = heat
    t = _A0 + h * (_A1 + h * (_A2 + h * (_A3 + h * (_A4 + h * _A5))))
    # ``heat_f`` and ``btu_per_gal_f`` written out: a call each per
    # step is most of what this costs.
    for _ in range(1 if _LOW_F <= t <= _HIGH_F else 3):
        at = _OFFSET_F + t * (_H1 + t * (_H2 + t * (_H3 + t * (_H4 + t * _H5))))
        per_f = _C0 + t * (_C1 + t * (_C2 + t * (_C3 + t * _C4)))
        t -= (at - heat) * WATER_BTU_PER_GAL_F / per_f
    return t
