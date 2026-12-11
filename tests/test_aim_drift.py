"""smlm_drift/aim.py: AIM drift tracking (XY), ported from Picasso and made incremental."""

import math

import numpy as np
import pytest

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_drift.aim import (
    LiveAIM,
    count_intersections,
    encode_bins,
    fft_peak,
)


def test_fft_peak_finds_an_off_centre_peak():
    steps = np.arange(-3, 4)
    gx, gy = np.meshgrid(steps, steps, indexing='ij')         # cc[x, y]
    cc = np.exp(-((gx - 1.0) ** 2 + (gy + 0.5) ** 2) / 2.0)
    px, py = fft_peak(cc, intersect_d=0.2)
    # The phase estimate is biased towards the centre for a peak this wide, but it
    # has the right sign and is close.
    assert px == pytest.approx(0.2, abs=0.05) and py == pytest.approx(-0.1, abs=0.05)
    assert fft_peak(np.pad([[1.0]], 3), 0.2) == pytest.approx((0.0, 0.0), abs=1e-9)


def test_count_intersections_matches_brute_force():
    rng = np.random.default_rng(3)
    ref = rng.integers(0, 12, (60, 2))
    tgt = rng.integers(0, 12, (50, 2))
    d = 1.0
    ref_codes, ref_counts = np.unique(encode_bins(ref[:, 0], ref[:, 1], d), return_counts=True)
    codes, counts = np.unique(encode_bins(tgt[:, 0], tgt[:, 1], d), return_counts=True)
    steps = np.arange(-2, 3)
    cc = count_intersections(ref_codes, ref_counts, codes, counts, steps)
    for i, sx in enumerate(steps):
        for j, sy in enumerate(steps):
            expected = 0
            for b in {tuple(v) for v in tgt}:
                n_t = int(np.sum((tgt == b).all(1)))
                n_r = int(np.sum((ref == (b[0] + sx, b[1] + sy)).all(1)))
                expected += min(n_t, n_r)
            assert cc[i, j] == expected, (sx, sy)


def test_negative_coordinates_do_not_wrap_into_another_row():
    a = encode_bins([-0.4, 5.0], [3.0, 3.0], 1.0)
    b = encode_bins([0.0, 5.0], [2.0, 3.0], 1.0)
    assert a[0] != b[0]


def _sim(n_frames, drift, seed=0, density=0.05, sites=400):
    rng = np.random.default_rng(seed)
    pos = rng.uniform(5, 59, (sites, 2))
    for f in range(n_frames):
        on = rng.random(sites) < density
        p = pos[on] + rng.normal(0, 0.1, (int(on.sum()), 2))
        yield f, p[:, 0] + drift[0](f), p[:, 1] + drift[1](f)


def test_live_aim_recovers_a_smooth_drift():
    """100 nm-scale drift (1 px = 100 nm) recovered to ~1 nm."""
    n = 1500
    drift = (lambda f: 1.0 * f / n + 0.2 * math.sin(f / 300), lambda f: -0.6 * f / n)
    aim = LiveAIM(segmentation=100, intersect_d=0.2, roi_r=0.6)
    for f, x, y in _sim(n, drift):
        aim.add(f, x, y)
    aim.flush()
    frames = np.arange(n)
    dx, dy = aim.drift_at(frames)
    true_x = np.array([drift[0](f) for f in frames])
    true_y = np.array([drift[1](f) for f in frames])
    err_x = dx - (true_x - true_x[:100].mean())
    err_y = dy - (true_y - true_y[:100].mean())
    assert np.sqrt(np.mean(err_x ** 2)) < 0.02 and np.sqrt(np.mean(err_y ** 2)) < 0.02
    assert (aim.n_building, aim.n_matched, aim.n_rejected, aim.n_empty) == (1, 14, 0, 0)


