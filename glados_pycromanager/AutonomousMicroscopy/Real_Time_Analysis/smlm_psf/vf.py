"""Thin adapter over ``vectorfit_py`` -- the only module in this package that imports it.

Conventions (pinned by ``tests/test_smlm_vf_adapter.py``):

- A spot is an ROI of photons ``(N, R, R)`` plus the integer ``(row, col)`` of its centre
  pixel in the frame. vectorfit wants that centre 1-based and as ``(2, N)``; done here.
- theta columns, as vectorfit returns them: ``[row_nm, col_nm, z_nm, photons, bg]`` and,
  for ``xyz_constaberrations``, the six Zernike coefficients of
  :data:`~.zernike.VF_ORDERS` after them. vectorfit calls the first two "x" and "y", but its
  "x" is the **row** offset (nm) from the centre pixel's centre -- see :data:`COL_ROW`.
- ``z_nm`` is vectorfit's own z (``ZType = stage``). Vermeer reports ``-z``; Glados keeps
  vectorfit's sign and calibrates it against the stage instead (``psf_file``).

Two things the bindings (0.3.4) do not offer, and how they are worked around:

1. **No way to set theta.** ``Fitter.theta()`` is a read-only numpy view of the C++ array.
   :func:`_writable_theta` makes a writable ctypes view of the *same memory*, and every write
   is read back through the official view to prove it landed. That is what lets
   :func:`fit_spots` start from chosen z values and per-spot aberrations, and :func:`mu_at`
   evaluate the model at a given theta (``NiterMax = 0`` + ``update()``). If a future
   binding adds ``Fitter.set_theta``, swap :func:`_set_theta` over to it.
2. **``dmudtheta()`` cannot be converted** (``npView<double,5>`` is not registered), so the
   aberration retrieval takes its derivatives as finite differences of :func:`mu_at`.

``Fitter.update()`` holds the GIL for its whole run (measured: other Python threads ran at
0.6 % of their normal rate during a 2 s fit), so never call it on a thread that must stay
responsive -- the RT node runs it in :mod:`.fit_worker`'s subprocess.

vectorfit's C++ core prints progress to stdout; :func:`native_stdout_silenced` hides it
(set ``GLADOS_VECTORFIT_VERBOSE=1`` to see it).
"""

from __future__ import annotations

import ctypes
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field

import numpy as np

from .psf_file import Optics
from .zernike import VF_ORDERS

#: theta column indices.
COL_ROW, COL_COL, COL_Z, COL_N, COL_BG = range(5)
N_PARAMS = 5
N_ABERR = len(VF_ORDERS)

#: ROI size -> pupil sampling. vectorfit's chirp-z needs ROI + Npupil - 1 to be a power of
#: two or three times one (cpp/VectorFitter/compute_gpu/czt_plan.inl; Vermeer's table).
#: (27 uses 70, not the 38 of Vermeer's table: with 38 a spot 800 nm out of focus was 11 % off
#: a converged 102-sample reference; with 70, ~1 %, like 13 px with 52.)
ROI_NPUPIL = {5: 44, 7: 42, 9: 40, 13: 52, 15: 50, 17: 48, 21: 44, 27: 70}

#: Delta log-likelihood credited to a spot whose two starts both converged on the same
#: side of focus (no fit exists on the other side to compare against).
ONE_SIDED_DLL = 1.0

INSTALL_HINT = ('vectorfit_py is not installed. Install it into the Glados venv with '
                '`uv pip install --python .venv/Scripts/python.exe vectorfit-py` '
                '(or vectorfit-py-cu12 for the CUDA build).')


def import_vectorfit():
    """Import ``vectorfit_py`` or raise ImportError with an install hint."""
    try:
        import vectorfit_py
    except ImportError as exc:
        raise ImportError(INSTALL_HINT) from exc
    return vectorfit_py


