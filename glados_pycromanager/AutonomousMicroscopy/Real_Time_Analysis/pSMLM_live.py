"""pSMLM live: phasor SMLM with switchable localization overlay, SR render and NeNA/FRC.

One node for what used to be `pSMLM_live` ("pSMLM live + SR") and
`pSMLM_live_precision` ("pSMLM live + NeNA/FRC"). Three checkboxes decide what it
does, and each one's settings only show in the parameter panel while it is ticked
(`visible_if`, see docs/developer/rt-analysis-parameters.md section 5):

- **showLocalizations**: red rings on the frame they were found in;
- **srRender**: a super-resolution render beside the frame;
- **nenaFrc**: a live NeNA precision / FRC resolution readout and an "enough
  localizations" stop flag, as a text overlay.

The analysed-frame layer is always there. The three toggles are `restart_on_change`:
they decide which napari layers exist, which is fixed when the node starts, so the RT
panel restarts a running analysis when one is flipped. They are therefore read once,
in `__init__`. User-facing documentation is `pSMLM_live.md` next to this file (the RT
panel's Help button).

Design notes kept from the two original nodes:

1. **Several layers from one node.** `visualise_init()` returns a list of layer specs,
   and `visualise()` receives a group it addresses by name.

2. **The analysed frame, not the newest one.** The localizations belong to the frame the
   analysis last finished, so they are drawn on that frame (its own layer) rather than on
   the live layer, which has moved on. `visualise()` already receives that frame as its
   `image` argument, so this costs no snapshot attribute.

3. **The SR canvas lives in the main process, not `run()`.** It is the frame upsampled
   10x per axis (100 MB at 512x512, 400 MB at 1024x1024), far too big to ship per frame.
   Every analysed frame's localizations reach the main process through
   `snapshot_received()`, which AnalysisClass calls before the visualisation drop gate, so
   the render gets every analysed frame rather than only the ones that are displayed (the
   visualisation runs at ~10 fps and drops payloads while the GUI thread is busy).
   `visualise()` stamps whatever has arrived since its last call, on the GUI thread, and
   refreshes the panel in place on a `SR_REFRESH_INTERVAL_S` timer. Replaying a frame
   stamps nothing, so scrubbing cannot double-count; the SR panel does not rewind.

4. **NeNA/FRC stays out of the frame path.** The estimator is `IncrementalNeNAFRC`
   (`AutonomousMicroscopy/exploration_nena_frc/nena_frc_live.py`). `run()` only appends the
   frame's localizations (in nm) to a pending buffer; every `updateEveryNFrames` analysed
   frames a background thread in the node's subprocess folds them in (the numba kernels
   release the GIL) and publishes a small `precision_status` dict. The stop criterion is
   ``locs > 2.71 / (M * 3 * pi) / NeNA_um^2 * w_um * h_um``, reported only. NeNA pairs
   localizations in consecutive camera frames (`ImageNumber`, else the `time` axis); a
   frame number going backwards is renumbered and keeps accumulating, or restarts the
   estimator with `restartOnFrameReset`. With AIM on (point 5) the main process feeds the
   estimator instead: every frame as soon as AIM has seen it, corrected by AIM's drift
   estimate at that moment (none until AIM has matched a segment, so those go in raw).
   AIM never holds NeNA/FRC back; the estimator is additive, so a frame's correction is
   not revised later.

5. **Optional AIM drift correction of the SR render, XY only** (`aimDrift`;
   `smlm_drift/aim.py`, adapted from Picasso). `snapshot_received()` feeds a `LiveAIM`
   that scores each completed segment of `aimSegmentation` camera frames against the
   first. A localization is stamped at its drift-corrected position; while its frame's
   drift is still extrapolated (roughly the last 1.5 segments) that stamp is provisional:
   it is subtracted and stamped again whenever the estimate changes, and becomes final
   once the next segment has been scored. The frame, localization and NeNA/FRC layers are
   not drift corrected.
"""

import collections
import logging
import re
import math
import threading
import time

import numpy as np

from glados_pycromanager.autonomous.registry import register

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_drift.aim import LiveAIM

from .pSMLM import getLocalizationList, getLocalPeaks_bspline, getLocalPeaks_rawIm

#: Linear upsampling factor of the super-resolution render.
SR_UPSAMPLING = 10

#: Half-width, in SR pixels, of the Gaussian stamped per localization.
SR_KERNEL_RADIUS = 3

#: Smallest points buffer. The buffer only ever grows (see _push_points), so this
#: is just the size below which growing is not worth the churn.
MIN_POINTS_CAPACITY = 64

#: Minimum wall-clock gap between two refreshes of the super-resolution panel.
#: The canvas is the frame upsampled 10x per axis -- 26 MB at a 256x256 camera,
#: 100 MB at 512, 400 MB at 1024 -- and handing it to napari re-slices it and
#: re-uploads it to the GPU. It is a *cumulative* reconstruction, so nothing is
#: lost by refreshing it on a timer instead of once per analysed frame. Before
#: this, the full array went to napari ~10x/s on the GUI thread.
SR_REFRESH_INTERVAL_S = 0.5

#: Pixel size assumed for the AIM distances when none is known. Picasso's own defaults
#: (20/130 and 60/130 px) are the nm defaults here at this pixel size.
AIM_FALLBACK_PIXEL_NM = 130.0

#: Layer names.
FRAME_LAYER = 'pSMLM: analysed frame'
POINTS_LAYER = 'pSMLM: localizations'
SR_LAYER = 'pSMLM: SR render'
PRECISION_LAYER = 'pSMLM: NeNA / FRC'
DEBUG_LAYER = 'pSMLM: debug'

#: With debugInfo on: seconds between two INFO log lines summarising the debug readout.
DEBUG_LOG_INTERVAL_S = 5.0

#: Readout lines longer than this are wrapped after "; " or ", ".
DEBUG_WRAP_CHARS = 90

#: Draws after which an SR render that has received nothing logs a warning.
NO_FEED_WARNING_AFTER_DRAWS = 20

#: AIM: localizations the reference must hold before segments are matched against it
#: (segments are pooled into it until then).
AIM_MIN_REFERENCE_LOCS = 1000

#: AIM: default of the aimMinSigma setting -- how many Poisson standard deviations a
#: segment's best shift must beat the score map's median (the chance level) by. 0 turns
#: the test off (the user's choice: 5 rejected real DNA-PAINT matches). A shift must
#: always line up at least AIM_MIN_MATCHES localizations.
AIM_DEFAULT_MIN_SIGMA = 0.0

#: AIM defaults, in nm (the user's choice for inSiliScope DNA-PAINT: Picasso's 20 / 60 nm
#: lost a diagonal drift of > 100 nm per segment).
AIM_DEFAULT_INTERSECT_NM = 50.0
AIM_DEFAULT_SEARCH_RADIUS_NM = 500.0
AIM_MIN_MATCHES = 10

#: The AIM thread exits after this long without work (and restarts on the next frame),
#: so a node instance nobody calls end() on does not keep a thread forever.
AIM_THREAD_IDLE_EXIT_S = 30.0

#: Detection methods offered by the `detection` dropdown.
DETECTION_BSPLINE = 'B-spline wavelet'
DETECTION_RAW = 'Raw threshold'

#: FRC curve smoothing: dropdown text -> IncrementalNeNAFRC's frc_smoothing.
FRC_SMOOTHING = {'Gaussian': 'gauss', 'webSMLM (1-2-1)': 'websmlm', 'None': 'none'}

#: Largest FRC canvas side. The canvas holds 1 + frcSplits float32 planes, so 4096^2
#: with 3 splits is 268 MB inside the node's subprocess.
MAX_FRC_PIXELS = 4096

#: Metadata keys holding the pixel size in um, in the order they are tried.
PIXEL_SIZE_KEYS = ('PixelSize_um', 'PixelSizeUm', 'pixel_size_um')

#: Repeats of the same raw frame number after which that frame source is abandoned.
STUCK_FRAMES_BEFORE_SWITCH = 2

#: Number of initial frames whose full metadata is logged (INFO) for diagnosis.
METADATA_DUMP_FRAMES = 3

#: How long end() waits for a running update before doing the final one itself.
END_JOIN_TIMEOUT_S = 30.0

_NENA = {"nenaFrc": True}
_AIM = {"aimDrift": True}


