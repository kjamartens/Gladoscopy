"""The bead-aware spot model of the Zernike retrieval (``smlm_psf/stack_model.py``).

A calibration sweep of 350 nm beads, fitted with a point-emitter model, put every spot near
focus ~300 nm away from it and the Zernikes never moved off zero. These pin that the
model reproduces vectorfit for a point, convolves a bead correctly, fits spots, and that the
retrieval recovers a bead's diameter together with the Zernikes. ~1 min in total.
"""

import numpy as np
import pytest

pytest.importorskip('vectorfit_py')

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import (  # noqa: E402
    aberration_retrieval as ar, psf_file, stack_model as sm, vf)

OPTICS = psf_file.Optics(na=1.35, wavelength_nm=560, n_med=1.51, n_cov=1.52, n_imm=1.515,
                         pixel_size_nm=78)
COEFS = np.array([0.0, 0.0, -15.0, 20.0, 0.0, 20.0])
SETUP = vf.FitSetup(OPTICS, 13, (256, 256), (-1000.0, 1000.0))


@pytest.fixture(scope='module')
def point_model():
    return sm.StackModel(SETUP, COEFS, 0.0)


def test_point_model_matches_vectorfit(point_model):
    theta = np.array([[0, 0, 0, 5000, 10], [30, -20, 400, 5000, 10], [-35, 25, -700, 5000, 10]], float)
    ours = point_model.mu(theta)
    ref = vf.mu_at(SETUP, vf.full_theta(theta, COEFS), np.full((3, 2), 100))
    for a, b in zip(ours, ref):
        assert np.abs(a - b).max() < 0.01 * b.max()


def test_roi27_pupil_sampling_is_converged():
    """Vermeer's 38 pupil samples for a 27 px ROI were 11 % off at 800 nm defocus."""
    z = np.array([800.0])
    crop = (slice(None), slice(7, 20), slice(7, 20))
    big = vf.psf_stack(vf.FitSetup(OPTICS, 27, (256, 256)), np.zeros(6), z)[crop]
    ref = vf.psf_stack(vf.FitSetup(OPTICS, 27, (256, 256), n_pupil=102), np.zeros(6), z)[crop]
    assert np.abs(big - ref).max() < 0.03 * ref.max()


def test_jacobian_matches_finite_differences(point_model):
    theta = np.array([[20.0, -10.0, 300.0, 4000.0, 12.0]])
    _, jac = point_model.mu(theta, jacobian=True)
    steps = [0.5, 0.5, 0.5, 1.0, 0.01]
    for p, h in enumerate(steps):
        up, down = theta.copy(), theta.copy()
        up[0, p] += h
        down[0, p] -= h
        fd = (point_model.mu(up) - point_model.mu(down))[0] / (2 * h)
        assert np.abs(jac[0, p] - fd).max() < 0.02 * np.abs(fd).max() + 1e-9, p


def test_bead_convolution_conserves_flux_and_widens_the_focus():
    stack = vf.psf_stack(vf.FitSetup(OPTICS, 27, (256, 256)), np.zeros(6),
                         np.arange(-600.0, 601.0, 10.0))
    bead = sm.convolve_bead(stack, 10.0, OPTICS.pixel_size_nm, 300.0)
    np.testing.assert_allclose(bead.sum(axis=(1, 2))[20:-20], stack.sum(axis=(1, 2))[20:-20], rtol=0.01)
    focus = len(stack) // 2
    assert bead[focus].max() < 0.8 * stack[focus].max()
    assert sm.convolve_bead(stack, 10.0, OPTICS.pixel_size_nm, 0.0) is stack


def _simulate(model, theta, seed):
    return np.random.default_rng(seed).poisson(model.mu(theta)).astype(float)


def test_fit_spots_recovers_bead_spots():
    model = sm.StackModel(SETUP, COEFS, 300.0)
    rng = np.random.default_rng(3)
    k = 60
    truth = np.column_stack([rng.uniform(-30, 30, k), rng.uniform(-30, 30, k),
                             rng.choice([-600.0, -300.0, 300.0, 600.0], k),
                             np.full(k, 5000.0), np.full(k, 10.0)])
    data = _simulate(model, truth, 4)
    fit = sm.fit_spots(model, data, sm.initial_theta(model, data, truth[:, 2] + 80.0))
    assert fit.converged.mean() > 0.95
    assert np.median(np.abs(fit.theta[:, 2] - truth[:, 2])) < 25
    assert np.median(np.abs(fit.theta[:, :2] - truth[:, :2])) < 10
    assert np.median(ar.deviance_per_pixel(data, fit.mu)) < 1.3


def test_retrieval_recovers_bead_diameter_zernikes_and_stage_line():
    """A bead sweep (one spot set per stage step, like a 1-frame-per-step movie)."""
    true_bead, focus, slope = 300.0, 2000.0, -1.0
    model = sm.StackModel(SETUP, COEFS, true_bead)
    rng = np.random.default_rng(5)
    levels = np.arange(-800.0, 801.0, 100.0)
    per_level = 18
    stage = np.repeat(levels + focus, per_level)
    k = len(stage)
    truth = np.column_stack([rng.uniform(-35, 35, k), rng.uniform(-35, 35, k),
                             slope * (stage - focus), rng.uniform(3000, 6000, k), np.full(k, 12.0)])
    rois = _simulate(model, truth, 6)
    spots = ar.SpotSet(rois, rng.integers(20, 230, (k, 2)), np.arange(k), stage, (256, 256))
    settings = ar.RetrievalSettings(bead_scan_nm=(0.0, 200.0, 400.0), n_outer=5,
                                    global_subset=300)

    result = ar.estimate_aberrations(spots, OPTICS, settings, log=lambda m: None)

    stats = result.model.stats
    assert stats['bead_diameter_fitted']
    assert stats['bead_diameter_nm'] == pytest.approx(true_bead, abs=40)
    fitted = [0, 2, 3, 4, 5]
    np.testing.assert_allclose(np.asarray(result.model.coefs_nm)[fitted], COEFS[fitted], atol=6)
    assert result.model.z_per_stage == pytest.approx(slope, abs=0.05)
    assert result.model.z_focus_stage_nm == pytest.approx(focus, abs=40)
    assert stats['z_vs_stage_residual_nm'] < 40
    assert stats['median_deviance_per_px'] < 1.3