@contextmanager
def native_stdout_silenced():
    """Redirect file descriptor 1 (where vectorfit's C++ ``std::cout`` goes) to devnull.

    Process-wide while active -- do not print from other threads meanwhile.
    """
    if os.environ.get('GLADOS_VECTORFIT_VERBOSE') == '1':
        yield
        return
    try:
        if sys.stdout is not None:
            sys.stdout.flush()
        saved = os.dup(1)
    except (OSError, ValueError, AttributeError):
        yield
        return
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, 1)
        yield
    finally:
        os.dup2(saved, 1)
        os.close(saved)
        os.close(devnull)


@dataclass
class FitSetup:
    """Everything vectorfit needs besides the spots."""
    optics: Optics
    roi_size: int
    frame_shape: tuple = (512, 512)
    z_range_nm: tuple = (-1000.0, 1000.0)
    n_iter: int = 30
    tol: float = 1e-6
    #: Worker threads in vectorfit's CPU estimator; 0 = all cores.
    n_threads: int = 0
    #: Pupil samples; None = :data:`ROI_NPUPIL`. ROI + n_pupil - 1 must be 2^n or 3 * 2^n.
    n_pupil: int | None = None

    def __post_init__(self):
        if self.roi_size not in ROI_NPUPIL:
            raise ValueError(f'ROI size {self.roi_size} is not supported by vectorfit; '
                             f'use one of {sorted(ROI_NPUPIL)}')
        if self.n_pupil is not None:
            m = self.roi_size + self.n_pupil - 1
            while m % 2 == 0:
                m //= 2
            if m not in (1, 3):
                raise ValueError(f'ROI {self.roi_size} + n_pupil {self.n_pupil} - 1 must be '
                                 'a power of two or three times one')

    @property
    def pupil_samples(self) -> int:
        return self.n_pupil or ROI_NPUPIL[self.roi_size]


def make_params(setup: FitSetup, n_iter: int | None = None):
    """A ``vectorfit_py.FitParams`` for ``xyz_constaberrations`` (mirrors Vermeer's)."""
    vf = import_vectorfit()
    o = setup.optics
    p = vf.FitParams(vf.FitParams.get_fitmodel_from_string('xyz_constaberrations'))
    p.imgSizeX = int(setup.frame_shape[1])
    p.imgSizeY = int(setup.frame_shape[0])
    p.NA = float(o.na)
    p.RefMed = float(o.n_med)
    p.RefCov = float(o.n_cov)
    p.RefImm = float(o.n_imm)
    p.RefImmNom = float(o.nominal_immersion())
    p.Fwd = float(o.working_distance_nm)
    p.Depth = 0.0
    p.Lambda = float(o.wavelength_nm)
    p.PixelSizeX = float(o.pixel_size_nm)
    p.PixelSizeY = float(o.pixel_size_nm)
    p.SamplingDistanceX = float(o.pixel_size_nm)
    p.SamplingDistanceY = float(o.pixel_size_nm)
    p.Mx = int(setup.roi_size)
    p.My = int(setup.roi_size)
    p.NPupil = setup.pupil_samples
    p.ZRange = [-800.0, 800.0]          # bead z-stacks only
    p.Mz = 1
    p.K = 1
    p.ZSpread = [float(setup.z_range_nm[0]), float(setup.z_range_nm[1])]
    p.ZType = vf.ZTypeEnum.stage
    p.Excitation = vf.ExcitationEnum.constant
    p.DipoleType = vf.DipoleTypeEnum.free
    p.DoeType = vf.DoeTypeEnum.none
    p.Alpha = 0.0
    p.Beta = 0.0
    p.initialization = vf.InitializationMethod.phasor
    p.Tollim = float(setup.tol)
    p.NumThreads = int(setup.n_threads or os.cpu_count() or 1)
    p.Varfit = 0.0
    p.NiterMax = int(setup.n_iter if n_iter is None else n_iter)
    p.XRange = float(o.pixel_size_nm) * setup.roi_size / 2
    p.YRange = float(o.pixel_size_nm) * setup.roi_size / 2
    p.ReadNoiseStd = 0.0
    p.ReadNoiseVariance = 0.0
    p.PupilSize = float(o.na) / float(o.wavelength_nm)
    p.FlagOTF = False
    return p


