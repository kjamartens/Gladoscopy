"""The vectorfit_py adapter (smlm_psf/vf.py): theta workaround, conventions, two-branch fits.

Spots are simulated with vectorfit's own model (vf.mu_at) plus Poisson noise, so these pin
the adapter's conventions rather than the physics. ~15 s.
"""

import numpy as np
import pytest

pytest.importorskip('vectorfit_py')

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import detection, vf  # noqa: E402
from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf.psf_file import Optics  # noqa: E402

#: (2,-2), (2,0), (2,2), (3,-1), (3,1), (4,0) in nm RMS.
COEFS = [10.0, 0.0, -5.0, 15.0, 0.0, 40.0]


@pytest.fixture(scope='module')
def setup():
    optics = Optics(na=1.45, wavelength_nm=670, n_med=1.33, n_cov=1.52, n_imm=1.515, pixel_size_nm=100)
    return vf.FitSetup(optics, roi_size=13, frame_shape=(64, 64), n_threads=4)


def _theta(count, **cols):
    theta = np.zeros((count, vf.N_PARAMS))
    theta[:, vf.COL_N] = 2000.0
    theta[:, vf.COL_BG] = 10.0
    for name, value in cols.items():
        theta[:, getattr(vf, f'COL_{name.upper()}')] = value
    return theta


def test_mu_at_follows_the_written_theta(setup):
    theta = _theta(3, z=[0.0, 500.0, 0.0], n=[2000.0, 2000.0, 4000.0], bg=0.0)
    mu = vf.mu_at(setup, vf.full_theta(theta, COEFS), np.full((3, 2), 20))
    assert mu.shape == (3, 13, 13)
    assert not np.allclose(mu[0], mu[1])                 # z reached the model
    np.testing.assert_allclose(mu[2], 2 * mu[0], rtol=1e-9)


def test_theta_columns_map_to_rows_then_columns(setup):
    """vectorfit's "x" is the numpy row: theta[:, 0] moves the spot down, [:, 1] right."""
    theta = _theta(2, bg=0.0)
    theta[0, vf.COL_ROW] = 200.0
    theta[1, vf.COL_COL] = 200.0
    mu = vf.mu_at(setup, vf.full_theta(theta, np.zeros(6)), np.full((2, 2), 20))
    r, c = np.mgrid[0:13, 0:13]

    def centroid(m):
        return (m * r).sum() / m.sum(), (m * c).sum() / m.sum()

    row0, col0 = centroid(mu[0])
    row1, col1 = centroid(mu[1])
    assert row0 > 7.3 and abs(col0 - 6) < 0.05
    assert col1 > 7.3 and abs(row1 - 6) < 0.05


def test_two_branch_fit_recovers_position_and_side(setup):
    rng = np.random.default_rng(0)
    n = 24
    truth = _theta(n, z=np.repeat([-450.0, -200.0, 200.0, 450.0], 6))
    truth[:, vf.COL_ROW] = rng.uniform(-40, 40, n)
    truth[:, vf.COL_COL] = rng.uniform(-40, 40, n)
    truth[:, vf.COL_N] = 3000.0
    centres = np.full((n, 2), 20)
    data = rng.poisson(vf.mu_at(setup, vf.full_theta(truth, COEFS), centres)).astype(float)

    res = vf.fit_two_branch(setup, data, centres, COEFS)

    side_ok = np.sign(res.delta_ll) == np.sign(truth[:, vf.COL_Z])
    assert side_ok.mean() >= 0.85
    z_best = np.where(res.delta_ll >= 0, res.z_pos, res.z_neg)
    assert np.median(np.abs(z_best - truth[:, vf.COL_Z])[side_ok]) < 40
    assert np.median(np.abs(res.best.theta[:, vf.COL_ROW] - truth[:, vf.COL_ROW])) < 20
    assert res.best.converged.mean() > 0.9
    assert np.all(np.isfinite(res.best.crlb[:, vf.COL_Z]))


def test_empty_batches_fit_to_empty_results(setup):
    res = vf.fit_two_branch(setup, np.empty((0, 13, 13)), np.empty((0, 2), int), COEFS)
    assert len(res.delta_ll) == 0 and len(res.best) == 0


def test_detection_finds_isolated_spots_and_drops_touching_pairs(setup):
    rng = np.random.default_rng(3)
    centres = np.array([[15, 15], [15, 45], [45, 30], [50, 50], [50, 55]])
    mu = vf.mu_at(setup, vf.full_theta(_theta(5, bg=0.0, n=3000.0), COEFS), centres)
    frame = detection.paste_spots(np.full((64, 64), 10.0), centres, mu)
    found, _ = detection.detect(rng.poisson(frame).astype(float), na=1.45, wavelength_nm=670,
                                pixel_size_nm=100, threshold=5, roi_size=13)
    found = {tuple(c) for c in found}
    for c in [(15, 15), (15, 45), (45, 30)]:
        assert any(abs(f[0] - c[0]) <= 1 and abs(f[1] - c[1]) <= 1 for f in found), c
    assert not any(f[0] >= 48 and f[1] >= 48 for f in found)   # the overlapping pair


def test_unsupported_roi_size_is_rejected():
    with pytest.raises(ValueError, match='ROI size'):
        vf.FitSetup(Optics(), roi_size=11)
