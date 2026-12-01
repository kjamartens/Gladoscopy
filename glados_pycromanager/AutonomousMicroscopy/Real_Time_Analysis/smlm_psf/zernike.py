"""Zernike conventions, following vectorfit.

vectorfit names a mode by its (n, m) pair (radial, azimuthal order), uses cos(m*phi) for
m >= 0 and sin(|m|*phi) for m < 0, and multiplies each mode by its RMS normalisation
sqrt(2(n+1)/(1+delta_m0)) inside the pupil. A coefficient is therefore the **RMS wavefront
error in nm** of that mode.

Axis caveat: vectorfit's pupil "x" is the image's first array axis (numpy rows), so
phi = atan2(col, row) here. That sets the orientation of the (2,+-2) and (3,+-1) modes;
:func:`pupil_phase_map` renders in the same frame, with rows down.
"""

from __future__ import annotations

import math

import numpy as np

#: vectorfit_py's fixed set of aberration orders (FitParams.AberrationOrders, MaxNaberr = 6).
#: The coefficients sit in theta columns 5..10 in this order.
VF_ORDERS: tuple[tuple[int, int], ...] = ((2, -2), (2, 0), (2, 2), (3, -1), (3, 1), (4, 0))

#: What the retrieval fits by default: everything except defocus (2,0), which is
#: degenerate with the emitter z.
DEFAULT_FITTED_ORDERS: tuple[tuple[int, int], ...] = ((2, -2), (2, 2), (3, -1), (3, 1), (4, 0))

NAMES = {
    (2, -2): 'oblique astigmatism',
    (2, 0): 'defocus',
    (2, 2): 'vertical astigmatism',
    (3, -1): 'vertical coma',
    (3, 1): 'horizontal coma',
    (4, 0): 'primary spherical',
}


def name(n: int, m: int) -> str:
    """Human-readable name of mode (n, m)."""
    return NAMES.get((n, m), f'Z({n},{m})')


def is_even(n: int, m: int) -> bool:
    """True for modes whose wavefront is even under rho -> -rho (flip sign with z -> -z)."""
    return m % 2 == 0


def rms_norm(n: int, m: int) -> float:
    """RMS normalisation factor sqrt(2(n+1)/(1+delta_m0))."""
    return math.sqrt(2 * (n + 1) / (2 if m == 0 else 1))


def radial(n: int, m: int, rho: np.ndarray) -> np.ndarray:
    """Zernike radial polynomial R_n^|m|(rho)."""
    m = abs(m)
    out = np.zeros_like(rho, dtype=float)
    if (n - m) % 2:
        return out
    for k in range((n - m) // 2 + 1):
        coef = ((-1) ** k * math.factorial(n - k)
                / (math.factorial(k) * math.factorial((n + m) // 2 - k)
                   * math.factorial((n - m) // 2 - k)))
        out += coef * rho ** (n - 2 * k)
    return out


def zernike(n: int, m: int, rho: np.ndarray, phi: np.ndarray) -> np.ndarray:
    """Unnormalised Zernike polynomial (vectorfit's cos/sin convention)."""
    ang = np.cos(m * phi) if m >= 0 else np.sin(-m * phi)
    return radial(n, m, rho) * ang


def pupil_phase_map(orders, coefs_nm, size: int = 128) -> np.ndarray:
    """Wavefront W (nm) over the unit pupil, NaN outside; rows = vectorfit's pupil x."""
    grid = (np.arange(size) + 0.5) / size * 2 - 1
    px, py = np.meshgrid(grid, grid, indexing='ij')
    rho = np.hypot(px, py)
    phi = np.arctan2(py, px)
    w = np.zeros_like(rho)
    for (n, m), c in zip(orders, coefs_nm):
        w += c * rms_norm(n, m) * zernike(n, m, rho, phi)
    w[rho > 1] = np.nan
    return w


def parse_orders(text: str) -> tuple[tuple[int, int], ...]:
    """Parse ``"2,-2 2,2 3,-1"`` (or ``;``-separated) into ((2,-2), (2,2), (3,-1)).

    Only vectorfit_py's six orders (:data:`VF_ORDERS`) can be fitted.
    """
    out = []
    for token in text.replace(';', ' ').split():
        n_str, m_str = token.split(',')
        nm = (int(n_str), int(m_str))
        if nm not in VF_ORDERS:
            raise ValueError(f'mode {nm} is not one of vectorfit_py\'s orders {VF_ORDERS}')
        out.append(nm)
    if not out:
        raise ValueError('no modes given')
    return tuple(out)