def _writable_theta(fitter) -> np.ndarray:
    """A writable numpy view of the fitter's theta (same memory as ``fitter.theta()``)."""
    view = np.asarray(fitter.theta())
    if view.ndim != 2 or view.shape[1] != N_PARAMS + N_ABERR or view.dtype != np.float64:
        raise RuntimeError(f'unexpected vectorfit theta layout {view.shape} {view.dtype}; '
                           'this adapter was written against vectorfit-py 0.3.4')
    if not view.flags.c_contiguous:
        raise RuntimeError('vectorfit theta is not C-contiguous; cannot write it in place')
    ptr = view.__array_interface__['data'][0]
    buf = (ctypes.c_double * view.size).from_address(ptr)
    return np.ctypeslib.as_array(buf).reshape(view.shape)


def _set_theta(fitter, values: np.ndarray, mask: np.ndarray | None = None) -> None:
    """Write theta (all of it, or where ``mask``) and verify it through the official view."""
    target = _writable_theta(fitter)
    if mask is None:
        target[...] = values
    else:
        target[mask] = values[mask]
    readback = np.asarray(fitter.theta())
    expected = values if mask is None else np.where(mask, values, readback)
    if not np.array_equal(readback, expected, equal_nan=True):
        raise RuntimeError('writing vectorfit theta in place did not take effect; this '
                           'vectorfit_py build needs a Fitter.set_theta binding')


def _spots_args(rois: np.ndarray, centres: np.ndarray):
    vf = import_vectorfit()
    spots = np.ascontiguousarray(np.maximum(np.asarray(rois, dtype=np.float64), 1e-3)[..., None])
    roixy = np.ascontiguousarray(np.asarray(centres, dtype=np.float64).T + 1.0)
    return vf.doubleArray4D(spots), vf.doubleArray2D(roixy)


def poisson_loglik(data: np.ndarray, mu: np.ndarray) -> np.ndarray:
    """Per-spot Poisson log-likelihood without the data-only constant."""
    mu = np.maximum(mu, 1e-12)
    axes = tuple(range(1, data.ndim))
    return np.sum(data * np.log(mu) - mu, axis=axes)


@dataclass
class FitResult:
    theta: np.ndarray            # (N, 5): row_nm, col_nm, z_nm, photons, bg
    crlb: np.ndarray             # (N, 5)
    converged: np.ndarray        # (N,) bool
    outlier: np.ndarray          # (N,) bool, vectorfit's get_outliers()
    loglik: np.ndarray           # (N,)
    mu: np.ndarray = field(repr=False)  # (N, R, R)
    n_iter: np.ndarray = field(default=None, repr=False)

    def __len__(self):
        return len(self.theta)

    def subset(self, idx) -> 'FitResult':
        return FitResult(self.theta[idx], self.crlb[idx], self.converged[idx], self.outlier[idx],
                         self.loglik[idx], self.mu[idx],
                         None if self.n_iter is None else self.n_iter[idx])


def _empty_result(roi: int) -> FitResult:
    return FitResult(np.empty((0, N_PARAMS)), np.empty((0, N_PARAMS)), np.empty(0, bool),
                     np.empty(0, bool), np.empty(0), np.empty((0, roi, roi)), np.empty(0, int))


