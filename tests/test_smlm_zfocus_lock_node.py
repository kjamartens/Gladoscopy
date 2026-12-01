"""The SMLM z focus lock RT node, closed loop against a simulated stage.

Frames are simulated with vectorfit's model at the z the fake stage currently puts the
sample at; the node fits them (inline worker, no subprocess) and moves the fake stage.
The real fitting subprocess is covered by the `slow` test at the end.
"""

import time

import numpy as np
import pytest

pytest.importorskip('vectorfit_py')

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis import SMLM_ZFocusLock as node_mod  # noqa: E402
from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import (  # noqa: E402
    psf_file, simulate, vf)
from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf.fit_worker import FitWorker  # noqa: E402

OPTICS = psf_file.Optics(na=1.45, wavelength_nm=670, n_med=1.33, n_cov=1.52, n_imm=1.515,
                         pixel_size_nm=100)
COEFS = [10.0, 0.0, -5.0, 15.0, 0.0, 40.0]
#: The calibration found the stage moves model z the opposite way (as in the retrieval test).
Z_PER_STAGE = -1.0
FOCUS_STAGE_NM = 0.0

KW = dict(lockEnabled=True, targetZnm=0.0, cameraOffset=100.0, electronsPerADU=1.0,
          detectionThreshold=5.0, maxSpotsPerFrame=12, windowS=100.0, minSpots=8,
          loopGain=0.7, deadbandNm=40.0, maxStepNm=300.0, minIntervalS=0.0, settleMs=0.0,
          maxCrlbZnm=100.0, signThreshold=6.0, zStage='', fitThreads=4)


@pytest.fixture(scope='module')
def psf_path(tmp_path_factory):
    model = psf_file.PsfModel(optics=OPTICS, roi_size=13, coefs_nm=COEFS,
                              z_per_stage=Z_PER_STAGE, z_focus_stage_nm=FOCUS_STAGE_NM)
    return str(psf_file.save_psf(tmp_path_factory.mktemp('psf') / 'psf.json', model))


class FakeProxy:
    def __init__(self, stage_nm):
        self.stage_nm = stage_nm
        self.moves = []

    def get_focus_device(self):
        return 'ZStage'

    def set_relative_position(self, device, dz_um):
        self.moves.append((device, dz_um))
        self.stage_nm += dz_um * 1000.0


class FakeShared:
    def __init__(self, stage_nm, live=True, mda=False):
        self.liveMode = live
        self.mdaMode = mda
        self._defaultFocusDevice = None
        self.proxy = FakeProxy(stage_nm)

    def microscope_proxy(self, priority=None):
        return self.proxy


def _inline(model, n_threads=4):
    return FitWorker(model, n_threads=n_threads, inline=True)


def _make_node(psf_path, **overrides):
    kw = {**KW, 'psfFile': psf_path, **overrides}
    node = node_mod.smlm_zfocus_lock(None, **kw)
    node._worker_factory = _inline
    return node, kw


def _drive(node, kw, shared, n_frames, seed=0):
    rng = np.random.default_rng(seed)
    setup = vf.FitSetup(OPTICS, 13, (96, 96), n_threads=4)
    for _ in range(n_frames):
        z_model = Z_PER_STAGE * (shared.proxy.stage_nm - FOCUS_STAGE_NM)
        frame, _c, _t = simulate.simulate_frame(setup, COEFS, z_model, rng, n_spots=12)
        node.run(frame, {'PixelSize_um': 0.1}, shared, None, **kw)
    return Z_PER_STAGE * (shared.proxy.stage_nm - FOCUS_STAGE_NM)


def test_metadata_contract():
    entry = node_mod.__function_metadata__()['smlm_zfocus_lock']
    assert entry['__needsLiveCore__'] is True
    assert entry['__replayable__'] is False
    assert entry['__snapshot_attrs__'] == ['zlock_locs', 'zlock_status']
    names = [k['name'] for k in entry['required_kwargs'] + entry['optional_kwargs']]
    assert names[0] == 'psfFile' and len(names) == len(set(names))