def __function_metadata__():
    return {
        "pSMLM_live": {
            "required_kwargs": [
                {"name": "ROIradius", "description": "Fitting ROI radius (px)",
                 "default": 3, "type": int}
            ],
            "optional_kwargs": [
                {"name": "detection",
                 "description": ("How spots are found: B-spline wavelet (ThunderSTORM-style, robust "
                                 "to an uneven background) or a threshold on the raw frame"),
                 "default": DETECTION_BSPLINE, "type": str,
                 "choices": [DETECTION_BSPLINE, DETECTION_RAW]},
                {"name": "stdmult",
                 "description": ("Detection threshold: B-spline wavelet plane F2 "
                                 "above this many std of plane F1"),
                 "default": 1.25, "type": float,
                 "visible_if": {"detection": DETECTION_BSPLINE}},
                {"name": "stdmultRaw",
                 "description": "Detection threshold: raw frame above median + this many std",
                 "default": 2.0, "type": float,
                 "visible_if": {"detection": DETECTION_RAW}},
                {"name": "showLocalizations",
                 "description": "Draw each localization as a red ring on the frame it was found in",
                 "default": True, "type": bool, "restart_on_change": True},
                {"name": "srRender",
                 "description": "Build a super-resolution render beside the frame",
                 "default": True, "type": bool, "restart_on_change": True},
                {"name": "srSigma",
                 "description": "Gaussian width (SR px) stamped per localization",
                 "default": 1.0, "type": float, "visible_if": {"srRender": True}},
                {"name": "aimDrift",
                 "description": ("Correct drift in the SR render with AIM (adaptive intersection "
                                 "maximization, Ma et al. 2024; XY only)"),
                 "default": False, "type": bool, "restart_on_change": True,
                 "visible_if": {"srRender": True}},
                {"name": "aimSegmentation",
                 "description": "AIM: camera frames per drift segment",
                 "default": 100, "type": int, "restart_on_change": True, "visible_if": _AIM},
                {"name": "aimIntersectNm",
                 "description": "AIM: intersection distance (nm)",
                 "default": AIM_DEFAULT_INTERSECT_NM, "type": float, "restart_on_change": True, "visible_if": _AIM},
                {"name": "aimSearchRadiusNm",
                 "description": ("AIM: search radius (nm) around the drift extrapolated from the "
                                 "last segments; widened automatically when the best shift lies "
                                 "on its edge"),
                 "default": AIM_DEFAULT_SEARCH_RADIUS_NM, "type": float, "restart_on_change": True, "visible_if": _AIM},
                {"name": "aimMinSigma",
                 "description": ("AIM: accept a segment's shift only when its overlap is this many "
                                 "standard deviations above chance; 0 = always take the best "
                                 "shift (as Picasso does)"),
                 "default": AIM_DEFAULT_MIN_SIGMA, "type": float, "restart_on_change": True,
                 "visible_if": _AIM},
                {"name": "pixelSizeNm",
                 "description": "Camera pixel size (nm); 0 = from Micro-Manager",
                 "default": 0.0, "type": float, "visible_if": [_NENA, _AIM]},
                {"name": "nenaFrc",
                 "description": ("Live NeNA precision and FRC resolution, and an 'enough "
                                 "localizations' stop flag"),
                 "default": False, "type": bool, "restart_on_change": True},
                {"name": "MFactor",
                 "description": "M in the stop criterion 2.71/(M*3*pi)/NeNA^2*w*h",
                 "default": 4.0, "type": float, "visible_if": _NENA},
                {"name": "updateEveryNFrames",
                 "description": "Analysed frames between NeNA/FRC updates",
                 "default": 1000, "type": int, "visible_if": _NENA},
                {"name": "frcMergeNm",
                 "description": "FRC only: merge locs in consecutive frames closer than this (nm, 0 = off)",
                 "default": 10.0, "type": float, "visible_if": _NENA},
                {"name": "frcSplits",
                 "description": "Random half-splits for the FRC (1 = fastest, no +-)",
                 "default": 3, "type": int, "visible_if": _NENA},
                {"name": "frcPixelNm",
                 "description": "FRC render pixel (nm)",
                 "default": 10.0, "type": float, "visible_if": _NENA},
                {"name": "frcSmoothing",
                 "description": "Smoothing of the FRC curve before its 1/7 crossing is found",
                 "default": "Gaussian", "type": str, "choices": list(FRC_SMOOTHING),
                 "visible_if": _NENA},
                {"name": "frcSmoothSigma",
                 "description": "Width of the Gaussian FRC smoothing (1/nm)",
                 "default": 4e-4, "type": float,
                 "visible_if": {"nenaFrc": True, "frcSmoothing": "Gaussian"}},
                {"name": "restartOnFrameReset",
                 "description": "Restart NeNA/FRC when the frame number goes back (off: keep accumulating)",
                 "default": False, "type": bool, "visible_if": _NENA},
                {"name": "debugInfo",
                 "description": ("Debug: show what the SR render and AIM receive and do, as text "
                                 "on the SR render, and log it every few seconds"),
                 "default": False, "type": bool, "restart_on_change": True},
            ],
            "help_string": ("Phasor SMLM showing the localizations on the frame they were found "
                            "in, with an optional super-resolution render beside it (optionally "
                            "AIM drift corrected) and an optional live NeNA precision / FRC "
                            "resolution readout."),
            "display_name": "pSMLM live",
            "run_delay": 5,
            "visualise_delay": 100,
            "visualisation_type": "points",
            "input": [],
            "output": [],
            "__runInSubprocess__": True,
            # Everything visualise() / snapshot_received() read that run() writes.
            # `sr_canvas` is NOT here: it is 100-400 MB depending on frame size and would
            # be snapshotted per frame. The two status dicts are a few hundred bytes; the
            # NeNA/FRC estimator itself (tens to hundreds of MB of canvases) stays in the
            # child. SMLMframe is the frame number the SR render's AIM tracks drift on.
            # SMLMdebug: a few numbers on the frame numbering, for the debugInfo readout.
            "__snapshot_attrs__": ["SMLMlocs", "SMLMframe", "SMLMdebug", "precision_status",
                                   "precision_progress"],
            # The localizations and status replay exactly; the SR panel is cumulative.
            "__replayable__": True,
        }
    }


def _as_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes', 'on')
    return bool(value)


def _gaussian_kernel(sigma, radius):
    """A small normalised Gaussian, stamped once per localization."""
    grid = np.arange(-radius, radius + 1, dtype=float)
    yy, xx = np.meshgrid(grid, grid, indexing='ij')
    kernel = np.exp(-(yy ** 2 + xx ** 2) / (2.0 * max(sigma, 1e-6) ** 2))
    total = kernel.sum()
    return kernel / total if total else kernel


def required_localizations(nena_nm, m_factor, w_um, h_um):
    """Localizations needed before stopping: 2.71 / (M * 3 * pi) / NeNA_um^2 * w * h."""
    return (2.71 / (m_factor * 3 * math.pi)) / ((nena_nm / 1000.0) ** 2) * w_um * h_um


def _load_estimator_module():
    # Imported lazily: it pulls in numba/scipy, and the main-process visualisation
    # shadow of this node never needs it.
    from glados_pycromanager.AutonomousMicroscopy.exploration_nena_frc import nena_frc_live
    return nena_frc_live


def _wrap_debug_line(line, width=DEBUG_WRAP_CHARS):
    """Break a long readout line after '; ' or ', ' so it stays near the SR render's
    width (napari draws text at a fixed screen size)."""
    if len(line) <= width:
        return line
    out, current = [], ''
    for part in re.split(r'(?<=[;,]) ', line):
        if current and len(current) + len(part) + 1 > width:
            out.append(current)
            current = '    ' + part
        else:
            current = f'{current} {part}' if current else part
    out.append(current)
    return '\n'.join(out)


