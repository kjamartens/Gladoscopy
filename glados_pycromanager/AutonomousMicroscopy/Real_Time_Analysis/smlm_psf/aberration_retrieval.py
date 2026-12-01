"""FOV-averaged Zernike aberrations from a z-sweep SMLM movie (in-situ, vectorfit-based).

The method is vectorfit's in-situ aberration retrieval (Droste et al., *Optica* 12(8):1220,
2025) with the field dependence switched off -- one set of Zernike coefficients shared by
every spot in the field of view:

1. **Collect** isolated spots from every frame, then keep up to ``max_spots`` of them,
   spread evenly over the stage z steps and a 10x10 grid over the field of view.
2. **Start**: Zernikes = 0; the stage position where spots are sharpest is a first guess
   of focus, so every spot gets a starting z = s0 * (stage z - focus). Without astigmatism
   the data alone cannot say which way z points, so both s0 = +1 and -1 are run for two
   rounds and the more likely one is kept.
3. **Alternate** until the total log-likelihood stops improving:
   - *local*: vectorfit fits x, y, z, photons and background of every spot with the
     current Zernikes held fixed (``vf.fit_spots``);
   - *global*: a Poisson Levenberg-Marquardt step on the shared Zernikes over a random
     subset of good spots, with each spot's local parameters *profiled out* (Schur
     complement of the per-spot Fisher blocks -- see ``_Alternator._profiled_step``;
     plain alternation crawls because spherical aberration and z compensate each other).
     Derivatives are forward finite differences of ``vf.mu_at``, because the bindings'
     ``dmudtheta()`` cannot be converted to numpy (vectorfit-py 0.3.4).
4. **Calibrate** the stage: a robust line through fitted z against stage z gives the slope
   (``z_per_stage``) and the stage position of focus, plus the residual.

All PSF evaluation is vectorfit's; this module only orchestrates.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import numpy as np

from . import detection, vf
from .movie_io import Movie
from .psf_file import Optics, PsfModel
from .zernike import DEFAULT_FITTED_ORDERS, VF_ORDERS


@dataclass
class RetrievalSettings:
    roi_size: int = 13
    #: Detection threshold, photons/pixel above background (difference-of-uniform filter).
    threshold: float = 10.0
    max_spots: int = 1500
    max_spots_per_frame: int = 30
    #: Detect in every n-th frame only (speed; a sweep has many frames per step).
    frame_stride: int = 1
    global_subset: int = 800
    n_outer: int = 8
    global_steps: int = 1
    #: Relative change in total log-likelihood that counts as converged.
    tol: float = 1e-6
    fitted_orders: tuple = DEFAULT_FITTED_ORDERS
    fd_step_nm: float = 2.0
    lm_lambda0: float = 1.0
    #: Largest change of one coefficient in one global step (nm RMS).
    max_step_nm: float = 50.0
    z_range_nm: tuple = (-1000.0, 1000.0)
    local_iters: int = 30
    n_threads: int = 0
    seed: int = 0


@dataclass
class SpotSet:
    rois: np.ndarray            # (N, R, R) photons
    centres: np.ndarray         # (N, 2) row/col of the centre pixel
    frame_index: np.ndarray     # (N,)
    stage_z_nm: np.ndarray      # (N,)
    frame_shape: tuple

    def __len__(self):
        return len(self.rois)

    def subset(self, idx) -> 'SpotSet':
        return SpotSet(self.rois[idx], self.centres[idx], self.frame_index[idx],
                       self.stage_z_nm[idx], self.frame_shape)


@dataclass
class RetrievalResult:
    model: PsfModel
    spots: SpotSet
    fit: vf.FitResult
    good: np.ndarray
    history: list = field(default_factory=list)
    #: {stage_z_nm: (mean data ROI, mean model ROI)} for a few z steps, for the report.
    mean_spots: dict = field(default_factory=dict)


def _log_default(msg):
    print(msg, flush=True)


# -- 1. spot collection ---------------------------------------------------------------------

def collect_spots(movie: Movie, optics: Optics, offset: float, electrons_per_adu: float,
                  settings: RetrievalSettings, log=_log_default) -> SpotSet:
    """Detect spots in the movie and keep a stratified subset (two passes over the frames)."""
    z = np.asarray(movie.z_nm, dtype=float)
    if np.all(np.isnan(z)):
        raise ValueError('no stage z is known for any frame; give --z-csv or '
                         '--z-start-nm/--z-step-nm/--frames-per-step')
    if len(np.unique(z[~np.isnan(z)])) < 3:
        raise ValueError('the movie has fewer than 3 distinct stage z positions; '
                         'record a z sweep (e.g. +-1 um in 100 nm steps)')
    t0 = time.perf_counter()
    found = []
    for i in range(0, movie.n_frames, max(1, settings.frame_stride)):
        if np.isnan(z[i]):
            continue
        photons = detection.to_photons(movie.frame(i), offset, electrons_per_adu)
        centres, scores = detection.detect(
            photons, na=optics.na, wavelength_nm=optics.wavelength_nm,
            pixel_size_nm=optics.pixel_size_nm, threshold=settings.threshold,
            roi_size=settings.roi_size, max_spots=settings.max_spots_per_frame)
        for (r, c), s in zip(centres, scores):
            found.append((i, r, c, s))
    if not found:
        raise ValueError('no spots detected; lower --threshold or check --offset/--e-per-adu')
    found = np.asarray(found, dtype=float)
    log(f'detected {len(found)} spots in {movie.n_frames} frames '
        f'({time.perf_counter() - t0:.1f} s)')

    chosen = _stratified_pick(found, z, movie.frame_shape, settings.max_spots, settings.seed)
    found = found[chosen]
    order = np.argsort(found[:, 0], kind='stable')
    found = found[order]
    rois = np.empty((len(found), settings.roi_size, settings.roi_size))
    for frame_idx in np.unique(found[:, 0]).astype(int):
        rows = np.nonzero(found[:, 0] == frame_idx)[0]
        photons = detection.to_photons(movie.frame(frame_idx), offset, electrons_per_adu)
        rois[rows] = detection.cut_rois(photons, found[rows, 1:3].astype(int), settings.roi_size)
    frames = found[:, 0].astype(int)
    log(f'kept {len(found)} spots over {len(np.unique(z[frames]))} stage z positions')
    return SpotSet(rois, found[:, 1:3].astype(int), frames, z[frames], tuple(movie.frame_shape))


def _stratified_pick(found, z, frame_shape, max_spots, seed):
    """Round-robin over (stage z, 10x10 FOV cell) strata so no step or region dominates."""
    rng = np.random.default_rng(seed)
    zs = np.round(z[found[:, 0].astype(int)], 1)
    cell_r = np.minimum((found[:, 1] / frame_shape[0] * 10).astype(int), 9)
    cell_c = np.minimum((found[:, 2] / frame_shape[1] * 10).astype(int), 9)
    keys = np.stack([zs, cell_r, cell_c], axis=1)
    _, stratum = np.unique(keys, axis=0, return_inverse=True)
    stratum = stratum.ravel()
    buckets = [rng.permutation(np.nonzero(stratum == s)[0]).tolist() for s in range(stratum.max() + 1)]
    picked = []
    while len(picked) < max_spots and any(buckets):
        for b in buckets:
            if b and len(picked) < max_spots:
                picked.append(b.pop())
    return np.asarray(sorted(picked), dtype=int)


# -- 2/3. alternating local/global fit ----------------------------------------------------

def _sharpest_stage_z(spots: SpotSet) -> float:
    """Stage z where spots are most compact: max median of sum(s^2)/sum(s)^2 (1/area).

    Background from the ROI rim -- a defocused spot fills much of its ROI, so the ROI
    median is not background there.
    """
    signal = spots.rois - vf.default_start(spots.rois)[:, vf.COL_BG][:, None, None]
    signal = np.maximum(signal, 0.0)
    total = np.maximum(signal.sum(axis=(1, 2)), 1.0)
    sharp = (signal ** 2).sum(axis=(1, 2)) / total ** 2
    levels = np.unique(spots.stage_z_nm)
    med = np.array([np.median(sharp[spots.stage_z_nm == lv]) for lv in levels])
    return float(levels[int(np.argmax(med))])


def _initial_theta(setup, spots: SpotSet, coefs, sign, z_focus):
    lo, hi = setup.z_range_nm
    z0 = np.clip(sign * (spots.stage_z_nm - z_focus), 0.9 * lo, 0.9 * hi)
    grid = vf.default_z_grid(setup)
    stack = vf.psf_stack(setup, coefs, grid)
    _, photons, bg = vf.coarse_z_scan(spots.rois, stack, grid)
    nearest = np.abs(grid[None, :] - z0[:, None]).argmin(axis=1)
    k = np.arange(len(spots))
    theta0 = np.full((len(spots), vf.N_PARAMS), np.nan)
    theta0[:, vf.COL_Z] = z0
    theta0[:, vf.COL_N] = photons[k, nearest]
    theta0[:, vf.COL_BG] = bg[k, nearest]
    return theta0


def _good_mask(setup, fit: vf.FitResult) -> np.ndarray:
    lo, hi = setup.z_range_nm
    z = fit.theta[:, vf.COL_Z]
    return (fit.converged & ~fit.outlier & np.isfinite(fit.loglik)
            & (z > 0.98 * lo) & (z < 0.98 * hi))


class _Alternator:
    """State of the alternating fit for one starting sign."""

    def __init__(self, setup, spots, settings, theta0, coefs, log):
        self.setup, self.spots, self.settings, self.log = setup, spots, settings, log
        self.theta = theta0
        self.coefs = np.asarray(coefs, dtype=float).copy()
        self.fitted = [VF_ORDERS.index(tuple(o)) for o in settings.fitted_orders]
        self.lam = settings.lm_lambda0
        self.rng = np.random.default_rng(settings.seed)
        self.history = []
        self.fit = None
        self.total_ll = -np.inf

    def local(self):
        self.fit = vf.fit_spots(self.setup, self.spots.rois, self.spots.centres, self.coefs,
                                theta0=self.theta, n_iter=self.settings.local_iters)
        self.theta = self.fit.theta.copy()
        self.total_ll = float(np.sum(self.fit.loglik))
        return self.total_ll

    def global_step(self):
        good = np.nonzero(_good_mask(self.setup, self.fit))[0]
        if len(good) < 20:
            raise RuntimeError(f'only {len(good)} spots fitted well; cannot estimate aberrations')
        take = self.rng.choice(good, size=min(len(good), self.settings.global_subset), replace=False)
        data = self.spots.rois[take]
        centres = self.spots.centres[take]
        theta5 = self.fit.theta[take].copy()
        for _ in range(self.settings.global_steps):
            theta5, improved = self._profiled_step(data, centres, theta5)
            if not improved:
                break

    def _profiled_step(self, data, centres, theta5):
        """One LM step on the shared Zernikes with each spot's local parameters profiled out.

        Plain alternation (Zernikes with spots fixed, then spots with Zernikes fixed) crawls,
        because spherical aberration and each spot's z compensate each other: measured ~2 nm
        of progress per round on a synthetic sweep. Here the per-spot Fisher blocks give the
        Schur complement H_cc - H_cl H_ll^-1 H_lc, i.e. the curvature *after* every spot's
        x, y, z, photons and background have followed the Zernikes, and the trial point moves
        the local parameters along with them (linearly) before it is scored.
        """
        k = len(theta5)
        h = self.settings.fd_step_nm
        lstep = np.stack([np.ones(k), np.ones(k), np.ones(k),
                          np.maximum(theta5[:, vf.COL_N] * 1e-3, 1e-3),
                          np.maximum(theta5[:, vf.COL_BG] * 1e-3, 1e-4)], axis=1)   # K,L
        thetas, coef_list = [theta5], [self.coefs]
        for j in self.fitted:
            c = self.coefs.copy()
            c[j] += h
            thetas.append(theta5)
            coef_list.append(c)
        for l in range(vf.N_PARAMS):
            t = theta5.copy()
            t[:, l] += lstep[:, l]
            thetas.append(t)
            coef_list.append(self.coefs)
        mus = self._mu_many(thetas, centres, coef_list)
        mu0 = np.maximum(mus[0], 1e-9)
        n_c = len(self.fitted)
        dmu_c = np.stack([(m - mus[0]) / h for m in mus[1:1 + n_c]])                   # P,K,R,R
        dmu_l = np.stack([(mus[1 + n_c + l] - mus[0]) / lstep[:, l, None, None]
                          for l in range(vf.N_PARAMS)])                                # L,K,R,R
        resid = data / mu0 - 1.0
        w = 1.0 / mu0
        h_cc = np.einsum('pkij,qkij->kpq', dmu_c, dmu_c * w)
        h_cl = np.einsum('pkij,lkij->kpl', dmu_c, dmu_l * w)
        h_ll = np.einsum('lkij,mkij->klm', dmu_l, dmu_l * w)
        g_c = np.einsum('pkij,kij->kp', dmu_c, resid)
        g_l = np.einsum('lkij,kij->kl', dmu_l, resid)
        h_ll_inv = np.linalg.pinv(h_ll + 1e-9 * np.eye(vf.N_PARAMS))
        cl_llinv = np.einsum('kpl,klm->kpm', h_cl, h_ll_inv)
        h_prof = np.sum(h_cc - np.einsum('kpm,kqm->kpq', cl_llinv, h_cl), axis=0)
        g_prof = np.sum(g_c - np.einsum('kpm,km->kp', cl_llinv, g_l), axis=0)
        ll0 = float(np.sum(vf.poisson_loglik(data, mu0)))
        lo, hi = self.setup.z_range_nm
        for _try in range(6):
            lhs = h_prof + self.lam * np.diag(np.diag(h_prof))
            try:
                delta = np.linalg.solve(lhs, g_prof)
            except np.linalg.LinAlgError:
                delta = np.linalg.lstsq(lhs, g_prof, rcond=None)[0]
            delta = np.clip(delta, -self.settings.max_step_nm, self.settings.max_step_nm)
            trial = self.coefs.copy()
            trial[self.fitted] += delta
            # The local parameters' Newton response to the Zernike change.
            d_local = np.einsum('klm,km->kl', h_ll_inv,
                                g_l - np.einsum('kpl,p->kl', h_cl, delta))
            t5 = theta5 + d_local
            t5[:, vf.COL_Z] = np.clip(t5[:, vf.COL_Z], 0.98 * lo, 0.98 * hi)
            t5[:, vf.COL_N] = np.maximum(t5[:, vf.COL_N], 1.0)
            t5[:, vf.COL_BG] = np.maximum(t5[:, vf.COL_BG], 1e-3)
            ll_t = float(np.sum(vf.poisson_loglik(data, self._mu_many([t5], centres, [trial])[0])))
            if ll_t > ll0:
                self.coefs = trial
                self.lam = max(self.lam / 10.0, 1e-6)
                return t5, True
            self.lam = min(self.lam * 10.0, 1e12)
        return theta5, False

    def _mu_many(self, thetas, centres, coef_list):
        """mu for several (theta5, coefs) pairs over the same spots, in one vectorfit call."""
        k = len(thetas[0])
        theta = np.concatenate([vf.full_theta(t, c) for t, c in zip(thetas, coef_list)])
        mu = vf.mu_at(self.setup, theta, np.concatenate([centres] * len(coef_list)))
        return [mu[i * k:(i + 1) * k] for i in range(len(coef_list))]

    def run(self, n_iter, label):
        prev = self.total_ll
        for it in range(n_iter):
            t0 = time.perf_counter()
            self.global_step()
            ll = self.local()
            good = _good_mask(self.setup, self.fit)
            self.history.append({'label': label, 'iteration': len(self.history) + 1,
                                 'total_ll': ll, 'good_spots': int(good.sum()),
                                 'coefs_nm': self.coefs.tolist(), 'lambda': self.lam,
                                 'seconds': time.perf_counter() - t0})
            self.log(f'  [{label}] iter {len(self.history)}: logL {ll:.1f}, '
                     f'{int(good.sum())}/{len(good)} good spots, Zernikes (nm) '
                     + ' '.join(f'{c:+.1f}' for c in self.coefs)
                     + f'  ({time.perf_counter() - t0:.1f} s)')
            if np.isfinite(prev) and abs(ll - prev) <= self.settings.tol * abs(prev):
                break
            prev = ll


def estimate_aberrations(spots: SpotSet, optics: Optics, settings: RetrievalSettings,
                         log=_log_default) -> RetrievalResult:
    setup = vf.FitSetup(optics, settings.roi_size, spots.frame_shape,
                        tuple(settings.z_range_nm), n_iter=settings.local_iters,
                        n_threads=settings.n_threads)
    coefs0 = np.zeros(len(VF_ORDERS))
    z_focus0 = _sharpest_stage_z(spots)
    log(f'{len(spots)} spots; sharpest stage z = {z_focus0:.0f} nm (first guess of focus)')

    runs = []
    for sign in (+1, -1):
        alt = _Alternator(setup, spots, settings, _initial_theta(setup, spots, coefs0, sign, z_focus0),
                          coefs0, log)
        alt.local()
        alt.run(2, f'sign {sign:+d}')
        runs.append(alt)
    best = max(runs, key=lambda a: a.total_ll)
    sign_check = [runs[0].total_ll, runs[1].total_ll]
    log(f'kept starting sign {"+1" if best is runs[0] else "-1"} '
        f'(logL {runs[0].total_ll:.1f} vs {runs[1].total_ll:.1f})')
    remaining = max(0, settings.n_outer - 2)
    if remaining:
        best.run(remaining, 'refine')

    fit = best.fit
    good = _good_mask(setup, fit)
    slope, z_focus, resid = _stage_line(spots.stage_z_nm[good], fit.theta[good, vf.COL_Z])
    log(f'fitted z vs stage z: slope {slope:+.3f}, focus at stage {z_focus:.0f} nm, '
        f'residual {resid:.0f} nm RMS')

    photons = float(np.median(fit.theta[good, vf.COL_N]))
    bg = float(np.median(fit.theta[good, vf.COL_BG]))
    curves = _curves(setup, best.coefs, photons, bg)
    model = PsfModel(
        optics=optics, roi_size=settings.roi_size,
        orders=[list(o) for o in VF_ORDERS], coefs_nm=[float(c) for c in best.coefs],
        z_range_nm=[float(v) for v in settings.z_range_nm],
        z_per_stage=float(slope), z_focus_stage_nm=float(z_focus),
        stats={'n_spots': int(len(spots)), 'n_good': int(good.sum()),
               'mean_loglik': float(np.mean(fit.loglik[good])),
               'z_vs_stage_residual_nm': float(resid),
               'median_photons': photons, 'median_bg': bg,
               'sign_check_loglik': sign_check,
               'fitted_orders': [list(o) for o in settings.fitted_orders],
               'iterations': len(best.history)},
        curves=curves)
    return RetrievalResult(model, spots, fit, good, best.history,
                           _mean_spots(spots, fit, good))


def _stage_line(stage_nm, z_nm, n_rounds: int = 3):
    """Robust (3-sigma clipped) line z = slope * stage + b -> (slope, stage at z=0, rms)."""
    keep = np.isfinite(stage_nm) & np.isfinite(z_nm)
    slope, b = 1.0, 0.0
    for _ in range(n_rounds):
        if keep.sum() < 3:
            break
        slope, b = np.polyfit(stage_nm[keep], z_nm[keep], 1)
        resid = z_nm - (slope * stage_nm + b)
        sigma = 1.4826 * np.median(np.abs(resid[keep] - np.median(resid[keep])))
        keep = keep & (np.abs(resid) <= 3 * max(sigma, 1e-9))
    resid = z_nm[keep] - (slope * stage_nm[keep] + b)
    return float(slope), float(-b / slope if slope else np.nan), float(np.sqrt(np.mean(resid ** 2)))


def _curves(setup, coefs, photons, bg, step_nm: float = 50.0):
    """CRLB_z(z) and the expected sign-discrimination dLL(z) at typical photons/background."""
    lo, hi = setup.z_range_nm
    z = np.arange(np.ceil(lo / step_nm) * step_nm, hi + 1e-9, step_nm)
    base = np.zeros((len(z), vf.N_PARAMS))
    base[:, vf.COL_Z] = z
    base[:, vf.COL_N] = photons
    base[:, vf.COL_BG] = bg
    steps = np.array([1.0, 1.0, 1.0, max(photons * 1e-3, 1e-3), max(bg * 1e-3, 1e-4)])
    thetas = [base] + [base + np.eye(vf.N_PARAMS)[p] * steps[p] for p in range(vf.N_PARAMS)]
    centres = np.full((len(z), 2), setup.roi_size)
    mu_all = vf.mu_at(setup, np.concatenate([vf.full_theta(t, coefs) for t in thetas]),
                      np.concatenate([centres] * len(thetas)))
    k = len(z)
    mu0 = np.maximum(mu_all[:k], 1e-9)
    dmu = np.stack([(mu_all[(p + 1) * k:(p + 2) * k] - mu_all[:k]) / steps[p]
                    for p in range(vf.N_PARAMS)], axis=1)                       # Z,P,R,R
    fisher = np.einsum('zpij,zqij->zpq', dmu, dmu / mu0[:, None])
    crlb_z = np.full(k, np.nan)
    for i in range(k):
        try:
            crlb_z[i] = float(np.sqrt(np.linalg.inv(fisher[i])[vf.COL_Z, vf.COL_Z]))
        except np.linalg.LinAlgError:
            pass
    # Expected dLL between the true z and the mirror plane -z (photons/bg refitted).
    mirror = vf.psf_stack(setup, coefs, -z)
    _ll, ph, b = vf.coarse_z_scan(mu0, mirror, -z)
    diag = np.arange(k)
    mu_m = ph[diag, diag][:, None, None] * mirror + b[diag, diag][:, None, None]
    dll = np.sum(mu0 * np.log(mu0 / np.maximum(mu_m, 1e-12)) - mu0 + mu_m, axis=(1, 2))
    return {'z_nm': z.tolist(), 'crlb_z_nm': crlb_z.tolist(), 'sign_dll': dll.tolist(),
            'photons': photons, 'bg': bg}


def _mean_spots(spots: SpotSet, fit: vf.FitResult, good, n_levels: int = 5):
    levels = np.unique(spots.stage_z_nm[good])
    if len(levels) == 0:
        return {}
    pick = levels[np.linspace(0, len(levels) - 1, min(n_levels, len(levels))).round().astype(int)]
    out = {}
    for lv in pick:
        sel = good & (spots.stage_z_nm == lv)
        out[float(lv)] = (spots.rois[sel].mean(axis=0), fit.mu[sel].mean(axis=0))
    return out
