"""Zernike retrieval from a synthetic z sweep, and the standalone script end to end.

The sweep is simulated with vectorfit's own model (known Zernikes, a stage that moves z
the "wrong" way and an offset focus) and the retrieval must recover all of it. The slowest
file in the SMLM set: ~1.5 min on an 8-core laptop.
"""

import json

import numpy as np
import pytest

pytest.importorskip('vectorfit_py')

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import (  # noqa: E402
    aberration_retrieval as ar, movie_io, psf_file, simulate)

OPTICS = psf_file.Optics(na=1.45, wavelength_nm=670, n_med=1.33, n_cov=1.52, n_imm=1.515,
                         pixel_size_nm=100)
#: (2,-2), (2,0), (2,2), (3,-1), (3,1), (4,0) in nm RMS; no deliberate astigmatism.
TRUE = np.array([15.0, 0.0, -10.0, 20.0, -10.0, 40.0])
LEVELS = np.arange(-600, 601, 200)
FRAMES_PER_STEP = 3
STAGE_OFFSET = 5000.0            # the stage's own coordinate of focus


@pytest.fixture(scope='module')
def sweep():
    frames, stage = simulate.simulate_sweep(
        OPTICS, TRUE, frame_shape=(96, 96), stage_levels_nm=LEVELS,
        frames_per_step=FRAMES_PER_STEP, spots_per_frame=12, z_per_stage=-1.0,
        photons=3000, bg=10, seed=1)
    return frames, stage + STAGE_OFFSET


def test_retrieval_recovers_zernikes_slope_and_focus(sweep):
    frames, stage = sweep
    movie = movie_io.Movie(len(frames), frames.shape[1:], stage, 'synthetic', lambda i: frames[i])
    settings = ar.RetrievalSettings(threshold=5, max_spots=250, global_subset=250, n_outer=5)
    spots = ar.collect_spots(movie, OPTICS, 100.0, 1.0, settings, log=lambda m: None)
    assert len(spots) >= 200

    result = ar.estimate_aberrations(spots, OPTICS, settings, log=lambda m: None)

    est = np.asarray(result.model.coefs_nm)
    fitted = [0, 2, 3, 4, 5]
    assert est[1] == 0.0                                  # defocus is never fitted
    np.testing.assert_allclose(est[fitted], TRUE[fitted], atol=6.0)
    assert result.model.z_per_stage == pytest.approx(-1.0, abs=0.05)
    assert result.model.z_focus_stage_nm == pytest.approx(STAGE_OFFSET, abs=50)
    assert result.model.stats['z_vs_stage_residual_nm'] < 60
    curves = result.model.curves
    assert len(curves['z_nm']) == len(curves['crlb_z_nm']) == len(curves['sign_dll'])
    assert np.nanmin(curves['crlb_z_nm']) > 0


def test_script_round_trip_writes_a_loadable_psf_and_report(sweep, tmp_path, capsys):
    tifffile = pytest.importorskip('tifffile')
    from scripts import estimate_psf_aberrations as script

    frames, _stage = sweep
    movie = tmp_path / 'sweep.tif'
    tifffile.imwrite(movie, frames)
    out = tmp_path / 'psf.json'

    rc = script.main([str(movie), '--out', str(out), '--pixel-size-nm', '100', '--na', '1.45',
                      '--wavelength-nm', '670', '--offset', '100', '--e-per-adu', '1',
                      '--z-start-nm', str(LEVELS[0] + STAGE_OFFSET), '--z-step-nm', '200',
                      '--frames-per-step', str(FRAMES_PER_STEP), '--threshold', '5',
                      '--max-spots', '80', '--outer-iters', '2', '--bead-diameter-nm', '0'])

    assert rc == 0
    printed = capsys.readouterr().out
    assert 'mlambda' in printed                          # coefficients also in milli-wavelengths
    assert 'bead) diameter: 0 nm (given' in printed
    model = psf_file.load_psf(out)
    assert model.optics.pixel_size_nm == 100
    assert model.camera == {'offset_adu': 100.0, 'electrons_per_adu': 1.0}
    assert json.loads(out.read_text())['format'] == psf_file.FORMAT
    assert (tmp_path / 'psf_report.png').stat().st_size > 10_000
    assert model.stats['bead_diameter_nm'] == 0.0 and not model.stats['bead_diameter_fitted']


def test_milli_lambda_and_bead_argument():
    from scripts import estimate_psf_aberrations as script

    assert script.milli_lambda(56.0, 560.0) == pytest.approx(100.0)
    assert script._bead_arg('fit') is None and script._bead_arg('Auto') is None
    assert script._bead_arg('200') == 200.0
    with pytest.raises(Exception):
        script._bead_arg('-5')
