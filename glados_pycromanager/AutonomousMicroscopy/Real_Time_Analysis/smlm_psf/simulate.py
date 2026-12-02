"""Synthetic SMLM frames from vectorfit's own PSF model (tests and dry runs).

Spots are pasted at integer pixel centres with a random sub-pixel offset, so the
simulated data exercise exactly the model the fits assume.
"""

from __future__ import annotations

import numpy as np

from . import detection, vf
from .psf_file import Optics


def simulate_frame(setup: vf.FitSetup, coefs, z_nm, rng, *, n_spots=20, photons=3000.0,
                   bg=10.0, offset=100.0, electrons_per_adu=1.0, min_sep=None, centres=None):
    """One frame (uint16 ADU) with ``n_spots`` emitters at model z ``z_nm`` (scalar or per spot).

    Returns ``(frame, centres (K, 2), theta5 (K, 5))``.
    """
    h, w = setup.frame_shape
    roi = setup.roi_size
    half = roi // 2
    if centres is None:
        sep = (roi + 2) if min_sep is None else min_sep
        centres = []
        tries = 0
        while len(centres) < n_spots and tries < 50 * n_spots:
            tries += 1
            c = rng.integers([half + 1, half + 1], [h - half - 1, w - half - 1])
            if all(np.abs(c - p).max() >= sep for p in centres):
                centres.append(c)
        centres = np.asarray(centres, dtype=int).reshape(-1, 2)
    k = len(centres)
    theta = np.zeros((k, vf.N_PARAMS))
    theta[:, vf.COL_ROW] = rng.uniform(-40, 40, k)
    theta[:, vf.COL_COL] = rng.uniform(-40, 40, k)
    theta[:, vf.COL_Z] = np.broadcast_to(np.asarray(z_nm, dtype=float), (k,))
    theta[:, vf.COL_N] = photons
    mu = vf.mu_at(setup, vf.full_theta(theta, coefs), centres) if k else np.empty((0, roi, roi))
    expected = np.full((h, w), float(bg))
    detection.paste_spots(expected, centres, mu)
    electrons = rng.poisson(expected)
    adu = electrons / float(electrons_per_adu) + float(offset)
    theta[:, vf.COL_BG] = bg
    return np.clip(np.round(adu), 0, 65535).astype(np.uint16), centres, theta


def simulate_sweep(optics: Optics, coefs, *, roi_size=13, frame_shape=(96, 96),
                   stage_levels_nm=(-600, -400, -200, 0, 200, 400, 600), frames_per_step=4,
                   spots_per_frame=12, z_focus_stage_nm=0.0, z_per_stage=1.0, photons=3000.0,
                   bg=10.0, offset=100.0, electrons_per_adu=1.0, seed=0, n_threads=0):
    """A z-sweep movie: ``(frames (T, H, W) uint16, stage_z_nm (T,))``.

    Model z of every emitter = ``z_per_stage * (stage - z_focus_stage_nm)`` (a flat sample).
    """
    rng = np.random.default_rng(seed)
    setup = vf.FitSetup(optics, roi_size, tuple(frame_shape), n_threads=n_threads)
    frames, stage = [], []
    for level in stage_levels_nm:
        z = z_per_stage * (level - z_focus_stage_nm)
        for _ in range(frames_per_step):
            frame, _c, _t = simulate_frame(setup, coefs, z, rng, n_spots=spots_per_frame,
                                           photons=photons, bg=bg, offset=offset,
                                           electrons_per_adu=electrons_per_adu)
            frames.append(frame)
            stage.append(float(level))
    return np.stack(frames), np.asarray(stage)