def default_start(rois) -> np.ndarray:
    """A start theta ``(N, 5)`` without vectorfit's ``init()``.

    Centred (the ROI is cut around the brightest pixel), z = 0, background = median of the
    ROI rim, photons = sum above that background. vectorfit's phasor ``init()`` costs
    ~2 ms per spot (it evaluates the PSF per spot to refine photons/background), more than a
    zero-iteration model evaluation, and every caller here overrides z anyway.
    """
    rois = np.asarray(rois, dtype=np.float64)
    rim = np.concatenate([rois[:, 0, :], rois[:, -1, :], rois[:, 1:-1, 0], rois[:, 1:-1, -1]], axis=1)
    bg = np.maximum(np.median(rim, axis=1), 1e-3)
    photons = np.maximum(rois.sum(axis=(1, 2)) - bg * rois[0].size, 10.0)
    theta = np.zeros((len(rois), N_PARAMS))
    theta[:, COL_N] = photons
    theta[:, COL_BG] = bg
    return theta


def fit_spots(setup: FitSetup, rois, centres, coefs_nm, theta0=None,
              n_iter: int | None = None) -> FitResult:
    """Fit x, y, z, photons, background per spot with fixed aberrations.

    ``coefs_nm``: six RMS coefficients in :data:`VF_ORDERS` order, or ``(N, 6)`` per spot.
    ``theta0``: optional ``(N, 5)`` start; NaN entries fall back to :func:`default_start`.
    vectorfit's own ``init()`` is not called (see :func:`default_start`).
    """
    rois = np.asarray(rois, dtype=np.float64)
    n = len(rois)
    if n == 0:
        return _empty_result(setup.roi_size)
    vf = import_vectorfit()
    spots, roixy = _spots_args(rois, centres)
    coefs = np.broadcast_to(np.asarray(coefs_nm, dtype=np.float64), (n, N_ABERR))
    start5 = default_start(rois)
    if theta0 is not None:
        theta0 = np.asarray(theta0, dtype=np.float64)
        given = np.isfinite(theta0)
        start5[given] = theta0[given]
    with native_stdout_silenced():
        fitter = vf.Fitter(spots, roixy, make_params(setup, n_iter), 'cpu')
        _set_theta(fitter, np.concatenate([start5, coefs], axis=1))
        fitter.update()
        theta = np.array(fitter.theta())[:, :N_PARAMS]
        crlb = np.array(fitter.fisher_crlb()).T
        converged = np.array(fitter.convergence()).astype(bool)
        mu = np.array(fitter.mu())[..., 0]
        iters = np.array(fitter.num_iters())
        outlier = np.zeros(n, dtype=bool)
        outlier[np.asarray(fitter.get_outliers(), dtype=int)] = True
    return FitResult(theta, crlb, converged, outlier, poisson_loglik(rois, mu), mu, iters)


_MU_SELF_CHECKED = False


def mu_at(setup: FitSetup, theta_full, centres) -> np.ndarray:
    """Expected photons per pixel ``(N, R, R)`` at ``theta_full`` = ``(N, 5 + 6)``.

    Uses the in-place theta write and a zero-iteration ``update()``; the first call in a
    process checks that this really evaluates the model at the written theta.
    """
    global _MU_SELF_CHECKED
    theta_full = np.asarray(theta_full, dtype=np.float64)
    n = len(theta_full)
    if n == 0:
        return np.empty((0, setup.roi_size, setup.roi_size))
    if not _MU_SELF_CHECKED:
        _self_check_mu(setup)
        _MU_SELF_CHECKED = True
    return _mu_at_unchecked(setup, theta_full, centres)


def _mu_at_unchecked(setup, theta_full, centres):
    vf = import_vectorfit()
    n = len(theta_full)
    spots, roixy = _spots_args(np.ones((n, setup.roi_size, setup.roi_size)), centres)
    with native_stdout_silenced():
        fitter = vf.Fitter(spots, roixy, make_params(setup, n_iter=0), 'cpu')
        _set_theta(fitter, theta_full)
        fitter.update()
        return np.array(fitter.mu())[..., 0]


