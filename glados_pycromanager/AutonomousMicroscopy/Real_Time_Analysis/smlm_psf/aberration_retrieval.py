"""FOV-averaged Zernike aberrations from a z-sweep SMLM movie (in-situ, vectorfit-based).

The method is vectorfit's in-situ aberration retrieval (Droste et al., *Optica* 12(8):1220,
2025) with the field dependence switched off -- one set of Zernike coefficients shared by
every spot in the field of view:

1. **Collect** isolated spots from every frame, then keep up to ``max_spots`` of them,
   spread evenly over the stage z steps and a 10x10 grid over the field of view.
2. **Start**: Zernikes = 0; the stage position where spots are sharpest is a first guess
   of focus, so every spot gets a starting z = s0 * (stage z - focus). Without astigmatism
   the data alone cannot say which way z points, so both s0 = +1 and -1 are run for two
   rounds and the more likely one is kept. When the bead diameter is to be fitted, a coarse
   scan over diameters (zero Zernikes) gives its first guess.
3. **Alternate** until the total log-likelihood stops improving:
   - *local*: x, y, z, photons and background of every spot, with the shared parameters
     held fixed (``stack_model.fit_spots``: a spline of a vectorfit PSF stack, convolved
     with the bead, analytic derivatives);
   - *global*: a Poisson Levenberg-Marquardt step on the shared Zernikes (and the bead
     diameter, if fitted) over a random subset of good spots, with each spot's local
     parameters *profiled out* (Schur complement of the per-spot Fisher blocks -- see
     ``_Alternator._profiled_step``; plain alternation crawls because spherical
     aberration, bead size and z compensate each other). Derivatives with respect to the
     shared parameters are finite differences of whole stacks.
4. **Calibrate** the stage: a robust line through fitted z against stage z gives the slope
   (``z_per_stage``) and the stage position of focus, plus the residual.

**Beads are not points.** A bead's image is the PSF convolved with the bead, which widens
and lengthens the focus; fitted with a point model, every spot near focus lands ~300 nm
away from it and no Zernikes fit (a 50 nm-step sweep of large beads). The bead diameter is
therefore a parameter of the calibration -- known, or fitted -- while the *stored* PSF is
the point-emitter PSF the focus lock needs for DNA-PAINT or dSTORM blinks.

All PSF evaluation is vectorfit's (via ``vf``); this module only orchestrates.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import numpy as np

from . import detection, stack_model as sm, vf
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
    local_iters: int = 40
    #: Diameter (nm) of the emitters: None (default) fits it, first guess from
    #: ``bead_scan_nm``; a number holds it fixed (0 = point emitters, e.g. DNA-PAINT).
    #: Fitting is the safe choice: it also absorbs blur that is constant over the sweep.
    bead_diameter_nm: float | None = None
    bead_scan_nm: tuple = (0.0, 100.0, 200.0, 300.0, 400.0, 500.0, 600.0)
    fd_bead_nm: float = 10.0
    max_bead_step_nm: float = 100.0
    #: z sampling of the spot model's spline (nm).
    model_z_step_nm: float = 10.0
    #: Spots whose deviance per pixel exceeds this times the median are left out of the
    #: shared-parameter step (neighbours inside the ROI, hot pixels); 0 disables.
    outlier_factor: float = 3.0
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
    fit: sm.StackFit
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


#: Largest shift of a spot's x, y or z (nm) credited to one global step's trial point.
LOCAL_RESPONSE_MAX_NM = 100.0
#: Largest bead diameter the retrieval will consider (nm).
MAX_BEAD_DIAMETER_NM = 2000.0


def _damped_inverse(h: np.ndarray, damping: float = 1e-6) -> np.ndarray:
    """Inverse of each (L, L) Fisher block, scale-normalised and lightly damped.

    The parameters' units differ by orders of magnitude (nm vs photons), so a plain
    ``pinv`` cutoff is meaningless; scaling to unit diagonal first makes the damping relative.
    """
    d = np.sqrt(np.maximum(np.einsum('kll->kl', h), 1e-30))
    hn = h / (d[:, :, None] * d[:, None, :]) + damping * np.eye(h.shape[-1])
    return np.linalg.pinv(hn, rcond=1e-8) / (d[:, :, None] * d[:, None, :])


def deviance_per_pixel(data: np.ndarray, mu: np.ndarray) -> np.ndarray:
    """Poisson deviance per pixel of each spot (~1 for a model that fits to shot noise)."""
    mu = np.maximum(mu, 1e-9)
    term = np.where(data > 0, data * np.log(np.maximum(data, 1e-9) / mu), 0.0) - data + mu
    return 2.0 * term.sum(axis=(1, 2)) / data[0].size


def _good_mask(setup, fit: sm.StackFit, data, outlier_factor: float) -> np.ndarray:
    """Converged, inside the z range, and not a misfit (e.g. a neighbour inside the ROI)."""
    lo, hi = setup.z_range_nm
    z = fit.theta[:, vf.COL_Z]
    ok = fit.converged & np.isfinite(fit.loglik) & (z > 0.98 * lo) & (z < 0.98 * hi)
    if ok.sum() >= 10 and outlier_factor > 0:
        dev = deviance_per_pixel(data, fit.mu)
        ok &= dev <= outlier_factor * np.median(dev[ok])
    return ok


class _Alternator:
    """State of the alternating fit for one starting sign."""

    def __init__(self, setup, spots, settings, theta0, coefs, bead_nm, log):
        self.setup, self.spots, self.settings, self.log = setup, spots, settings, log
        self.theta = theta0
        self.coefs = np.asarray(coefs, dtype=float).copy()
        self.bead = float(bead_nm)
        self.fit_bead = settings.bead_diameter_nm is None
        self.fitted = [VF_ORDERS.index(tuple(o)) for o in settings.fitted_orders]
        self.lam = settings.lm_lambda0
        self.rng = np.random.default_rng(settings.seed)
        self.history = []
        self.fit = None
        self.total_ll = -np.inf

    def model(self, coefs=None, bead=None) -> sm.StackModel:
        return sm.StackModel(self.setup, self.coefs if coefs is None else coefs,
                             self.bead if bead is None else bead, self.settings.model_z_step_nm)

    def good(self):
        return _good_mask(self.setup, self.fit, self.spots.rois, self.settings.outlier_factor)

    def local(self):
        self.fit = sm.fit_spots(self.model(), self.spots.rois, self.theta,
                                n_iter=self.settings.local_iters)
        self.theta = self.fit.theta.copy()
        self.total_ll = float(np.sum(self.fit.loglik))
        return self.total_ll

    def global_step(self):
        good = np.nonzero(self.good())[0]
        if len(good) < 20:
            raise RuntimeError(f'only {len(good)} spots fitted well; cannot estimate aberrations')
        take = self.rng.choice(good, size=min(len(good), self.settings.global_subset), replace=False)
        data = self.spots.rois[take]
        theta5 = self.fit.theta[take].copy()
        for _ in range(self.settings.global_steps):
            theta5, improved = self._profiled_step(data, theta5)
            if not improved:
                break

    def _global_vector(self):
        """The shared parameters as one vector: fitted Zernikes, then the bead (if fitted)."""
        v = list(self.coefs[self.fitted])
        if self.fit_bead:
            v.append(self.bead)
        return np.asarray(v, dtype=float)

    def _split(self, v):
        coefs = self.coefs.copy()
        coefs[self.fitted] = v[:len(self.fitted)]
        bead = float(np.clip(v[-1], 0.0, MAX_BEAD_DIAMETER_NM)) if self.fit_bead else self.bead
        return coefs, bead

    def _profiled_step(self, data, theta5):
        """One LM step on the shared parameters with each spot's own parameters profiled out.

        Plain alternation (shared parameters with spots fixed, then spots with them fixed)
        crawls, because spherical aberration, bead size and each spot's z compensate each
        other. Here the per-spot Fisher blocks give the Schur complement
        H_cc - H_cl H_ll^-1 H_lc, i.e. the curvature *after* every spot's x, y, z, photons
        and background have followed the shared parameters, and the trial point moves the
        local parameters along with them (linearly) before it is scored. The spots come
        straight from a converged local fit, so their own gradient is taken as zero.
        """
        s = self.settings
        v0 = self._global_vector()
        steps = np.array([s.fd_step_nm] * len(self.fitted) + ([s.fd_bead_nm] if self.fit_bead else []))
        limits = np.array([s.max_step_nm] * len(self.fitted) + ([s.max_bead_step_nm] if self.fit_bead else []))
        mu0, jac = self.model().mu(theta5, jacobian=True)
        mu0 = np.maximum(mu0, 1e-9)
        dmu_c = []
        for p, h in enumerate(steps):
            v = v0.copy()
            v[p] += h
            dmu_c.append((self.model(*self._split(v)).mu(theta5) - mu0) / h)
        dmu_c = np.stack(dmu_c)                                                    # P,K,R,R
        dmu_l = np.moveaxis(jac, 1, 0)                                             # L,K,R,R
        resid = data / mu0 - 1.0
        w = 1.0 / mu0
        h_cc = np.einsum('pkij,qkij->kpq', dmu_c, dmu_c * w)
        h_cl = np.einsum('pkij,lkij->kpl', dmu_c, dmu_l * w)
        h_ll = np.einsum('lkij,mkij->klm', dmu_l, dmu_l * w)
        g_c = np.einsum('pkij,kij->kp', dmu_c, resid)
        h_ll_inv = _damped_inverse(h_ll)
        cl_llinv = np.einsum('kpl,klm->kpm', h_cl, h_ll_inv)
        h_prof = np.sum(h_cc - np.einsum('kpm,kqm->kpq', cl_llinv, h_cl), axis=0)
        g_prof = np.sum(g_c, axis=0)
        ll0 = float(np.sum(vf.poisson_loglik(data, mu0)))
        lo, hi = self.setup.z_range_nm
        for _try in range(6):
            lhs = h_prof + self.lam * np.diag(np.diag(h_prof))
            try:
                delta = np.linalg.solve(lhs, g_prof)
            except np.linalg.LinAlgError:
                delta = np.linalg.lstsq(lhs, g_prof, rcond=None)[0]
            delta = np.clip(delta, -limits, limits)
            coefs_t, bead_t = self._split(v0 + delta)
            d_local = -np.einsum('klm,km->kl', h_ll_inv, np.einsum('kpl,p->kl', h_cl, delta))
            d_local[:, :vf.COL_N] = np.clip(d_local[:, :vf.COL_N], -LOCAL_RESPONSE_MAX_NM,
                                            LOCAL_RESPONSE_MAX_NM)
            t5 = theta5 + d_local
            t5[:, vf.COL_Z] = np.clip(t5[:, vf.COL_Z], 0.98 * lo, 0.98 * hi)
            t5[:, vf.COL_N] = np.maximum(t5[:, vf.COL_N], 1.0)
            t5[:, vf.COL_BG] = np.maximum(t5[:, vf.COL_BG], 1e-3)
            ll_t = float(np.sum(vf.poisson_loglik(data, self.model(coefs_t, bead_t).mu(t5))))
            if ll_t > ll0:
                self.coefs, self.bead = coefs_t, bead_t
                self.lam = max(self.lam / 10.0, 1e-6)
                return t5, True
            self.lam = min(self.lam * 10.0, 1e12)
        return theta5, False

    def run(self, n_iter, label):
        prev = self.total_ll
        for it in range(n_iter):
            t0 = time.perf_counter()
            self.global_step()
            ll = self.local()
            good = self.good()
            self.history.append({'label': label, 'iteration': len(self.history) + 1,
                                 'total_ll': ll, 'good_spots': int(good.sum()),
                                 'coefs_nm': self.coefs.tolist(), 'bead_diameter_nm': self.bead,
                                 'lambda': self.lam, 'seconds': time.perf_counter() - t0})
            self.log(f'  [{label}] iter {len(self.history)}: logL {ll:.1f}, '
                     f'{int(good.sum())}/{len(good)} good spots, Zernikes (nm) '
                     + ' '.join(f'{c:+.1f}' for c in self.coefs)
                     + (f', bead {self.bead:.0f} nm' if self.fit_bead or self.bead else '')
                     + f'  ({time.perf_counter() - t0:.1f} s)')
            if np.isfinite(prev) and abs(ll - prev) <= self.settings.tol * abs(prev):
                break
            prev = ll


def _start(setup, spots, settings, coefs, bead_nm, sign, z_focus):
    model = sm.StackModel(setup, coefs, bead_nm, settings.model_z_step_nm)
    return sm.initial_theta(model, spots.rois, sign * (spots.stage_z_nm - z_focus))


def _scan_bead_diameter(setup, spots, settings, z_focus, log) -> float:
    """Coarse first guess of the bead diameter: best total logL with zero Zernikes."""
    best = (-np.inf, 0.0)
    coefs = np.zeros(len(VF_ORDERS))
    for d in settings.bead_scan_nm:
        model = sm.StackModel(setup, coefs, d, settings.model_z_step_nm)
        ll = -np.inf
        for sign in (+1, -1):
            fit = sm.fit_spots(model, spots.rois, _start(setup, spots, settings, coefs, d, sign, z_focus),
                               n_iter=settings.local_iters)
            ll = max(ll, float(np.sum(fit.loglik)))
        log(f'  bead {d:.0f} nm: logL {ll:.1f}')
        if ll > best[0]:
            best = (ll, float(d))
    return best[1]


def estimate_aberrations(spots: SpotSet, optics: Optics, settings: RetrievalSettings,
                         log=_log_default) -> RetrievalResult:
    setup = vf.FitSetup(optics, settings.roi_size, spots.frame_shape,
                        tuple(settings.z_range_nm), n_iter=settings.local_iters,
                        n_threads=settings.n_threads)
    coefs0 = np.zeros(len(VF_ORDERS))
    z_focus0 = _sharpest_stage_z(spots)
    log(f'{len(spots)} spots; sharpest stage z = {z_focus0:.0f} nm (first guess of focus)')
    if settings.bead_diameter_nm is None:
        log('scanning the bead diameter (zero Zernikes):')
        bead0 = _scan_bead_diameter(setup, spots, settings, z_focus0, log)
        log(f'first guess of the bead diameter: {bead0:.0f} nm (fitted from here on)')
    else:
        bead0 = float(settings.bead_diameter_nm)

    runs = []
    for sign in (+1, -1):
        alt = _Alternator(setup, spots, settings,
                          _start(setup, spots, settings, coefs0, bead0, sign, z_focus0),
                          coefs0, bead0, log)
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
    good = best.good()
    slope, z_focus, resid = _stage_line(spots.stage_z_nm[good], fit.theta[good, vf.COL_Z])
    log(f'fitted z vs stage z: slope {slope:+.3f}, focus at stage {z_focus:.0f} nm, '
        f'residual {resid:.0f} nm RMS')
    dev = deviance_per_pixel(spots.rois, fit.mu)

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
               'median_deviance_per_px': float(np.median(dev[good])),
               'median_photons': photons, 'median_bg': bg,
               'bead_diameter_nm': float(best.bead),
               'bead_diameter_fitted': bool(best.fit_bead),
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


def _mean_spots(spots: SpotSet, fit: sm.StackFit, good, n_levels: int = 5):
    levels = np.unique(spots.stage_z_nm[good])
    if len(levels) == 0:
        return {}
    pick = levels[np.linspace(0, len(levels) - 1, min(n_levels, len(levels))).round().astype(int)]
    out = {}
    for lv in pick:
        sel = good & (spots.stage_z_nm == lv)
        out[float(lv)] = (spots.rois[sel].mean(axis=0), fit.mu[sel].mean(axis=0))
    return out
