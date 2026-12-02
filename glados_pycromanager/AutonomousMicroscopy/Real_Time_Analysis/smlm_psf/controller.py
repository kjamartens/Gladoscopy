"""Focus-lock logic: a rolling window of fitted spots, and the move decision. No hardware.

Everything is in *model z* (vectorfit's z, nm). The node turns a requested model-z change
into a stage move with the calibration slope (``PsfModel.z_per_stage``).

Without astigmatism a spot fits nearly as well above focus as below it, so every spot is
fitted on both sides (``vf.fit_two_branch``) and its ``delta_ll`` (log-likelihood of the
z >= 0 fit minus the z < 0 fit) is evidence for the side. The window sums it:

- ``|sum delta_ll| >= sign_threshold``: the sign is trusted, and the error is the
  CRLB-weighted median of the spots' z on the winning side, minus the target;
- otherwise **direction finding**: the controlled quantity is |z|. The controller assumes
  a side (the evidence's, else +), corrects toward focus, and after the move checks
  whether |z| shrank; if it grew by more than ``max(deadband, 0.3 * |step|)`` the assumed
  side was wrong and it flips. After ``max_reversals`` flips in a row it pauses -- the
  data cannot tell the direction, and hunting would only shake the stage.
"""

from __future__ import annotations

import collections
from dataclasses import dataclass

import numpy as np


@dataclass
class LockSettings:
    target_nm: float = 0.0
    loop_gain: float = 0.5
    deadband_nm: float = 30.0
    max_step_nm: float = 200.0
    min_interval_s: float = 1.0
    settle_s: float = 0.3
    min_spots: int = 20
    window_s: float = 2.0
    sign_threshold: float = 6.0
    max_crlb_nm: float = 100.0
    max_reversals: int = 3


@dataclass
class Estimate:
    n: int = 0
    evidence: float = 0.0
    z_signed: float = float('nan')
    z_abs: float = float('nan')
    sigma: float = float('nan')

    @property
    def signed(self) -> bool:
        return np.isfinite(self.z_signed)


def weighted_median(values, weights) -> float:
    values = np.asarray(values, dtype=float)
    weights = np.asarray(weights, dtype=float)
    keep = np.isfinite(values) & np.isfinite(weights) & (weights > 0)
    if not keep.any():
        return float('nan')
    v, w = values[keep], weights[keep]
    order = np.argsort(v)
    v, w = v[order], w[order]
    cum = np.cumsum(w)
    return float(v[np.searchsorted(cum, 0.5 * cum[-1])])


class SpotWindow:
    """Fitted spots from the last ``window_s`` seconds."""

    FIELDS = ('z_pos', 'z_neg', 'crlb_z_pos', 'crlb_z_neg', 'delta_ll')

    def __init__(self):
        self._items = collections.deque()       # (t, dict of 1-D arrays)

    def __len__(self):
        return sum(len(d['delta_ll']) for _t, d in self._items)

    def clear(self):
        self._items.clear()

    def add(self, t: float, packed: dict, settings: LockSettings, z_range_nm) -> np.ndarray:
        """Keep the usable spots of one fitted batch; returns the boolean mask that was kept."""
        lo, hi = z_range_nm
        z_pos, z_neg = packed['z_pos'], packed['z_neg']
        c_pos, c_neg = packed['crlb_z_pos'], packed['crlb_z_neg']
        best_pos = packed['delta_ll'] >= 0
        z_best = np.where(best_pos, z_pos, z_neg)
        c_best = np.where(best_pos, c_pos, c_neg)
        keep = (np.asarray(packed['converged'], bool) & ~np.asarray(packed['outlier'], bool)
                & np.isfinite(z_best) & np.isfinite(c_best) & (c_best <= settings.max_crlb_nm)
                & (z_best > 0.98 * lo) & (z_best < 0.98 * hi))
        if keep.any():
            self._items.append((t, {k: np.asarray(packed[k], float)[keep] for k in self.FIELDS}))
        return keep

    def prune(self, now: float, window_s: float) -> None:
        while self._items and now - self._items[0][0] > window_s:
            self._items.popleft()

    def estimate(self, settings: LockSettings) -> Estimate:
        if not self._items:
            return Estimate()
        data = {k: np.concatenate([d[k] for _t, d in self._items]) for k in self.FIELDS}
        n = len(data['delta_ll'])
        evidence = float(np.sum(data['delta_ll']))
        best_pos = data['delta_ll'] >= 0
        z_best = np.where(best_pos, data['z_pos'], data['z_neg'])
        c_best = np.where(best_pos, data['crlb_z_pos'], data['crlb_z_neg'])
        z_abs = weighted_median(np.abs(z_best), 1.0 / c_best ** 2)
        mad = np.median(np.abs(np.abs(z_best) - z_abs))
        sigma = float(1.4826 * mad / np.sqrt(max(n, 1)))
        z_signed = float('nan')
        if abs(evidence) >= settings.sign_threshold:
            side = 'pos' if evidence > 0 else 'neg'
            z_signed = weighted_median(data[f'z_{side}'], 1.0 / data[f'crlb_z_{side}'] ** 2)
        return Estimate(n, evidence, z_signed, z_abs, sigma)


