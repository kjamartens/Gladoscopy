"""SMLM z focus lock: fit z of single-molecule spots with a vectorial PSF, keep the sample in focus.

Meant for samples whose emitters sit at one known height -- DNA-PAINT nanorulers on the
coverslip are the reference case. Every analysed frame:

1. spots are detected and their ROIs cut (photons, from ``cameraOffset`` / ``electronsPerADU``);
2. the ROIs go to a fitting **subprocess** (``smlm_psf.fit_worker``), which fits each spot with
   vectorfit's vectorial PSF and the FOV-averaged Zernikes from ``psfFile``, once from above
   focus and once from below;
3. fitted spots from the last ``windowS`` seconds give a robust z estimate;
4. ``smlm_psf.controller`` decides whether to move, and the node moves the focus stage
   through the microscope owner thread (``shared_data.microscope_proxy()``).

Why a subprocess: ``vectorfit_py`` holds the GIL for the whole fit, so fitting on this node's
in-process thread would freeze the GUI. The node itself must stay in-process
(``__needsLiveCore__``) because it moves hardware.

No astigmatism needed, with a caveat: the PSF is then nearly symmetric in z, and only
spherical aberration and supercritical-angle fluorescence tell above from below. The
status overlay says whether the direction is currently known from the data ("signed") or
found by trial ("direction finding"); see ``smlm_psf/controller.py``.

The ``psfFile`` comes from ``scripts/estimate_psf_aberrations.py`` (a z-sweep movie of the
same kind of sample); see the user guide, ``docs/user-guide/focus-lock.md``.

Moves happen only while live mode or an MDA runs, never while the MDA itself steps z, and
never during replay (``__replayable__`` is False).
"""

import logging
import time

import numpy as np

from glados_pycromanager.autonomous.registry import register

_PKG = 'glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf'

POINTS_LAYER = 'Z-lock: spots'
TEXT_LAYER = 'Z-lock: status'

def __function_metadata__():
    return {
        "smlm_zfocus_lock": {
            "required_kwargs": [
                {"name": "psfFile", "description": "PSF calibration JSON from scripts/estimate_psf_aberrations.py",
                 "default": "C:/path/to/sweep_psf.json", "type": str},
            ],
            "optional_kwargs": [
                {"name": "lockEnabled", "description": "Move the stage (off = only measure z)",
                 "default": True, "type": bool},
                {"name": "targetZnm", "description": "Target emitter z (nm, model z; 0 = in focus)",
                 "default": 0.0, "type": float},
                {"name": "cameraOffset", "description": "Camera offset (ADU)",
                 "default": 100.0, "type": float},
                {"name": "electronsPerADU", "description": "Camera conversion (e-/ADU)",
                 "default": 1.0, "type": float},
                {"name": "detectionThreshold", "description": "Detection threshold (photons/px above bg)",
                 "default": 10.0, "type": float},
                {"name": "maxSpotsPerFrame", "description": "Brightest spots fitted per frame",
                 "default": 30, "type": int},
                {"name": "windowS", "description": "Spots from this many seconds form one z estimate",
                 "default": 2.0, "type": float},
                {"name": "minSpots", "description": "Spots needed before correcting",
                 "default": 20, "type": int},
                {"name": "loopGain", "description": "Fraction of the z error corrected per move",
                 "default": 0.5, "type": float},
                {"name": "deadbandNm", "description": "No move while |error| is below this (nm)",
                 "default": 30.0, "type": float},
                {"name": "maxStepNm", "description": "Largest single correction (nm)",
                 "default": 200.0, "type": float},
                {"name": "minIntervalS", "description": "Minimum time between moves (s)",
                 "default": 1.0, "type": float},
                {"name": "settleMs", "description": "Ignore spots for this long after a move (ms)",
                 "default": 300.0, "type": float},
                {"name": "maxCrlbZnm", "description": "Drop spots whose z CRLB exceeds this (nm)",
                 "default": 100.0, "type": float},
                {"name": "signThreshold", "description": "Summed dLL needed to trust the z sign",
                 "default": 6.0, "type": float},
                {"name": "zStage", "description": "Focus stage (empty = Micro-Manager focus device)",
                 "default": "", "type": str},
                {"name": "fitThreads", "description": "CPU threads for vectorfit",
                 "default": 4, "type": int},
            ],
            "help_string": ("Estimates the z of single-molecule spots (e.g. DNA-PAINT nanorulers) "
                            "with a vectorial PSF and moves the focus stage to keep them at the "
                            "target z. Needs a PSF file from scripts/estimate_psf_aberrations.py."),
            "display_name": "SMLM z focus lock (vectorial PSF)",
            "run_delay": 0,
            "visualise_delay": 200,
            "visualisation_type": "points",
            "input": [],
            "output": [],
            # Moves the focus stage from run(); a subprocess-isolated node gets no live
            # context. The fitting itself runs in this node's own worker process.
            "__needsLiveCore__": True,
            # Replay re-analyses frames on demand; that must never move the stage.
            "__replayable__": False,
            "__snapshot_attrs__": ["zlock_locs", "zlock_status"],
        }
    }


