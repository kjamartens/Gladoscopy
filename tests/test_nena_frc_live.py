"""IncrementalNeNAFRC (exploration_nena_frc/nena_frc_live.py), the estimator behind
pSMLM_live's NeNA / FRC readout (nenaFrc on)."""
import numpy as np
import pytest

pytest.importorskip('scipy')

from glados_pycromanager.AutonomousMicroscopy.exploration_nena_frc import nena_frc_live as live  # noqa: E402


def _stream(repeat, n_frames=600, per_frame=80, sigma=10.0, fov=25600.0, seed=0):
    """Per frame `per_frame` new molecules anywhere in the field; a fraction `repeat` of
    the previous frame's molecules shows up again (same molecule, `sigma` nm precision)."""
    rng = np.random.default_rng(seed)
    frames, xs, ys = [], [], []
    prev = np.empty((0, 2))
    for f in range(n_frames):
        mol = np.vstack((rng.uniform(0, fov, (per_frame, 2)), prev[rng.random(len(prev)) < repeat]))
        pos = mol + rng.normal(0, sigma, mol.shape)
        frames.append(np.full(len(pos), f))
        xs.append(pos[:, 0])
        ys.append(pos[:, 1])
        prev = mol
    return np.concatenate(frames), np.concatenate(xs), np.concatenate(ys)


def _estimate(repeat):
    est = live.IncrementalNeNAFRC(fov_nm=25600.0, n_pixels=256, frc_splits=1)
    est.add(*_stream(repeat))
    return est, est.update()


def test_sparse_blinking_still_gives_a_nena():
    """Most next-frame neighbours are unrelated molecules microns away, so the 25th
    percentile lies beyond r_max. That used to raise ('25th-percentile NN distance exceeds
    r_max'), killing the FRC readout too; the 10 nm peak is there to fit."""
    est, res = _estimate(repeat=0.2)
    assert est.fine_counts.sum() < 0.25 * est.n_pairs     # the case that used to raise
    assert est.nena_range_capped
    assert res.nena_nm == pytest.approx(10.0, abs=1.0)


def test_no_repeats_is_nan_not_an_error():
    est, res = _estimate(repeat=0.0)
    assert np.isnan(res.nena_nm) or res.nena_nm > 0      # whatever the fit makes of noise, no raise


def test_the_histogram_never_extends_past_what_is_stored():
    est, _ = _estimate(repeat=0.2)
    centers, _counts = est.nena_histogram()
    assert centers[-1] < est.r_max


def test_a_dense_repeat_case_keeps_webSMLMs_range():
    est, res = _estimate(repeat=0.6)
    assert not est.nena_range_capped
    centers, _counts = est.nena_histogram()
    assert centers[-1] < 4 * 40                            # 4 x p25 of a ~10 nm peak, not r_max
    assert res.nena_nm == pytest.approx(10.0, abs=1.0)
