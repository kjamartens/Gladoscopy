import datetime
import json
import logging
import os
from pathlib import Path
import sys
import time
import weakref
from collections import deque
from threading import Event, RLock, Thread, get_native_id

import appdirs
import napari
import numpy as np
import useq
from napari.qt import thread_worker
from PyQt5.QtCore import QCoreApplication, QEvent, QObject, Qt, QSize, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication,
    QGridLayout,
    QMessageBox,
)
from qtpy.QtWidgets import QMainWindow, QScrollArea, QVBoxLayout, QWidget

#Sys insert to allow for proper importing from module via debug
if 'glados_pycromanager' not in sys.modules and 'site-packages' not in __file__:
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

import glados_pycromanager.Core.microscopeInterfaceLayer as MIL
from glados_pycromanager.Core import arm_once
import glados_pycromanager.GUI.napariGlados as napariGlados
import glados_pycromanager.GUI.utils as utils
from glados_pycromanager.Core.MDAGlados import MDAGlados
from glados_pycromanager.Core.microscope_service import Priority
from glados_pycromanager.GUI.frame_ring import DEFAULT_CAPACITY as FRAME_RING_CAPACITY
from glados_pycromanager.GUI.fast_image_layer import FastImage, add_fast_image
from glados_pycromanager.GUI.layer_group import set_continuous_auto_contrast
from glados_pycromanager.GUI.frame_ring import FrameRing
from glados_pycromanager.GUI.frame_writer import NDTiffFrameWriter, ZarrFrameWriter
from glados_pycromanager.GUI.MMcontrols import microManagerControlsUI
from glados_pycromanager.GUI.napariHelperFunctions import InitateNapariUI, getLayerIdFromName
from glados_pycromanager.io.appdata import cleanUpTemporaryFiles
from glados_pycromanager.observability import startup_timeline
from glados_pycromanager.ui.layout import build_stylesheet, set_current_theme, theme_from_config
from glados_pycromanager.ui.layout.theme import LEGACY_SCALE_FACTOR

    # from glados_pycromanager.GUI.sharedFunctions import Shared_data #Gives circular import error in sharedFunctions

def _connect_mda_signal_direct(mda_signal, slot):
    """Connect a core.mda.events.* callback with an explicit Qt.DirectConnection.

    pymmcore-plus auto-selects a Qt-based (PyQt5) signaler for core.mda.events
    whenever a QApplication is running, which is always true in this GUI app.
    These connect() calls happen inside a napari @thread_worker (a QThreadPool
    worker thread with no Qt event loop of its own), so under the default
    Qt.AutoConnection the slot invocation is queued for that thread and is
    never dispatched — nothing pumps it, and it silently never fires (the
    MDA/hardware acquisition proceeds independently regardless, so nothing in
    the log looks wrong). DirectConnection makes the callback run synchronously
    on the emitting thread instead, which is both correct and avoids any
    polling overhead. Applies equally to frameReady, sequenceStarted,
    sequenceFinished, sequenceCanceled, etc. — all live on the same signaler.

    Falls back to a plain connect() for the psygnal backend (used when no Qt
    app is running, e.g. in tests), which doesn't accept a `type` kwarg and
    already invokes synchronously in the emitting thread.
    """
    try:
        return mda_signal.connect(slot, type=Qt.DirectConnection)
    except TypeError:
        return mda_signal.connect(slot)


def _get_cached_dimensions(shared_data):
    """Return getDimensionsFromAcqData result, recomputing only when _mdaModeParams changes.

    Keyed on `shared_data._mdaModeParamsGeneration`, a counter the
    `_mdaModeParams` setter bumps on every assignment (T-D5). The key used to be
    `id(params)`, which is not an acquisition identity at all: CPython reuses the
    addresses of freed objects, so once the previous acquisition's event list was
    released a new one could land on the same address and the cache would return
    the *previous* acquisition's dimension map. sliceTuple, the zarr shape and the
    napari dims stepping all derive from it.

    The generation is read before `_mdaModeParams`, so a cache hit does not touch
    the property at all -- which also avoids triggering its lazy
    useq.MDASequence -> pycromanager-event-list conversion for a value already
    summarised here.
    """
    # The cache itself lives in utils.getAcquisitionDimensions since T-G8, so that
    # node code (pSMLM, RT_counter) can reach it too -- it used to call
    # getDimensionsFromAcqData uncached, per frame, inside run().
    return utils.getAcquisitionDimensions(shared_data)


#: Metadata key stamped by `_try_write_frame_to_zarr` on a frame it has already
#: written into the multiDstack store, holding the slice index it wrote to. The
#: display path reads it to skip a second, identical write of the same frame
#: (T-D2). Absent for backends whose acquisition path does no zarr write (both
#: pycromanager `image_process_fn` / `image_saved_fn` paths), and absent if that
#: write failed -- in both cases the display path writes the frame itself.
ZARR_WRITTEN_SLICE_KEY = '_gladosZarrWrittenSlice'


#: Output-handler suffixes pymmcore-plus infers a writer from. `handler_for_path`
#: dispatches on the extension: '.zarr' -> OMEZarrWriter, '.tif'/'.tiff' ->
#: OMETiffWriter. Anything else raises, so these are not free-form strings.
MMCORE_SAVE_SUFFIXES = {'ome-zarr': '.ome.zarr', 'ome-tiff': '.ome.tiff'}

#: The save format Glados writes itself (T-D8). pymmcore-plus has no NDTiff sink, so
#: this is not a run_mda(output=...) path and deliberately not in the dict above.
MMCORE_NDTIFF_FORMAT = 'ndtiff'

#: NDTiff axis names, matching what pycromanager writes, so a dataset reads the same
#: whichever backend recorded it.
NDTIFF_AXIS_NAMES = {'t': 'time', 'c': 'channel', 'z': 'z', 'p': 'position'}