def test_lock_brings_a_defocused_sample_back_into_focus(psf_path):
    t0 = time.perf_counter()
    node, kw = _make_node(psf_path)
    shared = FakeShared(stage_nm=-400.0)          # model z = +400 nm
    z_final = _drive(node, kw, shared, n_frames=14)
    moves = shared.proxy.moves
    assert moves, node.zlock_status
    assert moves[0][0] == 'ZStage'
    assert moves[0][1] > 0                        # model z must fall; z_per_stage < 0
    assert all(abs(dz) <= 0.3 + 1e-9 for _d, dz in moves)
    assert abs(z_final) < 80, (z_final, moves, node.zlock_status)
    # Near focus the PSF is almost symmetric, so the lock may end in direction finding.
    assert node.zlock_status['mode'] in ('signed', 'direction finding')
    assert len(node.zlock_locs) > 0
    print(f'closed loop: {len(moves)} moves, final z {z_final:+.0f} nm, '
          f'{time.perf_counter() - t0:.1f} s')


@pytest.mark.parametrize('case', ['lock off', 'not live', 'mda steps z'])
def test_no_move_when_not_allowed(psf_path, monkeypatch, case):
    overrides = {'lockEnabled': False} if case == 'lock off' else {}
    node, kw = _make_node(psf_path, **overrides)
    shared = FakeShared(stage_nm=-400.0, live=(case != 'not live'), mda=(case == 'mda steps z'))
    if case == 'mda steps z':
        shared.liveMode = False
        monkeypatch.setattr(node_mod, '_acquisition_has_z', lambda sd: True)
    _drive(node, kw, shared, n_frames=3)
    assert shared.proxy.moves == []
    assert node.zlock_status['state'].startswith(('measuring', 'paused'))
    status = node.zlock_status
    assert status['n'] > 0                        # still measuring z
    # 400 nm out, spherical aberration makes the side clear: a signed estimate.
    assert status['evidence'] > KW['signThreshold']
    assert status['z_signed'] == pytest.approx(400, abs=60)


def test_settling_discards_frames_taken_before_a_move(psf_path):
    node, kw = _make_node(psf_path, settleMs=60_000.0)
    shared = FakeShared(stage_nm=-400.0)
    _drive(node, kw, shared, n_frames=4)
    assert len(shared.proxy.moves) == 1           # then settling for a minute
    assert node.zlock_status['n'] == 0


def test_a_bad_psf_file_reports_instead_of_raising(tmp_path):
    node = node_mod.smlm_zfocus_lock(None, psfFile=str(tmp_path / 'missing.json'))
    status = node.run(np.zeros((32, 32), np.uint16), {}, FakeShared(0.0), None,
                      **{**KW, 'psfFile': str(tmp_path / 'missing.json')})
    assert 'error' in status and node.zlock_status['state'] == 'error'


class _FakeLayer:
    def __init__(self):
        self.data = np.zeros((0, 2))
        self.selected_data = set()

    def refresh_text(self):
        pass


class _FakeGroup(dict):
    def __missing__(self, key):
        self[key] = _FakeLayer()
        return self[key]


def test_visualise_shows_spots_and_status(psf_path):
    node, kw = _make_node(psf_path)
    _drive(node, kw, FakeShared(stage_nm=-300.0), n_frames=2)
    group = _FakeGroup()
    node.visualise(None, {}, None, group)
    points = group[node_mod.POINTS_LAYER]
    assert points.shown.sum() == len(node.zlock_locs) > 0
    text = group[node_mod.TEXT_LAYER].features['label'][0]
    assert text.startswith('Z-lock:') and 'nm' in text
    assert [s['name'] for s in node.visualise_init()] == [node_mod.POINTS_LAYER, node_mod.TEXT_LAYER]


@pytest.mark.slow
def test_real_worker_subprocess_fits_a_batch(psf_path):
    model = psf_file.load_psf(psf_path)
    rng = np.random.default_rng(4)
    setup = vf.FitSetup(OPTICS, 13, (96, 96), n_threads=2)
    frame, centres, _t = simulate.simulate_frame(setup, COEFS, 300.0, rng, n_spots=6)
    from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import detection
    photons = detection.to_photons(frame, 100, 1.0)
    rois = detection.cut_rois(photons, centres, 13)

    worker = FitWorker(model, n_threads=2)
    worker.start()
    try:
        deadline = time.monotonic() + 120
        while not worker.ready and not worker.error and time.monotonic() < deadline:
            worker.poll()
            time.sleep(0.1)
        assert worker.ready, worker.error
        assert worker.submit(1, rois, centres, photons.shape)
        assert not worker.submit(2, rois, centres, photons.shape)   # one batch in flight
        results = []
        while not results and time.monotonic() < deadline:
            results = worker.poll()
            time.sleep(0.05)
        (batch_id, packed, err), = results
        assert batch_id == 1 and err is None
        assert np.nanmedian(packed['z_pos']) == pytest.approx(300, abs=60)
    finally:
        worker.stop()
    assert not worker.alive()