def test_committed_frame_and_version():
    aim = LiveAIM(segmentation=10, intersect_d=0.2, roi_r=0.6)
    assert aim.committed_frame == -math.inf
    for f in range(10):
        assert not aim.add(f, [10.0], [10.0])
    assert aim.add(10, [10.0], [10.0])                 # first frame past segment 0
    assert aim.n_segments == 1 and aim.committed_frame == -math.inf
    for f in range(11, 21):
        aim.add(f, [10.0], [10.0])
    assert aim.n_segments == 2 and aim.committed_frame == pytest.approx(14.5)
    assert aim.version == 2


def _lattice(n_side=8, pitch=6.0):
    g = np.arange(n_side) * pitch + 5.0
    gx, gy = np.meshgrid(g, g)
    return gx.ravel(), gy.ravel()


def test_empty_segments_keep_the_drift_and_an_empty_start_is_no_reference():
    sx, sy = _lattice()                                  # 64 sites, one loc each per frame
    aim = LiveAIM(segmentation=10, intersect_d=0.2, roi_r=0.6, min_reference=100)
    aim.add(0, [], [])                                  # segment 0: nothing
    for f in range(10, 20):
        aim.add(f, sx, sy)                              # segment 1 becomes the reference
    for f in range(20, 30):
        aim.add(f, sx + 0.4, sy)                        # segment 2: +2 bins in x
    aim.add(45, [], [])                                 # closes 2, segment 3 empty
    aim.add(50, [], [])
    t, dx, dy = aim.knots()
    assert list(dx[:2]) == [0.0, 0.0]
    assert dx[2] == pytest.approx(0.4, abs=0.05) and dx[3] == dx[2]
    assert aim.n_empty == 2 + 1                         # segments 0, 3 and 4
    assert (aim.n_building, aim.n_matched) == (1, 1)


def test_a_small_first_segment_is_pooled_until_the_reference_is_big_enough():
    """The reported failure: a restart left a 272-loc reference that 8000-loc segments
    were matched against. Segments are now pooled until the reference has enough."""
    sx, sy = _lattice()
    aim = LiveAIM(segmentation=10, intersect_d=0.2, roi_r=0.6, min_reference=1000)
    aim.add(0, sx[:30], sy[:30])                        # segment 0: 30 locs only
    for f in range(10, 30):
        aim.add(f, sx, sy)                              # segments 1-2: 640 each
    for f in range(30, 40):
        aim.add(f, sx - 0.2, sy + 0.4)                  # segment 3: moved
    aim.add(40, [], [])
    # Pooled while the reference is below 1000: 0 (30), 1 (-> 670), 2 (-> 1310).
    assert (aim.n_building, aim.n_matched) == (3, 1) and aim.n_ref == 1310 + 640
    assert aim.last_score['result'] == 'matched'
    t, dx, dy = aim.knots()
    assert dx[-1] == pytest.approx(-0.2, abs=0.05) and dy[-1] == pytest.approx(0.4, abs=0.05)


def test_matched_segments_join_the_reference_at_their_corrected_positions():
    sx, sy = _lattice()
    aim = LiveAIM(segmentation=10, intersect_d=0.2, roi_r=0.6, min_reference=100)
    for f in range(0, 10):
        aim.add(f, sx, sy)
    for f in range(10, 20):
        aim.add(f, sx + 0.4, sy - 0.2)
    aim.add(20, [], [])
    # Corrected, segment 1 lands on segment 0's bins: no new bins, every count doubled.
    assert aim.n_ref == 2 * 640
    assert aim._ref_codes.size == 64 and set(aim._ref_counts) == {20}


def test_chance_level_matches_are_rejected_and_the_drift_stays_put():
    """Emitters at new random positions every frame: no shift is better than chance.
    Taking the best one anyway random-walked the drift (+911 nm in the reported run)."""
    rng = np.random.default_rng(1)
    aim = LiveAIM(segmentation=50, intersect_d=0.4, roi_r=3.2, min_reference=1000)
    for f in range(1000):
        p = rng.uniform(0, 256, (150, 2))
        aim.add(f, p[:, 0], p[:, 1])
    aim.flush()
    assert aim.n_matched == 0 and aim.n_rejected == aim.n_segments - 1
    t, dx, dy = aim.knots()
    assert not np.any(dx) and not np.any(dy)
    assert aim.last_score['result'] == 'no clear match, drift kept'
    assert aim.last_score['significance'] < aim.min_significance


