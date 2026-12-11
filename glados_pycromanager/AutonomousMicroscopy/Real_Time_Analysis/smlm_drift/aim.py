"""AIM drift correction in XY, incremental, for a live super-resolution render.

Adapted from Picasso's ``picasso/aim.py`` (MIT licence, Copyright (c) 2016-2026 Jungmann
Lab, MPI of Biochemistry; authors H. Ma, M. Chen, P. Nguyen, Y. Liu, R. Kowalewski), which
implements Ma, H., et al., "Adaptive Intersection Maximization", *Science Advances* 2024.

What is the same as Picasso's first AIM round (``intersection_max(..., aim_round=1)``):

- Localizations are cut into temporal segments of ``segmentation`` frames; the first
  segment is the reference.
- Coordinates are binned in units of the intersection distance ``intersect_d``; two
  localizations intersect when they fall in the same bin, and a shift's score is the sum
  over bins of ``min(reference count, target count)``.
- Each segment is scored over a square local search region of radius ``roi_r`` around the
  drift found so far (the *adaptive* part), and the peak of that score map is located to
  sub-bin precision from the phase of its first Fourier coefficient (``fft_peak``, a
  line-for-line port of ``_get_fft_peak``).

What is different, because a live render cannot wait for the whole acquisition:

- **A growing reference instead of a second round.** Picasso runs a second round against
  the whole, once-corrected dataset; that needs every localization and revises every past
  drift. Here every *matched* segment is added to the reference at its corrected
  positions, so each new segment is compared against everything corrected so far -- the
  live counterpart of that round. A new segment is never part of its own reference.
- **A minimum reference size.** Segments are pooled into the reference (at the drift so
  far, i.e. none) until it holds ``min_reference`` localizations: a reference of a frame
  or two (the first segment after a restart, say) matches nothing.
- **Chance-level matches are rejected.** The median of the score map is the overlap any
  shift gets by chance; a segment is accepted only when its best shift exceeds that by
  ``min_significance`` Poisson standard deviations and reaches ``min_matches``. Otherwise
  the previous drift is kept and the segment is *not* added to the reference. Picasso
  takes the peak unconditionally, which on data without repeatedly blinking sites turns
  noise into a random walk of the drift.
- The sub-bin peak is located on the score map minus its median, clipped at zero: a
  uniform background does not move the Fourier phase, an uneven one does.
- **Linear interpolation between segment midpoints**, not Picasso's cubic spline: with a
  spline every new segment would move every frame's drift a little, so no frame could ever
  be rendered final. With linear interpolation a frame's drift is final once the segment
  after its own has been scored (``committed_frame``).
- An empty segment keeps the previous drift.
- No numba: the per-shift counting is a handful of vectorised ``searchsorted`` calls,
  ~1 ms for a few thousand localizations and the default 7x7 search region.

Units are whatever the caller uses for x and y (the node passes camera pixels).
"""
from __future__ import annotations

import math

import numpy as np

__all__ = ['LiveAIM', 'AimView', 'interpolate_drift', 'count_intersections', 'fft_peak',
           'encode_bins']

#: Row stride of the 1-D bin encoding, and the offset that keeps a negative bin index
#: (a localization pushed past the edge by the drift) from wrapping into another row.
_STRIDE = 1 << 22
_OFFSET = 1 << 20

#: Largest search-region side. 101 bins at 20 nm is +-1 um of drift within one segment.
MAX_BOX = 101


def encode_bins(x, y, intersect_d):
    """1-D int64 codes of the ``intersect_d`` bins that (x, y) fall in."""
    xu = np.rint(np.asarray(x, dtype=float) / intersect_d).astype(np.int64)
    yu = np.rint(np.asarray(y, dtype=float) / intersect_d).astype(np.int64)
    return (yu + _OFFSET) * _STRIDE + (xu + _OFFSET)


def count_intersections(ref_codes, ref_counts, codes, counts, steps):
    """Score map ``cc[i, j]``: intersections when the target is shifted by
    ``(steps[i], steps[j])`` bins in (x, y). ``ref_codes`` must be sorted and unique,
    ``codes`` unique (both as returned by ``np.unique``)."""
    box = len(steps)
    cc = np.zeros((box, box), dtype=np.int64)
    if ref_codes.size == 0 or codes.size == 0:
        return cc
    last = ref_codes.size - 1
    for j, dy in enumerate(steps):
        row = codes + int(dy) * _STRIDE
        for i, dx in enumerate(steps):
            keys = row + int(dx)
            pos = np.minimum(np.searchsorted(ref_codes, keys), last)
            hit = ref_codes[pos] == keys
            if hit.any():
                cc[i, j] = np.minimum(ref_counts[pos[hit]], counts[hit]).sum()
    return cc