@register("pSMLM_live.pSMLM_live")
class pSMLM_live:

    def __init__(self, core, **kwargs):
        # The toggles decide which layers exist (visualise_init) and are
        # restart_on_change, so they are fixed for this instance's lifetime.
        self.show_localizations = _as_bool(kwargs.get('showLocalizations', True))
        self.sr_render = _as_bool(kwargs.get('srRender', True))
        self.nena_frc = _as_bool(kwargs.get('nenaFrc', False))
        self.aim_drift = self.sr_render and _as_bool(kwargs.get('aimDrift', False))
        # restart_on_change, so fixed for this instance too.
        self._aim_min_sigma = max(0.0, float(kwargs.get('aimMinSigma', AIM_DEFAULT_MIN_SIGMA)))
        self._aim_settings = (max(1, int(kwargs.get('aimSegmentation', 100))),
                              float(kwargs.get('aimIntersectNm', AIM_DEFAULT_INTERSECT_NM)),
                              float(kwargs.get('aimSearchRadiusNm', AIM_DEFAULT_SEARCH_RADIUS_NM)),
                              float(kwargs.get('pixelSizeNm', 0.0) or 0.0))

        self.debug_info = _as_bool(kwargs.get('debugInfo', False))

        self.SMLMlocs = np.empty((0, 2))
        self.SMLMframe = None
        self.SMLMdebug = {}
        # Main-process counters for the debug readout (always kept; cheap).
        self._dbg = {'frames': 0, 'locs': 0, 'no_frame': 0, 'last_frame': None,
                     'final': 0, 'outside': 0, 'draws': 0, 'inbox_max': 0,
                     # Steps between consecutive analysed frame numbers, and wall time.
                     'prev_frame': None, 'prev_t': None, 'steps': collections.deque(maxlen=2000),
                     'max_step': 0, 'max_step_at': None, 'max_step_s': 0.0,
                     'max_wait_s': 0.0, 'max_wait_at': None, 'long_steps': 0}
        self._dbg_last_log = 0.0
        self._dbg_text = {}
        self._dbg_warned_no_feed = False
        self.sr_canvas = np.zeros((1, 1), dtype=np.float32)
        self._frame_shape = None
        self._kernel = None
        self._kernel_sigma = None
        # Main-process SR feed: snapshot_received() (an analysis thread) appends,
        # visualise() (GUI thread) stamps. [(aim generation, frame, locs)]
        self._sr_lock = threading.Lock()
        self._sr_inbox = []
        # AIM (main process). Its trackers run on their own thread (_aim_worker), because
        # scoring a segment can take ~0.5 s: on the analysis hand-off thread that dropped
        # every frame in the meantime, and the GUI waited for it in _update_sr. The
        # thread publishes a read-only AimView per generation into _aim_views; everything
        # else reads those. A frame number going backwards starts a new generation; the
        # previous one's view is kept to finish stamping its own frames.
        self._aim_views = {}
        self._aim_trackers = {}          # AIM thread only: generation -> LiveAIM
        self._aim_queue = collections.deque()
        self._aim_wake = threading.Event()
        self._aim_thread = None
        self._aim_busy = False
        self._aim_stop = False
        self._aim_failed = False
        self._aim_stats = {'scored': 0, 'last_s': 0.0, 'max_s': 0.0, 'total_s': 0.0}
        self._aim_generation = 0
        self._aim_last_frame = None
        self._aim_pixel_nm = None
        self._aim_seen = None            # (generation, version) the provisional stamps used
        self._provisional = None         # stamps whose drift is still an extrapolation
        # The points layer's style is applied once, not per frame -- see visualise().
        self._points_styled = False
        # Bumped whenever the SR canvas changes, so visualise() can skip re-pushing
        # an unchanged (and very large) array to napari.
        self._sr_version = 0
        self._sr_pushed_version = -1
        # Wall clock of the last SR refresh, for the SR_REFRESH_INTERVAL_S gate.
        self._sr_last_push = 0.0
        # The points layer's array is a fixed-capacity buffer that only grows --
        # see _push_points for why its *length* must not follow the localization
        # count.
        self._points_capacity = 0
        # Pixel size is only used to scale the layers; a subprocess-isolated node
        # gets core=None, so fall back rather than failing to start.
        try:
            self.pxsizeum = core.get_pixel_size_um()
        except Exception:
            self.pxsizeum = 1.0
        if not self.pxsizeum:
            self.pxsizeum = 1.0

        # NeNA/FRC. Published to the main process every frame (__snapshot_attrs__).
        self.precision_status = {'state': 'waiting' if self.nena_frc else 'off'}
        self.precision_progress = {'pending_frames': 0, 'every': 0}
        # With AIM on, the main process feeds the estimator instead, each frame at once with
        # AIM's current drift (see _frc_release). Its status lives in attributes of its
        # own: the subprocess keeps shipping precision_status, which would overwrite it.
        self._frc_from_aim = self.nena_frc and self.aim_drift
        self.aim_precision_status = {'state': 'waiting' if self._frc_from_aim else 'off'}
        self.aim_precision_progress = {'pending_frames': 0, 'every': 0}
        self._frc_hold = []              # AIM thread: [(frame, locs_px)] awaiting the frame size
        self._frc_shape = None           # (h, w) camera pixels, from the child's SMLMdebug
        self._frc_first = None
        self._frc_last = None
        self._frc_count = 0
        self._frc_raw = 0                # frames fed before AIM had matched any segment
        self._node_kwargs = dict(kwargs)
        # Child-process state, never snapshotted.
        self._lock = threading.Lock()
        self._pending = []               # [(frame_numbers, x_nm, y_nm)] not yet handed on
        self._pending_frames = 0
        self._busy = False
        self._worker = None
        self._generation = 0             # bumped on a new acquisition; stale results are dropped
        self._est = None
        self._est_generation = -1
        self._frame_source = None        # 'ImageNumber' | 'time' | 'counter', fixed per acquisition
        self._counter = -1
        self._frame_offset = 0           # renumbering after a frame-number reset (live mode)
        self._renumber_logged = False
        self._rejected_sources = set()   # frame sources seen stuck at one value
        self._last_raw = None
        self._stuck_count = 0
        self._metadata_dumps = 0
        self._last_frame = None
        self._first_frame = None
        self._frames_analysed = 0
        self._geometry = None            # (pixel_nm, w_um, h_um)
        self._nena_text = {}

    # -- analysis ---------------------------------------------------------

    def _ensure_canvas(self, image, sigma):
        """(Re)allocate the SR canvas when the frame size or kernel changes."""
        if self._frame_shape != image.shape:
            # Provisional stamps were in the old canvas; their locs are not re-stamped.
            self._provisional = None
            self._frame_shape = image.shape
            self.sr_canvas = np.zeros(
                (image.shape[0] * SR_UPSAMPLING, image.shape[1] * SR_UPSAMPLING),
                dtype=np.float32)
            self._sr_version += 1
            logging.info('pSMLM_live: super-resolution canvas is now %s',
                         self.sr_canvas.shape)
        if self._kernel is None or self._kernel_sigma != sigma:
            self._kernel = _gaussian_kernel(sigma, SR_KERNEL_RADIUS).astype(np.float32)
            self._kernel_sigma = sigma

    def _stamp_xy(self, x, y, kernel, sign=1.0):
        """Add (sign=-1: remove) a kernel per localization (x, y in camera px).
        Returns the (rows, cols) actually stamped, for an exact later removal."""
        radius = kernel.shape[0] // 2
        height, width = self.sr_canvas.shape
        cols = np.rint(np.asarray(x, dtype=float) * SR_UPSAMPLING).astype(np.int64)
        rows = np.rint(np.asarray(y, dtype=float) * SR_UPSAMPLING).astype(np.int64)
        inside = ((rows >= radius) & (rows < height - radius)
                  & (cols >= radius) & (cols < width - radius))
        rows, cols = rows[inside], cols[inside]
        self._stamp_rc(rows, cols, kernel, sign)
        return rows, cols

    def _stamp_final(self, x, y):
        """Stamp for good, counting for the debug readout."""
        rows, _ = self._stamp_xy(x, y, self._kernel)
        self._dbg['final'] += len(rows)
        self._dbg['outside'] += len(x) - len(rows)

    def _stamp_rc(self, rows, cols, kernel, sign=1.0):
        if not rows.size:
            return
        radius = kernel.shape[0] // 2
        for dr in range(-radius, radius + 1):
            for dc in range(-radius, radius + 1):
                np.add.at(self.sr_canvas, (rows + dr, cols + dc),
                          sign * kernel[dr + radius, dc + radius])

    # -- SR feed (main process) ---------------------------------------------

    def snapshot_received(self, state, metadata):
        """Main process, once per analysed frame, off the GUI thread (AnalysisClass
        calls it before the visualisation drop gate). Queues the frame's
        localizations for the SR render and feeds AIM."""
        if not self.sr_render or not state:
            return
        locs = state.get('SMLMlocs')
        if locs is None:
            return
        locs = np.asarray(locs, dtype=float).reshape(-1, 2)
        frame = state.get('SMLMframe')
        shape = (state.get('SMLMdebug') or {}).get('shape')
        with self._sr_lock:
            if shape is not None:
                self._frc_shape = tuple(shape)
            dbg = self._dbg
            if dbg['frames'] == 0:
                logging.info('pSMLM_live: SR render is receiving analysed frames (first: frame %s, '
                             '%d locs, AIM %s)', frame, len(locs), 'on' if self.aim_drift else 'off')
            dbg['frames'] += 1
            dbg['locs'] += len(locs)
            dbg['last_frame'] = frame
            if frame is None:
                dbg['no_frame'] += 1
            else:
                self._note_frame_step(int(frame))
            if self.aim_drift and frame is not None:
                frame = int(frame)
                if self._aim_last_frame is not None and frame <= self._aim_last_frame:
                    logging.info('pSMLM_live: frame number went back (%s -> %s); restarting AIM '
                                 'drift tracking', self._aim_last_frame, frame)
                    self._aim_generation += 1
                self._aim_last_frame = frame
                self._aim_queue.append((self._aim_generation, frame, locs, metadata))
                self._ensure_aim_thread()
            self._sr_inbox.append((self._aim_generation, frame, locs))
            dbg['inbox_max'] = max(dbg['inbox_max'], len(self._sr_inbox))

    def _note_frame_step(self, frame):
        """Under _sr_lock: how far apart consecutive analysed frames are, in frame numbers
        and in time (for the debug readout)."""
        dbg = self._dbg
        now = time.monotonic()
        prev, prev_t = dbg['prev_frame'], dbg['prev_t']
        if prev is not None and frame > prev:
            step, wait = frame - prev, now - prev_t
            dbg['steps'].append(step)
            if step > dbg['max_step']:
                dbg['max_step'], dbg['max_step_at'], dbg['max_step_s'] = step, (prev, frame), wait
            if wait > dbg['max_wait_s']:
                dbg['max_wait_s'], dbg['max_wait_at'] = wait, (prev, frame)
            if step > self._aim_settings[0]:
                dbg['long_steps'] += 1
        dbg['prev_frame'], dbg['prev_t'] = frame, now

    # -- AIM thread -----------------------------------------------------------

    @property
    def _aim(self):
        """The current generation's AimView (None until its tracker exists)."""
        return self._aim_views.get(self._aim_generation)

    @property
    def _aim_retired(self):
        return self._aim_views.get(self._aim_generation - 1)

    def _ensure_aim_thread(self):
        """Under _sr_lock."""
        self._aim_wake.set()
        if self._aim_thread is None or not self._aim_thread.is_alive():
            self._aim_thread = threading.Thread(target=self._aim_worker, daemon=True,
                                                name='pSMLM_live AIM')
            self._aim_thread.start()

    def _aim_worker(self):
        idle_since = time.monotonic()
        while not self._aim_stop:
            if not self._aim_wake.wait(1.0):
                if time.monotonic() - idle_since >= AIM_THREAD_IDLE_EXIT_S:
                    # Nothing for a while (acquisition stopped?): update NeNA/FRC with
                    # what is waiting rather than wait for updateEveryNFrames.
                    self._frc_flush_idle()
                    with self._sr_lock:
                        if not self._aim_queue:
                            self._aim_thread = None
                            return
                continue
            self._aim_wake.clear()
            while not self._aim_stop:
                with self._sr_lock:
                    if not self._aim_queue:
                        break
                    item = self._aim_queue.popleft()
                    self._aim_busy = True
                try:
                    self._aim_process(*item)
                except Exception:
                    if not self._aim_failed:
                        self._aim_failed = True
                        logging.exception('pSMLM_live: AIM drift tracking failed')
                finally:
                    self._aim_busy = False
            idle_since = time.monotonic()

    def _aim_publish(self, generation, tracker):
        view = tracker.view()
        with self._sr_lock:
            self._aim_views[generation] = view
            for old in [g for g in self._aim_views if g < generation - 1]:
                del self._aim_views[old]

    def _aim_process(self, generation, frame, locs, metadata):
        """AIM thread: no lock held while the tracker works."""
        tracker = self._aim_trackers.get(generation)
        if tracker is None:
            for old in sorted(g for g in self._aim_trackers if g < generation):
                retired = self._aim_trackers.pop(old)
                retired.flush()
                self._aim_publish(old, retired)
            if generation > 0 and self._frc_from_aim:
                self._frc_restart()
            segmentation, intersect_nm, radius_nm, override = self._aim_settings
            pixel_nm = self._pixel_size_nm(metadata, {'pixelSizeNm': override})
            if pixel_nm is None:
                logging.warning('pSMLM_live: no pixel size known for AIM; assuming %.0f nm '
                                '(set pixelSizeNm)', AIM_FALLBACK_PIXEL_NM)
                pixel_nm = AIM_FALLBACK_PIXEL_NM
            self._aim_pixel_nm = pixel_nm
            tracker = LiveAIM(segmentation, intersect_nm / pixel_nm, radius_nm / pixel_nm,
                              min_reference=AIM_MIN_REFERENCE_LOCS,
                              min_significance=self._aim_min_sigma,
                              min_matches=AIM_MIN_MATCHES)
            self._aim_trackers[generation] = tracker
            logging.info('pSMLM_live: AIM drift correction on - %d frames per segment, '
                         'intersection %.1f nm, search radius %.1f nm (%d x %d bins), pixel %.1f nm',
                         segmentation, intersect_nm, radius_nm, len(tracker.steps),
                         len(tracker.steps), pixel_nm)
            self._aim_publish(generation, tracker)
        start = time.perf_counter()
        changed = tracker.add(frame, locs[:, 0], locs[:, 1])
        if self._frc_from_aim:
            self._frc_hold.append((frame, locs))
            self._frc_release(tracker)
        if changed:
            took = time.perf_counter() - start
            st = self._aim_stats
            st['scored'] += 1
            st['last_s'] = took
            st['max_s'] = max(st['max_s'], took)
            st['total_s'] += took
            self._aim_publish(generation, tracker)
            logging.log(logging.INFO if self.debug_info else logging.DEBUG,
                        'pSMLM_live: %s (%.2f s)', self._aim_score_text(tracker.last_score), took)

    # -- NeNA/FRC fed from AIM (main process, AIM thread) ----------------------

    def _frc_release(self, tracker):
        """Hand the held frames to NeNA/FRC, corrected by AIM's drift estimate as it is now
        (zero until AIM has matched a segment: those frames go in raw). Frames wait only
        for the camera frame size, which the FRC canvas needs. AIM thread, or end() once
        that thread has stopped."""
        if tracker is None or not self._frc_hold:
            return
        pixel_nm = self._aim_pixel_nm
        shape = self._frc_shape
        if not pixel_nm or shape is None:
            # Keep the frames (they used to be dropped here) until the size arrives.
            self._set_status({'state': 'no pixel size' if not pixel_nm else 'no frame size'})
            return
        ready, self._frc_hold = self._frc_hold, []
        h_px, w_px = shape
        self._geometry = (pixel_nm, w_px * pixel_nm / 1000.0, h_px * pixel_nm / 1000.0)
        frames = np.concatenate([np.full(len(l), f, np.int64) for f, l in ready])
        locs = np.concatenate([l for _, l in ready]) if frames.size else np.empty((0, 2))
        if frames.size:
            dx, dy = tracker.drift_at(frames)
            x_nm, y_nm = (locs[:, 0] - dx) * pixel_nm, (locs[:, 1] - dy) * pixel_nm
        else:
            x_nm = y_nm = np.empty(0)
        numbers = [f for f, _ in ready]
        self._frc_first = min(numbers) if self._frc_first is None else self._frc_first
        self._frc_last = max(numbers)
        self._frc_count += len(ready)
        if tracker.n_matched == 0:
            self._frc_raw += len(ready)
        if self._status().get('state') in ('no frame size', 'no pixel size'):
            self._set_status({'state': 'waiting'})
        self._queue_precision(frames, x_nm, y_nm, len(ready), self._node_kwargs)

    def _frc_flush_idle(self):
        """AIM thread, after AIM_THREAD_IDLE_EXIT_S without frames: update NeNA/FRC even if
        fewer than updateEveryNFrames frames are waiting."""
        if not self._frc_from_aim:
            return
        self._frc_release(self._aim_trackers.get(self._aim_generation))
        with self._lock:
            pending = self._pending_frames
        if pending:
            self._dispatch(dict(self._node_kwargs))

    def _frc_restart(self):
        """AIM thread: the frame number went back, so a new AIM generation starts; NeNA/FRC
        starts over with it."""
        with self._lock:
            self._generation += 1
            self._pending = []
            self._pending_frames = 0
        self._frc_hold = []
        self._frc_first = self._frc_last = None
        self._frc_count = 0
        self._frc_raw = 0
        self._set_status({'state': 'waiting'})

    def aim_wait_idle(self, timeout=10.0):
        """Block until the AIM thread has processed everything queued (tests, end())."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._sr_lock:
                if not self._aim_queue and not self._aim_busy:
                    return True
            time.sleep(0.002)
        return False

    def _update_sr(self, image, sigma):
        """GUI thread: stamp what snapshot_received() queued since the last call."""
        self._ensure_canvas(image, sigma)
        with self._sr_lock:
            inbox, self._sr_inbox = self._sr_inbox, []
            if self.aim_drift:
                changed = self._stamp_with_aim(inbox)
            else:
                changed = False
                for _gen, _frame, locs in inbox:
                    if len(locs):
                        self._stamp_final(locs[:, 0], locs[:, 1])
                        changed = True
            self._dbg['draws'] += 1
        if changed:
            self._sr_version += 1

    def _tracker_for(self, generation):
        if generation == self._aim_generation:
            return self._aim
        if generation == self._aim_generation - 1:
            return self._aim_retired
        return None

    def _stamp_with_aim(self, inbox):
        """Under _sr_lock. Stamp at drift-corrected positions; keep the stamps whose
        drift is still extrapolated so they can be redone when it changes."""
        current = (self._aim_generation, self._aim.version if self._aim is not None else -1)
        records = []
        keep = []
        prov = self._provisional
        self._provisional = None
        if prov is not None:
            if current != self._aim_seen or prov['kernel'] is not self._kernel:
                self._stamp_rc(prov['rows'], prov['cols'], prov['kernel'], -1.0)
                records.append((prov['gen'], prov['frames'], prov['x'], prov['y']))
            else:
                # Estimate unchanged: those stamps stay, and stay provisional.
                keep.append((prov['frames'], prov['x'], prov['y'], prov['rows'], prov['cols']))
        self._aim_seen = current
        for gen, frame, locs in inbox:
            if len(locs):
                f = np.full(len(locs), np.nan if frame is None else float(frame))
                records.append((gen, f, locs[:, 0], locs[:, 1]))
        if not records:
            self._provisional = prov if keep else None
            return False
        for gen in sorted({r[0] for r in records}):
            frames = np.concatenate([r[1] for r in records if r[0] == gen])
            x = np.concatenate([r[2] for r in records if r[0] == gen])
            y = np.concatenate([r[3] for r in records if r[0] == gen])
            tracker = self._tracker_for(gen)
            known = ~np.isnan(frames)
            dx = np.zeros_like(x)
            dy = np.zeros_like(y)
            final = np.ones(len(x), dtype=bool)
            if tracker is not None and known.any():
                dx[known], dy[known] = tracker.drift_at(frames[known])
                if gen == self._aim_generation:
                    final = ~known | (frames <= tracker.committed_frame)
            elif gen == self._aim_generation:
                # The AIM thread has not caught up with this generation yet: no drift
                # known, so draw it uncorrected for now and redo it once one is.
                final = ~known
            self._stamp_final(x[final] - dx[final], y[final] - dy[final])
            pending = ~final
            if pending.any():
                rows, cols = self._stamp_xy(x[pending] - dx[pending], y[pending] - dy[pending],
                                            self._kernel)
                keep.append((frames[pending], x[pending], y[pending], rows, cols))
        if keep:
            self._provisional = {
                'gen': self._aim_generation, 'kernel': self._kernel,
                'frames': np.concatenate([k[0] for k in keep]),
                'x': np.concatenate([k[1] for k in keep]),
                'y': np.concatenate([k[2] for k in keep]),
                'rows': np.concatenate([k[3] for k in keep]),
                'cols': np.concatenate([k[4] for k in keep]),
            }
        return True

    # -- debug readout (main process) ---------------------------------------

    def _aim_score_text(self, score):
        if not score:
            return 'AIM: no segment closed yet'
        px = self._aim_pixel_nm or 1.0
        text = f"AIM segment {score['segment']}: {score['result']}"
        if 'cc_chance' in score and score['peak_offset'] is not None:
            text += (f"; {score['n_locs']} locs vs {score['n_ref']} in the reference, best overlap "
                     f"{score['cc_max']} at {score['peak_offset']} bins vs chance "
                     f"{score['cc_chance']:.0f} ({score['significance']:.1f} sigma, needs "
                     + (f"{self._aim_min_sigma:g} and " if self._aim_min_sigma else '')
                     + f">= {AIM_MIN_MATCHES})")
            if 'box' in score:
                pred = score['predicted']
                text += (f"; search box {score['box']} bins around the expected drift "
                         f"({pred[0] * px:+.1f}, {pred[1] * px:+.1f}) nm"
                         + (', best shift still at the edge' if score['on_edge'] else ''))
            if score['result'] == 'matched':
                text += (f", peak shift ({score['peak'][0] * px:+.1f}, "
                         f"{score['peak'][1] * px:+.1f}) nm")
        elif score['result'] == 'building the reference':
            text += f" ({score['n_ref']}/{AIM_MIN_REFERENCE_LOCS} locs)"
        text += f"; drift now ({score['drift'][0] * px:+.1f}, {score['drift'][1] * px:+.1f}) nm"
        return text

    def debug_lines(self):
        """The debug readout, one string per line (main process)."""
        with self._sr_lock:
            d = dict(self._dbg)
            d['steps'] = list(d['steps'])
            inbox = len(self._sr_inbox)
            prov = 0 if self._provisional is None else len(self._provisional['x'])
            aim = self._aim
            aim_queue = len(self._aim_queue)
            aim_info = None
            if aim is not None:
                aim_info = (aim.n_segments, (aim.n_building, aim.n_matched, aim.n_rejected,
                                             aim.n_empty, aim.n_ref), aim.filling,
                            aim.committed_frame, aim.last_score, aim.segmentation,
                            aim.intersect_d, len(aim.steps), self._aim_generation)
        if not self.sr_render:
            lines = ['SR render: off (nothing below is collected)']
        else:
            last = d['last_frame']
            lines = [f"SR feed: {d['frames']} frames, {d['locs']} locs received; last frame {last}"
                     + (f"; {d['no_frame']} without a frame number" if d['no_frame'] else '')]
            if d['frames'] == 0:
                lines.append('  nothing received: snapshot_received() is not being called '
                             '(restart Glados after updating?)')
            h, w = self.sr_canvas.shape
            lines.append(f"SR canvas {w}x{h}: {d['final']} locs drawn, {prov} provisional, "
                         f"{d['outside']} off the canvas; {d['draws']} draws, inbox {inbox} "
                         f"(max {d['inbox_max']})")
        c = self.SMLMdebug or {}
        lines.append(f"analysis: frame source {c.get('source')}, raw frame {c.get('raw')}, "
                     f"offset {c.get('offset')}, {c.get('analysed')} frames analysed, "
                     f"{len(self.SMLMlocs)} locs in the shown frame")
        if d['steps']:
            steps = np.asarray(d['steps'])
            lines.append(f"analysed frames: typically every {np.median(steps):.0f}th frame number; "
                         f"largest jump {d['max_step']} ({d['max_step_at'][0]} -> "
                         f"{d['max_step_at'][1]}, {d['max_step_s']:.1f} s); longest wait "
                         f"{d['max_wait_s']:.1f} s ({d['max_wait_at'][0]} -> {d['max_wait_at'][1]}); "
                         f"{d['long_steps']} jumps longer than a segment")
        if not self.aim_drift:
            lines.append('AIM: off')
        elif aim_info is None:
            lines.append('AIM: on, waiting for the first frame with a frame number')
        else:
            (n_seg, (n_building, n_matched, n_rejected, n_empty, n_ref), (filling, n_filling),
             committed, score, seg, bin_px, box, gen) = aim_info
            px = self._aim_pixel_nm
            lines.append(f"AIM: pixel {px:.1f} nm, {seg} frames/segment, bin {bin_px * px:.1f} nm, "
                         f"search {box}x{box} bins" + (f", restarted {gen}x" if gen else ''))
            lines.append(f"AIM: {n_seg} segments: {n_matched} matched, {n_rejected} no clear "
                         f"match, {n_empty} empty, {n_building} building the reference; "
                         f"reference {n_ref} locs")
            lines.append(f"AIM: filling #{filling} ({n_filling} locs so far), final up to frame "
                         + (f'{committed:.0f}' if np.isfinite(committed) else '- (needs 2 segments)'))
            lines.append(self._aim_score_text(score))
            st = self._aim_stats
            lines.append(f"AIM thread: {st['scored']} segments scored in {st['total_s']:.1f} s "
                         f"(last {st['last_s']:.2f} s, max {st['max_s']:.2f} s), "
                         f"{aim_queue} frames waiting" + (', FAILED (see log)' if self._aim_failed
                                                          else ''))
            if n_rejected and n_rejected >= n_matched:
                lines.append('  mostly no clear match: too few locs per segment, intersection '
                             'distance below the precision, drift faster than the search radius, '
                             'or no sites that blink repeatedly')
        return lines

    def _show_debug(self, layer):
        lines = self.debug_lines()
        # Under the SR render (or, without one, under the analysed frame, where the
        # layer's 'below' placement puts row 0), growing downward: nothing else is drawn
        # there. Above the image it went off-screen and over the NeNA/FRC text.
        row = self.sr_canvas.shape[0] if self.sr_render else 0
        self._render_text(layer, '\n'.join(_wrap_debug_line(line) for line in lines), 'cyan',
                          self._dbg_text, position=(row, 0), anchor='lower_left')
        now = time.monotonic()
        if now - self._dbg_last_log >= DEBUG_LOG_INTERVAL_S:
            self._dbg_last_log = now
            logging.info('pSMLM_live debug: %s', ' | '.join(lines))

    def _warn_if_unfed(self):
        if (self.sr_render and not self._dbg_warned_no_feed and self._dbg['frames'] == 0
                and self._dbg['draws'] >= NO_FEED_WARNING_AFTER_DRAWS):
            self._dbg_warned_no_feed = True
            logging.warning('pSMLM_live: the SR render has been drawn %d times but has received no '
                            'analysed frames: snapshot_received() is not being called. Is Glados '
                            'running code from before this node changed? Restart it.',
                            self._dbg['draws'])

    def aim_drift_nm(self):
        """(frames, dx_nm, dy_nm) at the AIM segment midpoints, or None (main process)."""
        with self._sr_lock:
            if self._aim is None:
                return None
            t, dx, dy = self._aim.knots()
            return t, dx * self._aim_pixel_nm, dy * self._aim_pixel_nm

    @staticmethod
    def _detect(image, kwargs):
        radius = int(kwargs['ROIradius'])
        if str(kwargs.get('detection', DETECTION_BSPLINE)) == DETECTION_RAW:
            return getLocalPeaks_rawIm(image, radius, stdmult=float(kwargs.get('stdmultRaw', 2.0)))
        # B-spline wavelet detection: a global threshold on the raw frame finds
        # nothing on the dark side of a vignetted field and floods the bright side.
        return getLocalPeaks_bspline(image, radius, stdmult=float(kwargs.get('stdmult', 1.25)))

    def run(self, image, metadata, shared_data, core, **kwargs):
        peaks = self._detect(image, kwargs)
        locs = getLocalizationList(peaks, image, int(kwargs['ROIradius']))
        # The only thing that crosses the process boundary, and the only thing
        # retained per frame for replay.
        self.SMLMlocs = np.asarray(locs, dtype=float).reshape(-1, 2)
        # Camera frame number, renumbered to keep increasing (see _advance_frame); the SR
        # render's AIM and NeNA both rely on it.
        self.SMLMframe = self._advance_frame(metadata, kwargs)
        self.SMLMdebug = {'source': self._frame_source, 'raw': self._last_raw,
                          'offset': self._frame_offset, 'analysed': self._frames_analysed,
                          'shape': tuple(int(n) for n in np.asarray(image).shape[-2:])}
        if self.nena_frc and not self._frc_from_aim:
            # With AIM on, the main process feeds NeNA/FRC drift-corrected localizations
            # instead (_frc_release).
            self._feed_precision(image, metadata, kwargs, self.SMLMframe)
        return f'pSMLM_live: {len(self.SMLMlocs)} localizations'

    # -- NeNA / FRC (the node's subprocess; with AIM on, the main process) --

    def _status(self):
        return self.aim_precision_status if self._frc_from_aim else self.precision_status

    def _set_status(self, status):
        if self._frc_from_aim:
            self.aim_precision_status = status
        else:
            self.precision_status = status

    def _progress(self):
        return self.aim_precision_progress if self._frc_from_aim else self.precision_progress

    def _set_progress(self, progress):
        if self._frc_from_aim:
            self.aim_precision_progress = progress
        else:
            self.precision_progress = progress

    def _precision_span(self):
        """(first frame, last frame, frames fed) of what the estimator has received."""
        if self._frc_from_aim:
            return self._frc_first, self._frc_last, self._frc_count
        return self._first_frame, self._last_frame, self._frames_analysed

    def _pixel_size_nm(self, metadata, kwargs):
        override = float(kwargs.get('pixelSizeNm', 0) or 0)
        if override > 0:
            return override
        for key in PIXEL_SIZE_KEYS:
            try:
                value = float((metadata or {}).get(key) or 0)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value * 1000.0
        # pxsizeum falls back to 1.0 when core is None (always, in the child).
        return self.pxsizeum * 1000.0 if self.pxsizeum and self.pxsizeum != 1.0 else None

    def _frame_number(self, metadata):
        metadata = metadata or {}
        if self._frame_source is None:
            if 'ImageNumber' in metadata and 'ImageNumber' not in self._rejected_sources:
                self._frame_source = 'ImageNumber'
            elif 'time' in (metadata.get('Axes') or {}) and 'time' not in self._rejected_sources:
                self._frame_source = 'time'
            else:
                self._frame_source = 'counter'
        try:
            if self._frame_source == 'ImageNumber':
                return int(metadata['ImageNumber'])
            if self._frame_source == 'time':
                return int(metadata['Axes']['time'])
        except (KeyError, TypeError, ValueError):
            pass
        self._counter += 1
        return self._counter

    def _restart(self):
        """New acquisition: drop everything accumulated for the previous one."""
        with self._lock:
            self._generation += 1
            self._pending = []
            self._pending_frames = 0
        self._first_frame = None
        self._last_frame = None
        self._frames_analysed = 0
        self._counter = -1
        self._frame_offset = 0
        if not self._frc_from_aim:
            self.precision_status = {'state': 'waiting' if self.nena_frc else 'off'}

    def _advance_frame(self, metadata, kwargs):
        """This frame's number: MM's ImageNumber (camera frames), else the time axis, else
        a counter; a source stuck at one value is abandoned, and a number going backwards
        is renumbered to keep increasing (or restarts NeNA/FRC with restartOnFrameReset)."""
        first_call = self._frame_source is None
        raw_frame = self._frame_number(metadata)
        if self._last_raw is not None and raw_frame == self._last_raw and self._frame_source != 'counter':
            # A source stuck at one value (e.g. a camera that always reports ImageNumber 0) would
            # make every frame a 'reset' and the renumbering below leaves a gap after each, so
            # NeNA finds no consecutive frames at all. Drop the source and take the next one.
            self._stuck_count += 1
            if self._stuck_count >= STUCK_FRAMES_BEFORE_SWITCH:
                old = self._frame_source
                self._rejected_sources.add(old)
                self._frame_source = None
                raw_frame = self._frame_number(metadata)
                logging.info('pSMLM_live: frame source %r stuck at %r for %d frames; switching to '
                             '%r (raw %s). ImageNumber=%r, Axes=%r', old, self._last_raw,
                             self._stuck_count + 1, self._frame_source, raw_frame,
                             (metadata or {}).get('ImageNumber'), (metadata or {}).get('Axes'))
                self._stuck_count = 0
        else:
            self._stuck_count = 0
        self._last_raw = raw_frame
        if first_call:
            logging.info('pSMLM_live: frame source %r (first raw frame %s), ImageNumber=%r, Axes=%r',
                         self._frame_source, raw_frame, (metadata or {}).get('ImageNumber'),
                         (metadata or {}).get('Axes'))
        frame = raw_frame + self._frame_offset
        if self._last_frame is not None and frame <= self._last_frame:
            if _as_bool(kwargs.get('restartOnFrameReset', False)):
                logging.info('pSMLM_live: frame number went back (%s -> %s); '
                             'restarting NeNA/FRC', self._last_frame, frame)
                self._restart()
                frame = raw_frame
            else:
                # Live mode has no real frame number (and a live restart - e.g. an exposure
                # change - resets it), so keep accumulating: continue the numbering after
                # the last frame, one frame apart so no NeNA pair spans the discontinuity.
                self._frame_offset = self._last_frame + 2 - raw_frame
                frame = raw_frame + self._frame_offset
                if not self._renumber_logged:
                    logging.info('pSMLM_live: frame numbers are not increasing (live mode?); '
                                 'renumbering and continuing to accumulate (source %r, raw %s, last %s)',
                                 self._frame_source, raw_frame, self._last_frame)
                    self._renumber_logged = True
        self._last_frame = frame
        if self._first_frame is None:
            self._first_frame = frame
        self._frames_analysed += 1
        return frame

    def _feed_precision(self, image, metadata, kwargs, frame):
        """Queue this frame's localizations for the next NeNA/FRC update."""
        pixel_nm = self._pixel_size_nm(metadata, kwargs)
        every = max(1, int(kwargs.get('updateEveryNFrames', 1000)))
        if pixel_nm is None:
            if self._status().get('state') != 'no pixel size':
                logging.info('pSMLM_live: no pixel size (pixelSizeNm=%s, metadata keys %s, '
                             'pxsizeum=%s) - NeNA/FRC disabled until one is known',
                             kwargs.get('pixelSizeNm'), sorted((metadata or {}).keys()), self.pxsizeum)
            self._set_status({'state': 'no pixel size'})
            return
        h_px, w_px = np.asarray(image).shape[-2:]
        first_call = self._geometry is None
        self._geometry = (pixel_nm, w_px * pixel_nm / 1000.0, h_px * pixel_nm / 1000.0)

        if self._metadata_dumps < METADATA_DUMP_FRAMES:
            # Everything the frame carries, to find a real camera frame counter in live mode.
            self._metadata_dumps += 1
            logging.info('pSMLM_live: metadata dump %d/%d: %s', self._metadata_dumps,
                         METADATA_DUMP_FRAMES,
                         {k: (v if len(repr(v)) <= 80 else repr(v)[:80] + '...')
                          for k, v in sorted((metadata or {}).items(), key=lambda kv: str(kv[0]))})
        if first_call:
            logging.info('pSMLM_live: NeNA/FRC first frame - pixel %.2f nm, image %dx%d px, '
                         'frame %s, updateEveryNFrames=%d', pixel_nm, w_px, h_px, frame, every)

        locs = self.SMLMlocs
        self._queue_precision(np.full(len(locs), frame, np.int64), locs[:, 0] * pixel_nm,
                              locs[:, 1] * pixel_nm, 1, kwargs)

    def _queue_precision(self, frames, x_nm, y_nm, n_frames, kwargs):
        """Queue localizations (nm) of `n_frames` frames for the next NeNA/FRC update, and
        start it once updateEveryNFrames frames are waiting."""
        every = max(1, int(kwargs.get('updateEveryNFrames', 1000)))
        with self._lock:
            if len(x_nm):
                self._pending.append((np.asarray(frames, np.int64), np.asarray(x_nm, float),
                                      np.asarray(y_nm, float)))
            self._pending_frames += n_frames
            due = self._pending_frames >= every and not self._busy
            self._set_progress({'pending_frames': self._pending_frames, 'every': every,
                                'busy': self._busy})
        if due:
            self._dispatch(dict(kwargs))

    def _dispatch(self, kwargs, final=False):
        with self._lock:
            if self._busy:
                return
            batch, self._pending = self._pending, []
            self._pending_frames = 0
            self._busy = True
            generation = self._generation
        if batch:
            frames = np.unique(np.concatenate([b[0] for b in batch]))
            n_locs = sum(len(b[0]) for b in batch)
            # NeNA only pairs locs in frame f with locs in frame f+1: gaps here mean few pairs.
            n_consecutive = int(np.sum(np.diff(frames) == 1))
            logging.info('pSMLM_live: dispatching NeNA/FRC update%s - %d locs in %d frames with '
                         'locs (frames %d..%d), %d of those have their next frame present',
                         ' (final)' if final else '', n_locs, frames.size, frames[0], frames[-1],
                         n_consecutive)
        else:
            logging.info('pSMLM_live: dispatching NeNA/FRC update%s with NO localizations',
                         ' (final)' if final else '')
        self._worker = threading.Thread(target=self._update, args=(batch, generation, kwargs, final),
                                        name='pSMLM_live NeNA/FRC update', daemon=True)
        self._worker.start()

    def _estimator_for(self, generation, kwargs):
        if self._est is not None and self._est_generation == generation:
            return self._est
        live = _load_estimator_module()
        pixel_nm, w_um, h_um = self._geometry
        fov_nm = max(w_um, h_um) * 1000.0
        frc_px = max(float(kwargs.get('frcPixelNm', 10.0)), 0.1)
        n = int(math.ceil(fov_nm / frc_px))
        if n > MAX_FRC_PIXELS:
            logging.warning('pSMLM_live: FRC canvas capped at %d px (%.1f nm/px instead of %.1f)',
                            MAX_FRC_PIXELS, fov_nm / MAX_FRC_PIXELS, frc_px)
            n = MAX_FRC_PIXELS
        from scipy.fft import next_fast_len
        n = next_fast_len(max(n, 64), real=True)
        n += n % 2
        smoothing = FRC_SMOOTHING.get(str(kwargs.get('frcSmoothing', 'Gaussian')), 'gauss')
        est = live.IncrementalNeNAFRC(fov_nm=fov_nm, origin_nm=(0.0, 0.0), n_pixels=n,
                                      frc_splits=max(1, int(kwargs.get('frcSplits', 3))),
                                      frc_merge_nm=float(kwargs.get('frcMergeNm', 10.0)),
                                      frc_smoothing=smoothing,
                                      frc_smooth_sigma=float(kwargs.get('frcSmoothSigma', 4e-4)))
        t0 = time.perf_counter()
        est.warmup()
        logging.info('pSMLM_live: NeNA/FRC estimator ready (%dx%d FRC canvas at %.1f nm/px, '
                     'smoothing %s, warm-up %.0f ms)', n, n, fov_nm / n, smoothing,
                     (time.perf_counter() - t0) * 1e3)
        self._est, self._est_generation = est, generation
        return est

    def _update(self, batch, generation, kwargs, final):
        """Background thread: fold the batch into the estimator and publish a status."""
        try:
            est = self._estimator_for(generation, kwargs)
            if batch:
                est.add(np.concatenate([b[0] for b in batch]),
                        np.concatenate([b[1] for b in batch]),
                        np.concatenate([b[2] for b in batch]))
            if final:
                est.finalize()
            res = est.update()
            n_within = int(est.fine_counts.sum())
            logging.info('pSMLM_live: NeNA/FRC update done - %d locs total, %d NeNA pairs (%d '
                         'closer than r_max=%.0f nm), NeNA %.3f +- %.3f nm, FRC %.2f nm (%d FRC '
                         'locs), last frame %d, %.0f ms', res.n_locs, res.n_nena_pairs, n_within,
                         est.r_max, res.nena_nm, res.nena_err_nm, res.frc_nm, res.n_frc_locs,
                         res.last_frame, res.timings_ms.get('total', float('nan')))
            if not np.isfinite(res.nena_nm):
                if res.n_nena_pairs < 50:
                    logging.info('pSMLM_live: NeNA is n/a - only %d consecutive-frame pairs (<50 '
                                 'needed); are frames being skipped (live pull policy "latest", '
                                 'RT drops) so few frames have their successor?', res.n_nena_pairs)
                else:
                    logging.info('pSMLM_live: NeNA is n/a - the histogram fit failed '
                                 '(%d pairs, %d within r_max); last histogram %s',
                                 res.n_nena_pairs, n_within,
                                 getattr(est, '_last_nena', (None, None))[1])
            if generation != self._generation:
                logging.info('pSMLM_live: NeNA/FRC result dropped (acquisition restarted meanwhile)')
                return
            pixel_nm, w_um, h_um = self._geometry
            m_factor = float(kwargs.get('MFactor', 4.0))
            required = (required_localizations(res.nena_nm, m_factor, w_um, h_um)
                        if np.isfinite(res.nena_nm) and res.nena_nm > 0 else float('nan'))
            first, last, fed = self._precision_span()
            span = (last - first + 1) if first is not None else 0
            self._set_status({
                'state': 'ok',
                'nena_nm': res.nena_nm, 'nena_err_nm': res.nena_err_nm,
                'frc_nm': res.frc_nm, 'frc_err_nm': res.frc_err_nm,
                'frc_merge_nm': est.frc_merge_nm, 'frc_pixel_nm': est.pixel,
                'n_locs': res.n_locs, 'n_frc_locs': res.n_frc_locs,
                'required': required, 'm_factor': m_factor,
                'stop': bool(np.isfinite(required) and res.n_locs > required),
                'last_frame': res.last_frame,
                'analysed_fraction': fed / span if span > 0 else float('nan'),
                'fov_um': (w_um, h_um),
                'update_ms': res.timings_ms.get('total', float('nan')),
                'drift_corrected': self._frc_from_aim,
                'raw_frames': self._frc_raw if self._frc_from_aim else 0,
            })
        except Exception as exc:                             # never kill the node over the readout
            logging.exception('pSMLM_live: NeNA/FRC update failed')
            self._set_status({'state': 'error', 'error': f'{type(exc).__name__}: {exc}'})
        finally:
            with self._lock:
                self._busy = False

    def end(self, core, **kwargs):
        """With NeNA/FRC on: a final update including the frames since the last one and
        still-open blink chains."""
        if self._frc_from_aim and self._aim_thread is not None:
            self.aim_wait_idle(END_JOIN_TIMEOUT_S)
        self._aim_stop = True
        self._aim_wake.set()
        if self._frc_from_aim:
            thread = self._aim_thread
            if thread is not None:
                thread.join(2.0)
            # Anything still waiting for the frame size.
            self._frc_release(self._aim_trackers.get(self._aim_generation))
        if not self.nena_frc:
            return None
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(END_JOIN_TIMEOUT_S)
            if worker.is_alive():
                logging.warning('pSMLM_live: a NeNA/FRC update was still running after %.0f s at '
                                'end(); skipping the final update (%d frames not included)',
                                END_JOIN_TIMEOUT_S, self._pending_frames)
                return None
        logging.info('pSMLM_live: end() - geometry %s, %d pending batches, estimator %s, '
                     '%d frames analysed, status %s', self._geometry, len(self._pending),
                     'present' if self._est is not None else 'none', self._precision_span()[2],
                     self._status().get('state'))
        if self._geometry is not None and (self._pending or self._est is not None):
            self._dispatch(dict(kwargs), final=True)
            if self._worker is not None:
                self._worker.join(END_JOIN_TIMEOUT_S)
            s = self._status()
            if s.get('state') == 'ok':
                logging.info('pSMLM_live final: NeNA %.2f +- %.2f nm, FRC %.2f +- %.2f nm, '
                             '%d locs (%d needed at M=%g), STOP=%s', s['nena_nm'], s['nena_err_nm'],
                             s['frc_nm'], s['frc_err_nm'], s['n_locs'], s['required'], s['m_factor'],
                             s['stop'])
        return None

    # -- visualisation ----------------------------------------------------

    def visualise_init(self):
        scale = [self.pxsizeum, self.pxsizeum]
        sr_scale = [self.pxsizeum / SR_UPSAMPLING, self.pxsizeum / SR_UPSAMPLING]
        # The frame the localizations were actually found in; always present.
        specs = [{'name': FRAME_LAYER, 'type': 'image',
                  'colormap': 'gray', 'placement': 'overlay', 'scale': scale}]
        if self.show_localizations:
            specs.append({'name': POINTS_LAYER, 'type': 'points',
                          'placement': 'overlay', 'scale': scale})
        if self.sr_render:
            # Beside the pair above, not on top of them.
            specs.append({'name': SR_LAYER, 'type': 'image',
                          'colormap': 'magma', 'placement': 'right', 'scale': sr_scale})
        if self.nena_frc:
            specs.append({'name': PRECISION_LAYER, 'type': 'points', 'placement': 'overlay',
                          'scale': scale})
        if self.debug_info:
            # Beside the frame like the SR render; _show_debug puts its one point on the
            # SR render's bottom edge and hangs the text below it.
            specs.append({'name': DEBUG_LAYER, 'type': 'points',
                          'placement': 'right' if self.sr_render else 'below',
                          'scale': sr_scale if self.sr_render else scale})
        return specs

    def visualise(self, image, metadata, core, napariLayer, **kwargs):
        # `image` is the frame this node's run() analysed, not the newest frame the
        # camera produced -- which is the whole point of showing it here.
        # Edits to non-restarting kwargs (updateEveryNFrames, MFactor) reach the
        # main-process NeNA/FRC feed this way.
        self._node_kwargs.update(kwargs)
        if image is not None:
            image = np.asarray(image)
            # Update in place where possible: assigning `.data` runs napari's
            # setter (_update_dims, the data event, a contrast rescan while
            # auto-contrast is on), where an in-place write plus refresh() does
            # not. Same idiom as the live display path in napariGlados.
            frame_layer = napariLayer[FRAME_LAYER]
            existing = getattr(frame_layer, 'data', None)
            if (existing is not None and getattr(existing, 'shape', None) == image.shape
                    and getattr(existing, 'dtype', None) == image.dtype):
                existing[:] = image
                frame_layer.refresh()
            else:
                frame_layer.data = image
            if self.sr_render:
                # Stamps what snapshot_received() queued (every analysed frame, not just
                # this one); see the module docstring. A replayed frame queues nothing.
                self._update_sr(image, float(kwargs.get('srSigma', 1.0)))

        if self.show_localizations:
            self._show_points(napariLayer[POINTS_LAYER])
        if self.sr_render:
            self._show_sr(napariLayer[SR_LAYER])
        if self.nena_frc:
            try:
                self._show_text(napariLayer[PRECISION_LAYER])
            except Exception:                                # the readout must never break the overlay
                logging.debug('pSMLM_live: NeNA/FRC text update failed', exc_info=True)
        self._warn_if_unfed()
        if self.debug_info:
            try:
                self._show_debug(napariLayer[DEBUG_LAYER])
            except Exception:
                logging.warning('pSMLM_live: debug text update failed', exc_info=True)
        return napariLayer

    def _show_points(self, points):
        # Style once, never per frame. Every one of these assignments emits a napari
        # event whose handler re-reads the layer's view data through the indices of
        # the *last completed* slice. napari 0.7 slices asynchronously, so doing that
        # on each frame -- right after the point count changed -- races a slice
        # response computed for the previous, longer point list:
        #     IndexError: index 52 is out of bounds for axis 0 with size 52
        # from Points._view_data / _update_slice_response.
        self._style_points(points)

        # pSMLM reports (x, y); napari points are (row, col).
        coords = self.SMLMlocs[:, [1, 0]].copy() if len(self.SMLMlocs) else np.empty((0, 2))
        # A selection left over from the previous frame refers to points that may no
        # longer exist -- the same stale-index bug by another route. Cleared *before*
        # the data changes, and only when there is something to clear.
        try:
            if len(points.selected_data):
                points.selected_data = set()
        except (AttributeError, TypeError):
            pass
        # Assigned last: the style events above therefore fire while the data and
        # napari's slice indices still agree with each other.
        self._push_points(points, coords)

    def _show_sr(self, sr_layer):
        # The SR canvas is up to 400 MB, and handing it to napari re-slices it,
        # rescans contrast and re-uploads it to the GPU. Two guards:
        #
        # * the version guard stops a *byte-identical* array being re-pushed --
        #   which is what every slider step did while scrubbing frames that were
        #   already stamped;
        # * the interval guard stops a genuinely-changed canvas being pushed at
        #   the overlay's rate (the version changes on every frame with any
        #   localization). The panel is cumulative, so a timer loses nothing.
        now = time.monotonic()
        if getattr(sr_layer, 'data', None) is not self.sr_canvas:
            # First push, or _ensure_canvas reallocated: napari is holding a
            # different (or no) array, so it must be given this one. Never
            # throttled -- the layer would otherwise show a stale canvas.
            sr_layer.data = self.sr_canvas
            self._sr_pushed_version = self._sr_version
            self._sr_last_push = now
        elif (self._sr_version != self._sr_pushed_version
                and now - self._sr_last_push >= SR_REFRESH_INTERVAL_S):
            # napari already holds this exact array and _stamp mutated it in
            # place, so refresh() re-renders it without going through the data
            # setter at all.
            sr_layer.refresh()
            self._sr_pushed_version = self._sr_version
            self._sr_last_push = now

    #(style attribute, value) pairs. The `current_*` form is what governs points
    #added *later*, which is the only form that works here -- see _style_points.
    #border_* is napari's newer name for edge_*; whichever exists is set.
    _POINT_STYLE = (
        ('symbol', 'disc'),
        ('size', 8),
        ('face_color', [0, 0, 0, 0]),
        ('border_color', 'red'), ('edge_color', 'red'),
        ('border_width', 0.05), ('edge_width', 0.05),
    )

    def _push_points(self, points, coords):
        """Show `coords` without changing the layer's array length.

        napari 0.7 slices asynchronously (and Glados runs it with NAPARI_ASYNC=1),
        so a slice response computed for one point list can arrive after a
        different one has been assigned. napari then indexes the *new* `shown`
        array with the *old* response's indices:

            self.__indices_view = value[self.layer.shown[value]]
            IndexError: index 21 is out of bounds for axis 0 with size 21

        Every reported instance of this is that shape -- index N into an array of
        size N -- i.e. purely a point-count change. So the count is kept out of it:
        the layer holds a fixed-capacity buffer and `shown` masks the unused rows,
        which means a stale index is always in range however late the response is.

        The buffer only ever grows. Shrinking it would reintroduce exactly the
        length change this exists to avoid, and the memory is trivial (two floats
        per slot). Surplus rows are parked on the first real localization rather
        than at the origin, so a response that briefly renders them unmasked shows
        nothing stray.
        """
        n = len(coords)
        if self._points_capacity < n or self._points_capacity == 0:
            #Geometric growth, so this is O(log n) length changes over a session
            #rather than one per frame.
            self._points_capacity = max(MIN_POINTS_CAPACITY, 2 * n)
        capacity = self._points_capacity

        buffer = np.zeros((capacity, 2), dtype=float)
        if n:
            buffer[:n] = coords
            buffer[n:] = coords[0]
        points.data = buffer
        try:
            points.shown = np.arange(capacity) < n
        except (AttributeError, ValueError):
            #Older/other napari without `shown`: fall back to the plain assignment,
            #which is correct but can still hit the race above.
            points.data = coords

    def _style_points(self, points):
        """Apply the point style once per layer. See _show_points for why not per frame.

        Uses `current_face_color` and friends rather than `face_color`. napari
        stores these **per point**, so assigning `face_color` to a layer that is
        still empty styles nothing and the points added on the next line come up
        with napari's defaults instead -- white filled discs with a grey border,
        rather than the open red rings this node wants. The `current_*` properties
        are the ones that govern points added later. The per-point arrays are set
        too, but only when the layer already holds points.
        """
        if self._points_styled:
            return
        has_points = False
        try:
            has_points = len(points.data) > 0
        except (AttributeError, TypeError):
            pass
        for attribute, value in self._POINT_STYLE:
            for name in (f'current_{attribute}', attribute if has_points else None):
                if name is None:
                    continue
                try:
                    setattr(points, name, value)
                except (AttributeError, ValueError, KeyError):
                    pass
        self._points_styled = True

    def _status_text(self):
        s = self._status() or {}
        p = self._progress() or {}
        state = s.get('state', 'waiting')
        progress = f"next update in {max(p.get('every', 0) - p.get('pending_frames', 0), 0)} frames"
        if p.get('busy'):
            progress = 'updating...'
        if state == 'waiting':
            if p.get('busy'):
                return ('NeNA / FRC: first update running\n'
                        '(the very first one compiles numba and plans the FFT - up to a minute, once)')
            return f"NeNA / FRC: collecting ({p.get('pending_frames', 0)}/{p.get('every', 0)} frames)"
        if state == 'no pixel size':
            return 'NeNA / FRC: pixel size unknown - set pixelSizeNm'
        if state == 'no frame size':
            return 'NeNA / FRC: waiting for the camera frame size'
        if state == 'error':
            return f"NeNA / FRC error: {s.get('error', '?')}"
        if state == 'off':
            return 'NeNA / FRC: off'

        def pm(v, e):
            if not np.isfinite(v):
                return 'n/a'
            return f'{v:.2f} +- {e:.2f} nm' if np.isfinite(e) else f'{v:.2f} nm'
        frc = pm(s['frc_nm'], s['frc_err_nm']) if np.isfinite(s['frc_nm']) else (
            f"finer than Nyquist ({2 * s['frc_pixel_nm']:.0f} nm)")
        merge = f" (merged <{s['frc_merge_nm']:g} nm)" if s.get('frc_merge_nm') else ''
        required = f"{s['required']:,.0f}" if np.isfinite(s['required']) else '?'
        corrected = ''
        if s.get('drift_corrected'):
            raw = s.get('raw_frames', 0)
            corrected = (f', drift-corrected (first {raw:,} frames raw)' if raw
                         else ', drift-corrected')
        return (f"NeNA  {pm(s['nena_nm'], s['nena_err_nm'])}\n"
                f"FRC   {frc}{merge}{corrected}\n"
                f"locs  {s['n_locs']:,} / {required} needed (M = {s['m_factor']:g})\n"
                f"STOP: {s['stop']}\n"
                f"frame {s['last_frame']}, {100 * s['analysed_fraction']:.0f}% analysed, {progress}")

    def _show_text(self, layer):
        s = self._status() or {}
        color = 'lime' if s.get('stop') else ('red' if s.get('state') == 'error' else 'yellow')
        self._render_text(layer, self._status_text(), color, self._nena_text)

    @staticmethod
    def _render_text(layer, text, color, state, position=(0, 0), anchor='upper_left'):
        """One constant point at `position` (layer data coordinates) carries the text. Its
        count never changes, so napari's async slicing cannot race it (see _push_points).
        `state` remembers what this layer was given, so unchanged text costs nothing.
        napari anchors to the point's bounding box: 'upper_left' grows the text upward
        from the point, 'lower_left' downward."""
        if state.get('position') != position:
            layer.data = np.array([position], dtype=float)
            state['position'] = position
            state['color'] = None                     # re-apply the text style below
        if not state.get('styled'):
            for name, value in (('size', 1), ('face_color', [0, 0, 0, 0]), ('border_color', [0, 0, 0, 0]),
                                ('edge_color', [0, 0, 0, 0]), ('border_width', 0), ('edge_width', 0)):
                try:
                    setattr(layer, name, value)
                except (AttributeError, ValueError, KeyError):
                    pass
            state['styled'] = True
        if color != state.get('color'):
            layer.features = {'label': [text]}
            layer.text = {'string': '{label}', 'color': color, 'size': 10, 'anchor': anchor}
            state['color'], state['shown'] = color, text
        elif text != state.get('shown'):
            layer.features = {'label': [text]}
            layer.refresh_text()
            state['shown'] = text
