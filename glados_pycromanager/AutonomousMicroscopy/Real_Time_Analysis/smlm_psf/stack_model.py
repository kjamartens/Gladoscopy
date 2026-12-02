"""Spot model from a vectorfit PSF z-stack, optionally convolved with a fluorescent bead.

Calibration movies are usually of beads, and a bead is not a point: a 200 nm bead visibly
widens and lengthens the focus. A point-emitter model can only explain a wide in-focus spot
as a *defocused* one, so every spot near focus is fitted ~300 nm away from it and the
Zernike retrieval has nothing consistent to fit (seen on a real 50 nm-step bead sweep).
vectorfit_py cannot convolve with an object (its ``psf_blur`` is pixel integration only),
so this module does it around vectorfit:

- vectorfit computes a fine through-focus stack of the point PSF in a large ROI
  (:func:`vf.psf_stack`, ``BIG_ROI`` pixels, ``z_step_nm`` apart);
- the stack is convolved in 3-D Fourier space with a uniform sphere of the bead's diameter
  (its transform is ``3 (sin q - q cos q) / q^3``, ``q = 2 pi |k| R``) -- exact for the
  band-limited, Nyquist-sampled PSF, and the lateral and axial extent of the bead both count;
- a spot at offset (row, col) nm, depth z, photons N and background bg is
  ``N * crop(shift(S(z), row, col)) + bg``: S(z) is a cubic spline of the stack's lateral
  Fourier transform along z, and the sub-pixel shift is a Fourier phase ramp, so every
  derivative is analytic.

:func:`fit_spots` is a vectorised Poisson Levenberg-Marquardt fit of all spots at once
against that model. The *stored* PSF stays the point-emitter PSF (its Zernikes): the bead
is a nuisance parameter of the calibration only, since SMLM emitters are points.

Read a *fitted* diameter as an effective blur: on a real 50 nm-step bead sweep a 350 nm
sphere and a z-independent lateral Gaussian of sigma 100 nm (stage vibration, drift) fitted
equally well, so the sweep cannot tell them apart.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import vf

#: ROI the stack is computed in (the largest vectorfit's pupil table supports); spots are
#: cropped from its centre after the shift, so the shift's wrap-around never reaches them.
BIG_ROI = 27
#: Lateral FFT size for the bead convolution (zero-padded, so the convolution does not wrap).
PAD_ROI = 64
COL_ROW, COL_COL, COL_Z, COL_N, COL_BG = range(5)
N_PARAMS = 5


def sphere_transfer(k_cyc_per_nm: np.ndarray, diameter_nm: float) -> np.ndarray:
    """3-D Fourier transform of a uniform sphere (unit integral) at spatial frequency |k|."""
    r = diameter_nm / 2.0
    q = 2.0 * np.pi * np.asarray(k_cyc_per_nm, dtype=float) * r
    out = np.ones_like(q)
    big = q > 1e-3
    qb = q[big]
    out[big] = 3.0 * (np.sin(qb) - qb * np.cos(qb)) / qb ** 3
    small = ~big
    out[small] = 1.0 - q[small] ** 2 / 10.0
    return out


def convolve_bead(stack: np.ndarray, z_step_nm: float, pixel_nm: float,
                  diameter_nm: float) -> np.ndarray:
    """Convolve a (Z, B, B) stack with a uniform sphere; returns the same shape."""
    if diameter_nm <= 0:
        return stack
    n_z, b, _ = stack.shape
    pad_z = int(np.ceil(diameter_nm / 2.0 / z_step_nm)) + 2
    nz = n_z + 2 * pad_z
    nb = max(PAD_ROI, b + 2 * int(np.ceil(diameter_nm / 2.0 / pixel_nm)) + 4)
    padded = np.zeros((nz, nb, nb))
    o = (nb - b) // 2
    padded[pad_z:pad_z + n_z, o:o + b, o:o + b] = stack
    # Edge planes repeat outwards so the axial convolution sees no artificial drop to zero.
    padded[:pad_z, o:o + b, o:o + b] = stack[0]
    padded[pad_z + n_z:, o:o + b, o:o + b] = stack[-1]
    kz = np.fft.fftfreq(nz, d=z_step_nm)
    kx = np.fft.fftfreq(nb, d=pixel_nm)
    k = np.sqrt(kz[:, None, None] ** 2 + kx[None, :, None] ** 2 + kx[None, None, :] ** 2)
    out = np.fft.ifftn(np.fft.fftn(padded) * sphere_transfer(k, diameter_nm)).real
    return out[pad_z:pad_z + n_z, o:o + b, o:o + b]


@dataclass
class StackModel:
    """Spots of ``roi_size`` pixels for one set of Zernikes and one bead diameter."""
    setup: vf.FitSetup
    coefs_nm: np.ndarray
    bead_diameter_nm: float = 0.0
    z_step_nm: float = 10.0

    def __post_init__(self):
        from scipy.interpolate import CubicSpline

        roi = self.setup.roi_size
        if roi > BIG_ROI - 4:
            raise ValueError(f'ROI {roi} is too large for the bead model (at most {BIG_ROI - 4})')
        self.coefs_nm = np.asarray(self.coefs_nm, dtype=float)
        lo, hi = self.setup.z_range_nm
        margin = self.bead_diameter_nm / 2.0 + 3 * self.z_step_nm
        self.z_grid = np.arange(lo - margin, hi + margin + 1e-9, self.z_step_nm)
        frame = (max(self.setup.frame_shape[0], 2 * BIG_ROI), max(self.setup.frame_shape[1], 2 * BIG_ROI))
        big = vf.FitSetup(self.setup.optics, BIG_ROI, frame, (float(self.z_grid[0]), float(self.z_grid[-1])),
                          n_threads=self.setup.n_threads)
        px = self.setup.optics.pixel_size_nm
        stack = vf.psf_stack(big, self.coefs_nm, self.z_grid)
        stack = convolve_bead(stack, self.z_step_nm, px, self.bead_diameter_nm)
        spectrum = np.fft.fft2(stack)
        self._spline = CubicSpline(self.z_grid, spectrum, axis=0)
        self._dspline = self._spline.derivative()
        f = np.fft.fftfreq(BIG_ROI) / px                                  # cycles per nm
        self._fr = f[:, None]
        self._fc = f[None, :]
        c = BIG_ROI // 2
        h = roi // 2
        self._crop = (slice(c - h, c - h + roi), slice(c - h, c - h + roi))

    @property
    def roi_size(self) -> int:
        return self.setup.roi_size

    def centred_stack(self, z_grid) -> np.ndarray:
        """Unit-photon spots at zero offset, (Z, R, R) -- for coarse z scans."""
        z = np.clip(np.asarray(z_grid, dtype=float), self.z_grid[0], self.z_grid[-1])
        img = np.fft.ifft2(self._spline(z)).real
        return img[(slice(None),) + self._crop]

    def mu(self, theta: np.ndarray, jacobian: bool = False):
        """mu (K, R, R) at theta (K, 5); with ``jacobian`` also d mu / d theta (K, 5, R, R)."""
        theta = np.asarray(theta, dtype=float)
        z = np.clip(theta[:, COL_Z], self.z_grid[0], self.z_grid[-1])
        phase = np.exp(-2j * np.pi * (self._fr[None] * theta[:, COL_ROW, None, None]
                                      + self._fc[None] * theta[:, COL_COL, None, None]))
        spec = self._spline(z) * phase                                     # K,B,B
        crop = (slice(None),) + self._crop
        unit = np.fft.ifft2(spec).real[crop]
        n = theta[:, COL_N, None, None]
        mu = n * unit + theta[:, COL_BG, None, None]
        if not jacobian:
            return mu
        jac = np.empty((len(theta), N_PARAMS) + unit.shape[1:])
        jac[:, COL_ROW] = n * np.fft.ifft2(spec * (-2j * np.pi * self._fr[None])).real[crop]
        jac[:, COL_COL] = n * np.fft.ifft2(spec * (-2j * np.pi * self._fc[None])).real[crop]
        jac[:, COL_Z] = n * np.fft.ifft2(self._dspline(z) * phase).real[crop]
        jac[:, COL_N] = unit
        jac[:, COL_BG] = 1.0
        return mu, jac


@dataclass
class StackFit:
    theta: np.ndarray          # (K, 5)
    loglik: np.ndarray         # (K,)
    mu: np.ndarray             # (K, R, R)
    converged: np.ndarray      # (K,) bool


def _loglik(data, mu):
    return vf.poisson_loglik(data, mu)


def initial_theta(model: StackModel, rois, z_start, coarse_step_nm: float = 50.0) -> np.ndarray:
    """Start at the given z, with photons/background from a centred-stack scan at that z."""
    rois = np.asarray(rois, dtype=float)
    lo, hi = model.setup.z_range_nm
    grid = np.arange(np.ceil(lo / coarse_step_nm) * coarse_step_nm, hi + 1e-9, coarse_step_nm)
    _, photons, bg = vf.coarse_z_scan(rois, model.centred_stack(grid), grid)
    z0 = np.clip(np.asarray(z_start, dtype=float), 0.98 * lo, 0.98 * hi)
    nearest = np.abs(grid[None, :] - z0[:, None]).argmin(axis=1)
    k = np.arange(len(rois))
    theta = np.zeros((len(rois), N_PARAMS))
    theta[:, COL_Z] = z0
    theta[:, COL_N] = photons[k, nearest]
    theta[:, COL_BG] = bg[k, nearest]
    return theta


def fit_spots(model: StackModel, rois, theta0, n_iter: int = 40, tol: float = 1e-7,
              lam0: float = 1e-3) -> StackFit:
    """Poisson LM fit of every spot against ``model`` (vectorised; per-spot damping)."""
    data = np.asarray(rois, dtype=float)
    theta = np.asarray(theta0, dtype=float).copy()
    k = len(theta)
    px = model.setup.optics.pixel_size_nm
    lo, hi = model.setup.z_range_nm
    lam = np.full(k, lam0)
    mu, jac = model.mu(theta, jacobian=True)
    ll = _loglik(data, mu)
    active = np.ones(k, dtype=bool)
    converged = np.zeros(k, dtype=bool)
    for _ in range(n_iter):
        idx = np.nonzero(active)[0]
        if len(idx) == 0:
            break
        m = np.maximum(mu[idx], 1e-9)
        j = jac[idx]
        g = np.einsum('kpij,kij->kp', j, data[idx] / m - 1.0)
        h = np.einsum('kpij,kqij->kpq', j, j / m[:, None])
        diag = np.einsum('kpp->kp', h)
        lhs = h + lam[idx, None, None] * (diag[:, :, None] * np.eye(N_PARAMS))
        try:
            step = np.linalg.solve(lhs, g[..., None])[..., 0]
        except np.linalg.LinAlgError:
            step = np.einsum('kpq,kq->kp', np.linalg.pinv(lhs), g)
        trial = theta[idx] + step
        trial[:, COL_ROW] = np.clip(trial[:, COL_ROW], -2 * px, 2 * px)
        trial[:, COL_COL] = np.clip(trial[:, COL_COL], -2 * px, 2 * px)
        trial[:, COL_Z] = np.clip(trial[:, COL_Z], lo, hi)
        trial[:, COL_N] = np.maximum(trial[:, COL_N], 1.0)
        trial[:, COL_BG] = np.maximum(trial[:, COL_BG], 1e-3)
        mu_t, jac_t = model.mu(trial, jacobian=True)
        ll_t = _loglik(data[idx], mu_t)
        better = ll_t > ll[idx]
        gain = np.where(better, ll_t - ll[idx], 0.0)
        acc = idx[better]
        theta[acc], mu[acc], jac[acc], ll[acc] = trial[better], mu_t[better], jac_t[better], ll_t[better]
        lam[acc] = np.maximum(lam[acc] / 10.0, 1e-9)
        rej = idx[~better]
        lam[rej] = lam[rej] * 10.0
        # Converged: an accepted step that gained (relatively) nothing, or no step left
        # that improves at all.
        done = (better & (gain <= tol * np.abs(ll_t))) | (lam[idx] > 1e8)
        active[idx[done]] = False
    return StackFit(theta, ll, mu, ~active)