def test_drift_at_extrapolates_linearly_past_the_knots():
    aim = LiveAIM(segmentation=10, intersect_d=0.2, roi_r=0.6)
    aim._mid, aim._dx, aim._dy = [4.5, 14.5], [0.0, 1.0], [0.0, -1.0]
    dx, dy = aim.drift_at([-5.5, 4.5, 9.5, 24.5])
    np.testing.assert_allclose(dx, [-1.0, 0.0, 0.5, 2.0])
    np.testing.assert_allclose(dy, [1.0, 0.0, -0.5, -2.0])


def test_bad_settings_are_refused():
    with pytest.raises(ValueError):
        LiveAIM(segmentation=0)
    with pytest.raises(ValueError):
        LiveAIM(intersect_d=0)


def test_smlm_drift_is_not_discovered_as_a_node():
    import glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis as rta

    assert 'pSMLM_live' in rta.__all__
    assert not any(name.startswith(('smlm_drift', 'aim')) for name in rta.__all__)


def _filaments(n_frames, v_per_frame, seed=0, fov=200.0, true_frac=0.3, per_frame=100):
    """Filament-like sites that keep rebinding (DNA-PAINT), plus random false detections,
    under a steady drift (pixels per frame)."""
    rng = np.random.default_rng(seed)
    sites = []
    for _ in range(30):
        p0, ang = rng.uniform(0, fov, 2), rng.uniform(0, math.pi)
        t = rng.uniform(-40, 40, 60)
        sites.append(p0 + np.outer(t, [math.cos(ang), math.sin(ang)]))
    sites = np.concatenate(sites)
    out = []
    for f in range(n_frames):
        n_true = rng.binomial(per_frame, true_frac)
        true = sites[rng.integers(0, len(sites), n_true)] + rng.normal(0, 0.15, (n_true, 2))
        noise = rng.uniform(0, fov, (per_frame - n_true, 2))
        out.append((f, np.concatenate([true, noise]) + np.asarray(v_per_frame) * f))
    return out


def test_drift_faster_than_the_search_radius_is_followed():
    """A user's inSiliScope run: diagonal drift > the 100 nm radius per segment. Centring
    each search on the extrapolated drift, and widening the box when the best shift is on
    its edge, follows it; searching around the last drift fell 3.7 um behind."""
    px = 97.5
    v = np.full(2, 250 / 100 / px)                 # 250 nm per 100-frame segment, per axis
    aim = LiveAIM(100, 50 / px, 100 / px, min_reference=1000, min_significance=0.0)
    for f, p in _filaments(800, v):
        aim.add(f, p[:, 0], p[:, 1])
    t, dx, dy = aim.knots()
    # Relative to the first segment, whose own drift is the reference's.
    t0 = t[0]
    err = np.hypot(dx - v[0] * (t - t0), dy - v[1] * (t - t0)) * px
    assert aim.n_matched == len(t) - 1
    assert err.max() < 40, err
    assert aim.last_score['box'] == len(aim.steps)   # the prediction made widening unneeded
    assert aim.last_score['on_edge'] is False


def test_the_box_widens_when_the_best_shift_is_on_its_edge():
    """A sudden jump past the search radius: the overlap rises toward the box edge, so the
    box is widened until the best shift is inside it."""
    px = 97.5
    frames = _filaments(300, (0.0, 0.0), seed=4)
    jump = np.array([250.0, -200.0]) / px             # 5 x 4 bins of 50 nm; the box is +-2
    frames = [(f, p + jump if f >= 200 else p) for f, p in frames]
    aim = LiveAIM(100, 50 / px, 100 / px, min_reference=1000, min_significance=0.0)
    for f, p in frames:
        aim.add(f, p[:, 0], p[:, 1])
    aim.flush()
    s = aim.last_score
    assert s['result'] == 'matched' and s['box'] > len(aim.steps)
    assert np.asarray(s['drift']) * px == pytest.approx((250.0, -200.0), abs=15)
