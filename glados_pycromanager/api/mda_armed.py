"""The ``mda.armed`` event: the camera is ready for hardware triggers.

An external client that drives an MDA with hardware triggers (MATLAB, a pulse
generator) must not send the first trigger before the camera is armed: a
trigger that arrives earlier is lost, and the camera then waits for pulses that
never come (``Expected 130, got 0``). ``mda.armed`` is published **once per MDA**
at the earliest point the camera can accept one:

* **PyMMCorePlus:** right after ``startSequenceAcquisition`` returned for a
  sequenced event (the resilient engine's ``post_sequence_started`` hook), or just
  before the first ``snapImage`` for a plan that is not sequenced
  (``GUI_napari.register_resilient_mmcore_mda_engine``).
* **PycroManager (Python and Java engines):** the engine runs the arming itself
  (AcqEngJ is compiled into the JVM, the Python engine has no post-arm hook), so
  `watch_pycromanager_armed` polls the core until a sequence is running, a frame
  arrived, or `PYCRO_ARMED_FALLBACK_TIMEOUT_S` passed.

Everything here goes through `events.publish`, like ``mda.started``, so the event
carries a seq and `wait_for` / ``X-Glados-Seq`` cannot miss it. It is a no-op while
the API is off.
"""
from __future__ import annotations

import itertools
import logging
import threading
import time

from glados_pycromanager.api.events import get_bus, publish

logger = logging.getLogger(__name__)

#: How long the pycromanager watcher waits for the camera to report a running
#: sequence (or for a first frame) before it publishes ``mda.armed`` regardless.
#: Plans that are not hardware-sequenced (one snap per event) never report a
#: running sequence, and a client must not hang on them.
PYCRO_ARMED_FALLBACK_TIMEOUT_S = 30.0
#: Poll interval of that watcher (each poll is one MIL call; ~0.26 s on the Java bridge).
PYCRO_ARMED_POLL_S = 0.1

_run_ids = itertools.count(1)


def begin_mda_run(shared_data, acquisition_id: int | None = None) -> int:
    """Start the bookkeeping of one MDA; returns the run id. GUI thread.

    Called by every MDA start site before ``mdaMode`` goes True. `acquisition_id`
    lets the API's own id (`POST /mda` returns it) be the one the events carry.
    """
    run_id = int(acquisition_id) if acquisition_id is not None else next(_run_ids)
    shared_data._mdaRunId = run_id
    shared_data._mdaExpectedSavePath = None
    shared_data._mdaExpectedImages = None
    return run_id


def count_expected_images(shared_data) -> int | None:
    """Number of images the current plan produces, or None when it cannot be told.

    Counts events of the useq sequence (pymmcore-plus) or the pycromanager event
    list. It iterates the whole plan, so callers run it on the acquisition worker
    and only when the API is on.
    """
    try:
        sequence = getattr(shared_data, '_mdaModeParams_useq', None)
        if sequence is not None and hasattr(sequence, 'iter_events'):
            return sum(1 for _ in sequence.iter_events())
        params = getattr(shared_data, '_mdaModeParams', None)
        if params is not None and hasattr(params, 'iter_events'):
            return sum(1 for _ in params.iter_events())
        if params is not None:
            return len(params)
    except Exception:  # noqa: BLE001 -- a count is never worth failing an MDA
        logger.debug('Could not count the MDA plan\'s images', exc_info=True)
    return None


def prepare_expected(shared_data, save_path=None) -> None:
    """Record what ``mda.armed`` will report, once the worker knows it.

    `save_path` is where this acquisition will be written (None: unsaved or not
    known yet). The image count is only computed when somebody can hear it.
    """
    if get_bus(shared_data) is None:
        return
    if save_path is not None:
        shared_data._mdaExpectedSavePath = str(save_path)
    if getattr(shared_data, '_mdaExpectedImages', None) is None:
        shared_data._mdaExpectedImages = count_expected_images(shared_data)


def armed_payload(shared_data) -> dict:
    """``{id, layer_name, save_path_expected, n_images_expected}``."""
    layer = getattr(shared_data, '_mdaLayerName', None)
    if layer is None:
        layer = getattr(shared_data, 'newestLayerName', None) or None
    return {
        'id': getattr(shared_data, '_mdaRunId', None),
        'layer_name': layer,
        'save_path_expected': getattr(shared_data, '_mdaExpectedSavePath', None),
        'n_images_expected': getattr(shared_data, '_mdaExpectedImages', None),
    }


def publish_mda_armed(shared_data) -> None:
    """Publish ``mda.armed`` for the MDA in flight. Never raises.

    Not once-guarded: each backend hook guards itself (the engine per run, the
    watcher per watch), because only they know where a run starts.
    """
    if get_bus(shared_data) is None:
        return
    try:
        prepare_expected(shared_data)  # fills the count if the worker did not
        publish(shared_data, 'mda', 'armed', **armed_payload(shared_data))
        logger.info('mda.armed published: %s', armed_payload(shared_data))
    except Exception:  # noqa: BLE001
        logger.debug('mda.armed publish failed', exc_info=True)


def watch_pycromanager_armed(shared_data, *, timeout_s: float | None = None,
                             poll_s: float | None = None) -> threading.Thread | None:
    """Publish ``mda.armed`` for a pycromanager-backend MDA once the camera is armed.

    Runs on a short daemon thread started right before ``acq.acquire(events)``.
    Armed means, whichever comes first: MMCore reports a running sequence
    acquisition, a frame arrived (a plan that snaps never reports a sequence), or
    the fallback timeout passed (logged: the arm could not be confirmed). Stops
    quietly when the MDA ends or is cancelled first. Returns the thread, or None
    when the API is off.
    """
    if get_bus(shared_data) is None:
        return None
    timeout_s = PYCRO_ARMED_FALLBACK_TIMEOUT_S if timeout_s is None else timeout_s
    poll_s = PYCRO_ARMED_POLL_S if poll_s is None else poll_s
    run_id = getattr(shared_data, '_mdaRunId', None)
    frames_before = _frame_counter(shared_data)

    def _still_this_run():
        return (bool(getattr(shared_data, 'mdaMode', False))
                and not getattr(shared_data, '_mdaCancelRequested', False)
                and getattr(shared_data, '_mdaRunId', None) == run_id)

    def _watch():
        deadline = time.monotonic() + timeout_s
        reason = None
        while _still_this_run():
            try:
                if shared_data.MILcore.is_sequence_running():
                    reason = 'sequence running'
                    break
            except Exception:  # noqa: BLE001 -- keep polling, the timeout bounds it
                logger.debug('is_sequence_running failed in the armed watcher', exc_info=True)
            if _frame_counter(shared_data) != frames_before:
                reason = 'first frame'
                break
            if time.monotonic() >= deadline:
                logger.warning('mda.armed: the camera did not report a running sequence '
                               'within %.0f s; publishing anyway', timeout_s)
                reason = 'timeout'
                break
            time.sleep(poll_s)
        if reason is not None and _still_this_run():
            logger.debug('mda.armed (%s)', reason)
            publish_mda_armed(shared_data)

    thread = threading.Thread(target=_watch, name='glados-mda-armed-watch', daemon=True)
    thread.start()
    return thread


def _frame_counter(shared_data):
    return getattr(getattr(shared_data, 'latest_frame', None), 'counter', None)