def fft_peak(roi_cc, intersect_d):
    """Sub-bin peak of ``roi_cc`` (indexed ``[x, y]``) in the caller's units.

    Port of Picasso's ``_get_fft_peak``: the phase of the first Fourier coefficient along
    each axis gives the peak position, measured from the centre of the search region."""
    fft_values = np.fft.fft2(roi_cc.T)
    ang_x = np.angle(fft_values[0, 1])
    ang_x = ang_x - 2 * np.pi * (ang_x > 0)
    px = np.abs(ang_x) / (2 * np.pi / roi_cc.shape[0]) - (roi_cc.shape[0] - 1) / 2
    ang_y = np.angle(fft_values[1, 0])
    ang_y = ang_y - 2 * np.pi * (ang_y > 0)
    py = np.abs(ang_y) / (2 * np.pi / roi_cc.shape[1]) - (roi_cc.shape[1] - 1) / 2
    return px * intersect_d, py * intersect_d


#: Half-width (bins) of the window around the best bin that the sub-bin peak is fitted in.
#: Over a whole large search box, the phase fit is pulled toward the box centre by every
#: other bump in the score map.
PEAK_WINDOW_HALF = 2


def _local_peak(score, i, j, steps, intersect_d):
    """Sub-bin peak (caller's units) of ``score`` near its best bin ``(i, j)``: the phase
    fit of :func:`fft_peak` on a window of ``2 * PEAK_WINDOW_HALF + 1`` bins around it,
    shifted inward where the box edge would cut it."""
    box = score.shape[0]
    w = min(2 * PEAK_WINDOW_HALF + 1, box)
    i0 = int(np.clip(i - w // 2, 0, box - w))
    j0 = int(np.clip(j - w // 2, 0, box - w))
    px, py = fft_peak(score[i0:i0 + w, j0:j0 + w], intersect_d)
    return (px + steps[i0 + w // 2] * intersect_d, py + steps[j0 + w // 2] * intersect_d)


def interpolate_drift(t, dx, dy, frames):
    """Drift (dx, dy) at `frames`, linear between the knots (t, dx, dy) and linearly
    extrapolated past either end."""
    frames = np.asarray(frames, dtype=float)
    n = len(t)
    if n == 0:
        return np.zeros_like(frames), np.zeros_like(frames)
    if n == 1:
        return np.full_like(frames, dx[0]), np.full_like(frames, dy[0])
    t = np.asarray(t, dtype=float)
    out = []
    for d in (np.asarray(dx, dtype=float), np.asarray(dy, dtype=float)):
        v = np.interp(frames, t, d)
        # Linear extrapolation past either end (np.interp holds the end value).
        lo, hi = frames < t[0], frames > t[-1]
        v[lo] = d[0] + (frames[lo] - t[0]) * (d[1] - d[0]) / (t[1] - t[0])
        v[hi] = d[-1] + (frames[hi] - t[-1]) * (d[-1] - d[-2]) / (t[-1] - t[-2])
        out.append(v)
    return out[0], out[1]


class AimView:
    """A read-only copy of a LiveAIM's results, for reading on other threads while the
    tracker keeps working (a segment can take a good fraction of a second to score)."""

    def __init__(self, aim):
        self.version = aim.version
        self.committed_frame = aim.committed_frame
        self._t = np.asarray(aim._mid, dtype=float)
        self._dx = np.asarray(aim._dx, dtype=float)
        self._dy = np.asarray(aim._dy, dtype=float)
        self.n_segments = aim.n_segments
        self.n_building = aim.n_building
        self.n_matched = aim.n_matched
        self.n_rejected = aim.n_rejected
        self.n_empty = aim.n_empty
        self.n_ref = aim.n_ref
        self.filling = aim.filling
        self.last_score = dict(aim.last_score) if aim.last_score else None
        self.segmentation = aim.segmentation
        self.intersect_d = aim.intersect_d
        self.steps = aim.steps

    def knots(self):
        return self._t.copy(), self._dx.copy(), self._dy.copy()

    def drift_at(self, frames):
        return interpolate_drift(self._t, self._dx, self._dy, frames)


class LiveAIM:
    """Drift of a growing localization list, one segment at a time.

    Feed localizations in frame order with :meth:`add`; a segment is scored as soon as a
    frame past its end arrives. :meth:`drift_at` gives the drift for any frame (subtract it
    to correct); frames up to :attr:`committed_frame` have their final value, later ones an
    extrapolated estimate that the next segment revises. :attr:`version` changes whenever
    the estimate does. Not thread-safe: the caller serialises access.
    """

    def __init__(self, segmentation=100, intersect_d=20 / 130, roi_r=60 / 130,
                 min_reference=1000, min_significance=5.0, min_matches=10):
        if segmentation < 1:
            raise ValueError('segmentation must be at least 1 frame')
        if intersect_d <= 0 or roi_r <= 0:
            raise ValueError('intersect_d and roi_r must be positive')
        self.min_reference = max(int(min_reference), 1)
        self.min_significance = float(min_significance)
        self.min_matches = int(min_matches)
        self.segmentation = int(segmentation)
        self.intersect_d = float(intersect_d)
        self.roi_r = float(roi_r)
        half = int(math.ceil(self.roi_r / self.intersect_d))
        half = min(half, (MAX_BOX - 1) // 2)
        self.steps = np.arange(-half, half + 1)
        self.first_frame = None
        self.last_frame = None
        self.version = 0
        self._segment = 0                 # index of the segment being filled
        self._buf_x = []
        self._buf_y = []
        # The reference: sorted unique bin codes and their counts (np.unique's output,
        # which count_intersections needs), grown by every matched segment.
        self._ref_codes = np.empty(0, dtype=np.int64)
        self._ref_counts = np.empty(0, dtype=np.int64)
        self._rel = np.zeros(2)           # drift found so far, as Picasso's rel_drift
        # Drift velocity (per frame) from the last two matched segments: each search is
        # centred on the drift extrapolated with it, so steady drift faster than the
        # search radius per segment is still followed.
        self._velocity = np.zeros(2)
        self._last_match_mid = None
        self._mid = []                    # knot frames (segment midpoints)
        self._dx = []                     # knot drifts
        self._dy = []
        self.n_building = 0               # segments pooled into the initial reference
        self.n_matched = 0                # segments matched and added to the reference
        self.n_rejected = 0               # segments with no clear match: drift kept
        self.n_empty = 0                  # segments without localizations: drift kept
        self.n_ref = 0                    # localizations in the reference
        #: Diagnostics of the last segment closed, for debugging (see _close_segment).
        self.last_score = None

    # -- feeding -------------------------------------------------------------

    def _segment_of(self, frame):
        return (int(frame) - self.first_frame) // self.segmentation

    def add(self, frame, x, y):
        """Add one frame's localizations. Returns True when the drift estimate changed."""
        frame = int(frame)
        if self.first_frame is None:
            self.first_frame = frame
        changed = False
        segment = self._segment_of(frame)
        while segment > self._segment:
            self._close_segment()
            changed = True
        self.last_frame = frame if self.last_frame is None else max(self.last_frame, frame)
        x = np.asarray(x, dtype=float).ravel()
        if x.size:
            self._buf_x.append(x)
            self._buf_y.append(np.asarray(y, dtype=float).ravel())
        return changed

    def flush(self):
        """Score the segment being filled now (e.g. when the acquisition ends)."""
        if self.first_frame is None:
            return False
        self._close_segment()
        return True

    def _add_to_reference(self, x, y):
        """Add (already corrected) localizations to the reference histogram."""
        codes, counts = np.unique(encode_bins(x, y, self.intersect_d), return_counts=True)
        if self._ref_codes.size:
            merged, inverse = np.unique(np.concatenate([self._ref_codes, codes]),
                                        return_inverse=True)
            counts = np.bincount(inverse, weights=np.concatenate([self._ref_counts, counts]),
                                 minlength=merged.size).astype(np.int64)
            codes = merged
        self._ref_codes, self._ref_counts = codes, counts
        self.n_ref += int(np.asarray(x).size)

    @property
    def reference_ready(self):
        return self.n_ref >= self.min_reference

    def _close_segment(self):
        k = self._segment
        x = np.concatenate(self._buf_x) if self._buf_x else np.empty(0)
        y = np.concatenate(self._buf_y) if self._buf_y else np.empty(0)
        self._buf_x, self._buf_y = [], []
        self._segment += 1
        score = {'segment': k, 'n_locs': int(x.size), 'n_ref': self.n_ref,
                 'cc_max': 0, 'cc_centre': 0, 'cc_chance': 0.0, 'significance': 0.0,
                 'peak_offset': None, 'peak': (0.0, 0.0)}
        if x.size == 0:
            self.n_empty += 1
            score['result'] = 'empty, drift kept'
        elif not self.reference_ready:
            # Pool into the reference at the drift so far (none yet, as no segment has
            # been matched): too small a reference matches nothing.
            self._add_to_reference(x + self._rel[0], y + self._rel[1])
            self.n_building += 1
            score['result'] = 'building the reference'
            score['n_ref'] = self.n_ref
        else:
            mid = self.first_frame + k * self.segmentation + (self.segmentation - 1) / 2
            predicted = self._rel.copy()
            if self._last_match_mid is not None:
                predicted += self._velocity * (mid - self._last_match_mid)
            codes, counts = np.unique(
                encode_bins(x + predicted[0], y + predicted[1], self.intersect_d),
                return_counts=True)
            steps = self.steps
            while True:
                cc = count_intersections(self._ref_codes, self._ref_counts, codes, counts, steps)
                i, j = np.unravel_index(int(np.argmax(cc)), cc.shape)
                on_edge = i in (0, len(steps) - 1) or j in (0, len(steps) - 1)
                if not on_edge or len(steps) >= MAX_BOX:
                    break
                # The best overlap is on the edge: the true peak may lie beyond it.
                half = min(2 * (len(steps) // 2), (MAX_BOX - 1) // 2)
                steps = np.arange(-half, half + 1)
            half = len(steps) // 2
            chance = float(np.median(cc))
            cc_max = int(cc.max())
            significance = (cc_max - chance) / math.sqrt(max(chance, 1.0))
            score.update(cc_max=cc_max, cc_centre=int(cc[half, half]), cc_chance=chance,
                         significance=float(significance),
                         peak_offset=(int(steps[i]), int(steps[j])), box=len(steps),
                         predicted=(float(-predicted[0]), float(-predicted[1])),
                         on_edge=bool(on_edge))
            if cc_max >= self.min_matches and significance >= self.min_significance:
                px, py = _local_peak(np.clip(cc - chance, 0, None), i, j, steps,
                                     self.intersect_d)
                new_rel = predicted + (px, py)
                if self._last_match_mid is not None and mid > self._last_match_mid:
                    self._velocity = (new_rel - self._rel) / (mid - self._last_match_mid)
                self._last_match_mid = mid
                score['peak'] = (float(new_rel[0] - self._rel[0]),
                                 float(new_rel[1] - self._rel[1]))
                self._rel = new_rel
                self.n_matched += 1
                score['result'] = 'matched'
                # Everything corrected so far is the next segment's reference.
                self._add_to_reference(x + self._rel[0], y + self._rel[1])
            else:
                self.n_rejected += 1
                score['result'] = 'no clear match, drift kept'
        drift = (-self._rel[0], -self._rel[1])
        score['drift'] = (float(drift[0]), float(drift[1]))
        self.last_score = score
        self._mid.append(self.first_frame + k * self.segmentation + (self.segmentation - 1) / 2)
        self._dx.append(float(drift[0]))
        self._dy.append(float(drift[1]))
        self.version += 1

    # -- reading -------------------------------------------------------------

    @property
    def filling(self):
        """(index of the segment being filled, localizations in it so far)."""
        return self._segment, int(sum(a.size for a in self._buf_x))

    @property
    def n_segments(self):
        """Segments scored so far (knots of the drift curve)."""
        return len(self._mid)

    @property
    def committed_frame(self):
        """Frames <= this have their final drift; -inf until two segments are scored."""
        return self._mid[-1] if len(self._mid) >= 2 else -math.inf

    def knots(self):
        """(frames, drift_x, drift_y) at the segment midpoints."""
        return np.asarray(self._mid), np.asarray(self._dx), np.asarray(self._dy)

    def drift_at(self, frames):
        """Drift (dx, dy) for each frame; subtract it from the localizations."""
        return interpolate_drift(self._mid, self._dx, self._dy, frames)

    def view(self):
        """A read-only copy of the current results (see AimView)."""
        return AimView(self)