class ZLockController:
    """Decides moves (in model z); the caller performs them and reports back."""

    def __init__(self, settings: LockSettings | None = None):
        self.settings = settings or LockSettings()
        self.state = 'starting'
        self.settle_until = 0.0
        self.last_move_t = -np.inf
        self.last_move_nm = 0.0
        self.total_moved_nm = 0.0
        self.n_moves = 0
        self.mode = '-'
        # Direction finding.
        self.side = None            # +1 / -1: the side of focus currently assumed
        self.reversals = 0
        self._check_after_move = False
        self._mag_before_move = float('nan')

    def decide(self, now: float, est: Estimate) -> float | None:
        """Requested change of model z (nm), or None to hold."""
        s = self.settings
        if now < self.settle_until:
            self.state = 'settling'
            return None
        if est.n < s.min_spots:
            self.state = f'collecting {est.n}/{s.min_spots} spots'
            return None
        if est.signed:
            self.mode = 'signed'
            self.side = 1 if est.evidence > 0 else -1
            self.reversals = 0
            self._check_after_move = False
            err = est.z_signed - s.target_nm
            return self._step(now, err)
        self.mode = 'direction finding'
        mag = est.z_abs - abs(s.target_nm)
        if self._check_after_move:
            self._check_after_move = False
            if mag > self._mag_before_move + max(s.deadband_nm, 0.3 * abs(self.last_move_nm)):
                self.side = -(self.side or 1)
                self.reversals += 1
            else:
                self.reversals = 0
        if self.reversals >= s.max_reversals:
            self.state = 'paused: direction ambiguous'
            return None
        if self.side is None:
            self.side = 1 if est.evidence >= 0 else -1
        move = self._step(now, self.side * mag)
        if move is not None:
            self._check_after_move = True
            self._mag_before_move = mag
        return move

    def _step(self, now: float, err: float) -> float | None:
        s = self.settings
        if abs(err) <= s.deadband_nm:
            self.state = 'locked'
            return None
        if now - self.last_move_t < s.min_interval_s:
            self.state = 'correcting'
            return None
        self.state = 'correcting'
        return -float(np.clip(s.loop_gain * err, -s.max_step_nm, s.max_step_nm))

    def note_moved(self, now: float, move_nm: float) -> None:
        self.last_move_t = now
        self.last_move_nm = move_nm
        self.total_moved_nm += move_nm
        self.n_moves += 1
        self.settle_until = now + self.settings.settle_s

    def note_failed(self, now: float) -> None:
        """A move raised: back off for one interval rather than retrying every frame."""
        self.last_move_t = now
        self._check_after_move = False
        self.state = 'move failed'

    def reset_direction(self) -> None:
        self.side = None
        self.reversals = 0
        self._check_after_move = False
