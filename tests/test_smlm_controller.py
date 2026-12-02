"""Focus-lock decisions (smlm_psf/controller.py): pure logic, no vectorfit, no hardware."""

import numpy as np
import pytest

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf.controller import (
    Estimate, LockSettings, SpotWindow, ZLockController, weighted_median)


def _packed(z_pos, z_neg, dll, crlb=20.0):
    n = len(dll)
    return {'z_pos': np.asarray(z_pos, float), 'z_neg': np.asarray(z_neg, float),
            'crlb_z_pos': np.full(n, crlb), 'crlb_z_neg': np.full(n, crlb),
            'delta_ll': np.asarray(dll, float), 'converged': np.ones(n, bool),
            'outlier': np.zeros(n, bool)}


def test_weighted_median_ignores_bad_weights():
    assert weighted_median([1, 2, 3, 100], [1, 1, 1, 0]) == 2
    assert np.isnan(weighted_median([np.nan], [1]))


def test_window_signs_with_strong_evidence_and_not_otherwise():
    s = LockSettings(sign_threshold=6)
    w = SpotWindow()
    w.add(0.0, _packed([300] * 10, [-280] * 10, [2.0] * 10), s, (-1000, 1000))
    est = w.estimate(s)
    assert est.n == 10 and est.evidence == pytest.approx(20)
    assert est.z_signed == pytest.approx(300) and est.z_abs == pytest.approx(300)

    w.clear()
    w.add(0.0, _packed([300] * 10, [-280] * 10, [0.2, -0.2] * 5), s, (-1000, 1000))
    est = w.estimate(s)
    assert not est.signed and est.z_abs == pytest.approx(290, abs=10)


def test_window_drops_unusable_spots_and_old_batches():
    s = LockSettings(max_crlb_nm=50)
    w = SpotWindow()
    p = _packed([100, 100, 995, 100], [-90] * 4, [1, 1, 1, 1])
    p['crlb_z_pos'][1] = 80                      # too uncertain
    p['converged'][3] = False
    keep = w.add(0.0, p, s, (-1000, 1000))       # [2] sits at the range edge
    assert keep.tolist() == [True, False, False, False]
    w.add(5.0, _packed([100], [-90], [1]), s, (-1000, 1000))
    w.prune(6.0, window_s=2.0)
    assert len(w) == 1


def _signed(z, n=30):
    return Estimate(n=n, evidence=50.0 * np.sign(z or 1), z_signed=z, z_abs=abs(z), sigma=5)


def test_signed_correction_is_gain_times_error_clipped():
    c = ZLockController(LockSettings(loop_gain=0.5, max_step_nm=200, deadband_nm=30, min_interval_s=0))
    assert c.decide(0.0, _signed(100.0)) == pytest.approx(-50.0)
    assert c.decide(1.0, _signed(-1000.0)) == pytest.approx(200.0)
    assert c.decide(2.0, _signed(20.0)) is None and c.state == 'locked'


def test_target_offset_is_honoured():
    c = ZLockController(LockSettings(target_nm=200, loop_gain=1.0, min_interval_s=0))
    assert c.decide(0.0, _signed(300.0)) == pytest.approx(-100.0)


def test_rate_limit_settling_and_minimum_spots():
    c = ZLockController(LockSettings(min_interval_s=1.0, settle_s=0.5, min_spots=20))
    assert c.decide(0.0, _signed(300.0, n=5)) is None and c.state.startswith('collecting')
    move = c.decide(0.0, _signed(300.0))
    c.note_moved(0.0, move)
    assert c.decide(0.2, _signed(300.0)) is None and c.state == 'settling'
    assert c.decide(0.7, _signed(300.0)) is None            # settled, but < min interval
    assert c.decide(1.1, _signed(300.0)) is not None


def _unsigned(mag, n=30):
    return Estimate(n=n, evidence=0.5, z_signed=float('nan'), z_abs=mag, sigma=5)


def test_direction_finding_reverses_when_the_error_grows_then_pauses():
    c = ZLockController(LockSettings(loop_gain=1.0, deadband_nm=30, min_interval_s=0, max_step_nm=2000,
                                     max_reversals=2))
    m1 = c.decide(0.0, _unsigned(300.0))
    assert m1 == pytest.approx(-300.0) and c.mode == 'direction finding'   # assumes z > 0
    c.note_moved(0.0, m1)
    m2 = c.decide(1.0, _unsigned(600.0))                    # it was below focus: worse
    assert m2 == pytest.approx(600.0) and c.side == -1 and c.reversals == 1
    c.note_moved(1.0, m2)
    m3 = c.decide(2.0, _unsigned(1200.0))                   # worse again: second reversal
    assert m3 is None and c.state.startswith('paused')


def test_direction_finding_keeps_a_side_that_works():
    c = ZLockController(LockSettings(loop_gain=0.5, deadband_nm=30, min_interval_s=0))
    c.note_moved(0.0, c.decide(0.0, _unsigned(400.0)))
    m = c.decide(1.0, _unsigned(200.0))
    assert m == pytest.approx(-100.0) and c.reversals == 0
    c.note_moved(1.0, m)
    assert c.decide(2.0, _unsigned(20.0)) is None and c.state == 'locked'