def mmcore_output_path(shared_data, savefolder, savename, fmt=None):
    """Where pymmcore-plus should write this MDA, or None to acquire unsaved.

    The `MMCORE_PLUS` MDA branch used to ignore the user's Storage folder
    completely: `savefolder`/`savename` were computed and never read, and the
    only copy of the data was the scratch zarr in a `TemporaryDirectory` that
    `release_all_temp_dirs()` deletes on exit. So an MDA on that backend saved
    nothing, anywhere. It has no NDTiff engine of its own, which is why the
    pycromanager branches next to it did not have this problem -- and why the
    'ndtiff' format (T-D8) is written by Glados, not by pymmcore-plus.

    pymmcore-plus can do the recording itself -- `run_mda(..., output=<path>)`
    picks a writer from the suffix -- which is also the design this project
    wants: the backend records, Glados hooks on. This just builds the path:
    `<name>.ome.zarr` / `<name>.ome.tiff` for those, and a pycromanager-style
    `<name>_1` directory for 'ndtiff', which `run_mda` never sees.

    Returns None when the user set no Storage folder, or chose 'none', so
    "acquire without saving" stays reachable. `fmt` overrides the configured
    format (the pycromanager backends' arm-once path always writes NDTiff).
    """
    if fmt is None:
        fmt = getattr(shared_data.config.mda_config, 'mmcore_save_format', 'ome-zarr')
    is_ndtiff = fmt == MMCORE_NDTIFF_FORMAT
    suffix = '' if is_ndtiff else MMCORE_SAVE_SUFFIXES.get(fmt)
    if suffix is None or not savefolder:
        return None
    folder = Path(savefolder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logging.error('Cannot write to Storage folder %s (%s); MDA will not be saved',
                      savefolder, exc)
        return None
    stem = savename or 'MDA'
    if is_ndtiff:
        # An NDTiff acquisition is a directory named the way pycromanager names
        # its own: <name>_1, <name>_2, ...
        attempt = 1
        candidate = folder / f'{stem}_{attempt}'
        while candidate.exists():
            attempt += 1
            candidate = folder / f'{stem}_{attempt}'
        return candidate
    # Never overwrite a previous acquisition -- the same reflex pycromanager has
    # when it suffixes a duplicate acquisition name.
    candidate = folder / f'{stem}{suffix}'
    attempt = 1
    while candidate.exists():
        candidate = folder / f'{stem}_{attempt}{suffix}'
        attempt += 1
    return candidate


def ndtiff_coordinates(event):
    """NDTiff coordinates for one `useq.MDAEvent`: pycromanager's axis names, with the
    channel as its config name (as pycromanager stores it) and every index an int."""
    coordinates = {}
    for axis, value in dict(event.index).items():
        if axis == 'c' and getattr(event, 'channel', None) is not None:
            value = event.channel.config
        coordinates[NDTIFF_AXIS_NAMES.get(axis, axis)] = value if isinstance(value, str) else int(value)
    return coordinates


def open_ndtiff_store(path, frame_nbytes, summary_metadata=None):
    """Create the NDTiff dataset at `path` and start its writer thread (T-D8).

    `summary_metadata` is the acquisition summary of the "Store metadata" option
    (Core/acquisition_metadata.py): the plan and every device property.
    """
    from ndstorage import NDTiffDataset
    summary = {'writer': 'Glados NDTiffFrameWriter'}
    if summary_metadata:
        from glados_pycromanager.Core.acquisition_metadata import json_safe
        summary.update(json_safe(summary_metadata))
    dataset = NDTiffDataset(str(path), summary_metadata=summary, writable=True)
    writer = NDTiffFrameWriter(dataset, frame_nbytes=frame_nbytes, name='GladosNDTiffWriter-mda')
    writer.start()
    return dataset, writer


def submit_ndtiff_frame(writer, image, event, metadata):
    """Queue one frame for the NDTiff archive. Blocks only while the queue is full.

    The metadata dict is shallow-copied: the frame-ring consumer's
    `metadata_refactor` mutates the original while the writer thread may still be
    serialising it.
    """
    return writer.submit((ndtiff_coordinates(event), dict(metadata or {})), image)


def finish_ndtiff_store(dataset, writer):
    """Drain the writer, then finish the dataset -- in that order, or frames still
    queued would land after the index was closed."""
    if writer is not None:
        writer.close()
    try:
        dataset.finish()
    except Exception:
        logging.exception('Finishing the NDTiff dataset at %s failed', getattr(dataset, 'path', None))


def _camera_dtype(shared_data):
    """numpy dtype of one camera pixel (uint8 for 8-bit cameras, else uint16).

    Falls back to uint16 -- the common case -- if the core cannot be asked.
    Through MIL, so the pycromanager backends (snake_case cores) answer too.
    """
    try:
        bytes_per_pixel = shared_data.MILcore.get_bytes_per_pixel()
        return np.uint8 if bytes_per_pixel <= 1 else np.uint16
    except Exception as exc:
        logging.debug('_camera_dtype: falling back to uint16 (%s)', exc)
        return np.uint16


def _create_mda_zarr(shared_data, layer_name, shape, h, w, dtype):
    """Create the multiDstack display store for `layer_name` and register it.

    The single creation site for `shared_data.mdaZarrData` (T-D1). It used to
    have two, and they disagreed: the display-path fallback called `zarr.open()`
    with no `dtype=`, which on zarr 3.x yields a **float64** array, so every
    uint16 camera frame was upcast on write -- 4x the bytes through the
    compressor and on disk, and napari's contrast fast path defeated. Which
    array you ended up with was a race between the two sites.

    `dtype` is therefore required, not defaulted. `shape` is the acquisition's
    non-image dimensions; `h`/`w` are appended as the frame plane. The
    TemporaryDirectory backing the store is owned by shared_data, keyed by layer
    name, so it is not GC'd (and the directory deleted) while zarr is still
    writing or a layer still renders it (T-D7).
    """
    import zarr
    shape = list(shape)
    tmpdir = shared_data.new_zarr_temp_dir(layer_name)
    # `zarr.create_array`, not `zarr.open`: on zarr 3.1.0 `open` cannot set
    # compression at all -- it rejects both `compressor` ("cannot be used for
    # arrays with zarr_format 3") and `compressors` (unexpected keyword). This is
    # a scratch store in a TemporaryDirectory, deleted on exit, so paying Zstd to
    # shrink it is the wrong trade: measured on a 1024x1024 uint16 frame,
    # compressors=None writes at ~9.1 ms/frame against ~12.8 ms compressed, and
    # serves a single slice back to napari in ~2.8 ms against ~7.9 ms, for ~17%
    # more bytes on a disk we are about to throw away.
    array = zarr.create_array(
        store=str(tmpdir.name),
        shape=shape + [h, w],
        # One frame per chunk. Bigger chunks were measured and rejected -- see
        # claude_decisions.md (T-D3): even with perfectly batched whole-chunk
        # writes, 8- and 32-frame chunks were slower to write *and* much slower
        # to read, because napari paints a multiDstack layer by reading one
        # slice out of this very array.
        chunks=tuple([1] * len(shape) + [h, w]),
        dtype=dtype,
        compressors=None,
        overwrite=True,
    )
    shared_data.mdaZarrData[layer_name] = array
    _store_generations(shared_data)[layer_name] = getattr(
        shared_data, '_mdaModeParamsGeneration', None)
    shared_data.allMDAslicesRendered = set()
    logging.debug('_create_mda_zarr: layer=%s shape=%s dtype=%s',
                  layer_name, shape + [h, w], np.dtype(dtype))
    return array


def _store_generations(shared_data):
    """Per-layer `_mdaModeParamsGeneration` each multiDstack store was created for."""
    gens = getattr(shared_data, '_mda_zarr_store_generation', None)
    if not isinstance(gens, dict):
        gens = {}
        shared_data._mda_zarr_store_generation = gens
    return gens


def _discard_mismatched_mda_zarr(shared_data, layer_name, expected_shape, dtype):
    """Drop `layer_name`'s store unless it has exactly this shape and dtype
    *and* was created for the current acquisition plan.

    A same-shaped store left over from a previous MDA still holds that MDA's
    frames; reusing it showed the old acquisition until every slice had been
    overwritten. Each assignment of `_mdaModeParams` (every Acquire) bumps the
    generation, so a store is reused only within one acquisition.

    Returns True if a store was discarded. A missing store is left alone.
    """
    existing = shared_data.mdaZarrData.get(layer_name)
    if existing is None:
        return False
    current_gen = getattr(shared_data, '_mdaModeParamsGeneration', None)
    same_plan = _store_generations(shared_data).get(layer_name, current_gen) == current_gen
    if (same_plan and tuple(existing.shape) == tuple(expected_shape)
            and existing.dtype == np.dtype(dtype)):
        return False
    logging.info('Stale multiDstack store for %r: shape=%s dtype=%s, expected shape=%s '
                 'dtype=%s; recreating', layer_name, existing.shape, existing.dtype,
                 tuple(expected_shape), np.dtype(dtype))
    shared_data.mdaZarrData[layer_name] = None
    shared_data.release_zarr_temp_dir(layer_name)
    _invalidate_layer_shape_validation(shared_data, layer_name)
    return True


def prewarm_display_imports():
    """Import zarr on a background thread, ahead of the first MDA frame.

    `_create_mda_zarr` imports zarr lazily (it stays off the startup path),
    so the first multiDstack frame used to pay for that import on the GUI
    thread. zarr scans every installed package's entry points while importing.
    With a 10 ms acquisition competing for the GIL, that took about 4 s of a
    7 s frozen first display update. Importing it here, once startup is ready,
    moves the cost off the GUI thread. A GUI-thread import that arrives while
    this one is still running waits for it rather than starting over.
    """
    def _import():
        try:
            import zarr  # noqa: F401
        except Exception:
            logging.exception('Background import of zarr failed')
    Thread(target=_import, name='glados-prewarm-imports', daemon=True).start()


WARMUP_LAYER_NAME = '__glados_layer_warmup__'


def warm_up_napari_image_layer(viewer):
    """Add and remove a tiny hidden 3-D image layer, once, at startup-ready.

    napari's first image layer of a session is the slowest to build (0.71 s
    against 0.26 s for the next one, measured): its layer controls, dims
    slider widgets and vispy visual pay one-off setup costs. Paying them here,
    while the user is not waiting, makes the first MDA layer cheaper. Both
    steps run in one GUI-thread call, so the layer is never painted.
    """
    t0 = time.perf_counter()
    try:
        layer = viewer.add_image(np.zeros((2, 8, 8), dtype=np.uint16),
                                 name=WARMUP_LAYER_NAME, visible=False)
        viewer.layers.remove(layer)
    except Exception:
        logging.debug('napari layer warm-up failed', exc_info=True)
        return
    logging.debug('napari image layer warm-up took %.2f s', time.perf_counter() - t0)


def _slice_safe_to_display(shared_data, arrived_slice):
    """Which slice the viewer should actually be pointed at.

    Since T-D3 the zarr write is queued, not immediate: the frame path can run a
    full writer queue ahead of the disk. Pointing napari at the frame that just
    *arrived* therefore asks it to render slices the writer has not written yet,
    and an unwritten slice in a freshly created store is zeros -- which is
    exactly the "live view is black during the acquisition, perfect once it
    finishes" symptom.

    So follow the writer instead: show the newest slice that has genuinely
    reached disk. Slightly behind live, never black. `arrived_slice` is the
    fallback for every path with no writer running (both pycromanager backends,
    and the inline-write fallback), where the frame is already on disk by the
    time this is reached.
    """
    writer = getattr(shared_data, 'zarrFrameWriter', None)
    if writer is None:
        return arrived_slice
    written = writer.last_written_tag
    if written is None or len(written) != len(arrived_slice):
        # Nothing committed yet, or a store that changed shape under us: the
        # arrived index is the better guess, and it is what the old code did.
        return arrived_slice
    return written


#: How long to wait, once per acquisition, for the multiDstack ZarrFrameWriter
#: to complete its first write before handing the store to napari's
#: add_image() -- see _wait_for_zarr_writer_progress. Best-effort: a writer
#: that has not landed a single write within this window (a stuck disk, an
#: exposure far longer than this) is logged and the caller proceeds anyway,
#: matching this codebase's other bounded-wait conventions.
ZARR_WRITER_FIRST_WRITE_TIMEOUT_S = 5.0
ZARR_WRITER_FIRST_WRITE_POLL_S = 0.01


def _wait_for_zarr_writer_progress(shared_data,
                                    timeout_s=ZARR_WRITER_FIRST_WRITE_TIMEOUT_S):
    """Block until the multiDstack ZarrFrameWriter has completed at least one
    write, so a subsequent napari read of the store cannot race an in-flight one.

    zarr's LocalStore is not atomic: writing a chunk truncates the file to 0
    bytes *before* the bytes are written (`_put` in zarr's local store opens
    the path with mode "wb", which truncates on open). A read landing in that
    window gets a 0-byte chunk, which crashes napari's own async layer-slicer
    thread pool with "cannot reshape array of size 0 into shape (...)" --
    outside anything Glados can catch, since it runs on napari's own thread.

    Every *explicit* read this codebase drives is already safe:
    `_slice_safe_to_display` only ever points `dims.point` at a slice the
    writer has confirmed complete. `add_image()` is the one napari-internal
    read this module does not otherwise control the target of -- it reads
    whatever the viewer's current `dims.point` already is (all-zeros for a
    brand new layer) practically immediately once the layer is attached.

    Waiting for *any* completed write, not specifically slice (0, 0, ...), is
    enough: the frame-ring consumer submits to the writer's queue in arrival
    order and multiDstack acquisitions use the deep ring (every frame reaches
    storage), so the first frame submitted -- index (0, 0, ...) -- is also the
    first one the single writer thread completes.
    """
    writer = getattr(shared_data, 'zarrFrameWriter', None)
    if writer is None:
        # No async writer running for this store: either this backend never
        # has one, or the frame was already written synchronously (the
        # inline-write fallback in _try_write_frame_to_zarr) -- already safe.
        return
    deadline = time.monotonic() + timeout_s
    while writer.last_written_tag is None:
        if time.monotonic() >= deadline:
            logging.warning('Zarr writer has not completed a write after %.1fs; '
                            'attaching the store to napari anyway', timeout_s)
            return
        time.sleep(ZARR_WRITER_FIRST_WRITE_POLL_S)


def _get_contrast_frame_counters(shared_data):
    """Per-layer-name frame counters backing the throttled auto-contrast
    refresh (see _maybe_refresh_contrast). Lazily initialized on shared_data,
    same pattern as _dims_cache.
    """
    counters = getattr(shared_data, '_contrast_frame_counters', None)
    if counters is None:
        counters = {}
        shared_data._contrast_frame_counters = counters
    return counters


def _layer_shape_already_validated(shared_data, layerName, layer):
    """True if `layer` was shape-checked against the current acquisition plan.

    The multiDstack display path used to re-derive the plan's dimensions and
    re-compare them against the layer's shape on **every frame**, with a
    `layers.pop()` plus zarr reset waiting on the other side of any mismatch --
    a full teardown, texture re-upload and store re-creation, driven from the
    hot path (T-E3). The shape of an existing layer cannot drift on its own:
    it can only stop matching when the *plan* changes (a new MDA with different
    dimensions) or when the layer object itself is replaced. Both are exactly
    what this cache keys on, so the real check runs once per acquisition
    instead of once per frame.

    Keyed on `_mdaModeParamsGeneration` -- the same counter `_get_cached_dimensions`
    uses, bumped by the `_mdaModeParams` setter -- plus a **weak reference** to
    the validated layer. The weakref, not `id(layer)`, is the identity test on
    purpose: `id()` of a freed object is recycled by CPython, which is the T-D5
    bug this codebase already paid for once.
    """
    cache = getattr(shared_data, '_mda_layer_shape_validated', None)
    if cache is None:
        return False
    entry = cache.get(layerName)
    if entry is None:
        return False
    generation, layer_ref = entry
    return generation == shared_data._mdaModeParamsGeneration and layer_ref() is layer


def _mark_layer_shape_validated(shared_data, layerName, layer):
    """Record that `layer` matches the current plan, so later frames skip the check."""
    cache = getattr(shared_data, '_mda_layer_shape_validated', None)
    if cache is None:
        cache = {}
        shared_data._mda_layer_shape_validated = cache
    cache[layerName] = (shared_data._mdaModeParamsGeneration, weakref.ref(layer))


def _invalidate_layer_shape_validation(shared_data, layerName):
    """Forget the cached verdict for `layerName` (its layer is being torn down)."""
    cache = getattr(shared_data, '_mda_layer_shape_validated', None)
    if cache is not None:
        cache.pop(layerName, None)


def _get_contrast_refresh_interval(shared_data):
    """Cached `visualisation_config.contrast_refresh_every_n_frames`.

    The raw config value can be a string (it comes back from a QLineEdit), so it
    needs an int() parse + clamp; doing that on every displayed frame is pure
    waste. Cached on shared_data and invalidated by
    `invalidate_contrast_refresh_interval()`, which the Advanced Settings save
    handler calls.
    """
    n = getattr(shared_data, '_contrast_refresh_interval_cache', None)
    if n is None:
        try:
            n = max(1, int(shared_data.config.visualisation_config.contrast_refresh_every_n_frames))
        except (TypeError, ValueError):
            logging.warning('Invalid contrast_refresh_every_n_frames %r; falling back to 10',
                            shared_data.config.visualisation_config.contrast_refresh_every_n_frames)
            n = 10
        shared_data._contrast_refresh_interval_cache = n
    return n


def invalidate_contrast_refresh_interval(shared_data):
    """Drop the cached contrast-refresh interval so the next frame re-reads it."""
    shared_data._contrast_refresh_interval_cache = None


def _maybe_refresh_contrast(shared_data, layer, layerName):
    """Recompute contrast limits every Nth frame, but only while the layer's
    native napari "continuous" auto-contrast button is selected.

    `layer._keep_auto_contrast` is napari's own flag, driven by the
    "once"/"continuous" buttons in napari's built-in layer controls
    (AutoScaleButtons in qt_contrast_limits.py). Glados no longer overrides
    the user's choice: a fresh live/MDA/album layer is seeded to
    `_keep_auto_contrast = True` (continuous) at creation, and if the user
    switches to "once" or drags the contrast sliders manually, the flag goes
    False and this function must do nothing -- the whole point is that the
    displayed range then stays exactly where the user left it.

    When continuous, bench_live_display measured napari's own per-frame
    auto-contrast recompute as the single largest recurring cost in the
    live-display path (~25-30% of steady-state frame time) -- so this still
    recomputes on a throttle (visualisation_config.contrast_refresh_every_n_frames,
    default 10) rather than on every single frame, for the frameByFrame path
    where the in-place data mutation bypasses napari's own slicing pipeline
    and nothing else would ever refresh it. (The multiDstack path goes
    through `dims.set_current_step`, which *does* run napari's normal
    slicing pipeline, so napari's own per-slice recompute already covers it
    natively while continuous is selected -- see the multiDstack call site.)
    """
    if not getattr(layer, '_keep_auto_contrast', False):
        return
    counters = _get_contrast_frame_counters(shared_data)
    n = _get_contrast_refresh_interval(shared_data)
    count = counters.get(layerName, 0) + 1
    counters[layerName] = count
    if count % n == 0:
        layer.reset_contrast_limits()


#region real-time visualisation/analysis handling
#These need to be functions outside of any class due to Yield-calling
def _axes_key(axes):
    """Hashable, order-independent form of a frame's `Axes` dict."""
    return tuple(sorted(axes.items()))


def _record_rendered_axes(shared_data, axes):
    """Note that `axes` now exists in the multiDstack store.

    A `set` of `_axes_key` tuples, not the old dict-with-running-integer-key:
    the only consumer is a membership test at finalisation, and the dict form
    made that test O(N_events x M_rendered) dict-subset comparisons. Repeats
    (the same slice displayed twice) collapse instead of accumulating.
    """
    rendered = getattr(shared_data, 'allMDAslicesRendered', None)
    if not isinstance(rendered, set):
        rendered = set()
        shared_data.allMDAslicesRendered = rendered
    rendered.add(_axes_key(axes))


def _rendered_axes_lookup(rendered, key_names):
    """Project every rendered axes tuple onto `key_names`, for O(1) membership.

    The old test was `expected['axes'].items() <= rendered.items()` -- a
    *subset*, because a frame's metadata `Axes` can carry keys the event's
    `axes` does not. Projecting the rendered keys down to exactly the expected
    event's key names preserves that semantics while turning the per-event cost
    into a single set lookup. Built once per distinct expected key set, of
    which a normal MDA has one.
    """
    lookup = set()
    for entry in rendered:
        as_dict = dict(entry)
        try:
            lookup.add(tuple(as_dict[name] for name in key_names))
        except KeyError:
            # This rendered frame does not carry every expected axis, so it can
            # never satisfy the subset test for this key set.
            continue
    return lookup


def _backfill_missing_slices(shared_data, layerName, cursor=None, on_current_slice_filled=None):
    """Fill multiDstack slices the display path never rendered, from NDTiff.

    Only the pycromanager backends need this. Their acquisition callbacks
    (`image_process_fn` / `image_saved_fn`) do no zarr write at all, so the
    fps-throttled display path is the store's only writer and most slices are
    missing -- but they do have an NDTiff `Dataset` to read them back from.
    `MMCORE_PLUS` is the mirror image: T-D3's frame-ring writer already puts
    every frame in the store, and there is no NDTiff dataset to read anyway, so
    the whole pass is skipped rather than run to produce N debug lines.

    `cursor`, if given, is a zero-argument callable returning the slice the
    viewer is on (its leading `current_step` indices) or None. The fill then
    always takes the missing slice nearest to it next, so scrubbing a fast
    acquisition while it is being filled shows real frames around where the
    user is looking instead of waiting for a front-to-back pass. The remaining
    list is re-sorted only when the cursor has moved. Without a cursor, slices
    are filled in acquisition order. `on_current_slice_filled` is called after
    a write to the slice the cursor is on, so that slice can be redrawn.
    """
    dataset = getattr(getattr(shared_data, '_mdaModeAcqData', None), '_dataset', None)
    if dataset is None:
        logging.debug('Backfill skipped: no NDTiff dataset for this acquisition.')
        return 0

    expected_events = shared_data._mdaModeParams or []
    rendered = getattr(shared_data, 'allMDAslicesRendered', None) or set()
    # getDimensionsFromAcqData legitimately returns None for an empty or
    # malformed event list, in which case there is no slice index to write to.
    dimensions = _get_cached_dimensions(shared_data)
    if not expected_events or dimensions is None:
        logging.debug('Backfill skipped: no usable acquisition dimension map.')
        return 0
    dimensionOrder, n_entries_in_dims, uniqueEntriesAllDims = dimensions

    # One lookup set per distinct expected key set (normally exactly one),
    # instead of rescanning every rendered frame for every expected event.
    lookups = {}
    missing = []
    for expectedEntry in expected_events:
        expected_axes = expectedEntry['axes']
        key_names = tuple(sorted(expected_axes))
        lookup = lookups.get(key_names)
        if lookup is None:
            lookup = _rendered_axes_lookup(rendered, key_names)
            lookups[key_names] = lookup
        if tuple(expected_axes[name] for name in key_names) in lookup:
            continue
        try:
            sliceTuple = tuple(
                int(np.searchsorted(uniqueEntriesAllDims[dimensionOrder[dim_id]],
                                    expected_axes[dimensionOrder[dim_id]]))
                for dim_id in range(len(n_entries_in_dims)))
        except (KeyError, TypeError, ValueError) as exc:
            logging.debug('Entry %s tried, but not acquired: %s', expectedEntry, exc)
            continue
        missing.append((sliceTuple, expectedEntry))

    n_dims = len(n_entries_in_dims)

    def _current():
        if cursor is None:
            return None
        try:
            here = cursor()
        except Exception:  # a closed viewer must not stop the fill
            return None
        if here is None or len(here) < n_dims:
            return None
        return tuple(int(v) for v in here[:n_dims])

    # Kept so that the *last* element is filled next: pop() from the end.
    missing.reverse()
    sorted_for = None
    filled = 0
    while missing:
        here = _current()
        if here is not None and here != sorted_for:
            missing.sort(key=lambda item: sum(abs(a - b) for a, b in zip(item[0], here)),
                         reverse=True)
            sorted_for = here
        sliceTuple, expectedEntry = missing.pop()
        expected_axes = expectedEntry['axes']
        try:
            # Every axis of the event, not a fixed list: a plan with repeat loops
            # (Core/mda_plan.py) has axes such as 'r1' that pick the frame too.
            sliceImage = dataset.read_image(**expected_axes)
            shared_data.mdaZarrData[layerName][sliceTuple + (slice(None), slice(None))] = sliceImage
            filled += 1
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
            logging.debug('Entry %s tried, but not acquired: %s', expectedEntry, exc)
            continue
        if on_current_slice_filled is not None and sliceTuple == here:
            on_current_slice_filled()

    logging.debug('Backfill filled %d of %d expected slices from NDTiff.',
                  filled, len(expected_events))
    return filled


def _mirrored_exposure_ms(shared_data) -> float:
    """Exposure in ms from `Shared_data`'s mirror, never calling MIL per frame.

    T-B2: this runs on the GUI thread for every candidate frame. The mirror is
    refreshed by MIL's hardware-mirror callback (core bind, set_exposure,
    set_roi) and at acquisition start; the MIL fallback only ever runs before
    the first refresh (or if the backend could not answer then).
    """
    exposure = getattr(shared_data, 'hw_exposure_ms', None)
    if exposure is not None:
        return float(exposure)
    try:
        shared_data.refresh_hardware_mirror('exposure')
    except AttributeError:  # a stub/mock shared_data without the mirror
        pass
    exposure = getattr(shared_data, 'hw_exposure_ms', None)
    if exposure is not None:
        return float(exposure)
    return float(shared_data.MILcore.get_exposure())


def _mirrored_pixel_size_um(shared_data) -> float:
    """Pixel size in um from the mirror, falling back to MIL once (see T-B2)."""
    pixel_size = getattr(shared_data, 'hw_pixel_size_um', None)
    if pixel_size is None:
        try:
            shared_data.refresh_hardware_mirror('core')
        except AttributeError:
            pass
        pixel_size = getattr(shared_data, 'hw_pixel_size_um', None)
    if pixel_size is None:
        pixel_size = shared_data.MILcore.get_pixel_size_um()
    return float(pixel_size)


def _apply_pixel_scale(layer, shared_data) -> None:
    """Scale a freshly created layer to the camera pixel size (or 1 um)."""
    pixel_size = _mirrored_pixel_size_um(shared_data)
    if pixel_size != 0:
        layer.scale = [pixel_size, pixel_size]  # type:ignore
    else:
        logging.error('Pixel size in MM set to 1, probably not set properly in MicroManager, please set this!')
        layer.scale = [1, 1]


def _slice_index_for_axes(shared_data, axes):
    """The multiDstack store index (leading dims) for a frame's `Axes` dict."""
    dimensionOrder, n_entries_in_dims, uniqueEntriesAllDims = _get_cached_dimensions(shared_data)
    return tuple(int(np.searchsorted(uniqueEntriesAllDims[dimensionOrder[dim_id]],
                                     axes[dimensionOrder[dim_id]]))
                 for dim_id in range(len(n_entries_in_dims)))


#: Sentinel: no store for this plan yet, so no existing layer can match it.
_NO_STORE = object()


def _current_store(shared_data, layer_name):
    store = shared_data.mdaZarrData.get(layer_name)
    return _NO_STORE if store is None else store


def _layer_matches_plan(layer, n_entries_in_dims, frame_shape, dtype, store=None):
    """True if `layer` can hold this plan's stack of `frame_shape` frames as is.

    With `store` given, the layer must also display that very store: a layer
    left over from a previous MDA has the right shape but still shows the old
    store, while this acquisition writes into a new one.
    """
    data = layer.data
    if store is not None and data is not store:
        return False
    expected = tuple(int(n) for n in n_entries_in_dims) + tuple(int(v) for v in frame_shape)
    return (tuple(int(v) for v in data.shape) == expected
            and np.dtype(data.dtype) == np.dtype(dtype))


def _build_mda_layer(shared_data, viewer, layer_name, colormap, frame_shape, dtype,
                     seed_image=None, seed_slice=None, wait_for_writer=True):
    """Create, or re-point, the multiDstack layer for the current plan.

    Called on the GUI thread, by `_precreate_mda_layer` when Acquire is
    clicked and by the display path when the first frame finds no usable
    layer. Building a layer costs ~2 s of napari work (layer controls, dims
    sliders, the GL texture) while a fast acquisition competes for the CPU.

    An existing layer with the same number of dimensions is re-pointed at the
    new store (`layer.data = store`) instead of being deleted and rebuilt: only
    the dims sliders change then. A layer whose ndim differs is replaced,
    because napari 0.7's vispy layer cannot change ndim after creation (see
    the Album note in CLAUDE.md).

    `seed_image` is written at `seed_slice` *before* napari first reads the
    store: add_image() reads the current slice at once on napari's slicer
    thread, and zarr's LocalStore truncates a chunk file before writing it, so
    a write racing that read can hand napari a 0-byte chunk. Returns True if the
    seed was written. `wait_for_writer=False` is for a build that happens *before*
    the acquisition starts (MMCORE_PLUS, `_precreate_mda_layer(wait=True)`): no
    writer can be running yet, and waiting for its first write would block the GUI
    thread for the whole timeout of an externally triggered MDA.
    """
    dimensionOrder, n_entries_in_dims, _unique = _get_cached_dimensions(shared_data)
    frame_shape = tuple(int(v) for v in frame_shape)
    expected = tuple(int(n) for n in n_entries_in_dims) + frame_shape

    found = getLayerIdFromName(layer_name, viewer, shared_data)
    old_layer = viewer.layers[found[0]] if found else None

    _discard_mismatched_mda_zarr(shared_data, layer_name, expected, dtype)
    seeded = False
    reused_store = shared_data.mdaZarrData.get(layer_name) is not None
    if not reused_store:
        # One creation site, one explicit dtype (T-D1).
        _create_mda_zarr(shared_data, layer_name, n_entries_in_dims,
                         frame_shape[0], frame_shape[1], dtype)
    if seed_image is not None and seed_slice is not None:
        shared_data.mdaZarrData[layer_name][tuple(seed_slice) + (slice(None), slice(None))] = seed_image
        seeded = True
    elif reused_store and wait_for_writer:
        # Pre-created by _preinit_mda_zarr (MMCORE_PLUS): its ZarrFrameWriter
        # may be writing slice (0, ...) right now. Wait for its first write to
        # land before napari reads the store (see the docstring).
        _wait_for_zarr_writer_progress(shared_data)
    store = shared_data.mdaZarrData[layer_name]

    # Re-point only a layer of exactly this shape and dtype. A layer re-pointed
    # at a store of another shape (a different XY frame size, or another number
    # of steps along an axis) kept showing the previous MDA: napari 0.7 does not
    # reliably rebuild the slice/texture for a same-ndim, different-shape data
    # swap. Replacing the layer is ~2 s of napari work, paid only when the
    # shape actually changed.
    if (old_layer is not None
            and tuple(int(v) for v in old_layer.data.shape) == expected
            and np.dtype(old_layer.data.dtype) == np.dtype(dtype)):
        logging.info('Re-pointing layer %r at a new %s store', layer_name, expected)
        if old_layer.data is not store:
            old_layer.data = store
        old_layer.refresh()
        layer = old_layer
    else:
        if old_layer is not None:
            logging.info('Replacing layer %r: shape %s, the plan needs %s',
                         layer_name, tuple(old_layer.data.shape), expected)
            viewer.layers.remove(old_layer)
        layer = viewer.add_image(store, colormap=colormap, name=layer_name)
        _apply_pixel_scale(layer, shared_data)
        viewer.reset_view()
    # Default to napari's native "continuous" auto-contrast, overridable via
    # napari's own layer controls. This path re-slices via
    # `dims.set_current_step`, which goes through napari's slicing pipeline,
    # so napari's per-slice recompute adapts brightness by itself.
    set_continuous_auto_contrast(viewer, layer)

    # Built from this plan's dimensions, so it matches by construction (T-E3).
    _mark_layer_shape_validated(shared_data, layer_name, layer)

    for dim_id in range(len(n_entries_in_dims)):
        viewer.dims.set_axis_label(dim_id, dimensionOrder[dim_id])
    viewer.dims.set_current_step(list(range(len(n_entries_in_dims))),
                                 [0] * len(n_entries_in_dims))
    logging.info('MDA layer %r ready: %s %s, axes %s', layer_name, expected,
                 np.dtype(dtype), list(dimensionOrder))
    return seeded


def _prepare_mda_layer_for_frame(shared_data, viewer, layer_name, colormap, image, metadata):
    """Make sure the multiDstack layer fits this frame before it is written.

    Validated once per acquisition, not once per frame (T-E3): an existing
    layer only stops matching when the plan changes or the layer object is
    replaced, and `_layer_shape_already_validated` keys on exactly those.
    A layer that does not match (plan, frame size or dtype) is rebuilt; the
    frame is then written as the seed, and stamped as written.
    """
    found = getLayerIdFromName(layer_name, viewer, shared_data)
    if found:
        layer = viewer.layers[found[0]]
        if _layer_shape_already_validated(shared_data, layer_name, layer):
            return
        _dims, n_entries_in_dims, _unique = _get_cached_dimensions(shared_data)
        _discard_mismatched_mda_zarr(shared_data, layer_name,
                                     tuple(n_entries_in_dims) + tuple(image.shape[-2:]),
                                     image.dtype)
        if _layer_matches_plan(layer, n_entries_in_dims, image.shape[-2:], image.dtype,
                               store=_current_store(shared_data, layer_name)):
            _mark_layer_shape_validated(shared_data, layer_name, layer)
            return
        logging.info('Layer %r no longer matches the acquisition plan; rebuilding it',
                     layer_name)
        _invalidate_layer_shape_validation(shared_data, layer_name)

    stamped = metadata.get(ZARR_WRITTEN_SLICE_KEY)
    seed_slice = None if stamped is not None else _slice_index_for_axes(shared_data, metadata['Axes'])
    if _build_mda_layer(shared_data, viewer, layer_name, colormap, image.shape[-2:],
                        image.dtype, seed_image=image if seed_slice is not None else None,
                        seed_slice=seed_slice):
        metadata[ZARR_WRITTEN_SLICE_KEY] = seed_slice


#: How long the MMCORE_PLUS worker waits for the GUI thread to build the MDA layer
#: before it starts the acquisition anyway (the first frame then builds it).
MDA_LAYER_PRECREATE_TIMEOUT_S = 10.0


def _precreate_mda_layer(shared_data, layer_name, colormap='gray', *, wait=False):
    """Build the MDA layer as soon as Acquire is clicked, not on the first frame.

    The acquisition is not held up: it starts on its own worker as before, and
    its first frame arrives 1-5 s after the click (measured, Python backend).
    The frame size and dtype are read from MIL on a short-lived thread (the
    GUI thread must not call the hardware), and the build is then posted to
    the GUI thread. Whatever is first -- this build or the first frame --
    builds the layer; the other finds it matching and does nothing.

    Skipped on MMCORE_PLUS unless `wait` is true: there the frame-ring writer
    may already be writing the pre-created store, and napari reading a chunk
    mid-write fails. `wait=True` is the MMCORE_PLUS worker's call, made from the
    acquisition worker after `_preinit_mda_zarr` and *before* `run_mda()`: it
    reads the camera inline and blocks until the GUI thread has built the layer
    (bounded, best-effort), so no frame can be in flight yet and the layer exists
    when the engine arms the camera -- the PyMMCorePlus equivalent of what the
    pycromanager backends get at Acquire. Without it the layer only appeared with
    the first frame, which an externally triggered MDA waits for the layer to send.
    Returns the thread (or None) for `wait=False`.
    """
    try:
        if shared_data.config.mda_config.vis_method != 'multiDstack' or layer_name == 'Live':
            return None
        mil = shared_data.MILcore
        if mil.MI() == MIL.MicroscopeInstance.MMCORE_PLUS and not wait:
            return None
    except Exception:
        logging.debug('MDA layer pre-creation skipped', exc_info=True)
        return None
    generation = getattr(shared_data, '_mdaModeParamsGeneration', None)

    def _read_and_build():
        try:
            h = int(mil.get_image_height())
            w = int(mil.get_image_width())
            dtype = _camera_dtype(shared_data)
        except Exception:
            logging.debug('MDA layer pre-creation: could not read the camera', exc_info=True)
            return

        def _build(viewer):
            if not shared_data.mdaMode or generation != getattr(
                    shared_data, '_mdaModeParamsGeneration', None):
                return  # stopped, or another plan started meanwhile
            found = getLayerIdFromName(layer_name, viewer, shared_data)
            if found:
                _dims, n_entries, _unique = _get_cached_dimensions(shared_data)
                layer = viewer.layers[found[0]]
                _discard_mismatched_mda_zarr(shared_data, layer_name,
                                             tuple(n_entries) + (h, w), dtype)
                if _layer_matches_plan(layer, n_entries, (h, w), dtype,
                                       store=_current_store(shared_data, layer_name)):
                    return
            _build_mda_layer(shared_data, viewer, layer_name, colormap, (h, w), dtype,
                             wait_for_writer=not wait)
            # Not marked validated: if the camera's real frames differ (a
            # binning change the ROI does not show), the first frame rebuilds.
            _invalidate_layer_shape_validation(shared_data, layer_name)

        from glados_pycromanager.GUI.napari_bridge import get_bridge
        if wait:
            try:
                get_bridge(shared_data).submit(_build, wait=True, timeout=MDA_LAYER_PRECREATE_TIMEOUT_S)
            except Exception:
                # The first frame builds the layer as before; never fail the MDA over this.
                logging.warning('MDA layer %r was not pre-created', layer_name, exc_info=True)
        else:
            get_bridge(shared_data).submit(_build)

    if wait:
        _read_and_build()
        return None
    thread = Thread(target=_read_and_build, name='glados-mda-layer-precreate', daemon=True)
    thread.start()
    return thread


#: How long a display payload may sit unacknowledged by the GUI thread before the
#: single hand-off slot is force-released. `napariUpdateLive` always releases the
#: slot in a `finally`, so this is only reached if a yielded signal never arrives
#: at all -- a worker torn down mid-flight, or a GUI-side crash. Without it, one
#: lost signal would freeze the display for the rest of the session.
DISPLAY_INFLIGHT_TIMEOUT_S = 5.0


def _claim_display_slot(shared_data):
    """Reserve the one display hand-off slot, or refuse it.

    This is the *depth* limit on the display path. `_should_display_now` is the
    *rate* limit, and on its own it is not enough: it only measures how long ago
    the GUI thread last finished a frame, so once the GUI thread falls behind,
    `elapsed` grows and the gate passes every single time. Both hand-offs to the
    GUI thread are queued Qt connections, so payloads then accumulate in the
    event loop and the displayed frame drifts further and further behind the
    camera -- unboundedly, because nothing in the loop ever catches up.

    A caller that is refused must **drop** its frame, not hold it: holding one
    just moves the queue somewhere else and keeps the latency this exists to
    bound. Dropping the stale frame and letting the next fresh one through is
    what turns overload into honest frame-dropping.
    """
    pending = getattr(shared_data, 'displayUpdateInFlight', None)
    if pending is not None:
        if time.monotonic() - pending < DISPLAY_INFLIGHT_TIMEOUT_S:
            return False
        logging.warning(
            'Display update was never acknowledged by the GUI thread within %ss; '
            'releasing the hand-off slot', DISPLAY_INFLIGHT_TIMEOUT_S)
    shared_data.displayUpdateInFlight = time.monotonic()
    return True


def _release_display_slot(shared_data):
    """Release the hand-off slot. Safe to call when nothing is outstanding."""
    shared_data.displayUpdateInFlight = None


def _should_display_now(shared_data, now=None):
    """Rate-limit decision for the live/MDA display path.

    Returns True if a frame arriving *now* would actually be drawn. Called from
    two places:

    * the visualisation worker thread, *before* it marshals a payload across the
      Qt signal boundary -- so frames the GUI would drop anyway never pay the
      cross-thread hand-off cost, and
    * `napariUpdateLive` on the GUI thread, as a second line of defence (cheap,
      and still correct if a frame was queued before the gate closed).

    The decision only reads `shared_data.last_display_update_time`, which is
    stamped at the end of a successful display update, so calling it twice for
    the same frame is idempotent: elapsed time only grows between the two calls.
    """
    if now is None:
        now = time.time()
    #The min_delay_time is here to prevent 2 frames updating 1ms after one another if they arrive like this. Ideally, we wait exactly the frame-time between frames.
    # builtin min() on two scalars -- np.min() here allocated a numpy array per call.
    min_delay_time = min(50/1000, (_mirrored_exposure_ms(shared_data)*0.99)/1000) #Never more than 50 ms! This is on the main thread, so we don't want to unnecessarily wait.
    display_update_time = 1/float(shared_data.config.visualisation_config.fps)#0.05

    elapsed = now - shared_data.last_display_update_time
    if elapsed < display_update_time: #less than a 50-100ms ago already update live mode? wait a bit before displaying live then.
        if logging.getLogger(__name__).isEnabledFor(logging.DEBUG):
            logging.debug('Updated live preview Hindered (due to display update time) at time %s', now)
        return False

    if elapsed < min_delay_time and elapsed > 1/1000:
        if logging.getLogger(__name__).isEnabledFor(logging.DEBUG):
            logging.debug('Updated live preview Delayed (due to display update time) val found %s', elapsed)
            logging.debug('Updated live preview Delayed (due to display update time) by %s', min_delay_time - elapsed)
        # Skip this frame rather than sleeping. napariUpdateLive is called from
        # the main thread (napari dispatches yielded-worker signals there), so
        # sleeping here would freeze the entire UI. Dropping is always safer.
        return False

    return True


def napariUpdateLive(DataStructure):
    """
    Function that finally shows the  image in napari

    Basically the core visualisation method
    """
    # The whole body is wrapped so the hand-off slot claimed by the producer in
    # _claim_display_slot is released on *every* path out of here -- including
    # the early returns below. Miss one and the producer is refused forever and
    # the display freezes (until the DISPLAY_INFLIGHT_TIMEOUT_S watchdog).
    try:
        if not getattr(shared_data, '_napariUpdateLive_first_call_logged', False):
            logging.info('napariUpdateLive: first yielded call received (layer=%s)', DataStructure.get('layer_name'))
            shared_data._napariUpdateLive_first_call_logged = True

        # Second line of defence: the visualisation worker already applied this same
        # gate before marshalling the payload across the thread boundary, but a frame
        # may still have been in flight when the gate closed.
        if not _should_display_now(shared_data):
            return

        #shared_data.debugImageDisplayTimes.append(time.time())
        napariViewer = DataStructure['napariViewer']
        acqstate = DataStructure['acqState']
        core = DataStructure['core']
        image_queue_analysisA = DataStructure['image_queue_analysis']
        analysisThreads = DataStructure['analysisThreads']
        layerName = DataStructure['layer_name']


        # Check if the update is in progress
        if shared_data.liveModeUpdateOngoing:
            return

        shared_data.liveModeUpdateOngoing = True
        try:
            _napariUpdateLive_locked(DataStructure, napariViewer, acqstate, core, image_queue_analysisA, analysisThreads, layerName)
        except Exception:
            # napariUpdateLive runs as a napari thread_worker 'yielded' slot; an
            # uncaught exception here goes to Qt's default exception hook (stderr),
            # NOT this app's log file, so it's invisible in a windowed GUI session.
            # Log it explicitly so a silently-failing frame update is diagnosable.
            logging.exception('napariUpdateLive: display update failed (frame dropped)')
        finally:
            # Must always release the guard, even on early returns/exceptions above —
            # otherwise a single failed frame permanently freezes the live layer for
            # the rest of the session (every later call bails out at the
            # liveModeUpdateOngoing check above).
            shared_data.liveModeUpdateOngoing = False
    finally:
        _release_display_slot(shared_data)


def _napariUpdateLive_locked(DataStructure, napariViewer, acqstate, core, image_queue_analysisA, analysisThreads, layerName):
    #Visualise the MDA data on a frame-by-frame method - i.e. not a 'stack', but simply a single image which is replaced every frame update
    if shared_data.config.mda_config.vis_method == 'frameByFrame' or DataStructure['layer_name']=='Live':
        liveImage = DataStructure['data'][0]
        # NOTE: no metadata_refactor here -- the frameByFrame display path never
        # reads the refactored metadata, and on MMCORE_PLUS the acquisition
        # callback has already refactored it once. (multiDstack below does use it.)
        if liveImage is None:
            return
        if acqstate == False:
            return
        # Guarantee C-contiguous memory before handing to napari; avoids a
        # hidden copy inside napari's layer setter when the array is F-order
        # or non-contiguous (e.g. a strided slice from some camera drivers).
        liveImage = np.ascontiguousarray(liveImage)
        liveImageLayer = getLayerIdFromName(layerName,napariViewer,shared_data)

        #If it's the first liveImageLayer
        if not liveImageLayer:
            logging.info('napariUpdateLive: creating "%s" layer, shape=%s dtype=%s', layerName, liveImage.shape, liveImage.dtype)
            nrLayersBefore = len(napariViewer.layers)
            #The following line takes 2 seconds to run: #TODO: optimize
            # rendering='attenuated_mip' is a 3-D volumetric mode; for 2-D
            # live images use the default 2-D renderer (omit the kwarg).
            # FastImage: same-shape frames below skip napari's async slicer
            # (~23 ms -> ~5 ms of GUI-thread time per frame at 256x256).
            layer = add_fast_image(napariViewer, liveImage, colormap=DataStructure['layer_color_map'],name = layerName)
            layer.contrast_every_n_frames = _get_contrast_refresh_interval(shared_data)
            #Set correct scale - in nm
            _apply_pixel_scale(layer, shared_data)
            # New live/MDA/album layers default to napari's native "continuous"
            # auto-contrast (the same flag its own AutoScaleButtons drive) --
            # the user can switch to "once" or drag the sliders manually via
            # napari's own layer controls to hold the range constant. In-place
            # data updates below bypass napari's slicing pipeline, so this flag
            # alone would never actually refresh anything here; the throttled
            # call in _maybe_refresh_contrast is what makes "continuous" work
            # for this path without paying a full min/max scan every frame
            # (bench_live_display measured that as ~25-30% of steady-state
            # frame time at 512-2048px).
            set_continuous_auto_contrast(napariViewer, layer)
            _get_contrast_frame_counters(shared_data)[layerName] = 0
            napariViewer.reset_view()
        #Else if the layer already exists, replace it!
        else:
            # layer is present; update in-place to avoid reallocating the
            # layer's internal data pointer when shape and dtype match.
            layer = napariViewer.layers[liveImageLayer[0]]
            if layer.data.shape == liveImage.shape and layer.data.dtype == liveImage.dtype:
                layer.data[:] = liveImage
                layer.refresh()  # in-place mutation doesn't trigger napari's setter; must refresh manually
                # A FastImage throttles its own continuous auto-contrast rescan.
                if not isinstance(layer, FastImage):
                    _maybe_refresh_contrast(shared_data, layer, layerName)
            else:
                # Shape/dtype changed (e.g. ROI or binning changed mid-session) --
                # force an immediate contrast recompute rather than waiting for the
                # throttle, since limits fitted to the old shape/range would
                # otherwise look wrong until the next scheduled refresh.
                layer.data = liveImage
                layer.reset_contrast_limits()
                _get_contrast_frame_counters(shared_data)[layerName] = 0
            logging.debug('Put liveImage in the live layer')
            
    #Visualise the MDA data via a 'stack' - i.e. a multiD method where the user can (later) scroll through the frames
    elif shared_data.config.mda_config.vis_method == 'multiDstack':
        # layerName is never 'Live' here: the frameByFrame branch above takes
        # every 'Live'-named frame regardless of vis_method.
        if DataStructure['finalisationProcedure'] == False:
            latestImage = DataStructure['data'][0]
            metadata = utils.metadata_refactor(DataStructure['data'][1],shared_data)
            if latestImage is None:
                return
            if acqstate == False:
                return
            # Guarantee C-contiguous memory for zarr writes (same reason as frameByFrame).
            latestImage = np.ascontiguousarray(latestImage)

            # Make sure a layer matching this plan and frame exists. Normally it
            # was already built when Acquire was clicked (_precreate_mda_layer)
            # and validated by the first frame, so this is a dict lookup.
            _prepare_mda_layer_for_frame(shared_data, napariViewer, layerName,
                                         DataStructure['layer_color_map'], latestImage, metadata)

            # One writer per frame (T-D2). The acquisition side writes every
            # frame -- that is why it exists, the vis queue drops frames --
            # and stamps the index it used. When that stamp is present this
            # frame is already in the store, so writing it again is a full
            # chunk re-encode of identical data, on the GUI thread. Reuse
            # the index instead; it is also the one actually written.
            sliceTuple = metadata.get(ZARR_WRITTEN_SLICE_KEY)
            if sliceTuple is None:
                # No acquisition-side write for this frame: both pycromanager
                # paths, and any frame whose ring write failed. The display
                # path is then the only writer and must do the work.
                sliceTuple = _slice_index_for_axes(shared_data, metadata['Axes'])
                shared_data.mdaZarrData[layerName][sliceTuple + (slice(None),slice(None))] = latestImage

            #One batched call, not one per dimension (T-E1). Each scalar
            #call assigns napari's `Dims.point` separately, emitting a
            #`point` event and forcing a complete re-slice -- chunk fetch,
            #decompress, contrast rescan, GPU upload -- so a 4-D plan cost
            #four full re-slices per displayed frame. `set_current_step`
            #also accepts sequences, and that form routes through a single
            #`set_point`, which builds the whole tuple and assigns `point`
            #once. Measured against the pinned napari 0.7.0: 4 point events
            #for the per-axis loop, 1 for the batched call, same resulting
            #`current_step`.
            displaySlice = _slice_safe_to_display(shared_data, sliceTuple)
            napariViewer.dims.set_current_step(list(range(len(displaySlice))),
                                               list(displaySlice))

            # No explicit contrast call here: `set_current_step` above
            # already ran napari's own slicing pipeline, which natively
            # recomputes contrast limits on every re-slice while the
            # layer's `_keep_auto_contrast` (napari's own "continuous"
            # flag) is True, and does nothing while it's False ("once"
            # already consumed, or the user is holding a manual range).

            #Store exactly which axes is rendered
            _record_rendered_axes(shared_data, metadata['Axes'])
                    
        elif DataStructure['finalisationProcedure'] == True:
            #Render the missing images in the MDA acquisition.
            #
            #This used to be an O(N_events x M_rendered) subset scan with a
            #`time.sleep(0.001)` and an NDTiff `read_image()` per missing frame,
            #on the GUI thread -- and because the vis queue is fps-throttled,
            #"missing" is most of the acquisition, so a large MDA froze the UI
            #for seconds at the end of every run. The scan is now a set lookup
            #and the pass is skipped entirely on backends that have no NDTiff
            #dataset to read back from (T-D4).
            shared_data._busy = True
            try:
                _backfill_missing_slices(shared_data, layerName)
            finally:
                shared_data._busy = False

            #napari does not watch a zarr array for writes, so whatever the
            #backfill (or the acquisition-side writer) put in the store only
            #appears once the layer is refreshed and the sliders are pointed at
            #a real slice.
            finalLayer = getLayerIdFromName(layerName, napariViewer, shared_data)
            if finalLayer:
                try:
                    napariViewer.layers[finalLayer[0]].refresh()
                except (AttributeError, IndexError, KeyError) as exc:
                    logging.debug('Final layer refresh skipped: %s', exc)
            logging.debug('Finalised up visualisation...')

    shared_data.last_display_update_time = time.time()

class _AcqTransitionSignals(QObject):
    """Live/MDA transition progress, so the toggle can disable itself (T-F10).

    `started` fires when a transition has to wait for a previous acquisition
    worker to finish tearing down; `finished` carries True if it did stop in
    time, False if `ACQ_STOP_TIMEOUT_S` elapsed. Both are emitted on the GUI
    thread, so a widget slot can act on them directly.
    """

    started = pyqtSignal()
    finished = pyqtSignal(bool)


class LivePollPacer:
    """Idle schedule for the live-sequence pull loop.

    The loop asks "is a frame ready?" and idles when not. A flat 0.5 ms idle
    polled ~21 times per delivered frame at 50 ms exposure (5595 polls for 268
    frames), and every poll is a hardware-locked MIL call holding the GIL the
    GUI thread needs to paint. A frame cannot arrive much sooner than one frame
    interval after the previous one, so after each frame the pacer idles for
    `COARSE_FRACTION` of that interval in one go, then polls finely (every
    `FINE_FRACTION` of it) until the next frame lands. Added latency is bounded
    by the fine step, not the coarse one.

    The interval is an EMA of the per-frame gap between pulls (gap divided by
    the camera frames that pull consumed, so a pull that skipped frames under
    the `latest` policy does not read as one long interval -- that fed back
    into ever-longer coarse sleeps), seeded from the exposure. A sample is
    clamped to `MAX_SAMPLE_GROWTH` x the estimate so
    one long stall (owner thread busy with a stage move) cannot inflate the
    estimate into oversleeping several frames. Pure logic, clock-injectable.
    """

    COARSE_FRACTION = 0.9
    FINE_FRACTION = 0.03
    MIN_IDLE_S = 0.0005
    MAX_IDLE_S = 0.05
    EMA_ALPHA = 0.2
    MAX_SAMPLE_GROWTH = 2.0

    def __init__(self, expected_interval_s, clock=time.perf_counter):
        try:
            expected = float(expected_interval_s)
        except (TypeError, ValueError):
            expected = 0.0
        # A zero/unknown exposure leaves the pacer at its finest step.
        self.interval_s = max(expected, 0.0)
        self._clock = clock
        self._last_frame = None

    def _clamp(self, seconds):
        return min(max(seconds, self.MIN_IDLE_S), self.MAX_IDLE_S)

    def frame_arrived(self, now=None, frames=1):
        now = self._clock() if now is None else now
        if self._last_frame is not None:
            gap = (now - self._last_frame) / max(int(frames), 1)
            if self.interval_s > 0:
                gap = min(gap, self.interval_s * self.MAX_SAMPLE_GROWTH)
                self.interval_s += self.EMA_ALPHA * (gap - self.interval_s)
            else:
                self.interval_s = gap
        self._last_frame = now

    def idle_sleep(self, now=None):
        now = self._clock() if now is None else now
        fine = self._clamp(self.interval_s * self.FINE_FRACTION)
        if self._last_frame is None:
            return fine
        remaining = self.interval_s * self.COARSE_FRACTION - (now - self._last_frame)
        if remaining > fine:
            return self._clamp(remaining)
        return fine


class _NoPycromanagerHardwareError(Exception):
    """Stands in for pycromanager's HardwareControlException while pycromanager is unimported."""


def _pycromanager_hardware_control_exception():
    """pycromanager's HardwareControlException, without importing pycromanager for it.

    Only pycromanager's acquisition engine raises it, and that engine cannot run before
    pycromanager is imported (start_headless does that on its two backends). On
    PyMMCorePlus, importing it would cost ~2.7 s on the first Live click.
    """
    if 'pycromanager' not in sys.modules:
        return _NoPycromanagerHardwareError
    from pycromanager.acquisition.acq_eng_py.internal.engine import HardwareControlException
    return HardwareControlException


class napariHandler:
    # Max time to wait, in acqModeChanged, for a previous acquisition worker to
    # fully stop before allowing a new one to start. Generous relative to normal
    # native cancel/drain time (sub-second in practice) without hanging the
    # calling (usually GUI) thread indefinitely if teardown is genuinely stuck.
    ACQ_STOP_TIMEOUT_S = 10.0

    # Frame-ring depth used when the ring only feeds the display + RT-analysis
    # fan-out. Both of those drop frames at their own gate anyway, so a backlog
    # buys nothing and a shallow ring turns a slow consumer into a visible
    # `dropped` count instead of into latency.
    FRAME_RING_CAPACITY_DISPLAY = FRAME_RING_CAPACITY
    # Depth used when the consumer also has to write every frame into the
    # multiDstack zarr store: a dropped frame there is a permanently black slice
    # (the MMCORE_PLUS backend has no NDTiff store to recover it from), so the
    # ring must absorb a disk-write hiccup rather than overwrite.
    FRAME_RING_CAPACITY_STORAGE = 256

    #: How long to wait for pymmcore-plus' output handler to finalise the file it
    #: wrote after the sequence ends. OME-TIFF assembles the whole stack at that
    #: point, so this is proportional to acquisition size, not a quick flush.
    MDA_WRITER_FINALISE_TIMEOUT_S = 300.0
    # How long _stop_frame_ring_consumer waits for the consumer to drain and exit.
    FRAME_RING_DRAIN_TIMEOUT_S = 10.0
    # True only while run_liveSequence_worker is driving the camera. A class
    # attribute (not just an __init__ assignment) so a stray late callback on a
    # half-built or torn-down handler reads False rather than raising.
    _live_sequence_active = False

    # Floor of the idle back-off in run_liveSequence_worker when the circular
    # buffer is empty. The actual schedule comes from LivePollPacer, which
    # paces polls to the frame interval; this is its finest step. Every poll
    # is one @_hardware_locked MIL call, so it cannot be zero: on
    # PYCROMANAGER_JAVA it is a bridge round trip, and the lock is shared with
    # the GUI thread's stage/config calls.
    LIVE_SEQUENCE_POLL_S = LivePollPacer.MIN_IDLE_S
    #: How often the live worker re-checks `acqstate` while the
    #: MicroscopeService owns the pull loop (T-B3). Coarser than the
    #: pull poll: this thread is only waiting for the stop flag.
    LIVE_SEQUENCE_STOP_POLL_S = 0.02

    def __init__(self, shared_data,liveOrMda='live') -> None:
        logging.debug('#nH - ititalisation of napariHandler')
        self.shared_data = shared_data
        self.napariViewer = shared_data.napariViewer
        if liveOrMda == 'live':
            self.liveOrMda = 'live'
            self.acqstate = shared_data.liveMode
        elif liveOrMda == 'mda':
            self.liveOrMda = 'mda'
            self.acqstate = shared_data.mdaMode
        # Define a flag to control the continuous task
        self.stop_continuous_task = False
        # empty queue for (live) image data
        self.visualisation_queue = deque(maxlen=10)
        # Create a queue to pass image data between threads
        self.image_queue_analysis = deque(maxlen=10)
        # Create a signal to communicate between threads
        self.mda_acq_done_signal = pyqtSignal(bool)
        #Event when a new image is put in the queue
        self._new_image = Event() #Event when a new image is put in the queue
        # Worker handle – set by startMDA/LiveVisualisation, cleared on stop
        self.visualisation_worker = None
        # Guards the stop -> start transition so two acquisition workers can never
        # drive the same native MMCore/Java engine concurrently (see the
        # access-violation crash this fixes: rapid Live/MDA toggling started a new
        # worker while the old one was still tearing down the same core.mda /
        # Acquisition object). RLock (not Lock): the worker's own cleanup sets
        # shared_data.liveMode/mdaMode = False from inside the worker thread
        # (below), which re-enters acqModeChanged and would deadlock a plain Lock.
        self._acq_transition_lock = RLock()
        self._worker_stopped_event = Event()
        self._worker_stopped_event.set()  # no worker running yet
        # T-F10: the ON path may have to wait up to ACQ_STOP_TIMEOUT_S for the
        # previous worker. That wait must never happen on the GUI thread, so it
        # is handed to a short-lived thread and the transition resumes from a
        # GUI-thread callback. True while such a continuation is pending.
        self._transition_deferred = False
        self.transition_signals = _AcqTransitionSignals()
        self.acquisition_worker = None  # handle to the in-flight worker, mirrors self.visualisation_worker
        # Bounded hand-off between the frameReady callback (which runs
        # synchronously on pymmcore-plus' MDA thread, see
        # grab_image_liveVis_PyMMCore) and _frame_ring_consumer_loop, which does
        # the actual per-frame work. Re-created with a mode-appropriate capacity
        # in _start_frame_ring_consumer; a ring exists from construction so a
        # stray late callback can never hit an AttributeError.
        self.frame_ring = FrameRing(self.FRAME_RING_CAPACITY_DISPLAY)
        self._frame_ring_thread = None
        self._zarr_writer = None
        self._frame_ring_stop = Event()
        # See _effective_vis_method(); set by run_liveSequence_worker.
        self._live_sequence_active = False

        #Sleep time to keep responsiveness
        self.sleep_time = 1/shared_data.config.visualisation_config.fps #in sec
        self.layerName = 'newLayer'

    def mdaacqdonefunction(self, success=True):
        logging.debug('#nH - mdaacqdonefunction called in napariHandler')
        self.shared_data.mdaacqdonefunction(success)
    
    def put_data_in_visualisation_and_analysis_queues(self,visualisation_queue,analysis_entries,image,metadata):
        """Fan a single acquired frame out to the visualisation queue and to
        every active RT-analysis queue.

        `analysis_entries` is the `shared_data.RTAnalysisQueuesThreads` list
        itself (dicts with 'Queue'/'Thread' keys), not a list of queues. The
        previous signature took a freshly-built list of queues and then rescanned
        RTAnalysisQueuesThreads by object identity to recover the thread that
        owns each one -- O(n^2) plus a throwaway list allocation on every frame.

        The `if len(queue) < 1` drop-gate is deliberate: deeper queueing was
        benchmarked and rejected (see docs/bench-live-display.md). A frame is
        dropped for any consumer that has not yet finished the previous one.
        """
        #External API: newest-frame slot and (rate-limited) frame event
        if getattr(self.shared_data, 'api_events', None) is not None:
            from glados_pycromanager.api.hooks import on_frame
            on_frame(self.shared_data, image, metadata, self.liveOrMda)
        #Queue for visualisation of the data
        if len(visualisation_queue) < 1:
            visualisation_queue.append([image,metadata]) 
            self.new_image() #give the signal that we have a new image ready to be visualised

        # Timed with perf_counter() only when DEBUG is actually enabled -- this
        # runs once per acquired frame (on the frame-ring consumer thread, or on
        # the pycromanager image_process_fn thread), which can be tens of
        # thousands of times per second with hardware-sequenced acquisition; an
        # f-string here would format eagerly on every call regardless of level.
        debug_enabled = logging.getLogger(__name__).isEnabledFor(logging.DEBUG)
        start = time.perf_counter() if debug_enabled else None

        #Queue(s) for RT analysis of the data -- single pass, thread read directly
        #off the same entry rather than looked up by queue identity.
        for entry in analysis_entries:
            queue = entry.get('Queue') if hasattr(entry, 'get') else None
            if queue is None:
                continue
            if len(queue) < 1:
                queue.append([image,metadata])
                thread = entry.get('Thread')
                if thread is not None:
                    thread.new_image()

        if debug_enabled:
            end = time.perf_counter()
            logging.debug("RT analysis fan-out: %.4fms", (end-start)*1000)

    def grab_image_liveVisualisation_and_liveAnalysis(self,image,metadata, event_queue):
        """
        Function that runs on every frame obtained in live mode and puts it in the image queue(s)

        Inputs: array image: image from micromanager
                metadata: metadata from micromanager
        """
        if logging.getLogger(__name__).isEnabledFor(logging.DEBUG):
            logging.debug(f'#nH - Updated live preview requesting grab_image_liveVisualisation_and_liveAnalysis at time {time.time()}')
        if self.acqstate:
            self.put_data_in_visualisation_and_analysis_queues(self.visualisation_queue,self.shared_data.RTAnalysisQueuesThreads,image,metadata)
            #Give image and metadata back for storage done by pycromanager in case of MDA, NOT in case of live-viewing.
            if not self.shared_data.liveMode:
                recorder = getattr(self, '_metadata_recorder', None)
                if recorder is not None and isinstance(metadata, dict):
                    # "Store metadata": pycromanager stores the dict returned here.
                    recorder.record(metadata.get('Axes'), metadata, recorder.stamp(metadata))
                return image, metadata
        else:
            logging.info('Broke off live mode')
            event_queue.clear()
            try:
                self.shared_data.MILcore.stop_sequence_acquisition()
                logging.debug('aborted acquisition')
            except (RuntimeError, OSError, AttributeError) as exc:
                logging.warning('Stop-sequence on live abort failed: %s', exc)
            return None
    
    def grab_image_liveVis_PyMMCore(self,image: np.ndarray, event: useq.MDAEvent, metadata: dict):
        """frameReady callback — a pure hand-off, nothing else.

        This is connected with Qt.DirectConnection (see
        _connect_mda_signal_direct), so it runs *synchronously on
        pymmcore-plus' own MDA thread*: everything done here happens in front
        of the next camera frame. It therefore only pushes the frame into
        `self.frame_ring` and returns; metadata refactoring, the zarr write and
        the analysis fan-out all happen on the consumer thread
        (_frame_ring_consumer_loop).

        The broad try/except stays: an uncaught exception on a DirectConnection
        callback otherwise vanishes silently — the MDA keeps running and the
        frame count in the log looks normal, but no frame reaches the vis queue.
        """
        if self.acqstate:
            try:
                if not getattr(self, '_first_frame_logged', False):
                    logging.info('grab_image_liveVis_PyMMCore: first frame received, shape=%s dtype=%s', image.shape, image.dtype)
                    self._first_frame_logged = True
                recorder = getattr(self, '_metadata_recorder', None)
                if recorder is not None:
                    # "Store metadata": ns timestamps into the frame's own metadata
                    # (so they reach the NDTiff below) and one row of the frame table.
                    recorder.record(ndtiff_coordinates(event), metadata, recorder.stamp(metadata))
                writer = getattr(self, '_ndtiff_writer', None)
                if writer is not None:
                    # Storage first, and with backpressure: a frame the archive drops
                    # is lost data, where the ring below may shed display frames (T-D8).
                    # This is only a queue put; the write happens on the writer thread.
                    submit_ndtiff_frame(writer, image, event, metadata)
                self.frame_ring.push(image, metadata)
            except Exception:
                logging.exception('grab_image_liveVis_PyMMCore: frame hand-off failed (frame dropped)')
        else:
            logging.info('Need to break off!')
            self.shared_data.MILcore.stop_sequence_acquisition()

    def _effective_vis_method(self) -> str:
        """The visualisation method actually in force for the current frame.

        T-C4. `multiDstack` renders by indexing a zarr array with the
        acquisition axes of an MDAEvent. The sequence live path (T-C3) has no
        MDAEvents and no real axes -- its `Axes` is a synthesised
        `{'time': n}` counter -- so that rendering cannot work with it, and
        letting it try would write frames into a store nothing can index back
        out: silent black slices, exactly what T-C4 exists to prevent.

        `frameByFrame` is the honest answer for a preview, and it is also what
        the display already does: `_napariUpdateLive_locked` routes any
        DataStructure named 'Live' to its frameByFrame branch regardless of
        `vis_method`. This makes the storage side agree with the display side
        instead of quietly disagreeing with it.

        The user's configured value is never written back -- this is an
        override for the duration of live mode, not a settings change, so a
        crash mid-live cannot leave `frameByFrame` persisted.
        """
        configured = self.shared_data.config.mda_config.vis_method
        if self._live_sequence_active and configured == 'multiDstack':
            return 'frameByFrame'
        return configured

    def _process_ring_frame(self, image, metadata):
        """Per-frame work, off the acquisition thread.

        Was the body of grab_image_liveVis_PyMMCore until T-A7. Since T-D3 the
        zarr write is only *queued* here -- `ZarrFrameWriter` does it on its own
        thread -- so this stays fast even when the disk does not.
        """
        metadata = utils.metadata_refactor(metadata, self.shared_data)
        # For multiDstack MDA: write every frame directly to zarr so fast acquisitions
        # don't leave black slices (vis queue only passes ~fps frames/s, rest are dropped).
        # _effective_vis_method (not the raw config) so the sequence live path, which
        # has no real acquisition axes to index the store by, never gets here (T-C4).
        if self._effective_vis_method() == 'multiDstack':
            self._try_write_frame_to_zarr(image, metadata)
        self.put_data_in_visualisation_and_analysis_queues(self.visualisation_queue,self.shared_data.RTAnalysisQueuesThreads,image,metadata)

    def _frame_ring_consumer_loop(self):
        """Drain `self.frame_ring` until stopped, then drain what is left.

        Never touches the producer's timing: a slow frame here costs a ring
        drop, not a stalled camera thread.
        """
        native_id = get_native_id()
        self.shared_data.register_perf_thread_label(native_id, 'Frame-ring consumer (frameReady -> vis/RT queues)')
        try:
            while not self._frame_ring_stop.is_set():
                # Short timeout rather than an untimed wait: the stop flag is set
                # by another thread and must be noticed even if no frame follows.
                self.frame_ring.wait(timeout=0.1)
                self._drain_frame_ring()
            # Post-stop drain: frames pushed between the last camera frame and
            # the stop request still have to be written/displayed.
            self._drain_frame_ring()
        finally:
            self.shared_data.unregister_perf_thread_label(native_id)

    def _drain_frame_ring(self):
        while True:
            item = self.frame_ring.pop_next()
            if item is None:
                return
            try:
                self._process_ring_frame(item[0], item[1])
            except Exception:
                logging.exception('Frame-ring consumer: frame processing failed (frame dropped)')

    def _start_frame_ring_consumer(self, needs_every_frame: bool):
        """Start the consumer thread for one acquisition run.

        `needs_every_frame` selects the ring depth: the multiDstack MDA path
        writes each frame into zarr, where a drop is a permanently black slice.
        """
        self._stop_frame_ring_consumer()  # idempotent; also joins a stale thread
        capacity = self.FRAME_RING_CAPACITY_STORAGE if needs_every_frame else self.FRAME_RING_CAPACITY_DISPLAY
        self.frame_ring = FrameRing(capacity)
        self._frame_ring_stop = Event()
        self._frame_ring_thread = Thread(
            target=self._frame_ring_consumer_loop,
            name=f'GladosFrameRing-{self.liveOrMda}',
            daemon=True,
        )
        self._frame_ring_thread.start()
        logging.debug('Frame-ring consumer started (capacity=%d)', capacity)

    def _stop_frame_ring_consumer(self):
        """Stop the consumer, wait for it to drain, and report dropped frames.

        Then stop the storage writer -- strictly in that order, since the
        consumer is what submits to it, and a writer closed first would reject
        the frames still coming out of the ring's post-stop drain.
        """
        thread = self._frame_ring_thread
        self._frame_ring_thread = None
        if thread is not None:
            self._frame_ring_stop.set()
            # Wake it out of frame_ring.wait() immediately instead of waiting out the
            # poll timeout.
            self.frame_ring.event.set()
            thread.join(timeout=self.FRAME_RING_DRAIN_TIMEOUT_S)
            if thread.is_alive():
                logging.warning('Frame-ring consumer did not stop within %.0fs', self.FRAME_RING_DRAIN_TIMEOUT_S)
            dropped = self.frame_ring.dropped
            pushed = self.frame_ring.pushed
            if dropped:
                logging.warning('Frame ring dropped %d of %d frames this acquisition (consumer could not keep up)', dropped, pushed)
            else:
                logging.info('Frame ring handed over %d frames, none dropped', pushed)
        # Unconditional: the writer is started lazily on the first frame, so it
        # can outlive a consumer that was never started or was already stopped.
        self._stop_zarr_writer()

    def _try_write_frame_to_zarr(self, image: np.ndarray, metadata: dict):
        """Write a single frame to the multiDstack zarr array, bypassing the vis queue.

        Called from the frame-ring consumer thread (T-A7 moved it off the frameReady
        callback, which runs on pymmcore-plus' own MDA thread); zarr supports concurrent
        writes to non-overlapping chunks so this is safe alongside the vis worker.
        """
        layerName = self.shared_data.newestLayerName
        if not layerName:
            return
        zarr_data = self.shared_data.mdaZarrData.get(layerName)
        if zarr_data is None:
            return
        try:
            dimensionOrder, n_entries_in_dims, uniqueEntriesAllDims = \
                _get_cached_dimensions(self.shared_data)
            sliceTuple = ()
            for dim_name in dimensionOrder:
                current_val = metadata['Axes'][dim_name]
                slice_id = int(np.searchsorted(uniqueEntriesAllDims[dim_name], current_val))
                sliceTuple += (int(slice_id),)
            destination = sliceTuple + (slice(None), slice(None))
            image = np.ascontiguousarray(image)
            # Hand the write to the storage writer thread rather than doing it
            # here (T-D3). A zarr write is disk-bound -- ~9 ms for a 1024x1024
            # uint16 frame, ~4x that on a 2048x2048 sensor -- and this is the
            # frame-ring consumer, which also feeds the display and every RT
            # analysis queue. Charging disk latency to that thread capped the
            # whole frame path at roughly 110 fps and, once the camera outran it,
            # the overwrite-oldest ring silently shed frames that MMCORE_PLUS has
            # no NDTiff store to recover. The writer's own queue absorbs the
            # burst and pushes back instead of dropping.
            writer = self._get_zarr_writer(zarr_data)
            if writer is not None:
                writer.submit(destination, image, tag=sliceTuple)
            else:
                zarr_data[destination] = image
            # Tell the display path this exact frame is in the store already, and
            # at which index (T-D2). The metadata dict travels with the frame
            # through the vis queue and metadata_refactor mutates in place, so the
            # key survives the GUI thread's second call to it. Stamped once the
            # frame is committed to the writer, which retries nothing but does
            # report every failure -- a frame it drops is logged loudly rather
            # than quietly re-written by the GUI thread a full second later.
            metadata[ZARR_WRITTEN_SLICE_KEY] = sliceTuple
        except Exception as exc:
            logging.debug('_try_write_frame_to_zarr skipped: %s', exc)

    def _get_zarr_writer(self, zarr_data):
        """The writer thread for `zarr_data`, started on first use.

        Started lazily rather than alongside the ring consumer because the store
        can be created from either of two places and neither is the consumer's
        start: `_preinit_mda_zarr` builds it before `run_mda()` on the fast-camera
        path, and the display path builds it on the first displayed frame
        otherwise. Keying on the array object means a store re-created mid-session
        (the dimension-mismatch branch does exactly that) retires the old writer
        instead of writing into a discarded array.
        """
        writer = self._zarr_writer
        if writer is not None and writer.array is zarr_data and writer.is_running:
            return writer
        self._stop_zarr_writer()
        try:
            label = getattr(self, 'liveOrMda', 'acq')
            writer = ZarrFrameWriter(zarr_data, name=f'GladosZarrWriter-{label}')
            writer.start()
        except Exception:
            logging.exception('Could not start the zarr writer; writing inline instead')
            return None
        self._zarr_writer = writer
        # Published on shared_data because the display path
        # (`_napariUpdateLive_locked`) is a module-level function with no handler
        # reference, and needs to know how far behind the disk actually is. This
        # is the documented convention for cross-component state.
        self.shared_data.zarrFrameWriter = writer
        return writer

    def _stop_zarr_writer(self):
        """Drain and stop the writer. Idempotent.

        Must run before anything reads the store back (the finalisation pass) and
        before the layer's TemporaryDirectory can be released underneath it.
        """
        writer = self._zarr_writer
        self._zarr_writer = None
        if getattr(self.shared_data, 'zarrFrameWriter', None) is writer:
            self.shared_data.zarrFrameWriter = None
        if writer is None:
            return
        try:
            writer.close()
        except Exception:
            logging.exception('Stopping the zarr writer failed')

    def _preinit_mda_zarr(self, shared_data) -> bool:
        """Pre-create the zarr backing store before run_mda() fires.

        On fast cameras (demo cam) all frameReady callbacks complete before the
        vis worker creates the zarr array, causing _try_write_frame_to_zarr to
        return early (zarr_data is None) for every frame. Creating zarr here,
        while still on the background worker thread, fixes that race.
        """
        layerName = shared_data.newestLayerName
        if not layerName or layerName == 'Live':
            return False
        try:
            dimensionOrder, n_entries_in_dims, uniqueEntriesAllDims = \
                _get_cached_dimensions(shared_data)
            # Read the frame shape through MIL's get_roi()-derived accessor, not a raw
            # core.getImageHeight()/getImageWidth() call. On at least one real camera
            # (as opposed to the demo cam this function's race was written for) those
            # returned the unbinned sensor ROI extents rather than the actual binned
            # frame size -- 3200x3200 pre-created here against 800x800 frames actually
            # written, so every ZarrFrameWriter write raised
            # "could not broadcast input array from shape (800,800) into shape
            # (3200,3200)" and every frame of the acquisition was lost. get_roi() is
            # the same source _get_image_shape() uses to reshape live frames, which
            # does not exhibit this mismatch.
            h = int(self.shared_data.MILcore.get_image_height())
            w = int(self.shared_data.MILcore.get_image_width())
            dtype = _camera_dtype(self.shared_data)
            expected_shape = tuple(n_entries_in_dims) + (h, w)
            # A store from a previous acquisition under the same layer name
            # (repeated MDA, or a ROI/binning change) with the wrong shape is
            # discarded: reusing it as-is made every ZarrFrameWriter write of this
            # acquisition fail with a zarr "could not broadcast" error. A matching
            # one is kept, which lets frameReady callbacks write immediately even
            # for a repeated acquisition under the same layer name.
            _discard_mismatched_mda_zarr(shared_data, layerName, expected_shape, dtype)
            if shared_data.mdaZarrData.get(layerName) is not None:
                return False
            _create_mda_zarr(shared_data, layerName, n_entries_in_dims, h, w, dtype)
            return True
        except Exception as exc:
            logging.warning('_preinit_mda_zarr failed: %s', exc)
            return False

    def PyMMCore_finishedAcqCallback(self,sequence: useq.MDASequence):
        logging.info("MDA sequence finished: %s", sequence)
        self.shared_data.tempData = sequence

    def PyMMCore_cancelledAcqCallback(self,sequence: useq.MDASequence):
        logging.info("MDA sequence cancelled: %s", sequence)
        self.shared_data.tempDataC = sequence

    def _open_ndtiff_store(self, path):
        """Open this acquisition's NDTiff archive before run_mda() starts (T-D8)."""
        self._finish_ndtiff_store()  # never leave a previous store half-open
        # See the matching comment in _preinit_mda_zarr: use MIL's get_roi()-derived
        # accessors, not raw core.getImageWidth()/getImageHeight(), which on some
        # real cameras report the unbinned sensor ROI rather than the actual frame
        # size. Only sizes this writer's queue capacity, so being wrong here was not
        # itself a crash -- just an overly conservative budget -- but there is no
        # reason to keep the same stale read in two places.
        frame_nbytes = (int(self.shared_data.MILcore.get_image_width())
                         * int(self.shared_data.MILcore.get_image_height())
                         * int(self.shared_data.MILcore.get_bytes_per_pixel()))
        recorder = getattr(self, '_metadata_recorder', None)
        dataset, writer = open_ndtiff_store(
            path, frame_nbytes, summary_metadata=getattr(recorder, 'summary', None))
        self._ndtiff_dataset = dataset
        self._ndtiff_writer = writer
        self.shared_data.pyMMCdataset = dataset

    def _finish_ndtiff_store(self):
        """Drain, finish and publish the NDTiff archive. Idempotent.

        Publishing goes through `appendNewMDAdataset`, which also marks it as this
        acquisition's dataset, so `MDAGlados._resolve_finished_acquisition_data`
        hands it to downstream nodes exactly as it does a pycromanager dataset.
        """
        writer = getattr(self, '_ndtiff_writer', None)
        dataset = getattr(self, '_ndtiff_dataset', None)
        self._ndtiff_writer = None  # frameReady stops submitting from here on
        self._ndtiff_dataset = None
        if dataset is None:
            return
        finish_ndtiff_store(dataset, writer)
        self.shared_data.appendNewMDAdataset(dataset)

    def _begin_metadata_recording(self, saving, dataset_path=None):
        """Start the "Store metadata" recorder of this MDA, or leave it None.

        Only for an acquisition that is being saved with the option on. Runs on the
        acquisition worker: the summary reads the hardware state and every device
        property once. See Core/acquisition_metadata.py.
        """
        self._metadata_recorder = None
        shared_data = self.shared_data
        if not saving or not getattr(shared_data, '_mdaStoreMetadata', False):
            return None
        try:
            from glados_pycromanager.Core.acquisition_metadata import (
                AcquisitionMetadataRecorder, build_summary)
            plan = getattr(shared_data, '_mdaModeParams_useq', None)
            summary = build_summary(shared_data, plan=plan, dataset_path=dataset_path)
            self._metadata_recorder = AcquisitionMetadataRecorder(summary, dataset_path)
        except Exception:
            logging.exception('Could not start recording acquisition metadata')
        return self._metadata_recorder

    def _apply_fiji_hyperstack(self, dataset_path):
        """Make the finished NDTiff open in Fiji as a hyperstack (Core/fiji_hyperstack.py).

        Must run after the files are closed and before the MDA reports done: MATLAB
        clients check the files right after ``mda.finished``. Never raises; the result
        also goes into the Store-metadata summary, so call it before
        `_finish_metadata_recording`.
        """
        from glados_pycromanager.Core.fiji_hyperstack import apply_after_mda
        return apply_after_mda(self.shared_data, dataset_path,
                               recorder=getattr(self, '_metadata_recorder', None))

    def _finish_metadata_recording(self, dataset_path=None, dataset=None, success=True):
        """Write the metadata side-car files. Idempotent (the recorder is dropped)."""
        recorder = getattr(self, '_metadata_recorder', None)
        self._metadata_recorder = None
        if recorder is None:
            return None
        try:
            paths = recorder.finish(
                dataset_path, success=success, dataset=dataset,
                cancelled=bool(getattr(self.shared_data, '_mdaCancelRequested', False)))
        except Exception:
            logging.exception('Could not write the acquisition metadata files')
            paths = None
        self.shared_data.mdaMetadataPaths = paths
        return paths

    def PyMMCore_startedAcqCallback(self,sequence: useq.MDASequence):
        logging.info("MDA sequence started")
        #This used to create an NDTiffDataset in a scratch TemporaryDirectory that
        #nothing ever wrote to. The NDTiff store is real now (T-D8): the MDA worker
        #opens it before run_mda() when the save format is 'ndtiff'. It must not be
        #created here, on the MDA thread, where it would replace that real store.
        self.shared_data.tempDataStart = sequence
    
    def grab_image_liveVisualisation_and_liveAnalysis_savedFn(self,axes,dataset, event_queue):
        """ 
        Function that runs on every frame obtained in live mode and putis in the image queue
        
        Inputs: array image: image from micromanager
                metadata: metadata from micromanager
        """
        if logging.getLogger(__name__).isEnabledFor(logging.INFO):
            logging.info(f'#nH - Updated preview requesting grab_image_liveVisualisation_and_liveAnalysis_savedFn at time {time.time()}')
        # shared_data.debugImageArrivalTimes.append(time.time())
        recorder = getattr(self, '_metadata_recorder', None)
        if recorder is not None:
            # "Store metadata": the engine wrote this frame itself, so only its axes and
            # hand-over time are known here; its tags are read back at the end.
            recorder.record(axes)
        if self.acqstate:
            #Check if there is any reason to read the image:
            reasonToReadImage = False
            #Check if it should be put in the visualisation queue
            if len(self.visualisation_queue) < 2:
                reasonToReadImage = True
            #Check if it should be put in any of the analysis queues
            for queue in [item['Queue'] for item in self.shared_data.RTAnalysisQueuesThreads]:
                if len(queue) < 2:
                    reasonToReadImage = True
            if len(self.image_queue_analysis) < 2:
                reasonToReadImage = True
                
            if reasonToReadImage:
                image = dataset.read_image(**axes)
                metadata = {}
                metadata['Axes']=axes
                logging.debug("metadata: %s", metadata)
                self.put_data_in_visualisation_and_analysis_queues(self.visualisation_queue,self.shared_data.RTAnalysisQueuesThreads,image,metadata)
            
        else:
            logging.info('Broke off live mode')
            event_queue.clear()
            try:
                self.shared_data.MILcore.stop_sequence_acquisition()
                logging.debug('aborted acquisition')
            except (RuntimeError, OSError, AttributeError) as exc:
                logging.warning('Stop-sequence on live abort failed: %s', exc)

        # return image, metadata
        
    def _live_sequence_metadata(self, raw, frame_index, constants):
        """Build the per-frame metadata dict for the sequence live path.

        The continuous-sequence path produces no MDAEvent, so there is no
        `mda_event` key and `utils.metadata_refactor` passes the dict straight
        through (it only rewrites `Axes` when an mda_event is present). What
        downstream code actually reads is `Axes`, so that has to be synthesised
        here with a monotonic time counter; `Time`, `Exposure`, `ROI` and
        `PixelSize_um` mirror the shape the MMCORE_PLUS frames carried.

        `constants` is read once per acquisition, not per frame -- Exposure,
        ROI and PixelSize_um are each an @_hardware_locked MIL call.
        """
        metadata = dict(raw) if raw else {}
        metadata.setdefault(
            'Time', datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S:%f")
        )
        metadata.update(constants)
        metadata['Axes'] = {'time': frame_index}
        return metadata

    def _live_sequence_pull_once(self, MILcore, pull_latest, constants, state) -> int:
        """Pull at most one frame from the circular buffer into the ring.

        Returns how many camera frames this pull consumed (0 if the camera had
        nothing ready; with `pull_latest` it can be >1, the skipped ones
        cleared), so truthiness still means "a frame was pushed". The count is
        what keeps LivePollPacer's interval estimate honest when frames are
        skipped. Extracted from `run_liveSequence_worker` because T-B3 runs it as
        the `MicroscopeService` loop body (on the hardware's owner thread)
        whenever a service is running, and as a plain worker-thread loop
        otherwise. It calls the raw MIL deliberately: on the owner thread the
        proxy would only add a `Request` object per call, and off it T-B1's
        lock already makes the call safe.
        """
        remaining = MILcore.get_remaining_image_count()
        if remaining <= 0:
            return 0
        if pull_latest:
            image, raw = MILcore.get_last_image_and_metadata()
            # Peeking consumes nothing, so the frames we skipped would sit
            # there until the buffer overflowed.
            MILcore.clear_circular_buffer()
        else:
            image, raw = MILcore.pop_next_image_and_metadata()
        frame_index = state['frame_index']
        self.frame_ring.push(
            image, self._live_sequence_metadata(raw, frame_index, constants))
        state['frame_index'] = frame_index + 1
        return remaining if pull_latest else 1

    def run_liveSequence_worker(self, parent):
        """Live mode as a continuous sequence acquisition (`live_mode_method='sequence'`).

        Blocks until `self.acqstate` goes False, so the caller's `while
        self.acqstate:` loop exits straight afterwards.

        **Why this exists.** The legacy live path is not a live mode at all --
        it is a `live_mode_nr_frames`-long MDA restarted in a loop, so every
        preview frame is driven through an acquisition engine. On MMCORE_PLUS
        that means a pydantic-validated `MDAEvent` per frame (`_iter_exec_output`
        / `exec_sequenced_event` dominate the committed profiles); on
        PYCROMANAGER_JAVA every frame is written into an NDTiff dataset and then
        read back *over the Java bridge*; and on both, the whole acquisition
        object is torn down and rebuilt every `live_mode_nr_frames` frames
        (~17 s at 60 fps with the default 999).

        This path does what MM's own live window, napari-micromanager and any
        plain pycromanager script do instead: start a continuous sequence
        acquisition and read the circular buffer. It is backend-blind because
        it only calls the MIL primitives added in T-C1 -- no engine, no event,
        no store.

        Frames go into the same `frame_ring` the frameReady callback uses
        (T-A7), so everything downstream of the ring is unchanged.
        """
        MILcore = self.shared_data.MILcore
        policy = self.shared_data.config.mda_config.live_pull_policy
        # Anything other than an explicit 'sequential' means 'latest'. Peeking
        # cannot overflow the buffer no matter how far behind the display
        # falls, which is the right default for a preview; 'sequential' is the
        # opt-in for "I need every frame, in order".
        pull_latest = policy != 'sequential'

        # T-C4: must be set before the ring consumer starts, since the very
        # first frame it processes already consults _effective_vis_method().
        self._live_sequence_active = True
        if self.shared_data.config.mda_config.vis_method == 'multiDstack':
            logging.info(
                "Live: visualisation forced to 'frameByFrame' for the duration of live "
                "mode (configured: 'multiDstack'). The sequence live path produces no "
                "acquisition axes to index a multiDstack zarr store by; the configured "
                "setting is unchanged and still applies to MDA."
            )

        self.shared_data.allMDAslicesRendered = set()
        # Mutable so `_live_sequence_pull_once` can advance it from whichever
        # thread ends up running the pull, and so the finally block's log line
        # can read it. Must exist before anything inside the try can raise.
        state = {'frame_index': 0, 'camera_frames': 0}
        service = getattr(self.shared_data, 'microscope_service', None)
        if service is not None and not service.running:
            service = None
        # T-B3: the setup and teardown calls go through the owner thread too
        # when there is one, so the hardware is only ever touched from it.
        hw = MILcore if service is None else service.proxy(priority=Priority.FRAME)
        try:
            # Display-only path: the display and RT analysis each drop frames at
            # their own gate, so a deep ring would buy latency, not throughput.
            # Inside the try so that a failure to start the consumer still clears
            # _live_sequence_active -- a stuck override would silently downgrade
            # the next MDA's multiDstack rendering.
            self._start_frame_ring_consumer(needs_every_frame=False)
            # Drop whatever a previous run left behind, so the first displayed
            # frame is not a stale one.
            hw.clear_circular_buffer()
            hw.start_continuous_sequence_acquisition(0)
            # Read once, not per frame -- see _live_sequence_metadata.
            constants = {
                'Exposure': hw.get_exposure(),
                'PixelSize_um': hw.get_pixel_size_um(),
                'ROI': hw.get_roi(),
            }
            logging.info(
                'Live: continuous sequence acquisition started (pull policy=%s, owner=%s)',
                policy, 'service' if service is not None else 'worker'
            )

            try:
                exposure_s = float(constants['Exposure'] or 0) / 1000.0
            except (TypeError, ValueError):
                exposure_s = 0.0
            pacer = LivePollPacer(exposure_s)

            def pull_once():
                produced = self._live_sequence_pull_once(
                    MILcore, pull_latest, constants, state)
                if produced:
                    state['camera_frames'] += produced
                    pacer.frame_arrived(frames=produced)
                return produced

            if service is not None:
                # T-B3: the thread that owns the hardware is the thread that
                # pulls the frames, so the frame path gains no extra hop. This
                # worker thread only waits for the stop flag; the service loop
                # still services queued UI intents between frames (and its
                # idle wait wakes early for one, however long the pacer asks).
                service.start_streaming(pull_once,
                                        idle_sleep=pacer.idle_sleep,
                                        label='live sequence')
                while self.acqstate and service.is_streaming:
                    time.sleep(self.LIVE_SEQUENCE_STOP_POLL_S)
                service.stop_streaming()
            else:
                while self.acqstate:
                    if not pull_once():
                        time.sleep(pacer.idle_sleep())
        finally:
            # stop first, then drain: the consumer must not be shut down while
            # the camera is still filling the ring.
            if service is not None:
                service.stop_streaming()
            try:
                hw.stop_sequence_acquisition()
            except Exception:
                logging.exception('Live: stop_sequence_acquisition() failed')
            self._stop_frame_ring_consumer()
            # Only after the consumer has drained: a frame still in flight must
            # see the same visualisation method as every frame before it.
            self._live_sequence_active = False
            try:
                if hw.is_sequence_running():
                    logging.warning(
                        'Live: sequence still running after stop_sequence_acquisition(); '
                        'a later start may be refused'
                    )
            except Exception:
                logging.exception('Live: is_sequence_running() check failed')
            logging.info(
                'Live: continuous sequence acquisition stopped after %d frames '
                '(%d camera frames consumed, the rest skipped by the latest-frame policy)',
                state['frame_index'], state['camera_frames']
            )

    @thread_worker
    def run_MILCoreAcquisition_worker(self,parent):
        """ 
        Worker which handles live mode on/off turning etc
        
        """
        HardwareControlException = _pycromanager_hardware_control_exception()
        shared_data.register_perf_thread_label(get_native_id(), 'MDA/acquisition worker')
        # T-B2: refresh the mirrored hardware constants once here, on the
        # acquisition thread, so the GUI-thread display path reads plain
        # attributes for the whole run instead of calling MIL per frame.
        self.shared_data.refresh_hardware_mirror()
        visualisation_queue = parent.visualisation_queue
        shared_data.debugImageArrivalTimes=[]
        shared_data.debugImageDisplayTimes=[]
        global acq
        # shared_data = self.shared_data
        logging.debug('#nH - in run_MILCoreAcquisition_worker')
        #The idea of live mode is that we do a very very long acquisition (10k frames), and real-time show the images, and then abort the acquisition when we stop life.
        #The abortion is handled in grab_image_liveVisualisation_and_liveAnalysis
        # Whole body wrapped in try/finally so the event guarding acqModeChanged's
        # stop -> start transition (see napariHandler.__init__) is always set when
        # this worker truly exits, even on an uncaught exception -- otherwise a
        # future start would wait out ACQ_STOP_TIMEOUT_S and be refused forever.
        # An MDA must also always report "done" -- a recipe's acquisition node
        # waits on it, and an acquisition that raised used to never report,
        # leaving the node 'running' and mdaMode stuck on for the session.
        mda_done_reported = self.liveOrMda != 'mda'
        try:
            if self.liveOrMda == 'live':
                savefolder = None
                savename = None
                while self.acqstate:
                    if self.shared_data.mdaMode:
                        logging.error('LIVE NOT STARTED! MDA IS RUNNING')
                        self.shared_data.liveMode = False
                    elif shared_data.config.mda_config.live_mode_method == 'sequence':
                        # T-C3: drive the camera directly instead of restarting a
                        # 999-frame MDA. Blocks until self.acqstate goes False, so
                        # this while loop then exits on its own. `mda` keeps the
                        # legacy path below completely untouched.
                        self.run_liveSequence_worker(parent)
                    else:
                        #JavaBackendAcquisition is an acquisition on a different thread to not block napari I believe
                        logging.debug('#nH - starting acq')
                        self.shared_data.allMDAslicesRendered = set()
                        #Already move the live layer to top
                        # logging.debug('BMoved layer to top')
                        # moveLayerToTop(self.shared_data.napariViewer,"Live")
                        savefolder = None
                        savename = None
                        #Acquisitions are slightly tricky. If run Headlessly, we take images directly from image_process_fn. However, if we run with a MM instance running, we use the image_saved_fn

                        if self.shared_data.MILcore.MI() == MIL.MicroscopeInstance.MMCORE_PLUS:
                            logging.info('Connected to PymmCore!')


                            #Frame-ring consumer first: the frameReady callback below is a
                            #pure hand-off into the ring, so a consumer has to be draining it
                            #before the first frame can arrive. Live mode is display-only, so
                            #the shallow (drop-oldest) ring is the right one.
                            self._start_frame_ring_consumer(needs_every_frame=False)
                            #Connect the live update to this upcoming MDA
                            connected_callback = _connect_mda_signal_direct(self.shared_data.MILcore.core.mda.events.frameReady, self.grab_image_liveVis_PyMMCore)
                            #Create the MDA plan
                            mda_sequence_useq = useq.MDASequence(
                                time_plan={"interval": 0.0, "loops": shared_data.config.mda_config.live_mode_nr_frames} #type: ignore
                            )
                            #Set proper expected mda. Store the raw useq.MDASequence rather
                            #than eagerly calling to_pycromanager() here: that fully iterates
                            #and pydantic-validates every MDAEvent up front, which run_mda()
                            #below then does again internally to actually drive acquisition --
                            #wasted work in the common case where nothing ever reads
                            #_mdaModeParams this session. Shared_data._mdaModeParams is a
                            #property that converts lazily (and caches) on first read.
                            shared_data._mdaModeParams = mda_sequence_useq

                            #Actually start the MDA
                            self.shared_data.MILcore.core.run_mda(mda_sequence_useq)
                            logging.info("Started MDA sequence")
                            #Give some time to understand that it's running
                            time.sleep(0.1)
                            # Wait for the MDA to finish. processEvents() used to be polled here
                            # (Phase 13.2 removed it for being slow) — it turned out to be load-
                            # bearing: core.mda.events is a Qt-backed signaler in this GUI app
                            # (pymmcore-plus auto-selects Qt over psygnal whenever a QApplication
                            # is running), and this loop runs on a QThreadPool worker thread with
                            # no event loop of its own, so a Qt.AutoConnection frameReady delivery
                            # would just queue forever undelivered without something pumping it.
                            # Fixed properly at the connect() call above via
                            # _connect_mda_signal_direct (Qt.DirectConnection — synchronous
                            # dispatch on the emitting thread, no polling needed).
                            while self.shared_data.MILcore.core.mda.is_running():
                                time.sleep(0.01)

                            #When it's done, disconnect the callback, then let the consumer
                            #drain whatever the ring still holds before it exits.
                            self.shared_data.MILcore.core.mda.events.frameReady.disconnect(connected_callback)
                            self._stop_frame_ring_consumer()
                            logging.info('Finished live!')
                        else: #Pycromanager backend, either JAVA or Python
                            from pycromanager import Acquisition, multi_d_acquisition_events
                            if shared_data.config.mda_config.backend_method == 'saved':
                                with Acquisition(directory=None, name=None, show_display=False, image_saved_fn = self.grab_image_liveVisualisation_and_liveAnalysis_savedFn ) as acq: #type:ignore
                                    self.shared_data._mdaModeAcqData = acq
                                    events = multi_d_acquisition_events(num_time_points=shared_data.config.mda_config.live_mode_nr_frames, time_interval_s=0)
                                    acq.acquire(events)
                            elif shared_data._headless and shared_data.backend == 'Python':
                                try:
                                    logging.debug(f"Starting mda acq at location %s,%s",savefolder,savename)
                                    with Acquisition(directory=None, name=None, show_display=False, image_process_fn = self.grab_image_liveVisualisation_and_liveAnalysis) as acq: #type:ignore
                                        self.shared_data._mdaModeAcqData = acq
                                        events = multi_d_acquisition_events(num_time_points=shared_data.config.mda_config.live_mode_nr_frames, time_interval_s=0)
                                        acq.acquire(events)
                                except HardwareControlException:
                                    #Early quit of the acquisition
                                    logging.info("Acquisition interrupted.")
                                except Exception as e:
                                    logging.error(f"An actual error occurred: {e}")

                            else:
                                with Acquisition(directory=None, name=None, show_display=False, image_saved_fn = self.grab_image_liveVisualisation_and_liveAnalysis_savedFn ) as acq: #type:ignore
                                    self.shared_data._mdaModeAcqData = acq
                                    events = multi_d_acquisition_events(num_time_points=shared_data.config.mda_config.live_mode_nr_frames, time_interval_s=0)
                                    acq.acquire(events)

                        logging.debug('After Acq Live')
                #Now we're after the livestate
                self.shared_data.MILcore.stop_sequence_acquisition()
                self.shared_data.liveMode = False
                #We clean up, removing all LiveAcqShouldBeRemoved folders in /Temp:
                cleanUpTemporaryFiles(shared_data=self.shared_data)
            elif self.liveOrMda == 'mda':
                while self.acqstate:
                    if self.shared_data.liveMode:
                        self.shared_data.liveMode = False
                        time.sleep(0.2)

                    #JavaBackendAcquisition is an acquisition on a different thread to not block napari I believe
                    logging.debug('#nH - starting MDA acq - before JavaBackendAcquisition')
                    savefolder = None#'./temp'
                    savename = None#'MdaAcqShouldBeRemoved'
                    if self.shared_data._mdaModeSaveLoc[0] != '':
                        savefolder = self.shared_data._mdaModeSaveLoc[0]

                        savefolderAdv = utils.nodz_evaluateAdv(savefolder,self.shared_data.nodzInstance)
                        if savefolderAdv != None:
                            savefolder = savefolderAdv
                        logging.debug(savefolder)

                    if self.shared_data._mdaModeSaveLoc[1] != '':
                        savename = self.shared_data._mdaModeSaveLoc[1]
                        savenameAdv = utils.nodz_evaluateAdv(savename,self.shared_data.nodzInstance)
                        if savenameAdv != None:
                            savename = savenameAdv
                        logging.debug(savename)
                    if self.shared_data._mdaModeNapariViewer != None:
                        napariViewer = self.shared_data._mdaModeNapariViewer
                        showdisplay = True
                    else:
                        napariViewer = None
                        showdisplay = False

                    napariViewer = None
                    showdisplay = False
                    self.shared_data.allMDAslicesRendered = set()
                    #Which dataset this acquisition produced; appendNewMDAdataset sets it (T-D8)
                    self.shared_data.mdaCurrentDataset = None
                    #Already move the layer to top
                    # if self.shared_data.newestLayerName != '':
                    #     moveLayerToTop(self.shared_data.napariViewer,self.shared_data.newestLayerName)

                    logging.debug(f"MDABackendMethod is",shared_data.config.mda_config.backend_method)
                    if self.shared_data.MILcore.MI() == MIL.MicroscopeInstance.MMCORE_PLUS:
                        logging.info('Connected to PymmCore!')
                        acq=None
                        #pymmcore-plus' own MDA engine (_engine.py) unconditionally calls
                        #core.setShutterOpen(False) after every event whenever autoshutter
                        #was on at sequence start -- even with no shutter device configured
                        #at all, where getShutterDevice() is "" and setShutterOpen raises
                        #RuntimeError: No device with label "". getAutoShutter() defaults to
                        #True when no config is loaded, so this bites any shutter-less setup.
                        #Disable autoshutter up front in that case; there is no shutter for
                        #it to matter to.
                        try:
                            if (not self.shared_data.MILcore.get_shutter_device()
                                    and self.shared_data.MILcore.get_auto_shutter()):
                                logging.info('No shutter device configured; disabling '
                                              'autoshutter before MDA to avoid pymmcore-plus '
                                              'trying to toggle a nonexistent shutter')
                                self.shared_data.MILcore.set_auto_shutter(False)
                        except Exception:
                            logging.exception('Failed to check/disable autoshutter for a '
                                               'shutter-less setup')
                        #This backend has no NDTiff engine, so pymmcore-plus does the
                        #recording itself via run_mda(output=...) -- see
                        #mmcore_output_path(). Before that, savefolder/savename were
                        #computed here and never read, and the only copy of the data
                        #was the scratch zarr in a TemporaryDirectory that
                        #release_all_temp_dirs() deletes on exit: the MDA saved
                        #nothing at all. The zarr store remains, but as what it always
                        #really was -- the display buffer, not the archive.
                        output_path = mmcore_output_path(shared_data, savefolder, savename)
                        self.shared_data.mdaSavedPath = str(output_path) if output_path else None
                        if output_path is None:
                            logging.warning('pymmcore-plus MDA will not be saved '
                                            '(no Storage folder set, or save format is "none")')
                        else:
                            logging.info('pymmcore-plus MDA will be saved to %s', output_path)
                        #NDTiff is written by Glados itself (T-D8): pymmcore-plus has no
                        #NDTiff sink, so frameReady hands each frame to a writer thread
                        #and run_mda() gets no output of its own.
                        ndtiff_output = output_path is not None and getattr(
                            shared_data.config.mda_config, 'mmcore_save_format', '') == MMCORE_NDTIFF_FORMAT
                        #Metadata recorder, NDTiff archive, frame-ring consumer, the
                        #pre-created zarr store and layer, and what mda.armed reports.
                        self._begin_glados_frame_pipeline(output_path, ndtiff_output)
                        #Connect the live update to this upcoming MDA
                        connected_callback = _connect_mda_signal_direct(self.shared_data.MILcore.core.mda.events.frameReady, self.grab_image_liveVis_PyMMCore)
                        connected_callback_finishedAcq = _connect_mda_signal_direct(self.shared_data.MILcore.core.mda.events.sequenceFinished, self.PyMMCore_finishedAcqCallback)
                        connected_callback_cancelledAcq = _connect_mda_signal_direct(self.shared_data.MILcore.core.mda.events.sequenceCanceled, self.PyMMCore_cancelledAcqCallback)
                        connected_callback_startedAcq = _connect_mda_signal_direct(self.shared_data.MILcore.core.mda.events.sequenceStarted, self.PyMMCore_startedAcqCallback)
                        #Get the MDA plan
                        #A plain useq.MDASequence, or the event list of an MDAPlan
                        #(repeat loops, Core/mda_plan.py).
                        from glados_pycromanager.Core.mda_plan import plan_events
                        mda_sequence_useq = plan_events(shared_data._mdaModeParams_useq)
                        #Actually start the MDA. `output` is what makes pymmcore-plus
                        #write the data; None keeps the old acquire-without-saving
                        #behaviour.
                        mda_thread = self.shared_data.MILcore.core.run_mda(
                            mda_sequence_useq,
                            output=str(output_path) if output_path and not ndtiff_output else None)
                        logging.info("Started MDA sequence")
                        #Give some time to understand that it's running
                        time.sleep(0.1)
                        # See the matching comment in the live-mode wait loop above: frameReady
                        # delivery is now fixed via Qt.DirectConnection at connect() time, so no
                        # processEvents() polling is needed here either.
                        while self.shared_data.MILcore.core.mda.is_running():
                            time.sleep(0.01)
                        #Join the runner thread as well: is_running() can go False
                        #before the output handler has finalised the file it wrote
                        #(OME-TIFF in particular assembles on sequenceFinished), and
                        #the storage path is reported to nodz right after this.
                        if mda_thread is not None:
                            mda_thread.join(timeout=self.MDA_WRITER_FINALISE_TIMEOUT_S)
                            if mda_thread.is_alive():
                                logging.warning('MDA output handler did not finalise within %.0fs',
                                                self.MDA_WRITER_FINALISE_TIMEOUT_S)

                        #When it's done, disconnect the callback, then let the consumer drain
                        #the ring — the multiDstack finalisation pass below must not run while
                        #frames are still pending a zarr write.
                        self.shared_data.MILcore.core.mda.events.frameReady.disconnect(connected_callback)
                        #frameReady is disconnected, so nothing submits any more: drain
                        #the ring, finish the archive and the metadata side-car files.
                        self._end_glados_frame_pipeline(output_path)
                        self.shared_data.MILcore.core.mda.events.sequenceStarted.disconnect(connected_callback_startedAcq)
                        self.shared_data.MILcore.core.mda.events.sequenceFinished.disconnect(connected_callback_finishedAcq)
                        self.shared_data.MILcore.core.mda.events.sequenceCanceled.disconnect(connected_callback_cancelledAcq)
                        logging.info("Finished MDA!")
                    elif arm_once.requested(self.shared_data):
                        #Pycromanager backend, arm-once: their engines re-arm the camera
                        #per z-plane, so Glados drives one camera sequence itself
                        #(Core/arm_once.py) and feeds the PyMMCorePlus frame pipeline.
                        acq = None
                        self._run_arm_once_mda(savefolder, savename)
                    else: #Pycromanager backend, either JAVA or Python
                        from pycromanager import Acquisition
                        acq_kwargs = dict(directory=savefolder, name=savename,
                                          show_display=showdisplay, napari_viewer=napariViewer)
                        if (shared_data.config.mda_config.backend_method != 'saved'
                                and shared_data._headless and shared_data.backend == 'Python'):
                            acq_kwargs['image_process_fn'] = self.grab_image_liveVisualisation_and_liveAnalysis
                        else:
                            acq_kwargs['image_saved_fn'] = self.grab_image_liveVisualisation_and_liveAnalysis_savedFn
                        logging.debug("Starting mda acq at location %s,%s", savefolder, savename)
                        acq = self._run_pycromanager_mda(Acquisition, acq_kwargs)
                        finished_dataset = None
                        try:
                            finished_dataset = acq.get_dataset() if acq is not None else None
                        except Exception:
                            logging.exception('Could not get the finished MDA dataset')
                        #Fiji hyperstack: the engine finished the files, mda.finished not yet sent
                        self._apply_fiji_hyperstack(getattr(finished_dataset, 'path', None))
                        #"Store metadata": the side-car files, next to the finished dataset
                        if getattr(self, '_metadata_recorder', None) is not None:
                            self._finish_metadata_recording(
                                getattr(finished_dataset, 'path', None), dataset=finished_dataset)

                    self.shared_data.mdaMode = False
                    self.acqstate = False #End the MDA acq state

                    if acq is not None:
                        self.shared_data.appendNewMDAdataset(acq.get_dataset())

                logging.debug('#nH - Stopping the acquisition from napariHandler')
                #Now we're after the acquisition
                self.shared_data.MILcore.stop_sequence_acquisition()
                self.shared_data.mdaMode = False

                #Signal to all parents that the MDA acquisition is done - in the Nodz MDA, now we would trigger the MDA-based analysis for scoring or so
                mda_done_reported = True
                parent.mdaacqdonefunction()

                #We clean up, removing all LiveAcqShouldBeRemoved folders in /Temp:
                cleanUpTemporaryFiles(shared_data=self.shared_data)
        except Exception:
            # Log it here, never let it leave the worker: napari's @thread_worker
            # re-raises a worker's exception on the GUI thread, which aborted the
            # whole app. The finally below still reports a failed MDA.
            logging.exception('%s acquisition worker failed', self.liveOrMda)
        finally:
            # Safety net: if run_mda() or an Acquisition raised, the in-branch
            # _stop_frame_ring_consumer() never ran and the consumer thread would
            # outlive the acquisition. Idempotent when it already stopped.
            self._stop_frame_ring_consumer()
            # Same for the NDTiff archive: finish what was written rather than
            # leaving an unindexed dataset behind. Idempotent.
            self._finish_ndtiff_store()
            # And the metadata side-car files, if the branch never got to them.
            self._finish_metadata_recording(success=False)
            if not mda_done_reported:
                self._report_failed_mda(parent)
            self._worker_stopped_event.set()

    def _begin_glados_frame_pipeline(self, output_path, ndtiff_output):
        """Everything an MDA whose frames Glados receives one by one needs before the
        camera starts: the "Store metadata" recorder, the NDTiff archive (when
        `ndtiff_output`), the frame-ring consumer, the multiDstack zarr store and layer,
        and what ``mda.armed`` will report. Shared by the PyMMCorePlus branch and the
        pycromanager arm-once path; `_end_glados_frame_pipeline` undoes it.
        """
        shared_data = self.shared_data
        multi_d = shared_data.config.mda_config.vis_method == 'multiDstack'
        self._begin_metadata_recording(output_path is not None, output_path)
        if ndtiff_output:
            self._open_ndtiff_store(output_path)
        #Frame-ring consumer first -- see the live-mode branch. On the multiDstack
        #path the consumer also writes every frame into zarr, where a dropped frame
        #is a permanently black slice, so it gets the deep ring.
        self._start_frame_ring_consumer(needs_every_frame=multi_d)
        # Pre-create zarr so frame callbacks can write immediately. Without this, on
        # fast cameras all frames arrive before the vis worker creates the zarr,
        # leaving every slice as zeros (black).
        if multi_d:
            self._preinit_mda_zarr(shared_data)
            #And the plan-shaped layer, named as requested, before the camera starts:
            #layer-based API clients wait for it, and an externally triggered MDA
            #has no first frame to build it from.
            if shared_data.newestLayerName:
                _precreate_mda_layer(
                    shared_data, shared_data.newestLayerName,
                    getattr(shared_data, '_mdaLayerColorMap', 'gray') or 'gray',
                    wait=True)
        #What mda.armed will report (engine: GUI_napari.register_resilient_mmcore_mda_engine)
        from glados_pycromanager.api.mda_armed import prepare_expected
        prepare_expected(shared_data, output_path)

    def _end_glados_frame_pipeline(self, output_path):
        """Drain the ring (the multiDstack finalisation must not run with zarr writes
        pending), then finish the NDTiff archive, make it a Fiji hyperstack and write the metadata
        side-car files.
        Call once nothing submits frames any more."""
        had_ndtiff = getattr(self, '_ndtiff_dataset', None) is not None
        self._stop_frame_ring_consumer()
        self._finish_ndtiff_store()
        #Fiji hyperstack: the files are closed, mda.finished not yet sent
        if had_ndtiff:
            self._apply_fiji_hyperstack(output_path)
        self._finish_metadata_recording(output_path)

    def _run_arm_once_mda(self, savefolder, savename):
        """The current plan as **one** camera sequence, on a pycromanager backend.

        pycromanager's engines (Python and AcqEngJ) stop and re-arm the camera for
        every z-plane, and an externally triggered acquisition loses the triggers that
        land in between (Core/arm_once.py). Here Glados drives the camera through MIL
        instead: the first block's state and the exposure are applied and waited for,
        the camera is armed once for every frame of the plan (``mda.armed`` right
        after), and each later block's Z / XY / channel / properties are set while it
        stays armed. Frames go through the same pipeline as PyMMCorePlus frames
        (`grab_image_liveVis_PyMMCore`: NDTiff written by Glados, frame ring, zarr,
        metadata recorder), with pymmcore-plus-shaped metadata.

        Runs on this acquisition worker thread, not the MicroscopeService owner
        thread: its streaming loop serves queued requests between pulls, and one slow
        request would delay a block's Z move. MIL's `_hw_lock` serialises it with
        every other caller. `_mdaModeAcqData` stays None, so a Stop
        (`MDAGlados.cancel_mda`) stops the camera sequence and sets the cancel flag,
        which the loop polls. Returns the loop's `ArmOnceStats` (None if not run).
        """
        from time import perf_counter
        from glados_pycromanager.Core.mda_plan import plan_events
        from glados_pycromanager.api.mda_armed import publish_mda_armed
        shared_data = self.shared_data
        mil = shared_data.MILcore
        shared_data._mdaModeAcqData = None
        schedule = arm_once.ArmOnceSchedule.from_events(
            plan_events(shared_data._mdaModeParams_useq))
        n_channels = mil.get_number_of_camera_channels()
        if n_channels > 1:
            logging.error('arm-once needs a single-channel camera; this one has %d '
                          'channels. Nothing acquired.', n_channels)
            return None
        output_path = mmcore_output_path(shared_data, savefolder, savename,
                                         fmt=MMCORE_NDTIFF_FORMAT)
        shared_data.mdaSavedPath = str(output_path) if output_path else None
        if output_path is None:
            logging.warning('arm-once MDA will not be saved (no Storage folder set)')
        else:
            logging.info('arm-once MDA will be saved to %s', output_path)
        self._begin_glados_frame_pipeline(output_path, output_path is not None)
        stats = arm_once.ArmOnceStats()
        shared_data._mdaArmOnceStats = stats
        try:
            if getattr(shared_data, '_mdaCancelRequested', False):
                logging.info('MDA cancelled before it started acquiring')
                return stats
            hw = arm_once.MILArmOnceHardware(mil)
            hw.apply_initial_state(schedule)
            exposure_ms = schedule.exposure
            if exposure_ms is None:
                exposure_ms = mil.get_exposure()
            pixel_size_um = getattr(shared_data, 'hw_pixel_size_um', None)
            t0 = perf_counter()
            for frame in arm_once.run_arm_once(
                    schedule, hw,
                    trigger_timeout_s=arm_once.trigger_timeout_s(shared_data),
                    cancelled=arm_once.cancel_requested(shared_data),
                    on_started=lambda: publish_mda_armed(shared_data),
                    stats=stats):
                if frame is None:
                    continue  # never arrived; the loop logged how many
                metadata = arm_once.frame_metadata(
                    frame, t0=t0, exposure_ms=exposure_ms, pixel_size_um=pixel_size_um)
                self.grab_image_liveVis_PyMMCore(frame.image, frame.event, metadata)
        finally:
            self._end_glados_frame_pipeline(output_path)
        return stats

    def _run_pycromanager_mda(self, Acquisition, acq_kwargs):
        """Run the current MDA plan as one pycromanager `Acquisition`; returns it.

        A Stop (`MDAGlados.cancel_mda`) can land at any point of this, and two
        of those points used to turn a cancel into a failed MDA:

        - **before `acquire()`**: the abort finishes the acquisition, so
          `acquire()` then raises `AcqAlreadyCompleteException`. The plan is
          therefore materialised *before* the Acquisition exists (converting a
          10k-event plan takes long enough to be hit by an early Stop), and a
          cancel already requested skips `acquire()` altogether.
        - **while the engine waits on the camera**: pycromanager's Python engine
          raises "Expected images did not arrive in circular buffer" when the
          camera sequence stops before it has seen the abort.

        So once a cancel was requested, an exception out of the acquisition is
        logged and the run ends as a cancelled one; without a cancel it is a
        real failure and propagates.
        """
        shared_data = self.shared_data
        events = shared_data._mdaModeParams
        acq = None
        try:
            with Acquisition(**acq_kwargs) as acq:  # type:ignore
                shared_data._mdaModeAcqData = acq
                if getattr(shared_data, '_mdaCancelRequested', False):
                    logging.info('MDA cancelled before it started acquiring')
                else:
                    # The engine arms the camera itself, out of reach of a hook:
                    # tell API clients (mda.armed) once it reports a running sequence.
                    from glados_pycromanager.api.mda_armed import (
                        prepare_expected, watch_pycromanager_armed)
                    expected_path = _pycromanager_expected_path(acq)
                    prepare_expected(shared_data, expected_path)
                    self._begin_metadata_recording(bool(acq_kwargs.get('directory')), expected_path)
                    watch_pycromanager_armed(shared_data)
                    acq.acquire(events)
        except Exception as exc:
            if not getattr(shared_data, '_mdaCancelRequested', False):
                raise
            logging.warning('MDA cancelled; the acquisition engine reported while stopping: %s: %s',
                            type(exc).__name__, exc)
        return acq

    def _report_failed_mda(self, parent):
        """The MDA branch exited without reporting: undo the mode and say so."""
        logging.error('MDA acquisition ended abnormally; reporting it as failed')
        self.acqstate = False
        try:
            self.shared_data.MILcore.stop_sequence_acquisition()
        except Exception:
            logging.exception('stop_sequence_acquisition after a failed MDA also failed')
        try:
            self.shared_data.mdaMode = False
        except Exception:
            logging.exception('Resetting mdaMode after a failed MDA failed')
        parent.mdaacqdonefunction(success=False)


    def new_image(self):
        self._new_image.set()

    @thread_worker(connect={'yielded': napariUpdateLive})
    def run_napariVisualisation_worker(self,parent,layerName='Layer',layerColorMap='gray'):
        """
        Worker which handles the visualisation of the live mode queue
        Connected to display_napari function to update display 
        """
        
        # Get a reference to the worker object itself to check for .quit() signals
        current_worker = getattr(self, 'visualisation_worker', None) # Get reference to itself
        self.shared_data.register_perf_thread_label(get_native_id(), 'Visualisation worker (frame queue -> napariUpdateLive)')

        visualisation_queue = parent.visualisation_queue
        # Six of the eight payload keys are constant for the whole run; build them
        # once and shallow-copy per yield instead of re-deriving them per frame.
        # (A fresh dict per yield is required -- the payload crosses a queued Qt
        # signal boundary and the receiver may lag behind the producer.)
        base_payload = {
            'napariViewer': self.shared_data.napariViewer,
            'core': self.shared_data.core,
            'image_queue_analysis': [],#self.image_queue_analysis#-doesn't seem to be required?
            'analysisThreads': [],#self.shared_data.analysisThreads #-doesn't seem to be required?
            'layer_name': layerName,
            'layer_color_map': layerColorMap,
            'finalisationProcedure': False,
        }
        try:
            while self.acqstate:
                # 1. Check if the user called .quit() from the outside
                if current_worker and current_worker.abort_requested:
                    break
                
                # get elements from queue while there is more than one element
                # self._new_image.wait(timeout=0.1)  # old: woke up 10x/s spuriously
                self._new_image.wait(timeout=1.0)  # 1s deadman; acqModeChanged sets this on stop
                self._new_image.clear()
                
                if visualisation_queue:
                    frame = visualisation_queue.popleft()
                    # Apply the display rate-limit here, on the worker thread,
                    # rather than paying the cross-thread signal marshalling for a
                    # frame napariUpdateLive would immediately drop at the very
                    # same gate.
                    if not _should_display_now(self.shared_data):
                        continue
                    # Depth limit on top of the rate limit above. If the GUI
                    # thread has not drawn the previous payload yet, drop this
                    # frame rather than stacking another queued signal behind
                    # it -- see _claim_display_slot for why holding it instead
                    # would not help.
                    if not _claim_display_slot(self.shared_data):
                        continue
                    DataStructure = dict(base_payload)
                    DataStructure['data'] = frame
                    DataStructure['acqState'] = self.acqstate
                    logging.debug('live mode worker - yield DataStructure')
                    yield DataStructure
        finally:
            # This 'finally' block acts as your "destroy" logic
            # It runs whether the loop finishes naturally or is aborted
            logging.info("Visualization worker: Performing final cleanup")
            visualisation_queue.clear()
            # A payload may still have been in flight when the loop exited; the
            # drain and finalisation yields below must not be refused by a slot
            # left claimed by an acquisition that is already over.
            _release_display_slot(self.shared_data)
            
        # read out last remaining element(s) after end of acquisition
        while visualisation_queue:
            DataStructure = {}
            DataStructure['data'] = visualisation_queue.popleft()
            DataStructure['napariViewer'] = self.shared_data.napariViewer
            DataStructure['acqState'] = self.acqstate
            DataStructure['core'] = self.shared_data.core
            DataStructure['image_queue_analysis'] = self.image_queue_analysis
            DataStructure['analysisThreads'] = [item['Thread'] for item in self.shared_data.RTAnalysisQueuesThreads]
            logging.info('adding analysisThread in run_napariVisualisation_worker 2')
            DataStructure['layer_name'] = layerName
            DataStructure['layer_color_map'] = layerColorMap
            DataStructure['finalisationProcedure'] = False
            yield DataStructure#visualisation_queue.get(block = False)
            
        #Fill in the slices the fps-throttled display never rendered.
        #This was dead code: it tested `backend_method` (only ever 'process' or
        #'saved') against the vis_method value 'multiDstack', and only for a
        #layer literally named 'MDA' - never a recipe node's layer.
        if self.liveOrMda == 'mda' and self.shared_data.config.mda_config.vis_method == 'multiDstack':
            self._finalise_mda_layer(layerName)

        logging.debug("#nH - acquisition done")
        self.shared_data.liveModeUpdateOngoing = False

    def _defer_transition_until_worker_stops(self):
        """Move the wait-for-previous-worker off the GUI thread (T-F10).

        Returns True when the transition has been handed to a background waiter
        and the caller should return immediately; False when the caller should
        do the (blocking) wait itself, which is correct on a worker thread.

        The continuation re-enters `acqModeChanged`, so it re-reads the current
        mode: a user who toggles back off while the previous worker is still
        stopping gets the OFF path, not a stale start.
        """

        from glados_pycromanager.GUI.napari_bridge import NapariBridge, get_bridge

        if QApplication.instance() is None:
            # Headless: there is no GUI thread to protect and no event loop to
            # resume from. Block, exactly as before.
            return False
        if not NapariBridge.on_gui_thread():
            # A worker's own thread may block; that is what it is for.
            return False
        if self._transition_deferred:
            # A continuation is already pending and will re-read the mode.
            return True

        bridge = get_bridge(self.shared_data)
        if bridge is None:
            return False

        self._transition_deferred = True
        self.transition_signals.started.emit()

        mode_attribute = 'liveMode' if self.liveOrMda == 'live' else 'mdaMode'

        def _resume_on_gui_thread(_viewer):
            self._transition_deferred = False
            self.transition_signals.finished.emit(stopped_in_time[0])
            if stopped_in_time[0]:
                self.acqModeChanged()
            else:
                logging.error(
                    "Previous %s acquisition worker did not stop within %.0fs of "
                    "being cancelled; refusing to start a new one to avoid a native "
                    "MMCore/Java-bridge race. Try again once the previous acquisition "
                    "has finished.", self.liveOrMda, self.ACQ_STOP_TIMEOUT_S)
                setattr(self.shared_data, mode_attribute, False)
                if self.liveOrMda == 'mda':
                    self.shared_data.mdaacqdonefunction(False)

        stopped_in_time = [False]

        def _wait_off_the_gui_thread():
            stopped_in_time[0] = self._worker_stopped_event.wait(
                timeout=self.ACQ_STOP_TIMEOUT_S)
            bridge.submit(_resume_on_gui_thread, wait=False)

        Thread(target=_wait_off_the_gui_thread,
               name='acq-transition-wait', daemon=True).start()
        return True

    def _finalise_mda_layer(self, layerName):
        """Backfill a finished multiDstack store and repaint its layer.

        Runs on the visualisation worker thread. The backfill only reads the
        NDTiff dataset and writes the zarr store, so it stays here; only the
        repaint goes to the GUI thread. (By the time we get here
        stopMDAVisualisation has already disconnected `yielded`, so a yield
        would reach nothing - and calling napariUpdateLive directly would
        mutate napari from this thread.)
        """
        if self.shared_data.mdaZarrData.get(layerName) is None:
            logging.debug('MDA finalisation skipped: no store for layer %s', layerName)
            return
        logging.debug('Finalising MDA visualisation for layer %s', layerName)
        shared_data = self.shared_data
        bridge = self._napari_bridge()

        def _refresh(viewer):
            #napari does not watch a zarr array for writes.
            found = getLayerIdFromName(layerName, viewer, shared_data)
            if found:
                viewer.layers[found[0]].refresh()

        # The fill follows the slider: the GUI thread records where it is, this
        # thread only reads that tuple (it never touches napari itself).
        cursor = {'step': None, 'dims': None}

        def _on_step(event=None):
            cursor['step'] = tuple(cursor['dims'].current_step)

        def _connect(viewer):
            cursor['dims'] = viewer.dims
            viewer.dims.events.current_step.connect(_on_step)
            _on_step()

        def _disconnect(viewer):
            viewer.dims.events.current_step.disconnect(_on_step)

        try:
            bridge.submit(_connect, wait=True)
            connected = True
        except Exception:
            logging.debug('Backfill: could not follow the dims cursor', exc_info=True)
            connected = False
        try:
            _backfill_missing_slices(
                self.shared_data, layerName,
                cursor=lambda: cursor['step'],
                on_current_slice_filled=lambda: bridge.submit(_refresh))
        except Exception:
            logging.exception('Backfilling MDA layer %s failed', layerName)
        finally:
            if connected:
                bridge.submit(_disconnect)

        bridge.submit(_refresh)

    def _napari_bridge(self):
        """The GUI-thread receiver for this handler's napari mutations (T-F9)."""
        from glados_pycromanager.GUI.napari_bridge import get_bridge

        return get_bridge(self.shared_data)

    def acqModeChanged(self, newSharedData = None):
        """
        General function which is called if live mode is changed or not. Generally called from sharedFunction - when self._liveMode is altered
        
        Is called, and shared_data.liveMode should be changed seperately from running this funciton
        """
        # logging.debug('#nH - acqModeChanged called from napariHandler')
        # Serializes the whole stop -> start transition per napariHandler instance
        # (RLock: the worker's own cleanup re-enters this method from its own
        # thread via shared_data.liveMode/mdaMode = False, see run_MILCoreAcquisition_worker).
        with self._acq_transition_lock:
            if newSharedData is not None:
                global napariViewer, shared_data, Core
                self.shared_data = newSharedData
                shared_data = self.shared_data
                napariViewer = self.shared_data.napariViewer
                core = self.shared_data.core

            if self.liveOrMda == 'live':
                #Hook the live mode into the scripts here
                if self.shared_data.liveMode == False:
                    #Stop the ongoing acquisition
                    self.shared_data.MILcore.stop_sequence_acquisition()
                    #Signal that there is no acquisition ongoing
                    self.acqstate = False
                    self._new_image.set()  # unblock visualization worker immediately
                    self.stop_continuous_task = True
                    #Clear the image queue
                    self.visualisation_queue.clear()

                    #Check for all RT-analysis and ensure that they are stopping
                    for rtAnalysisThread in [item['Thread'] for item in self.shared_data.RTAnalysisQueuesThreads]:
                        rtAnalysisThread.set_activity(False)

                    #Stop live mode napari display worker
                    napariGlados.stopLiveModeVisualisation(shared_data)

                    logging.info("Live mode stopped")
                else:
                    # Don't start a new acquisition worker until the previous one has
                    # fully torn down -- otherwise two workers can drive the same
                    # native MMCore/Java engine concurrently (the access-violation
                    # crash this guard fixes). See ACQ_STOP_TIMEOUT_S.
                    # T-F10: never do that waiting on the GUI thread -- a single
                    # button click could freeze the UI for the full timeout.
                    if not self._worker_stopped_event.is_set():
                        if self._defer_transition_until_worker_stops():
                            return
                    if not self._worker_stopped_event.wait(timeout=self.ACQ_STOP_TIMEOUT_S):
                        logging.error(
                            "Previous live acquisition worker did not stop within %.0fs of "
                            "being cancelled; refusing to start a new one to avoid a native "
                            "MMCore/Java-bridge race. Try again once the previous acquisition "
                            "has finished.", self.ACQ_STOP_TIMEOUT_S)
                        self.shared_data.liveMode = False
                        return
                    self._worker_stopped_event.clear()

                    self.acqstate = True
                    self.stop_continuous_task = False
                    self._first_frame_logged = False
                    self.shared_data._napariUpdateLive_first_call_logged = False
                    #Always start live-mode visualisation:
                    napariGlados.startLiveModeVisualisation(self.shared_data)
                    #Move layer to top - if it isn't created yet, it will fail
                    # T-F9: acqModeChanged runs on the acquisition worker's own
                    # thread, so this goes through the GUI-thread bridge.
                    self._napari_bridge().move_to_top("Live")

                    #Start the worker to run the pycromanager acquisition
                    worker1 = self.run_MILCoreAcquisition_worker(self) #type:ignore
                    self.acquisition_worker = worker1
                    worker1.start() #type:ignore
                    # worker2 = self.run_analysis_worker(self) #type:ignore

                    #Check for all RT-analysis and ensure that they are starting
                    for rtAnalysisThread in [item['Thread'] for item in self.shared_data.RTAnalysisQueuesThreads]:
                        rtAnalysisThread.set_activity(True)

                    logging.info("Live mode started")
            elif self.liveOrMda == 'mda':
                #Hook the live mode into the scripts here
                if self.shared_data.mdaMode == False:
                    self.acqstate = False
                    self._new_image.set()  # unblock visualization worker immediately
                    self.stop_continuous_task = True
                    #Clear the image queue
                    self.visualisation_queue.clear()


                    #Check for all RT-analysis and ensure that they are stopping
                    for rtAnalysisThread in [item['Thread'] for item in self.shared_data.RTAnalysisQueuesThreads]:
                        rtAnalysisThread.set_activity(False)

                    #Stop live mode napari display worker
                    napariGlados.stopMDAVisualisation(shared_data)

                    logging.info("MDA mode stopped from acqModeChanged")
                    # self.mdaacqdonefunction()
                else:
                    # See the matching guard in the 'live' branch above.
                    # T-F10: never do that waiting on the GUI thread -- a single
                    # button click could freeze the UI for the full timeout.
                    if not self._worker_stopped_event.is_set():
                        if self._defer_transition_until_worker_stops():
                            return
                    if not self._worker_stopped_event.wait(timeout=self.ACQ_STOP_TIMEOUT_S):
                        logging.error(
                            "Previous MDA acquisition worker did not stop within %.0fs of "
                            "being cancelled; refusing to start a new one to avoid a native "
                            "MMCore/Java-bridge race. Try again once the previous acquisition "
                            "has finished.", self.ACQ_STOP_TIMEOUT_S)
                        self.shared_data.mdaMode = False
                        #Whoever asked for this MDA (a recipe node) is waiting on it.
                        self.shared_data.mdaacqdonefunction(False)
                        return
                    self._worker_stopped_event.clear()

                    logging.info('mdaMode changed to TRUE')
                    self.acqstate = True
                    self.stop_continuous_task = False
                    #Move layer to top - if it isn't created yet, it will fail
                    if self.shared_data.newestLayerName != '':
                        # T-F9: see the live branch above.
                        self._napari_bridge().move_to_top(self.shared_data.newestLayerName)
                    #Start the two workers, one to run it, one to visualise it.


                    worker1 = self.run_MILCoreAcquisition_worker(self) #type:ignore
                    self.acquisition_worker = worker1
                    # worker2 = self.run_napariVisualisation_worker(self) #type:ignore
                    worker1.start() #type:ignore

                    #Check for all RT-analysis and ensure that they are starting
                    for rtAnalysisThread in [item['Thread'] for item in self.shared_data.RTAnalysisQueuesThreads]:
                        rtAnalysisThread.set_activity(True)

                    # worker2.start()
                    logging.debug("MDA mode started from acqModeChanged")

#endregion

#region NapariWidgets
class dockWidgets(QMainWindow):
    sizeChanged = pyqtSignal(QSize)
    
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sizeChanged.emit(event.size())
        
    def __init__(self):
        logging.debug('dockwidget started')
        super().__init__()
        #Create all the widgets/layouts:
        self.central_widget = QWidget(self)
        self.central_layout = QVBoxLayout()
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.content_widget = QWidget()
        self.layout = QGridLayout() #type:ignore
        
        #Order them logically:
        self.content_widget.setLayout(self.layout)
        self.scroll_area.setWidget(self.content_widget)
        self.central_layout.addWidget(self.scroll_area)
        self.central_widget.setLayout(self.central_layout)
        self.setCentralWidget(self.central_widget)
        
        self.dockWidget = None

        #we end up with self.layout() that's changed by every indiv dockwidget
        
    def getDockWidget(self):
        return self.dockWidget

class dockWidget_MMcontrol(dockWidgets):
    def __init__(self): 
        logging.debug("dockWidget_MMcontrol started")
        super().__init__()
        #Add the full micro manager controls UI
        self.dockWidget = microManagerControlsUI(self.layout,shared_data)
        self.sizeChanged.connect(self.dockWidget.handleSizeChange)

class dockWidget_MDA(dockWidgets):
    def __init__(self): 
        logging.debug("dockWidget_MDA started")
        super().__init__()
        
        #load from appdata
        appdata_folder = appdirs.user_data_dir()#os.getenv('APPDATA')
        if appdata_folder is None:
            raise OSError("APPDATA environment variable not found")
        app_specific_folder = os.path.join(appdata_folder, 'Glados-PycroManager')
        os.makedirs(app_specific_folder, exist_ok=True)
        if os.path.exists(os.path.join(app_specific_folder, 'glados_state.json')):
            #Load the mda state
            with open(os.path.join(app_specific_folder, 'glados_state.json')) as file:
                gladosInfo = json.load(file)
                # A section can legitimately be missing (fresh install, or a
                # corrupt file that save_config_to_json had to overwrite). {}
                # makes the field reads below raise KeyError, which the
                # `except KeyError` already handles by building a default MDA.
                mdaInfo = gladosInfo.get('MDA', {})
            
            try:
                #Add the full micro manager controls UI
                self.dockWidget = MDAGlados(shared_data.MILcore,MM_JSON,self.layout,shared_data,
                            hasGUI=True,
                            num_time_points = mdaInfo['num_time_points'], 
                            time_interval_s = mdaInfo['time_interval_s'], 
                            time_interval_s_or_ms = mdaInfo['time_interval_s_or_ms'],
                            z_start = mdaInfo['z_start'],
                            z_end = mdaInfo['z_end'],
                            z_step = mdaInfo['z_step'],
                            z_stage_sel = mdaInfo['z_stage_sel'],
                            z_nr_steps = mdaInfo['z_nr_steps'],
                            z_step_distance = mdaInfo['z_step_distance'],
                            z_nrsteps_radio_sel = mdaInfo['z_nrsteps_radio_sel'],
                            z_stepdistance_radio_sel = mdaInfo['z_stepdistance_radio_sel'],
                            channel_group = mdaInfo['channel_group'],
                            channels = mdaInfo['channels'],
                            channel_exposures_ms = mdaInfo['channel_exposures_ms'],
                            xy_positions = mdaInfo['xy_positions'],
                            xyz_positions = mdaInfo['xyz_positions'],
                            position_labels = mdaInfo['position_labels'],
                            exposure_ms = mdaInfo['exposure_ms'],
                            exposure_s_or_ms = mdaInfo['exposure_s_or_ms'],
                            storage_folder = mdaInfo['storage_folder'],
                            storage_file_name = mdaInfo['storage_file_name'],
                            order = mdaInfo['order'],
                            #Added later: .get(), or a state file from before repeats
                            #existed would reset the whole panel to its defaults.
                            loop_order = mdaInfo.get('loop_order'),
                            repeats = mdaInfo.get('repeats'),
                            store_metadata = mdaInfo.get('store_metadata', True),
                            arm_once = mdaInfo.get('arm_once', False),
                            alternate = mdaInfo.get('alternate'),
                            GUI_show_exposure = mdaInfo['GUI_show_exposure'], 
                            GUI_show_xy = mdaInfo['GUI_show_xy'], 
                            GUI_show_z = mdaInfo['GUI_show_z'], 
                            GUI_show_channel = mdaInfo['GUI_show_channel'], 
                            GUI_show_time = mdaInfo['GUI_show_time'], 
                            GUI_show_order = mdaInfo['GUI_show_order'], 
                            GUI_show_storage = mdaInfo['GUI_show_storage'], 
                            GUI_xy_pos_fullInfo = mdaInfo['xy_positions_saveInfo'],
                            GUI_acquire_button = True,
                            autoSaveLoad=True).getGui()
            except KeyError:
                #Add the full micro manager controls UI
                self.dockWidget = MDAGlados(shared_data.MILcore,MM_JSON,self.layout,shared_data,
                            hasGUI=True,
                            GUI_acquire_button = True,
                            autoSaveLoad=True).getGui()
        else: #If no MDA state is yet saved, open a new MDAGlados from scratch
            #Add the full micro manager controls UI
            self.dockWidget = MDAGlados(shared_data.MILcore,MM_JSON,self.layout,shared_data,
                        hasGUI=True,
                        GUI_acquire_button = True,
                        autoSaveLoad=True).getGui()
            
        self.sizeChanged.connect(self.dockWidget.handleSizeChange)

class dockWidget_flowChart(dockWidgets):
    def __init__(self):
        logging.debug("dockWidget_flowchart started")
        super().__init__()
        from glados_pycromanager.GUI.FlowChart_dockWidgets import flowChart_dockWidgets
        self.dockWidget = flowChart_dockWidgets(shared_data.MILcore,MM_JSON,self.layout,shared_data)

class dockWidget_PerformanceMode(dockWidgets):
    def __init__(self):
        logging.debug("dockWidget_PerformanceMode started")
        super().__init__()
        from glados_pycromanager.GUI.performance_mode_widget import PerformanceModeWidget
        self.dockWidget = PerformanceModeWidget(shared_data)
        self.layout.addWidget(self.dockWidget, 0, 0) #type:ignore

#endregion

#region HelpfullFunctions
def startLiveModeVisualisation(shared_data,layerName='Live'):
    #Check for running liveVisualisation threads and remove those
    for thread in [item['Thread'] for item in shared_data.RTAnalysisQueuesThreads]:
        if thread.analysisInfo == 'LiveModeVisualisation':
            #Find the thread/queue:
            for item in shared_data.RTAnalysisQueuesThreads:
                if item['Thread'] == thread:
                    #Remove the thread
                    if item['Thread']:
                        # Signal the thread to stop (using an event, for example)
                        item['Thread'].destroy()
                    #Remove the queue
                    if item['Queue']:
                        # Clear the queue
                        while item['Queue']:
                            try:
                                item['Queue'].popleft()
                            except IndexError: # For deque
                                break
                    #remove from shared_data entry
                    shared_data.RTAnalysisQueuesThreads.remove(item)
                    logging.debug('removed old LiveModeVisualisation thread')   
                    break
    
    shared_data.newestLayerName = layerName
    #2024-10-16 refactor attempt: next line isn't needed --> maybe image_queue_analysis isn't needed?
    # create_analysis_thread(shared_data,analysisInfo='LiveModeVisualisation',createNewThread=False,throughputThread=shared_data._livemodeNapariHandler.image_queue_analysis) #type: ignore
    #Start a worker dedicated to running the live mode visualisation
    shared_data._livemodeNapariHandler.visualisation_worker = shared_data._livemodeNapariHandler.run_napariVisualisation_worker(shared_data._livemodeNapariHandler,layerName = layerName)
    shared_data._livemodeNapariHandler.visualisation_worker.finished.connect(_on_worker_fully_stopped_live)

def _on_worker_fully_stopped_live():
    logging.debug("LIVE worker is confirmed DEAD.")
    shared_data._livemodeNapariHandler.visualisation_worker = None

def stopLiveModeVisualisation(shared_data,layerName='Live'):
    if shared_data._livemodeNapariHandler.visualisation_worker is not None:
        shared_data._livemodeNapariHandler.visualisation_worker.yielded.disconnect()
        shared_data._livemodeNapariHandler.visualisation_worker.quit()
        shared_data._livemodeNapariHandler._new_image.set()

def _pycromanager_expected_path(acq):
    """Where a pycromanager `Acquisition` will write its NDTiff data, or None (unsaved/unknown)."""
    for read in (lambda: acq._dataset_disk_location, lambda: acq._dataset.path):
        try:
            path = read()
        except Exception:  # noqa: BLE001 -- attribute names differ per backend/version
            continue
        if path:
            return str(path)
    return None


def startMDAVisualisation(shared_data,layerName='MDA',layerColorMap='gray'):
    #Check for running mdaVisualisation threads and remove those
    for thread in [item['Thread'] for item in shared_data.RTAnalysisQueuesThreads]:
        if thread.analysisInfo == 'mdaVisualisation':
            #Find the thread/queue:
            for item in shared_data.RTAnalysisQueuesThreads:
                if item['Thread'] == thread:
                    #Remove the thread
                    if item['Thread'] and item['Thread'].is_alive():
                        # Signal the thread to stop (using an event, for example)
                        item['Thread'].stop_signal.set()
                        item['Thread'].join(timeout=1) # Wait for it to finish
                    #Remove the queue
                    if item['Queue']:
                        # Clear the queue
                        while item['Queue']:
                            try:
                                item['Queue'].popleft()
                            except IndexError: # For deque
                                break
                    #remove from shared_data entry
                    shared_data.RTAnalysisQueuesThreads.remove(item)
                    logging.debug('removed old mdaVisualisation thread')
                    break
    
    #Set the latest layer name to be the layer name
    shared_data.newestLayerName = layerName
    shared_data._mdaLayerColorMap = layerColorMap
    #Create an analysis thread which runs this MDA visualisation
    #2024-10-16 refactor attempt: next line isn't needed --> maybe image_queue_analysis isn't needed?
    # create_analysis_thread(shared_data,analysisInfo='mdaVisualisation',createNewThread=False,throughputThread=shared_data._mdamodeNapariHandler.image_queue_analysis) #type: ignore
    #Start a worker dedicated to running the mda mode visualisation
    shared_data._mdamodeNapariHandler.visualisation_worker = shared_data._mdamodeNapariHandler.run_napariVisualisation_worker(shared_data._mdamodeNapariHandler,layerName = layerName,layerColorMap=layerColorMap)
    shared_data._mdamodeNapariHandler.visualisation_worker.finished.connect(_on_worker_fully_stopped_mda)
    # Build the layer while the acquisition starts up, not on its first frame.
    _precreate_mda_layer(shared_data, layerName, layerColorMap)

def _on_worker_fully_stopped_mda():
    logging.debug("MDA worker is confirmed DEAD.")
    shared_data._mdamodeNapariHandler.visualisation_worker = None

def stopMDAVisualisation(shared_data,layerName='Live'):
    if shared_data._mdamodeNapariHandler.visualisation_worker is not None:
        shared_data._mdamodeNapariHandler.visualisation_worker.yielded.disconnect()
        shared_data._mdamodeNapariHandler.visualisation_worker.quit()
        shared_data._mdamodeNapariHandler._new_image.set()

def layer_removed_event_callback(event, shared_data):
    #The name of the layer that is being removed:
    layerRemoved = shared_data.napariViewer.layers[event.index].name
    #Find this layer in the analysis threads
    for thread in [item['Thread'] for item in shared_data.RTAnalysisQueuesThreads]:
        if thread.visualisationObject is not None:
            #Match against every layer the node owns, not just its primary one: a
            #node may declare several, and closing any one of them means the user
            #is done with that node. Going through the group also avoids derefing
            #`.layer`, which napariOverlay legitimately leaves unset when it was
            #constructed with layer_name=None.
            overlay = getattr(thread.visualisationObject, 'napariOverlay', None)
            group = getattr(overlay, 'group', None)
            if group is not None and layerRemoved in group.names:
                #Find the thread/queue:
                for item in shared_data.RTAnalysisQueuesThreads:
                    if item['Thread'] == thread:
                        #Remove the thread
                        if item['Thread']:
                            # Signal the thread to stop (using an event, for example)
                            item['Thread'].destroy()
                        #Remove the queue
                        if item['Queue']:
                            # Clear the queue
                            while item['Queue']:
                                try:
                                    item['Queue'].popleft()
                                except IndexError: # For deque
                                    break
                        #remove from shared_data entry
                        shared_data.RTAnalysisQueuesThreads.remove(item)
                        logging.debug('removed rtanalysis thread')
                        break
                #The node is gone, so its remaining layers would sit there being
                #written to by nothing. Drop them in the same pass rather than
                #leaving orphans behind. (No-op for a single-layer node: the one
                #layer is the one being removed.)
                #Deferred to the next event-loop turn: this runs on napari's `removing`
                #event, *before* the layer is deleted, and napari deletes it by an index
                #it computed up front (and `remove_selected` deletes a whole list of them).
                #Removing siblings synchronously shifted those indices and raised
                #IndexError in napari's own delete. remove_all tolerates layers that are
                #already gone (e.g. the user selected the siblings too).
                if len(group) > 1:
                    logging.info('Removing the %d other layer(s) of the node that owned %r',
                                 len(group) - 1, layerRemoved)
                    viewer = shared_data.napariViewer
                    QTimer.singleShot(0, lambda group=group, viewer=viewer: group.remove_all(viewer))
                #Closing the overlay is the user saying they are done with this
                #node, so drop its retained results too -- this is the one place
                #replay history is released, since the analysis thread stopping
                #(at acquisition end) deliberately does not.
                session = shared_data.rt_replay.session_for_layer(layerRemoved)
                if session is not None:
                    shared_data.rt_replay.unregister(session.key)
                
                
#endregion
#Delay before the startup layout pass; 0 = first event-loop iteration after startup.
STARTUP_LAYOUT_DELAY_MS = 0

#Run once, on the GUI thread, when startup is done: the event loop's first idle turn
#after the startup layout pass (see _sizeControlsDock). Used for the startup timeline.
_startup_ready_callbacks = []
_startup_ready_fired = False

def call_when_startup_ready(fn):
    """Run fn() once startup is done, or now if it already is."""
    if _startup_ready_fired:
        fn()
    else:
        _startup_ready_callbacks.append(fn)

def _startupReady():
    global _startup_ready_fired
    if _startup_ready_fired:
        return
    _startup_ready_fired = True
    startup_timeline.mark('ready (event loop idle after layout)')
    for fn in _startup_ready_callbacks:
        try:
            fn()
        except Exception:
            logging.exception('Startup-ready callback failed')
    _startup_ready_callbacks.clear()
#The Controls dock never takes more than this fraction of the window height at startup.
STARTUP_CONTROLS_MAX_HEIGHT_FRACTION = 0.6

def _suspend_napari_settings_saves():
    """Stop napari writing its settings file on every change; returns a resume token.

    napari records each dock's area in its settings and saves the whole file on every
    change (``QtViewerDockWidget._update_default_dock_area``): eight saves of 50-100 ms
    while napari's own docks and then the Glados docks are added and tabified. _resume_napari_settings_saves
    restores the flag and saves once.
    """
    try:
        from napari.settings import get_settings
        settings = get_settings()
        previous = settings._save_on_change
        settings._save_on_change = False
        return settings, previous
    except Exception:
        logging.debug('Could not suspend napari settings saves', exc_info=True)
        return None

_startup_settings_save_token = None

def _resume_napari_settings_saves(token):
    if token is None:
        return
    settings, previous = token
    try:
        settings._save_on_change = previous
        settings._maybe_save()
    except Exception:
        logging.exception('Could not save napari settings after startup')

def _finaliseStartupLayout(napariViewer, controlsWidget, alsoFit=()):
    """Maximise the window, show the Controls tab, and make it tall enough for its content.

    The top dock area is shared by the tabified docks, so it is sized for the
    tallest of `controlsWidget` and the `alsoFit` docks (the Multi-D acquisition
    tab), capped at STARTUP_CONTROLS_MAX_HEIGHT_FRACTION of the window.

    Runs from the event loop (see runNapariPycroManager): Qt only builds the tab bar
    of tabified dock widgets during layout, so raising a tab before that is ignored.
    """
    try:
        qtWindow = napariViewer.window._qt_window
        #napari restores a saved 'maximised' flag alongside a stale window size; if the
        #window is already flagged maximised, showMaximized() is a no-op and the stale
        #size stays. Dropping the flag first makes the maximise real.
        qtWindow.setWindowState(qtWindow.windowState() & ~Qt.WindowMaximized)
        qtWindow.showMaximized()
    except Exception:
        logging.exception("Could not maximise the main window")
    #The maximised geometry arrives as a resize event, so size the dock after it.
    QTimer.singleShot(0, lambda: _sizeControlsDock(napariViewer, controlsWidget, alsoFit))

def _dockContentHeight(dockContainer, width=None):
    """Height a `dockWidgets`' scrolled content needs at `width` (default: its own).

    Uses height-for-width when the content has it, as the scroll area does: a
    wrapping `FlowRow` (the Configurations buttons) is one line in `sizeHint()`
    but two once narrow.
    """
    content = dockContainer.content_widget
    if width is None:
        width = dockContainer.scroll_area.viewport().width()
    if content.hasHeightForWidth():
        return max(content.heightForWidth(width), content.minimumSizeHint().height())
    return content.sizeHint().height()

def _tallestDockContent(controlsWidget, alsoFit):
    #The other tabs are hidden, so their own viewport sizes are stale: measure
    #every tab at the Controls tab's width.
    width = controlsWidget.scroll_area.viewport().width()
    return max(_dockContentHeight(w, width) for w in (controlsWidget, *alsoFit))

def _sizeControlsDock(napariViewer, controlsWidget, alsoFit=()):
    """First pass: request content height + the dock's own chrome (up to the cap)."""
    requested = cap = None
    try:
        qtWindow = napariViewer.window._qt_window
        dock = controlsWidget.parent()
        dock.raise_()
        #Everything in the dock that is not the scrolled content (title bar, margins,
        #scroll-area frame), measured as laid out rather than guessed.
        overhead = dock.height() - controlsWidget.scroll_area.viewport().height()
        cap = int(qtWindow.height() * STARTUP_CONTROLS_MAX_HEIGHT_FRACTION)
        requested = min(_tallestDockContent(controlsWidget, alsoFit) + max(overhead, 0), cap)
        qtWindow.resizeDocks([dock], [requested], Qt.Vertical)
    except Exception:
        logging.exception("Could not select and size the Controls tab")
    #The tabified docks' tab bar comes out of the requested height and only
    #exists once laid out, so measure again and make up the difference.
    QTimer.singleShot(0, lambda: _correctControlsDockHeight(napariViewer, controlsWidget, alsoFit, requested, cap))

def _correctControlsDockHeight(napariViewer, controlsWidget, alsoFit, requested, cap):
    try:
        if requested is not None:
            QCoreApplication.sendPostedEvents(None, QEvent.LayoutRequest)
            deficit = (_tallestDockContent(controlsWidget, alsoFit)
                       - controlsWidget.scroll_area.viewport().height())
            if deficit > 0 and requested < cap:
                napariViewer.window._qt_window.resizeDocks(
                    [controlsWidget.parent()], [min(requested + deficit, cap)], Qt.Vertical)
    except Exception:
        logging.exception("Could not correct the Controls tab height")
    global _startup_settings_save_token
    _resume_napari_settings_saves(_startup_settings_save_token)
    _startup_settings_save_token = None
    startup_timeline.mark('startup layout finalised')
    QTimer.singleShot(0, _startupReady)

def runNapariPycroManager(sMM_JSON,sshared_data,include_flowChart_automatedMicroscopy:bool = True):
    #Go from self to global variables
    global core, MM_JSON, livestate, napariViewer, shared_data, _startup_settings_save_token
    # core = score
    MM_JSON = sMM_JSON
    livestate = False
    shared_data = sshared_data
    shared_data.register_perf_thread_label(get_native_id(), 'GUI main thread')
    startup_timeline.mark('event loop running, building GUI')

    #Run the UI on a second thread (hopefully robustly)
    #Napari start
    #Resumed (one save) by _correctControlsDockHeight, once napari's and Glados' docks have settled.
    _startup_settings_save_token = _suspend_napari_settings_saves()
    napariViewer = napari.Viewer()
    startup_timeline.mark('napari viewer created')

    # napariViewer._window._qt_viewer.canvas.view._transform.scale=[2,2,2,2]
    #Add a connect event if a layer is removed - to stop background processes
    napariViewer.layers.events.removing.connect(lambda event: layer_removed_event_callback(event,shared_data))
    shared_data.napariViewer = napariViewer
    
    # create_analysis_thread(shared_data,analysisInfo='LiveModeVisualisation',createNewThread=False,throughputThread=shared_data._livemodeNapariHandler.image_queue_analysis)
    # create_analysis_thread(shared_data,analysisInfo='mdaVisualisation',createNewThread=False,throughputThread=shared_data._mdamodeNapariHandler.image_queue_analysis)
    logging.debug("Live mode pseudo-analysis thread created")
    
    #Set some common things for the UI (scale bar on and such)
    InitateNapariUI(napariViewer)
    startup_timeline.mark('napari UI initialised')

    #The first hardware read of the GUI build, so it comes after the viewer: until the
    #owner thread has allocated the circular buffer (GUI_napari._allocate_circular_buffer)
    #it waits on MIL's hardware lock. The docks below need it.
    if shared_data.MILcore is not None:
        #Get some info from core to put in shared_data
        shared_data._defaultFocusDevice = shared_data.MILcore.get_focus_device()
        logging.debug(f"Default focus device set to {shared_data._defaultFocusDevice}")
    else:
        logging.warning("MILcore is None, cannot set default focus device.")

    # --- Developer: "Reload Custom Nodes" menu item -------------------------
    def _reload_custom_nodes():
        from glados_pycromanager.plugins.discovery import reload_all_node_modules
        from glados_pycromanager.GUI.AnalysisClass import terminate_all_rt_subprocesses
        n, failures = reload_all_node_modules()
        #Parked RT workers and the warm pool's blank child imported the node
        #modules before the reload; a reclaim would run the old code. Running
        #analyses are left alone (they keep their old code until restarted).
        terminate_all_rt_subprocesses(shared_data)
        msg = f"Reloaded {n} node module(s)."
        if failures:
            msg += f" {len(failures)} failure(s) — see log."
        logging.info(msg)
        QMessageBox.information(None, "Glados — Reload Custom Nodes", msg)

    try:
        from PyQt5.QtWidgets import QAction
        _reload_action = QAction("Reload Glados Custom Nodes", napariViewer.window._qt_window)
        _reload_action.triggered.connect(_reload_custom_nodes)
        # Place action inside the "Glados-PycroManager" plugin sub-menu that napari
        # creates from napari.yaml, falling back to the top-level Plugins menu.
        _glados_submenu = None
        for _act in napariViewer.window.plugins_menu.actions():
            if _act.menu() is not None and 'Glados-PycroManager' in _act.text():
                _glados_submenu = _act.menu()
                break
        if _glados_submenu is not None:
            _glados_submenu.addSeparator()
            _glados_submenu.addAction(_reload_action)
        else:
            napariViewer.window.plugins_menu.addSeparator()
            napariViewer.window.plugins_menu.addAction(_reload_action)
    except Exception as _menu_exc:
        logging.debug("Could not add 'Reload Custom Nodes' menu item: %s", _menu_exc)
    # -------------------------------------------------------------------------

    #Add widgets as wanted
    # custom_widget_analysisThreads = dockWidget_analysisThreads()
    # napariViewer.window.add_dock_widget(custom_widget_analysisThreads, area="top", name="Real-time analysis",tabify=True)
    
    # One theme for every Glados dock (ui/layout/theme.py), built from the hidden
    # `layout_config` settings. It must be set before the docks are constructed:
    # sections read their spacing from it while they are built.
    theme = theme_from_config(getattr(shared_data.config, 'layout_config', None))
    set_current_theme(theme)
    shared_data.GUIscaleFactor = LEGACY_SCALE_FACTOR
    dockStyleSheet = build_stylesheet(theme)

    logging.debug('In runNapariPycroManager')
    
    custom_widget_MMcontrols = dockWidget_MMcontrol()
    # Apply the stylesheet
    custom_widget_MMcontrols.setStyleSheet(dockStyleSheet)
    #Add to napari
    napariViewer.window.add_dock_widget(custom_widget_MMcontrols, area="top", name="Controls",tabify=True)
    startup_timeline.mark('dock built: Controls')
    
    custom_widget_MDA = dockWidget_MDA()
    custom_widget_MDA.setStyleSheet(dockStyleSheet)
    napariViewer.window.add_dock_widget(custom_widget_MDA, area="top", name="Multi-D acquisition",tabify=True)
    startup_timeline.mark('dock built: Multi-D acquisition')
    
    if include_flowChart_automatedMicroscopy:
        custom_widget_flowChart = dockWidget_flowChart()
        custom_widget_flowChart.setStyleSheet(dockStyleSheet)
        napariViewer.window.add_dock_widget(custom_widget_flowChart, area="top", name="Autonomous microscopy",tabify=True)
        custom_widget_flowChart.dockWidget.focus()
        startup_timeline.mark('dock built: Autonomous microscopy')
    
    #Performance Mode is a diagnostic tool, not opened by default. Users open it
    #on demand via Plugins > Glados-PycroManager > Performance Mode.

    # Maximise, select the "Controls" tab and size the top dock area to fit it
    # only once the event loop has run: Qt builds the tab bar of tabified docks
    # lazily, so a raise_() issued now is lost, and the last-added tab wins.
    QTimer.singleShot(STARTUP_LAYOUT_DELAY_MS,
                      lambda: _finaliseStartupLayout(napariViewer, custom_widget_MMcontrols,
                                                     alsoFit=(custom_widget_MDA,)))

    returnInfo = {}
    returnInfo['napariViewer'] = napariViewer
    returnInfo['MMcontrolWidget'] = custom_widget_MMcontrols.getDockWidget()
    
    # breakpoint
    return returnInfo