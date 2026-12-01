"""Camera counts -> photons, spot detection and ROI cutting (numpy + scipy.ndimage).

Detection follows vectorfit's SMLM segmentation in spirit: a difference of two uniform
(box) filters suppresses background, local maxima above a photon threshold are candidates,
and maxima too close to each other (overlapping ROIs) or to the border are dropped.
"""

from __future__ import annotations

import numpy as np


def to_photons(frame, offset: float, electrons_per_adu: float) -> np.ndarray:
    """``(ADU - offset) * e-/ADU``, clipped at 1e-3 (vectorfit needs strictly positive data).

    Note the gain convention: electrons per ADU (multiply). vectorfit/Vermeer's "gain" is
    ADU per electron (divide) -- pass ``1 / gain`` from those.
    """
    photons = (np.asarray(frame, dtype=np.float64) - float(offset)) * float(electrons_per_adu)
    np.maximum(photons, 1e-3, out=photons)
    return photons


def _odd(value: float) -> int:
    k = int(round(value))
    return k if k % 2 else k + 1


def filter_sizes(na: float, wavelength_nm: float, pixel_size_nm: float) -> tuple[int, int, int]:
    """(small box, large box, maximum-filter size) in pixels, from the PSF width."""
    r = wavelength_nm / (4.0 * na * pixel_size_nm)        # ~ PSF sigma in pixels
    small = max(3, _odd(2 * r + 1))
    large = max(small + 4, _odd(3 * small))
    nms = max(3, _odd(5 * r))
    return small, large, nms


def detect(photons: np.ndarray, *, na: float, wavelength_nm: float, pixel_size_nm: float,
           threshold: float, roi_size: int, max_spots: int | None = None):
    """Find isolated spots. Returns ``(centres (K, 2) int row/col, scores (K,))``, brightest first.

    ``threshold`` is in photons per pixel above local background, averaged over the small
    box (the value of the difference-of-uniform filter at the maximum).
    """
    from scipy import ndimage

    img = np.asarray(photons, dtype=np.float64)
    small, large, nms = filter_sizes(na, wavelength_nm, pixel_size_nm)
    dou = ndimage.uniform_filter(img, small) - ndimage.uniform_filter(img, large)
    peaks = (dou == ndimage.maximum_filter(dou, nms)) & (dou > threshold)
    rows, cols = np.nonzero(peaks)
    half = roi_size // 2
    inside = ((rows >= half) & (rows < img.shape[0] - half)
              & (cols >= half) & (cols < img.shape[1] - half))
    rows, cols = rows[inside], cols[inside]
    scores = dou[rows, cols]
    centres = np.stack([rows, cols], axis=1)
    if len(centres) > 1:
        # Drop both members of any pair whose ROIs would overlap substantially.
        diff = np.abs(centres[:, None, :] - centres[None, :, :]).max(axis=2)
        np.fill_diagonal(diff, np.iinfo(diff.dtype).max)
        crowded = (diff <= half).any(axis=1)
        centres, scores = centres[~crowded], scores[~crowded]
    order = np.argsort(-scores, kind='stable')
    if max_spots is not None:
        order = order[:int(max_spots)]
    return centres[order].astype(int), scores[order]


def cut_rois(photons: np.ndarray, centres, roi_size: int) -> np.ndarray:
    """``(K, R, R)`` float64 ROIs centred on ``centres`` (which must keep the ROI inside)."""
    centres = np.asarray(centres, dtype=int).reshape(-1, 2)
    half = roi_size // 2
    offsets = np.arange(-half, half + 1)
    rr = centres[:, 0, None, None] + offsets[None, :, None]
    cc = centres[:, 1, None, None] + offsets[None, None, :]
    return np.asarray(photons, dtype=np.float64)[rr, cc]


def paste_spots(frame: np.ndarray, centres, mus) -> np.ndarray:
    """Add model spots ``mus (K, R, R)`` into ``frame`` at ``centres`` (simulation helper)."""
    centres = np.asarray(centres, dtype=int).reshape(-1, 2)
    roi = mus.shape[-1]
    half = roi // 2
    for (r, c), mu in zip(centres, mus):
        frame[r - half:r + half + 1, c - half:c + half + 1] += mu
    return frame