def _self_check_mu(setup: FitSetup) -> None:
    """Two spots that differ only in z must give different mu, and photons must scale it."""
    theta = np.zeros((3, N_PARAMS + N_ABERR))
    theta[:, COL_N] = 1000.0
    theta[1, COL_Z] = 500.0
    theta[2, COL_N] = 2000.0
    centres = np.full((3, 2), setup.roi_size)
    mu = _mu_at_unchecked(setup, theta, centres)
    if np.allclose(mu[0], mu[1]) or not np.allclose(mu[2], 2 * mu[0], rtol=1e-6):
        raise RuntimeError('vectorfit_py did not evaluate mu at the written theta; this build '
                           'needs a Fitter.set_theta binding (see smlm_psf/vf.py)')


def full_theta(theta5: np.ndarray, coefs_nm) -> np.ndarray:
    """``(N, 5)`` + six coefficients (shared or ``(N, 6)``) -> ``(N, 11)``."""
    theta5 = np.asarray(theta5, dtype=np.float64)
    coefs = np.broadcast_to(np.asarray(coefs_nm, dtype=np.float64), (len(theta5), N_ABERR))
    return np.concatenate([theta5, coefs], axis=1)


_STACK_CACHE: dict = {}


def default_z_grid(setup: FitSetup, step_nm: float = 100.0) -> np.ndarray:
    lo, hi = setup.z_range_nm
    return np.arange(np.ceil(lo / step_nm) * step_nm, hi + 1e-9, step_nm)


def psf_stack(setup: FitSetup, coefs_nm, z_grid) -> np.ndarray:
    """Unit-photon, zero-background PSF centred in the ROI, ``(Z, R, R)``; cached."""
    z_grid = np.asarray(z_grid, dtype=np.float64)
    o = setup.optics
    key = (tuple(np.round(np.asarray(coefs_nm, float), 6)), tuple(z_grid), setup.roi_size,
           setup.pupil_samples,
           o.na, o.wavelength_nm, o.n_med, o.n_cov, o.n_imm, o.nominal_immersion(),
           o.pixel_size_nm)
    stack = _STACK_CACHE.get(key)
    if stack is None:
        theta = np.zeros((len(z_grid), N_PARAMS))
        theta[:, COL_Z] = z_grid
        theta[:, COL_N] = 1.0
        stack = mu_at(setup, full_theta(theta, coefs_nm), np.full((len(z_grid), 2), setup.roi_size))
        if len(_STACK_CACHE) > 16:
            _STACK_CACHE.clear()
        _STACK_CACHE[key] = stack
    return stack


def coarse_z_scan(rois, stack, z_grid):
    """Log-likelihood of every spot against every plane of ``stack`` (centred, no subpixel shift).

    Photons and background per (spot, plane) come from a linear least-squares fit. Returns
    ``(loglik (K, Z), photons (K, Z), bg (K, Z))``.
    """
    d = np.asarray(rois, dtype=np.float64).reshape(len(rois), 1, -1)        # K,1,P
    p = np.asarray(stack, dtype=np.float64).reshape(1, len(stack), -1)      # 1,Z,P
    n_pix = p.shape[-1]
    sp, spp = p.sum(-1), (p * p).sum(-1)
    sd, sdp = d.sum(-1), (d * p).sum(-1)
    det = n_pix * spp - sp * sp
    photons = (n_pix * sdp - sp * sd) / det
    bg = (sd - photons * sp) / n_pix
    photons = np.maximum(photons, 1.0)
    bg = np.maximum(bg, 1e-3)
    mu = photons[..., None] * p + bg[..., None]
    ll = np.sum(d * np.log(mu) - mu, axis=-1)
    return ll, photons, bg


def two_side_starts(rois, stack, z_grid):
    """Best start (z, photons, bg) on each side of focus from :func:`coarse_z_scan`."""
    ll, photons, bg = coarse_z_scan(rois, stack, z_grid)
    z_grid = np.asarray(z_grid)
    starts = []
    for pos in (True, False):
        cols = np.nonzero(z_grid >= 0 if pos else z_grid < 0)[0]
        if len(cols) == 0:
            cols = np.arange(len(z_grid))
        pick = cols[np.argmax(ll[:, cols], axis=1)]
        k = np.arange(len(rois))
        starts.append((z_grid[pick], photons[k, pick], bg[k, pick]))
    return starts