def _acquisition_has_z(shared_data) -> bool:
    """True while an MDA whose plan has a z axis runs (the MDA owns z then)."""
    try:
        from glados_pycromanager.GUI import utils
        dims = utils.getAcquisitionDimensions(shared_data)
    except Exception:                                    # noqa: BLE001 - be safe: assume it does
        return True
    return bool(dims) and 'z' in dims[0]


@register("SMLM_ZFocusLock.smlm_zfocus_lock")
class smlm_zfocus_lock:

    def __init__(self, core, **kwargs):
        self.zlock_locs = np.empty((0, 2))
        self.zlock_status = {'state': 'starting'}
        self.model = None
        self.error = None
        self._worker = None
        #: Swapped by tests for an inline worker.
        self._worker_factory = None
        self._batch_id = 0
        self._submitted = {}
        self._window = None
        self._ctrl = None
        self._pixel_warned = False
        self._points_capacity = 0
        self._points_styled = False
        self._text_styled = False
        self._text_color = None
        self._text_shown = None
        try:
            from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf.psf_file import load_psf
            path = str(kwargs.get('psfFile', '') or '').strip().strip('"')
            if not path:
                raise ValueError('no psfFile given')
            self.model = load_psf(path)
        except Exception as exc:                          # noqa: BLE001 - shown in the overlay
            self.error = f'PSF file: {exc}'
            logging.error('SMLM z focus lock: %s', self.error)
        if self.model is not None:
            try:
                from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import vf
                vf.import_vectorfit()
            except ImportError as exc:
                self.error = str(exc)
                logging.error('SMLM z focus lock: %s', exc)
        self.pxsizeum = (self.model.optics.pixel_size_nm / 1000.0) if self.model else 1.0

    # -- analysis ------------------------------------------------------------------------

    def _settings(self, kw):
        from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf.controller import LockSettings
        return LockSettings(
            target_nm=float(kw.get('targetZnm', 0.0)), loop_gain=float(kw.get('loopGain', 0.5)),
            deadband_nm=float(kw.get('deadbandNm', 30.0)), max_step_nm=float(kw.get('maxStepNm', 200.0)),
            min_interval_s=float(kw.get('minIntervalS', 1.0)),
            settle_s=float(kw.get('settleMs', 300.0)) / 1000.0,
            min_spots=int(kw.get('minSpots', 20)), window_s=float(kw.get('windowS', 2.0)),
            sign_threshold=float(kw.get('signThreshold', 6.0)),
            max_crlb_nm=float(kw.get('maxCrlbZnm', 100.0)))

    def _ensure_worker(self, kw):
        if self._worker is not None:
            return
        from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf.fit_worker import FitWorker
        factory = self._worker_factory or FitWorker
        self._worker = factory(self.model, n_threads=int(kw.get('fitThreads', 4)))
        self._worker.start()

    def run(self, image, metadata, shared_data, core, **kwargs):
        if self.error:
            self.zlock_status = {'state': 'error', 'error': self.error}
            return f'z-lock error: {self.error}'
        from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import controller, detection

        now = time.monotonic()
        settings = self._settings(kwargs)
        if self._ctrl is None:
            self._ctrl = controller.ZLockController(settings)
            self._window = controller.SpotWindow()
        self._ctrl.settings = settings
        self._check_pixel_size(metadata)
        self._ensure_worker(kwargs)

        for batch_id, packed, err in self._worker.poll():
            submitted_t, centres = self._submitted.pop(batch_id, (0.0, None))
            if err:
                logging.warning('SMLM z focus lock: fit failed: %s', err.strip().splitlines()[-1])
                continue
            if submitted_t < self._ctrl.settle_until:
                continue                                  # frame predates the last move
            keep = self._window.add(now, packed, settings, self.model.z_range_nm)
            if centres is not None and len(centres):
                px = self.model.optics.pixel_size_nm
                locs = np.stack([centres[:, 0] + packed['row_nm'] / px,
                                 centres[:, 1] + packed['col_nm'] / px], axis=1)
                self.zlock_locs = locs[keep]
        if self._worker.error:
            self.error = f'fit worker: {self._worker.error.strip().splitlines()[-1]}'
            self.zlock_status = {'state': 'error', 'error': self.error}
            return f'z-lock error: {self.error}'

        if not self._worker.busy and now >= self._ctrl.settle_until and image is not None:
            self._submit_frame(np.asarray(image), kwargs, now, detection)

        self._window.prune(now, settings.window_s)
        est = self._window.estimate(settings)
        may_move, reason = self._may_move(shared_data, kwargs)
        # decide() advances the direction-finding state, so only ask when a move may follow.
        move = self._ctrl.decide(now, est) if may_move else None
        if move is not None:
            self._move(shared_data, move, kwargs)
        self.zlock_status = self._status(est, None if may_move else reason)
        return self._status_line()

    def _submit_frame(self, image, kw, now, detection):
        optics = self.model.optics
        photons = detection.to_photons(image, float(kw.get('cameraOffset', 100.0)),
                                       float(kw.get('electronsPerADU', 1.0)))
        centres, _scores = detection.detect(
            photons, na=optics.na, wavelength_nm=optics.wavelength_nm,
            pixel_size_nm=optics.pixel_size_nm, threshold=float(kw.get('detectionThreshold', 10.0)),
            roi_size=self.model.roi_size, max_spots=int(kw.get('maxSpotsPerFrame', 30)))
        if not len(centres):
            return
        rois = detection.cut_rois(photons, centres, self.model.roi_size)
        self._batch_id += 1
        if self._worker.submit(self._batch_id, rois, centres, photons.shape):
            self._submitted[self._batch_id] = (now, centres)

    def _may_move(self, shared_data, kw):
        if not bool(kw.get('lockEnabled', True)):
            return False, 'measuring (lock off)'
        if shared_data is None:
            return False, 'measuring (no live core)'
        if not (getattr(shared_data, 'liveMode', False) or getattr(shared_data, 'mdaMode', False)):
            return False, 'measuring (no acquisition running)'
        if getattr(shared_data, 'mdaMode', False) and _acquisition_has_z(shared_data):
            return False, 'paused: the MDA steps z'
        return True, ''

    def _move(self, shared_data, move_model_nm, kw):
        dz_um = move_model_nm / self.model.z_per_stage / 1000.0
        proxy = None
        try:
            getter = getattr(shared_data, 'microscope_proxy', None)
            proxy = getter() if callable(getter) else shared_data.MILcore
            device = (str(kw.get('zStage', '') or '').strip()
                      or getattr(shared_data, '_defaultFocusDevice', None)
                      or proxy.get_focus_device())
            proxy.set_relative_position(device, dz_um)
        except Exception as exc:                          # noqa: BLE001 - keep the node alive
            logging.error('SMLM z focus lock: stage move of %+.3f um failed: %s', dz_um, exc)
            self._ctrl.note_failed(time.monotonic())
            return
        self._ctrl.note_moved(time.monotonic(), move_model_nm)
        self._window.clear()
        logging.info('SMLM z focus lock: moved %s by %+.3f um (model z %+.0f nm, %s)',
                     device, dz_um, move_model_nm, self._ctrl.mode)

    def _check_pixel_size(self, metadata):
        if self._pixel_warned or not isinstance(metadata, dict):
            return
        value = metadata.get('PixelSize_um')
        try:
            value = float(value)
        except (TypeError, ValueError):
            return
        expected = self.model.optics.pixel_size_nm / 1000.0
        if value > 0 and abs(value - expected) > 0.02 * expected:
            logging.warning('SMLM z focus lock: the camera reports %.4f um pixels but %s was '
                            'calibrated at %.4f um; z estimates will be off',
                            value, 'the PSF file', expected)
            self._pixel_warned = True

    def _status(self, est, hold_reason):
        ctrl = self._ctrl
        return {
            'state': hold_reason or ctrl.state, 'lock_state': ctrl.state, 'mode': ctrl.mode,
            'n': int(est.n), 'evidence': float(est.evidence),
            'z_signed': float(est.z_signed), 'z_abs': float(est.z_abs), 'sigma': float(est.sigma),
            'target': float(ctrl.settings.target_nm), 'min_spots': int(ctrl.settings.min_spots),
            'last_move_um': ctrl.last_move_nm / self.model.z_per_stage / 1000.0,
            'total_move_um': ctrl.total_moved_nm / self.model.z_per_stage / 1000.0,
            'n_moves': int(ctrl.n_moves), 'reversals': int(ctrl.reversals),
        }

    def _status_line(self):
        s = self.zlock_status
        z = s['z_signed'] if np.isfinite(s.get('z_signed', np.nan)) else s.get('z_abs', np.nan)
        return f"z-lock {s['state']}: z {z:+.0f} nm (n={s['n']}), {s['n_moves']} moves"

    def end(self, core, **kwargs):
        if self._worker is not None:
            try:
                self._worker.stop()
            finally:
                self._worker = None
        return None

    # -- visualisation -------------------------------------------------------------------

    def visualise_init(self):
        scale = [self.pxsizeum, self.pxsizeum]
        return [
            {'name': POINTS_LAYER, 'type': 'points', 'placement': 'overlay', 'scale': scale},
            {'name': TEXT_LAYER, 'type': 'points', 'placement': 'overlay', 'scale': scale},
        ]

    def visualise(self, image, metadata, core, napariLayer, **kwargs):
        try:
            points = napariLayer[POINTS_LAYER]
            self._style_points(points)
            self._push_points(points, np.asarray(self.zlock_locs, float).reshape(-1, 2))
        except Exception:                                 # noqa: BLE001 - never break the overlay
            logging.debug('SMLM z focus lock: points update failed', exc_info=True)
        try:
            self._show_text(napariLayer[TEXT_LAYER])
        except Exception:                                 # noqa: BLE001
            logging.debug('SMLM z focus lock: text update failed', exc_info=True)
        return napariLayer

    def _push_points(self, points, coords):
        # Same fixed-capacity buffer as pSMLM_live._push_points (napari's async slicing
        # races a changing point count).
        from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.pSMLM_live import pSMLM_live
        pSMLM_live._push_points(self, points, coords)

    def _style_points(self, points):
        if self._points_styled:
            return
        for name, value in (('current_symbol', 'square'), ('current_size', 9),
                            ('current_face_color', [0, 0, 0, 0]),
                            ('current_border_color', 'cyan'), ('current_edge_color', 'cyan'),
                            ('current_border_width', 0.08), ('current_edge_width', 0.08)):
            try:
                setattr(points, name, value)
            except (AttributeError, ValueError, KeyError):
                pass
        self._points_styled = True

    def _status_text(self):
        s = self.zlock_status or {}
        state = s.get('state', 'starting')
        if state == 'error':
            return f"Z-lock ERROR\n{s.get('error', '?')}"
        z = s.get('z_signed', np.nan)
        if np.isfinite(z):
            zline = f"z = {z:+.0f} +- {s.get('sigma', np.nan):.0f} nm (n={s.get('n', 0)})"
        elif np.isfinite(s.get('z_abs', np.nan)):
            zline = f"|z| = {s['z_abs']:.0f} +- {s.get('sigma', np.nan):.0f} nm (n={s.get('n', 0)})"
        else:
            zline = f"z = ? (n={s.get('n', 0)})"
        direction = ('signed' if np.isfinite(z) else 'direction finding') \
            + f" (evidence {s.get('evidence', 0.0):+.1f})"
        return (f"Z-lock: {state}\n{zline}, target {s.get('target', 0.0):+.0f} nm\n"
                f"direction: {direction}\n"
                f"moves {s.get('n_moves', 0)}: last {s.get('last_move_um', 0.0):+.3f} um, "
                f"total {s.get('total_move_um', 0.0):+.3f} um")

    def _show_text(self, layer):
        if not self._text_styled:
            layer.data = np.zeros((1, 2))
            for name, value in (('size', 1), ('face_color', [0, 0, 0, 0]), ('border_color', [0, 0, 0, 0]),
                                ('edge_color', [0, 0, 0, 0]), ('border_width', 0), ('edge_width', 0)):
                try:
                    setattr(layer, name, value)
                except (AttributeError, ValueError, KeyError):
                    pass
            self._text_styled = True
        text = self._status_text()
        state = (self.zlock_status or {}).get('state', '')
        color = ('red' if state in ('error', 'move failed') or state.startswith('paused')
                 else 'lime' if state == 'locked' else 'yellow')
        if color != self._text_color:
            layer.features = {'label': [text]}
            layer.text = {'string': '{label}', 'color': color, 'size': 10, 'anchor': 'upper_left'}
            self._text_color, self._text_shown = color, text
        elif text != self._text_shown:
            layer.features = {'label': [text]}
            layer.refresh_text()
            self._text_shown = text