@dataclass
class TwoBranchResult:
    """Each spot fitted from a start above and below focus (no astigmatism -> two minima)."""
    z_pos: np.ndarray            # best fit on the z >= 0 side (NaN if none landed there)
    z_neg: np.ndarray            # best fit on the z < 0 side
    crlb_z_pos: np.ndarray
    crlb_z_neg: np.ndarray
    delta_ll: np.ndarray         # LL(z>=0 side) - LL(z<0 side), +-ONE_SIDED_DLL if one-sided
    best: FitResult              # the higher-likelihood branch per spot


def fit_two_branch(setup: FitSetup, rois, centres, coefs_nm, z_grid=None,
                   n_iter: int | None = None) -> TwoBranchResult:
    """Fit every spot from the best start above and below focus (one vectorfit call, 2N spots).

    Starts come from :func:`coarse_z_scan` against a cached PSF stack: from vectorfit's
    default z = 0 start, spots defocused by ~500 nm reliably end in a poor local minimum
    (its photon bounds are relative to the phasor start, which underestimates them).
    """
    rois = np.asarray(rois, dtype=np.float64)
    centres = np.asarray(centres)
    n = len(rois)
    if n == 0:
        e = np.empty(0)
        return TwoBranchResult(e, e, e, e, e, _empty_result(setup.roi_size))
    if z_grid is None:
        z_grid = default_z_grid(setup)
    stack = psf_stack(setup, coefs_nm, z_grid)
    (zp, np_, bp), (zn, nn, bn) = two_side_starts(rois, stack, z_grid)
    theta0 = np.full((2 * n, N_PARAMS), np.nan)
    theta0[:n, COL_Z], theta0[:n, COL_N], theta0[:n, COL_BG] = zp, np_, bp
    theta0[n:, COL_Z], theta0[n:, COL_N], theta0[n:, COL_BG] = zn, nn, bn
    res = fit_spots(setup, np.concatenate([rois, rois]), np.concatenate([centres, centres]),
                    coefs_nm, theta0=theta0, n_iter=n_iter)
    a, b = res.subset(slice(0, n)), res.subset(slice(n, 2 * n))
    za, zb = a.theta[:, COL_Z], b.theta[:, COL_Z]
    lla, llb = a.loglik, b.loglik

    def side(pos: bool):
        in_a = za >= 0 if pos else za < 0
        in_b = zb >= 0 if pos else zb < 0
        use_a = in_a & (~in_b | (lla >= llb))
        use_b = in_b & ~use_a
        z = np.where(use_a, za, np.where(use_b, zb, np.nan))
        crlb = np.where(use_a, a.crlb[:, COL_Z], np.where(use_b, b.crlb[:, COL_Z], np.nan))
        ll = np.where(use_a, lla, np.where(use_b, llb, np.nan))
        return z, crlb, ll

    z_pos, c_pos, ll_pos = side(True)
    z_neg, c_neg, ll_neg = side(False)
    delta = ll_pos - ll_neg
    delta = np.where(np.isnan(ll_neg) & ~np.isnan(ll_pos), ONE_SIDED_DLL, delta)
    delta = np.where(np.isnan(ll_pos) & ~np.isnan(ll_neg), -ONE_SIDED_DLL, delta)
    pick_a = lla >= llb
    best = FitResult(np.where(pick_a[:, None], a.theta, b.theta),
                     np.where(pick_a[:, None], a.crlb, b.crlb),
                     np.where(pick_a, a.converged, b.converged),
                     np.where(pick_a, a.outlier, b.outlier),
                     np.where(pick_a, lla, llb),
                     np.where(pick_a[:, None, None], a.mu, b.mu),
                     np.where(pick_a, a.n_iter, b.n_iter))
    return TwoBranchResult(z_pos, z_neg, c_pos, c_neg, delta, best)
