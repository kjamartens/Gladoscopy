"""
The main function to call if running glados-napari from the python interface.
"""

#region imports

import argparse
import json
import logging
import os
import socket
import sys

#Sys insert to allow for proper importing from module via debug
if 'glados_pycromanager' not in sys.modules and 'site-packages' not in __file__:
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

# Run directly (`python -m ...GUI_napari`, or from an IDE): hand over to the light
# launcher *before* the heavy imports below, so the startup splash appears first. The
# launcher then imports this file again as a normal module. multiprocessing's spawned
# children import it as '__mp_main__', so they never take this branch.
if __name__ == '__main__':
    from glados_pycromanager.GUI.startup import main as _launch
    sys.exit(_launch())

# First Glados import, so the heavy imports below show up in the startup timeline.
from glados_pycromanager.observability import startup_timeline

startup_timeline.mark('GUI_napari import started')

# isort: off
# Must be imported before napari/PyQt5: loading Qt first and then constructing
# a pymmcore.CMMCore later (headless Python backend) crashes with an access
# violation on Windows (see docs/perf-runtime-recipe.md "Known gotchas"). With
# current pymmcore wheels this order alone no longer avoids it; the package
# __init__'s _msvc_runtime preload does.
import pymmcore  # noqa: F401

import napari
# isort: on
from PyQt5.QtCore import QObject, Qt, QThread, pyqtSignal
from PyQt5.QtGui import (
    QIcon,
    QPixmap,
)
from PyQt5.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QRadioButton,
    QToolButton,
    QWidget,
)

#Napari optimizations
os.environ['NAPARI_ASYNC'] = '1'
os.environ['NAPARI_OCTREE'] = '1' #this is rather smoother than async

startup_timeline.mark('napari + PyQt5 imported')

import glados_pycromanager.Core.microscopeInterfaceLayer as MIL

#Obtain the helperfunctions
import glados_pycromanager.GUI.utils as utils
from glados_pycromanager.io import appdata
from glados_pycromanager.GUI.napariGlados import call_when_startup_ready, runNapariPycroManager
from glados_pycromanager.GUI.sharedFunctions import Shared_data
from glados_pycromanager.GUI.utils import *

startup_timeline.mark('Glados modules imported')

#endregion

#: Default pymmcore-plus MDAEngine.timeout_action is "raise": if a sequenced
#: (hardware-triggered burst) camera acquisition delivers *zero* frames within
#: timeout_first_frame, the runner thread raises TimeoutError and the whole
#: MDA aborts on the spot -- every event still to come (remaining z-steps,
#: time points, positions) is silently lost, even though the frames already
#: acquired were saved fine. A camera/driver hiccup partway through a long
#: acquisition (a burst that drops 1-2 frames without erroring is already
#: tolerated -- see "Unexpected number of images returned from sequence" in
#: _engine.py -- it's a *complete* stall on one event that is fatal) then
#: takes down the entire run instead of costing one missing frame. Registering
#: a custom MDAEngine with timeout_action="warn" makes a stalled event
#: non-fatal: pymmcore-plus logs a warning, yields None for the missing
#: frame(s), and the runner moves on to the next event. MMCORE_MDA_TIMEOUT_FIRST_FRAME_S
#: is also raised from the library default (20s) since a busy serial/USB bus
#: (many devices are driven by round-trip serial commands in this rig) can
#: plausibly delay a stage move + trigger past 20s without the acquisition
#: actually being stuck.
MMCORE_MDA_TIMEOUT_BASE_S = 5.0
MMCORE_MDA_TIMEOUT_MULTIPLIER = 5.0
MMCORE_MDA_TIMEOUT_FIRST_FRAME_S = 60.0


def _build_z_settle_skipping_mda_engine_class():
    """Return an MDAEngine subclass that arms the camera for a sequenced
    (hardware-triggered) burst immediately after issuing the Z move command,
    instead of blocking on `core.waitForSystem()` until the stage reports
    settled first. See MDAConfig.mmcore_wait_for_z_settle for why: with a
    free-running external trigger generator that has no idea the camera isn't
    armed yet, every settle-wait is a window where pulses are silently lost.
    Built lazily (only called once or twice per session) so pymmcore_plus is
    never imported for the pycromanager backends."""
    from pymmcore_plus.core._sequencing import SequencedEvent
    from pymmcore_plus.mda import MDAEngine

    class ZSettleSkippingMDAEngine(MDAEngine):
        def setup_event(self, event):
            if isinstance(event, SequencedEvent):
                self.setup_sequenced_event(event)
                # Deliberately no waitForSystem() here -- see the docstring
                # above. The leading frame(s) of this burst may be captured
                # while Z is still in motion; that is the accepted trade-off.
            else:
                self.setup_single_event(event)
                self.mmcore.waitForSystem()

    return ZSettleSkippingMDAEngine


_ARM_ONCE_EVENT_CLASS = None


def _arm_once_event_class():
    """`SequencedEvent` subclass carrying a whole arm-once run (`Core/arm_once.py`).

    No ``*_sequence`` field is set: nothing is hardware-sequenced, the engine applies
    each block's state between frames itself. Built lazily (pymmcore_plus import) and
    once, so every engine class built in a session recognises the same class.
    """
    global _ARM_ONCE_EVENT_CLASS
    if _ARM_ONCE_EVENT_CLASS is None:
        from pymmcore_plus.core._sequencing import SequencedEvent

        class ArmOnceEvent(SequencedEvent):
            """Every event of an MDA, acquired as one camera sequence."""

        _ARM_ONCE_EVENT_CLASS = ArmOnceEvent
    return _ARM_ONCE_EVENT_CLASS


def make_arm_once_event(events, cls=None):
    """One `ArmOnceEvent` holding `events`; its own fields are the first event's."""
    cls = cls or _arm_once_event_class()
    events = tuple(events)
    if not events:
        raise ValueError('an arm-once MDA needs at least one event')
    first = events[0]
    return cls(events=events, index=dict(first.index), channel=first.channel,
               exposure=first.exposure, x_pos=first.x_pos, y_pos=first.y_pos,
               z_pos=first.z_pos, pos_name=first.pos_name, properties=first.properties,
               min_start_time=None, reset_event_timer=False)


class _MMCoreArmOnceHardware:
    """`Core.arm_once.ArmOnceHardware` on a `CMMCorePlus`, through the engine's own
    setters (so the engine's XY/config caches and per-position Z correction apply)."""

    def __init__(self, engine):
        self.engine = engine
        self.core = engine.mmcore

    def start(self, n_frames):
        self.core.startSequenceAcquisition(int(n_frames), 0, True)

    def remaining(self):
        return self.core.getRemainingImageCount()

    def pop(self):
        return self.core.popNextImageAndMD()

    def is_running(self):
        return self.core.isSequenceRunning()

    def stop(self):
        self.core.stopSequenceAcquisition()

    def apply_transition(self, prev, nxt):
        from glados_pycromanager.Core.arm_once import changed_fields
        changed = changed_fields(prev.state, nxt.state)
        event = nxt.event
        # Z first: on a z-stack it is the move the next block waits on.
        if 'z_pos' in changed and event.z_pos is not None:
            self.engine._set_event_z(event)
        if changed & {'x_pos', 'y_pos'}:
            self.engine._set_event_xy_position(event)
        if 'channel' in changed:
            self.engine._set_event_channel(event)
        if 'properties' in changed and event.properties:
            self.engine._set_event_properties(event.properties)


def _build_armed_publishing_mda_engine_class(base):
    """Subclass `base` (an `MDAEngine`) so it publishes ``mda.armed`` (api/mda_armed.py).

    A client that sends hardware triggers must know when the camera is ready for
    them. For a sequenced event that is right after ``startSequenceAcquisition``
    returned, which pymmcore-plus reports through `post_sequence_started`. A plan
    with no sequenced event snaps one image per event, so the camera is as armed
    as it gets just before the first ``snapImage``: `exec_single_event`. Either
    way it is published once per run (`setup_sequence` re-arms the once-flag).
    `shared_data` is read off the engine so a re-registered engine need not be
    rebuilt; with None (or the API off) the hooks do nothing.
    """
    arm_once_event_cls = _arm_once_event_class()

    class ArmedPublishingMDAEngine(base):
        glados_shared_data = None
        _glados_armed_published = False
        #: This run acquires as one camera sequence (Core/arm_once.py); read at setup_sequence.
        _glados_arm_once = False

        def setup_sequence(self, sequence):
            from glados_pycromanager.Core import arm_once
            self._glados_armed_published = False
            self._glados_arm_once = arm_once.requested(self.glados_shared_data)
            return super().setup_sequence(sequence)

        def setup_event(self, event):
            if isinstance(event, arm_once_event_cls):
                # The first block's state (Z, XY, channel, exposure, properties), and one
                # wait before arming: the trigger source waits for mda.armed.
                self.setup_single_event(event.events[0])
                self.mmcore.waitForSystem()
                return
            super().setup_event(event)

        def exec_event(self, event):
            if isinstance(event, arm_once_event_cls):
                return self._glados_exec_arm_once(event)
            return super().exec_event(event)

        def _glados_exec_arm_once(self, event):
            """One camera sequence for every frame; yields pymmcore-plus payloads, so
            frameReady, the sinks and Glados' own frame pipeline see ordinary frames."""
            from glados_pycromanager.Core import arm_once
            sd = self.glados_shared_data
            core = self.mmcore
            n_channels = core.getNumberOfCameraChannels()
            if n_channels != 1:
                logging.error('Arm camera once supports one camera (this setup has %d camera '
                              'channels); nothing was acquired', n_channels)
                for _ in event.events:
                    yield None
                return
            from time import perf_counter
            t0 = event.metadata.get("runner_t0")
            t0_ms = (perf_counter() - t0) * 1000 if t0 else 0.0
            schedule = arm_once.ArmOnceSchedule.from_events(event.events)
            stats = arm_once.ArmOnceStats()
            if sd is not None:
                sd._mdaArmOnceStats = stats
            frames = arm_once.run_arm_once(
                schedule, _MMCoreArmOnceHardware(self),
                trigger_timeout_s=arm_once.trigger_timeout_s(sd),
                cancelled=arm_once.cancel_requested(sd),
                on_started=lambda: self.post_sequence_started(event), stats=stats)
            try:
                item = next(frames)
                while True:
                    if item is None:
                        signal = yield None
                    else:
                        signal = yield self._create_seqimg_payload_from_popped(
                            item.image, item.metadata, event=item.event, channel=0,
                            event_t0=t0_ms, remaining=item.remaining)
                    item = frames.send(signal)
            except StopIteration:
                return

        def _glados_publish_armed(self):
            if self._glados_armed_published:
                return
            self._glados_armed_published = True
            sd = self.glados_shared_data
            # Live mode's legacy 'mda' method runs a 999-frame MDA on this engine too.
            if sd is None or not getattr(sd, 'mdaMode', False):
                return
            from glados_pycromanager.api.mda_armed import publish_mda_armed
            publish_mda_armed(sd)

        def post_sequence_started(self, event):
            super().post_sequence_started(event)
            self._glados_publish_armed()

        def exec_single_event(self, event):
            self._glados_publish_armed()
            yield from super().exec_single_event(event)

        def event_iterator(self, events):
            if self._glados_arm_once:
                # The whole plan as one event: one camera sequence, never disarmed.
                yield make_arm_once_event(events, arm_once_event_cls)
                return
            if not self.use_hardware_sequencing:
                yield from events
                return
            yield from iter_events_split_at_start_times(self.mmcore, events)

    return ArmedPublishingMDAEngine


def iter_events_split_at_start_times(core, events):
    """pymmcore-plus' `iter_sequenced_events`, never merging across a start time.

    Its `EventCombiner` refuses to fuse two events into one hardware-triggered burst
    only when their ``t`` index *and* their ``min_start_time`` differ. The passes of a
    timed repeat loop (`Core/mda_plan.py`) differ in ``min_start_time`` alone, so they
    would become one burst and the interval between them would be lost. Flushing the
    combiner whenever the start time changes keeps each pass its own event; for a plain
    timed Time axis that is what the combiner already did. Stays lazy.
    """
    from pymmcore_plus.core._sequencing import EventCombiner
    combiner = EventCombiner(core)
    last_start = None
    for event in events:
        start = event.min_start_time or 0.0
        if last_start is not None and start != last_start:
            flushed = combiner.flush()
            if flushed is not None:
                yield flushed
        last_start = start
        flushed = combiner.feed_event(event)
        if flushed is not None:
            yield flushed
    leftover = combiner.flush()
    if leftover is not None:
        yield leftover


#Buffer the Python backend's start_headless allocates before _allocate_circular_buffer
#sets the configured size: small, so it costs ~nothing.
HEADLESS_PLACEHOLDER_BUFFER_MB = 64

def _allocate_circular_buffer(shared_data, size_mb):
    """Queue the circular-buffer allocation as the owner thread's first job (L2.5).

    Allocating it commits the memory: ~1.75 s for 4096 MB, which was the whole
    PyMMCorePlus "backend up" step (the Python backend starts headless with
    HEADLESS_PLACEHOLDER_BUFFER_MB instead and gets its size here). On the owner thread it overlaps the napari viewer
    and dock build. It still runs before any acquisition, since nothing can queue one
    before the GUI exists and the queue is FIFO, and it holds MIL's hardware lock, so a
    direct MIL call waits for it instead of racing it. Without a running service it
    runs inline, as before. Returns the queued Request, or None.
    """
    if size_mb is None:
        return None
    mil = shared_data.MILcore
    service = shared_data.microscope_service

    def _report(request):
        if request.exception is not None:
            logging.error('Could not allocate the %s MB circular buffer: %r',
                          size_mb, request.exception)
        else:
            logging.info('Circular buffer of %s MB allocated in %.2f s on the owner thread',
                         size_mb, request.finished_at - request.started_at)

    if service is not None and service.running:
        return service.submit(mil.set_circular_buffer_memory_footprint, size_mb,
                              label='allocate circular buffer', callback=_report)
    mil.set_circular_buffer_memory_footprint(size_mb)
    return None

def register_resilient_mmcore_mda_engine(core, shared_data=None):
    """Register an MDAEngine on `core` that survives a stalled/dropped-frame
    sequenced acquisition instead of aborting the whole MDA. See the module-level
    comment above the MMCORE_MDA_TIMEOUT_* constants for why this exists.

    If `shared_data` is given and its `mda_config.mmcore_wait_for_z_settle` is
    not 'True' (the default), the registered engine also skips waiting for the
    Z stage to settle before arming the camera for the next sequenced burst --
    see `_build_z_settle_skipping_mda_engine_class`."""
    from pymmcore_plus.mda import MDAEngine
    wait_for_z_settle = True
    if shared_data is not None:
        wait_for_z_settle = str(
            shared_data.config.mda_config.mmcore_wait_for_z_settle) == 'True'
    base_cls = MDAEngine if wait_for_z_settle else _build_z_settle_skipping_mda_engine_class()
    engine_cls = _build_armed_publishing_mda_engine_class(base_cls)
    engine = engine_cls(
        core,
        timeout_action='warn',
        timeout_base=MMCORE_MDA_TIMEOUT_BASE_S,
        timeout_multiplier=MMCORE_MDA_TIMEOUT_MULTIPLIER,
        timeout_first_frame=MMCORE_MDA_TIMEOUT_FIRST_FRAME_S,
    )
    engine.glados_shared_data = shared_data
    core.register_mda_engine(engine)


def register_resilient_pycromanager_python_engine(shared_data):
    """Monkeypatch pycromanager's pure-Python acquisition engine (used by the
    headless 'Python' backend, `pycromanager.acquisition.acq_eng_py`) so its
    `Engine.start_z_drive` can skip waiting for the Z stage to settle before
    the next sequenced (hardware-triggered) camera burst is armed. Same
    rationale/trade-off as `register_resilient_mmcore_mda_engine` /
    `ZSettleSkippingMDAEngine`, for the backend where pymmcore-plus'
    MDAEngine does not apply: this engine's `move_z_device()` also does
    `wait_for_device(z_stage)` *after* the move, before `acquire_images()`
    arms the camera -- one such wait per z-step, and a window where a
    free-running external trigger's pulses are silently lost. There is no
    equivalent for the PYCROMANAGER_JAVA backend: that engine (AcqEngJ) runs
    compiled inside the JVM and cannot be patched from Python.

    Gated by `MDAConfig.pycromanager_wait_for_z_settle`, re-read from
    `shared_data` on every z-step (stashed on the `Engine` class) so toggling
    the GUI checkbox takes effect on the very next z move -- no
    re-registration step is needed here, unlike the MMCORE_PLUS engine.

    `pycromanager` is pulled from git main (unpinned, see pyproject.toml), so
    this patch verifies the installed `Engine.start_z_drive` still looks like
    what it was written against before replacing it, and does nothing (with a
    warning) if not -- a stale patch silently no-op'ing is far better than one
    that silently breaks Z moves.
    """
    try:
        import inspect
        from pycromanager.acquisition.acq_eng_py.internal.engine import (
            DELAY_BETWEEN_RETRIES_MS,
            HARDWARE_ERROR_RETRIES,
            Engine,
            HardwareControlException,
        )
    except ImportError as exc:
        logging.warning('Could not import pycromanager Python-engine internals '
                         'to patch Z-settle behaviour: %s', exc)
        return

    if getattr(Engine, '_glados_z_settle_patched', False):
        Engine._glados_shared_data = shared_data
        return

    try:
        original_source = inspect.getsource(Engine.start_z_drive)
    except (OSError, TypeError):
        original_source = ''
    if 'Wait for move to finish' not in original_source or 'wait_for_device(z_stage)' not in original_source:
        logging.warning(
            "pycromanager Engine.start_z_drive doesn't match the shape this "
            'patch was written against (pycromanager is unpinned/git-main) -- '
            'skipping the Z-settle-skip patch; the default wait-then-arm '
            'behaviour is kept.')
        return

    def _should_wait_for_z_settle():
        sd = getattr(Engine, '_glados_shared_data', None)
        if sd is None:
            return True
        return str(getattr(sd.config.mda_config, 'pycromanager_wait_for_z_settle', 'True')) == 'True'

    def patched_start_z_drive(self, event, hardware_sequences_in_progress):
        import time as _time
        import traceback as _traceback

        import pymmcore as _pymmcore

        def loop_hardware_command_retries(r, command_name):
            for i in range(HARDWARE_ERROR_RETRIES):
                try:
                    r()
                    return
                except Exception:
                    self.core.log_message(_traceback.format_exc())
                    print(self.get_current_date_and_time() + ": Problem " + command_name
                          + "\n Retry #" + str(i) + " in " + str(DELAY_BETWEEN_RETRIES_MS) + " ms")
                    _time.sleep(DELAY_BETWEEN_RETRIES_MS / 1000)
            raise HardwareControlException(command_name + " unsuccessful")

        def move_z_device(event):
            try:
                if event.is_z_sequenced():
                    self.core.start_stage_sequence(z_stage)
                else:
                    previous_z = None if self.last_event is None else None if self.last_event.get_sequence() is None else \
                        self.last_event.get_sequence()[0].get_z_position()
                    current_z = event.get_z_position() if event.get_sequence() is None else \
                        event.get_sequence()[0].get_z_position()
                    if current_z is None:
                        return
                    change = previous_z is None or previous_z != current_z
                    if not change:
                        return
                    # Wait for it to not be busy
                    self.core.wait_for_device(z_stage)
                    # Move Z
                    self.core.set_position(z_stage, float(current_z))
                    # Wait for move to finish -- unless told to arm the
                    # camera immediately instead (see
                    # MDAConfig.pycromanager_wait_for_z_settle)
                    if _should_wait_for_z_settle():
                        self.core.wait_for_device(z_stage)
            except Exception as ex:
                raise HardwareControlException(ex)

        try:
            z_stage = self.core.get_focus_device()
            if event.get_sequence() is not None:
                z_sequence = _pymmcore.DoubleVector() if event.is_z_sequenced() else None
                for e in event.get_sequence():
                    if z_sequence is not None:
                        z_sequence.append(e.get_z_position())
                if event.is_z_sequenced():
                    self.core.load_stage_sequence(z_stage, z_sequence)
                    hardware_sequences_in_progress.device_names.append(z_stage)
            loop_hardware_command_retries(lambda: move_z_device(event), "Moving Z device")
        except Exception:
            _traceback.print_exc()
            raise HardwareControlException("Error executing event")

    Engine.start_z_drive = patched_start_z_drive
    Engine._glados_z_settle_patched = True
    Engine._glados_shared_data = shared_data
    logging.info('Patched pycromanager Python-backend Engine.start_z_drive for '
                 'live Z-settle-wait control (MDAConfig.pycromanager_wait_for_z_settle)')


class MicroManagerStartError(RuntimeError):
    """Micro-Manager failed to start; the message is the reason it gave."""


def connect_headless_core(Core, start_error=None):
    """Connect to the core `start_headless()` just launched.

    When `start_headless()` itself failed (e.g. a config property the device
    does not have), `Core()` then fails with pycromanager's generic "Is
    Micro-Manager running and is the ZMQ server on 4827 option enabled?" --
    which hides the actual cause. Report the start error instead, with the
    connection error chained for the log.
    """
    try:
        return Core()
    except Exception as core_exc:
        if start_error is None:
            raise
        raise MicroManagerStartError(
            f'Micro-Manager could not start:\n{start_error}') from core_exc


#: Where --startup-exit appends its timeline (repo checkout layout, like docs/perf-runtime.txt).
STARTUP_REPORT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   '..', '..', 'docs', 'perf-startup.txt')

def _warn_if_install_is_stale() -> None:
    """After startup: say so when pyproject.toml changed since `make dev` (install_check)."""
    try:
        from glados_pycromanager.install_check import stale_install_message
        message = stale_install_message()
        if message is None:
            return
        logging.warning(message)
        from napari.utils.notifications import show_warning
        show_warning(message)
    except Exception:
        logging.exception('Could not check whether the install is up to date')

#: Backend names as the startup dialog saves them (headlessGUI.start) and --backend takes them.
HEADLESS_BACKENDS = ('JAVA', 'Python', 'PyMMCorePlus')

def resolve_last_setup(mm_cfg):
    """``(backend, config_path, mm_path)`` saved by the startup dialog, if still usable.

    ``mm_cfg`` is ``shared_data.config.micromanager_config``. Returns None when the
    backend is unknown or the install folder or config file has gone, so ``--last``
    falls back to the dialog rather than failing deep inside a backend start.
    """
    backend = str(getattr(mm_cfg, 'headless_backend', '') or '')
    config = str(getattr(mm_cfg, 'config_path', '') or '')
    mm_path = str(getattr(mm_cfg, 'path', '') or '')
    if backend not in HEADLESS_BACKENDS:
        return None
    if not (config and os.path.isfile(config) and mm_path and os.path.isdir(mm_path)):
        return None
    return backend, config, mm_path

def _write_startup_report(args) -> None:
    """Append the startup timeline to docs/perf-startup.txt (``--startup-exit``)."""
    import platform
    import time as _time
    source = ('--auto-demo' if args.auto_demo else '--last' if args.last
              else f'--backend {args.backend} --config {args.config}')
    header = (f"\n=== Startup timeline {_time.strftime('%Y-%m-%d %H:%M:%S')} "
              f"({source}, {platform.node()}) ===\n")
    out_file = os.path.abspath(STARTUP_REPORT_FILE)
    os.makedirs(os.path.dirname(out_file), exist_ok=True)
    with open(out_file, 'a', encoding='utf-8') as f:
        f.write(header)
        f.write(startup_timeline.format_report())
    print(f'[startup_exit] wrote {out_file}')

class Worker(QObject):
    """
    Worker wrapper for the runNapariPycroManager function
    """
    finished = pyqtSignal()

    def runNapariPycroManagerWrap(self, MM_JSON, shared_data:Shared_data):
        """
        Runs runNapariPycroManager, then emits `finished`.

        Args:
            MM_JSON: The MM_JSON object.
            shared_data: The shared data object.
        """
        runNapariPycroManager(MM_JSON, shared_data)
        self.finished.emit()

class headlessGUI(QWidget):
    """
    Small GUI for user input on a headless Pycromanager start
    """
    #: Emitted when the dialog closes, by Start or by the window's close button.
    closed = pyqtSignal()

    def closeEvent(self, event):
        super().closeEvent(event)
        self.closed.emit()

    def __init__(self, shared_data: Shared_data):
        super().__init__()
        self.shared_data = shared_data
        self.initUI()
    def initUI(self):
        self.setWindowTitle('Glados-PycroManager-Napari GUI')
        
        iconFolder = utils.findIconFolder()
        icon_path = iconFolder+os.sep+'GladosIcon.ico'
        self.setWindowIcon(QIcon(icon_path))
        
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint) #type:ignore
        
        # Center the window on the screen, fall back to just somewhere
        #TODO: new config in shared_data
        try:
            screen = QApplication.primaryScreen()
            screen_geometry = screen.availableGeometry() #type: ignore
            self.setGeometry(
                (screen_geometry.width() - 500) // 2,
                (screen_geometry.height() - 350) // 2,
                500,
                350
            )
        except Exception as e:
            logging.warning(f'Try/exception occured! {e}')
            self.setGeometry(100, 100, 500, 350)
            
        # Add a splash screen at the top
        self.splash_label = QLabel(self)
        from glados_pycromanager.GUI.startup_splash import SPLASH_IMAGE
        splash_png = SPLASH_IMAGE
        splash_pixmap = QPixmap(splash_png)
        new_width = 500
        self.splash_label.setPixmap(
            splash_pixmap.scaled(new_width, int(splash_pixmap.height() * new_width / splash_pixmap.width()),
            Qt.KeepAspectRatio, Qt.SmoothTransformation) #type:ignore
        )
        self.splash_label.setAlignment(Qt.AlignCenter) #type:ignore

        self.backendLabel = QLabel('Backend:', self)

        self.pyMMCorePlusRadio = QRadioButton('PyMMCore+ (testing)', self)
        self.pythonRadio = QRadioButton('Python (recommended)', self)
        self.javaRadio = QRadioButton('Java (deprecated)', self)
        self.javaRadio.setToolTip('The Java Micro-Manager bridge is no longer maintained or tested. '
                                  'Use Python or PyMMCore+.')
        self.pyMMCorePlusRadio.setChecked(False)
        self.pythonRadio.setChecked(False)
        self.javaRadio.setChecked(False)
        if self.shared_data.config.micromanager_config.headless_backend == 'JAVA':
            self.javaRadio.setChecked(True)
        if self.shared_data.config.micromanager_config.headless_backend == 'Python':
            self.pythonRadio.setChecked(True)
        if self.shared_data.config.micromanager_config.headless_backend == 'PyMMCorePlus':
            self.pyMMCorePlusRadio.setChecked(True)

        self.buttonGroup = QButtonGroup()
        self.buttonGroup.addButton(self.pyMMCorePlusRadio)
        self.buttonGroup.addButton(self.pythonRadio)
        self.buttonGroup.addButton(self.javaRadio)

        mm_cfg = self.shared_data.config.micromanager_config
        self.mm_app_pathLabel = QLabel('MicroManager Path:', self)
        self.mm_app_pathLineEdit = QLineEdit(mm_cfg.path, self)
        self.mm_app_history = self._makeHistoryButton(self.mm_app_pathLineEdit, mm_cfg.path_history)
        self.mm_app_browse = QPushButton('...', self)
        self.mm_app_browse.clicked.connect(self.BrowseMMAppPath)

        self.config_fileLabel = QLabel('Config File:', self)
        self.config_fileLineEdit = QLineEdit(mm_cfg.config_path, self)
        self.config_file_history = self._makeHistoryButton(self.config_fileLineEdit, mm_cfg.config_path_history)
        self.config_file_browse = QPushButton('...', self)
        self.config_file_browse.clicked.connect(self.BrowseConfigFile)

        self.buffer_size_mbLabel = QLabel('Buffer Size MB:', self)
        self.buffer_size_mbLineEdit = QLineEdit(str(self.shared_data.config.micromanager_config.buffer_mb), self)

        self.max_memory_mbLabel = QLabel('Max Memory MB:', self)
        self.max_memory_mbLineEdit = QLineEdit(str(self.shared_data.config.micromanager_config.max_memory_mb), self)

        self.startButton = QPushButton('Start', self)
        self.startButton.clicked.connect(self.start)
        # Phase 10.9: gate Start on real filesystem state for the MM path
        # and config file. Wire the textChanged signals so the button
        # reflects validity live as the user types or browses.
        self.mm_app_pathLineEdit.textChanged.connect(self._refresh_start_enabled)
        self.config_fileLineEdit.textChanged.connect(self._refresh_start_enabled)
        self._refresh_start_enabled()

        layout = QGridLayout()
        layout.addWidget(self.splash_label,1,0,1,4)
        layout.addWidget(self.backendLabel, 3, 0)
        layout.addWidget(self.pyMMCorePlusRadio, 3, 1)
        layout.addWidget(self.pythonRadio, 3, 2)
        layout.addWidget(self.javaRadio, 3, 3)
        layout.addWidget(self.mm_app_pathLabel, 4, 0)
        layout.addLayout(self._withHistoryButton(self.mm_app_pathLineEdit, self.mm_app_history), 4, 1,1,2)
        layout.addWidget(self.mm_app_browse, 4, 3)
        layout.addWidget(self.config_fileLabel, 5, 0)
        layout.addLayout(self._withHistoryButton(self.config_fileLineEdit, self.config_file_history), 5, 1,1,2)
        layout.addWidget(self.config_file_browse, 5, 3)
        layout.addWidget(self.buffer_size_mbLabel, 6, 0)
        layout.addWidget(self.buffer_size_mbLineEdit, 6, 1)
        layout.addWidget(self.max_memory_mbLabel, 6, 2)
        layout.addWidget(self.max_memory_mbLineEdit, 6, 3)
        layout.addWidget(self.startButton, 7, 0, 1, 4) # Span across two columns

        self.setLayout(layout)
        self.show()

    def _makeHistoryButton(self, lineEdit: QLineEdit, history) -> QToolButton:
        """Small down-arrow next to `lineEdit` listing previously used values
        (most recent first); picking one fills the line edit."""
        button = QToolButton(self)
        button.setArrowType(Qt.DownArrow) #type:ignore
        button.setPopupMode(QToolButton.InstantPopup)
        button.setToolTip('Recently used')
        menu = QMenu(button)
        entries = history if isinstance(history, list) else []
        for entry in entries:
            action = menu.addAction(entry)
            action.triggered.connect(lambda _checked=False, e=entry: lineEdit.setText(e))
        button.setMenu(menu)
        button.setEnabled(bool(entries))
        return button

    @staticmethod
    def _withHistoryButton(lineEdit: QLineEdit, button: QToolButton) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        row.addWidget(lineEdit)
        row.addWidget(button)
        return row

    def BrowseMMAppPath(self):
        options = QFileDialog.Options()
        folder_name = QFileDialog.getExistingDirectory(self, "Select Micro-Manager App Path", self.mm_app_pathLineEdit.text(), options=options)
        if folder_name:
            self.mm_app_pathLineEdit.setText(folder_name)

        
    def BrowseConfigFile(self):
        options = QFileDialog.Options()
        file_name, _ = QFileDialog.getOpenFileName(self, "Select Micro-Manager Config File", self.config_fileLineEdit.text(), "Config Files (*.cfg);;All Files (*)", options=options)
        if file_name:
            self.config_fileLineEdit.setText(file_name)

    def _refresh_start_enabled(self) -> None:
        """Enable Start only when the MM path and config file resolve."""
        from glados_pycromanager.GUI.headless_validation import (
            validate_headless_inputs,
        )

        errors = validate_headless_inputs(
            self.mm_app_pathLineEdit.text(),
            self.config_fileLineEdit.text(),
        )
        self.startButton.setEnabled(not errors)
        self.startButton.setToolTip("\n".join(errors) if errors else "")

        
    def start(self):
        self.backend = 'JAVA' if self.javaRadio.isChecked() else 'Python' if self.pythonRadio.isChecked() else 'PyMMCorePlus'
        self.mm_app_path = self.mm_app_pathLineEdit.text()
        self.config_file = self.config_fileLineEdit.text()
        self.buffer_size_mb = int(self.buffer_size_mbLineEdit.text())
        self.max_memory_mb = int(self.max_memory_mbLineEdit.text())
        
        #Also store these in the shared_data
        self.shared_data.config.micromanager_config.path = self.mm_app_path
        self.shared_data.config.micromanager_config.headless_backend = self.backend
        self.shared_data.config.micromanager_config.config_path = self.config_file
        self.shared_data.config.micromanager_config.buffer_mb = self.buffer_size_mb
        self.shared_data.config.micromanager_config.max_memory_mb = self.max_memory_mb
        from glados_pycromanager.GUI.headless_validation import push_path_history
        mm_cfg = self.shared_data.config.micromanager_config
        mm_cfg.path_history = push_path_history(mm_cfg.path_history, self.mm_app_path)
        mm_cfg.config_path_history = push_path_history(mm_cfg.config_path_history, self.config_file)
        #And update the JSON
        appdata.storeSharedData_GlobalData(self.shared_data)
        
        self.close()


class UserManualWidget(QWidget):
    """Napari dock widget showing the online Glados docs (docs_links.DOCS_URL)."""

    def __init__(self, viewer=None):
        super().__init__()
        from PyQt5.QtCore import QUrl
        from PyQt5.QtWebEngineWidgets import QWebEngineView
        from PyQt5.QtWidgets import QVBoxLayout

        from glados_pycromanager.docs_links import USER_GUIDE_PAGE, docs_url

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        view = QWebEngineView()
        view.setMinimumSize(680, 800)
        view.setUrl(QUrl(docs_url(USER_GUIDE_PAGE)))
        layout.addWidget(view)


# napari.yaml widget contribution points here
show_UserManualNapari = UserManualWidget


def _start_external_api(shared_data, args):
    """Serve the external API if enabled (setting, `--api` or `--api-port`). GUI thread.

    A failure (port taken, missing dependency) is reported and leaves Glados running.
    """
    cfg = shared_data.config.api_config
    enabled = cfg.enabled if isinstance(cfg.enabled, bool) else str(cfg.enabled).lower() == 'true'
    if not (enabled or getattr(args, 'api', False) or getattr(args, 'api_port', None)):
        return None
    try:
        from glados_pycromanager.api.runtime import start_api
        server = start_api(shared_data, has_gui=True, port=getattr(args, 'api_port', None))
        logging.info('External API: %s (web console at %s/, docs at %s/docs)',
                     server.url, server.url, server.url)
        return server
    except Exception as exc:
        logging.exception('Could not start the external API')
        try:
            from napari.utils.notifications import show_warning
            show_warning(f'Glados external API not started: {exc}')
        except Exception:
            pass
        return None


def main(app=None, splash=None):
    """
    Run the main function to start Glados-PycroManager-Napari interface for autonomous microscopy.
    
    Args:
        app: the QApplication, when GUI/startup.py already created it (to show the
            splash before this module's imports). Created here otherwise.
        splash: the StartupSplash on screen, if any; closed once startup is ready.
    
    Returns:
        None
    """
    startup_timeline.mark('main() entered')
    print('Glados-pycromanager main function called')
    
    #Create parser
    parser = argparse.ArgumentParser(description='Glados-PycroManager-Napari: an interface for autonomous microscopy via PycroManager')
    parser.add_argument('--debug', '-d', action='store_true', help='Enable debug')
    parser.add_argument('--backend', choices=['JAVA', 'Python', 'PyMMCorePlus'],
                        help='MM backend to start headlessly (JAVA is deprecated). Combined with --config, '
                             'bypasses the startup popup (useful for testing/profiling).')
    parser.add_argument('--config', help='Path to the Micro-Manager .cfg file (skips popup when set with --backend).')
    parser.add_argument('--mm-path', help='Path to the Micro-Manager install directory (defaults to the config in Shared_data).')
    parser.add_argument('--buffer-mb', type=int, help='Circular buffer size in MB (overrides Shared_data default).')
    parser.add_argument('--max-memory-mb', type=int, help='Max Java memory in MB (overrides Shared_data default; ignored by PyMMCorePlus).')
    parser.add_argument('--auto-demo', action='store_true',
                        help='Use the pymmcore-plus bundled demo install + MMConfig_demo.cfg. '
                             'Equivalent to --backend PyMMCorePlus with the bundled paths resolved at runtime.')
    parser.add_argument('--profile-runtime', type=float, metavar='SECS', default=None,
                        help='Dev only: after the GUI is up, auto-enable cProfile, toggle live mode '
                             'on for SECS seconds, then dump top-25 cumulative stats to '
                             'docs/perf-runtime.txt and quit. Requires a working backend (use '
                             '--auto-demo for a hardware-free run).')
    parser.add_argument('--startup-exit', action='store_true',
                        help='Dev only: quit as soon as the GUI is ready and append the startup '
                             'timeline to docs/perf-startup.txt. Needs a popup-free launch '
                             '(--auto-demo, or --backend with --config).')
    parser.add_argument('--last', action='store_true',
                        help='Start the backend, install and config used last time (saved by the '
                             'startup dialog) without showing the dialog. Falls back to the '
                             'dialog if any of them no longer exists.')
    parser.add_argument('--allow-second-instance', action='store_true',
                        help='Start even if Glados is already running (normally a second launch '
                             'brings the running one to the front instead).')
    parser.add_argument('--api', action='store_true',
                        help='Serve the external control API for this session (HTTP + WebSocket; '
                             'web test console at http://127.0.0.1:<port>/), regardless of the '
                             'saved "External API: enable" setting.')
    parser.add_argument('--api-port', type=int, default=None,
                        help='Port of the external API (implies --api).')
    args = parser.parse_args()

    # Validate CLI override combos before any heavy work.
    if args.backend and not (args.config or args.auto_demo):
        parser.error('--backend requires --config (or use --auto-demo)')
    if args.config and not (args.backend or args.auto_demo):
        parser.error('--config requires --backend (or use --auto-demo)')
    if args.last and (args.backend or args.config or args.auto_demo):
        parser.error('--last cannot be combined with --backend/--config/--auto-demo')
    if args.startup_exit and not (args.auto_demo or args.last or (args.backend and args.config)):
        parser.error('--startup-exit needs --auto-demo, --last or --backend with --config: a popup '
                     'would put the time the user takes to answer it in the timeline')

    #Set up logging to files in appData folder - INFO and DEBUG
    from glados_pycromanager.observability.logger import set_up_logger
    set_up_logger()
    # Log uncaught exceptions instead of dying from them. Without a custom
    # sys.excepthook, PyQt5 aborts the whole process (exit 127, after printing
    # "WARNING: Traceback ...") whenever a Python exception escapes a slot --
    # and every napari @thread_worker without an 'errored' handler re-raises its
    # worker's exception in exactly such a slot. A failed MDA killed the app that way.
    from glados_pycromanager.observability.exception_hook import install_exception_hooks
    install_exception_hooks()

    # Create an instance of the shared_data class
    print('Creating shared data.')
    shared_data = Shared_data()
    startup_timeline.mark('Shared_data created')
    # Ask Windows not to park us on efficiency cores while unfocused. Done after
    # Shared_data exists (it carries the switch) but before any acquisition, and
    # before the RT subprocess pool (started once startup is ready) spawns its
    # child -- the priority class is inherited, which is what we want for the
    # isolated RT-analysis worker too. Entirely best-effort; see the module docstring.
    from glados_pycromanager.observability.process_priority import (
        apply_foreground_scheduling_hints,
    )
    apply_foreground_scheduling_hints(
        str(shared_data.config.performance_config.foreground_scheduling_hints) == 'True')
    print('Cleaning up temporary files.')
    appdata.cleanUpTemporaryFiles(shared_data=shared_data)
    startup_timeline.mark('temporary files cleaned up')

    # --- CLI overrides for the headless popup --------------------------------
    # If the user passed --auto-demo or (--backend AND --config), we resolve
    # the MM install path and config now and skip the popup entirely. Anything
    # not overridden falls back to Shared_data defaults.
    cli_backend = args.backend
    cli_config = args.config
    cli_mm_path = args.mm_path
    if args.last:
        last = resolve_last_setup(shared_data.config.micromanager_config)
        if last is None:
            logging.warning('--last: the saved backend/install/config is incomplete or no '
                            'longer exists; showing the startup dialog instead')
        else:
            cli_backend, cli_config, cli_mm_path = last
            logging.info('--last: reusing backend=%s, mm_path=%s, config=%s', *last)
    if args.auto_demo:
        from pymmcore_plus import find_micromanager
        mm_paths = find_micromanager(return_first=False) or []
        if not mm_paths:
            parser.error('--auto-demo: no Micro-Manager install found by pymmcore_plus.find_micromanager(). '
                         'Run `python -m pymmcore_plus install` first.')
        cli_mm_path = cli_mm_path or str(mm_paths[0])
        cli_backend = cli_backend or 'PyMMCorePlus'
        if not cli_config:
            cli_config = os.path.join(cli_mm_path, 'MMConfig_demo.cfg')
    cli_override = bool(cli_backend and cli_config)
    if cli_override:
        # Push overrides into shared_data so downstream code sees a consistent view.
        shared_data.config.micromanager_config.headless_backend = cli_backend
        shared_data.config.micromanager_config.config_path = cli_config
        if cli_mm_path:
            shared_data.config.micromanager_config.path = cli_mm_path
        if args.buffer_mb is not None:
            shared_data.config.micromanager_config.buffer_mb = args.buffer_mb
        if args.max_memory_mb is not None:
            shared_data.config.micromanager_config.max_memory_mb = args.max_memory_mb
    # -------------------------------------------------------------------------

    # The app's one QApplication: the backend dialog and the main window share it.
    if app is None:
        app = QApplication.instance()
    if app is None:
        from glados_pycromanager.GUI.startup import set_qt_application_attributes
        set_qt_application_attributes()
        app = QApplication(sys.argv)
        startup_timeline.mark('QApplication created')

    napariSettings = napari.settings.get_settings() #type: ignore
    if napariSettings.application.playback_fps < shared_data.config.visualisation_config.fps:
        napariSettings.application.playback_fps = shared_data.config.visualisation_config.fps
        print(f'Set the napari Playback FPS to {shared_data.config.visualisation_config.fps}!')
    startup_timeline.mark('napari settings read')

    # get object representing MMCore, used throughout
    #try to open a running instance:
    print('Finding or creating micromanager instance.')
    #PyMMCorePlus and Python backends: the circular-buffer size, allocated once the
    #owner thread runs (JAVA allocates it in the JVM, inside start_headless).
    circular_buffer_mb = None
    if cli_override:
        # CLI override: go straight to the requested headless backend, no popup,
        # no Core() probe — the override is explicit intent to run headless.
        mm_cfg = shared_data.config.micromanager_config
        logging.info('Opening microscope from CLI override: backend=%s, mm_path=%s, config=%s, '
                     'buffer_mb=%s, max_memory_mb=%s',
                     cli_backend, mm_cfg.path, mm_cfg.config_path,
                     mm_cfg.buffer_mb, mm_cfg.max_memory_mb)
        if cli_backend in ('JAVA', 'Python'):
            from pycromanager import Core, start_headless
            logging.info('Headless PycroManager started (CLI override, backend=%s)', cli_backend)
            python_backend = cli_backend == 'Python'
            if python_backend:  # the real size is allocated on the owner thread below
                circular_buffer_mb = int(mm_cfg.buffer_mb)
            start_headless(mm_app_path=mm_cfg.path, config_file=mm_cfg.config_path,
                           python_backend=python_backend,
                           buffer_size_mb=(HEADLESS_PLACEHOLDER_BUFFER_MB if python_backend
                                           else int(mm_cfg.buffer_mb)),
                           max_memory_mb=int(mm_cfg.max_memory_mb))
            startup_timeline.mark('start_headless() returned')
            shared_data._headless = True
            shared_data.backend = cli_backend
            shared_data.MILcore = MIL.MicroscopeInterfaceLayer()
            shared_data.MILcore.set_core(Core())
            if cli_backend == 'Python':
                register_resilient_pycromanager_python_engine(shared_data)
        else:  # PyMMCorePlus
            from pymmcore_plus import CMMCorePlus
            logging.info('Headless PyMMCorePlus started (CLI override)')
            shared_data.MILcore = MIL.MicroscopeInterfaceLayer()
            mmc = CMMCorePlus(mm_path=mm_cfg.path)
            startup_timeline.mark('CMMCorePlus created')
            mmc.loadSystemConfiguration(mm_cfg.config_path)
            startup_timeline.mark('system configuration loaded')
            # Bind only now: set_core fills MIL's exposure/pixel-size caches and the
            # display mirror, and before the config is loaded there is no camera
            # (both read 0.0 and stayed cached, so the API and napari saw pixel size 0).
            shared_data.MILcore.set_core(mmc)
            circular_buffer_mb = int(mm_cfg.buffer_mb)  # allocated on the owner thread below
            register_resilient_mmcore_mda_engine(shared_data.MILcore.get_core(), shared_data)
            # Max memory MB is not settable in PyMMCorePlus; only buffer_mb (the
            # circular buffer footprint) applies to this backend. Warn instead of
            # silently no-op'ing the setting, since an unbounded acquisition could
            # otherwise grow memory usage further than the user expects.
            logging.warning('max_memory_mb (%s MB) has no effect on the MMCORE_PLUS backend; '
                             'only buffer_mb (%s MB, circular buffer) is applied.',
                             mm_cfg.max_memory_mb, mm_cfg.buffer_mb)
    else:
        # Fast socket probe: avoids spawning a pyjavaz bridge thread (and the
        # resulting 1-second timeout + thread-exception traceback) when MM isn't up.
        _java_mm_up = False
        try:
            with socket.create_connection(("127.0.0.1", 4827), timeout=0.2):
                _java_mm_up = True
        except OSError:
            pass

        if _java_mm_up:
            try:
                from pycromanager import Core
                core = Core()
                shared_data._headless = False
                shared_data.MILcore = MIL.MicroscopeInterfaceLayer()
                shared_data.MILcore.set_core(core)
            except Exception as e:
                logging.warning(f'Java MM detected but Core() failed: {e}')
                _java_mm_up = False  # fall through to dialog

        if not _java_mm_up:
            logging.info('No Java MM server on port 4827 — opening headless dialog')
            from PyQt5.QtCore import QEventLoop
            if splash is not None:
                splash.hide()
            # Closing the dialog must end only the wait below, not the application.
            quit_on_close = app.quitOnLastWindowClosed()
            app.setQuitOnLastWindowClosed(False)
            dialogLoop = QEventLoop()
            headlessGUIv = headlessGUI(shared_data)
            headlessGUIv.closed.connect(dialogLoop.quit)
            startup_timeline.mark('backend dialog shown')
            if headlessGUIv.isVisible():
                dialogLoop.exec_()
            app.setQuitOnLastWindowClosed(quit_on_close)
            startup_timeline.mark('backend dialog closed (includes user time)')
            if splash is not None:
                splash.show_now()

            if headlessGUIv.javaRadio.isChecked() or headlessGUIv.pythonRadio.isChecked():
                from pycromanager import Core, start_headless
                logging.info('Headless PycroManager started')

                #Get those settings and use to start headless
                python_backend = headlessGUIv.backend == 'Python'
                if python_backend:  # the real size is allocated on the owner thread below
                    circular_buffer_mb = int(headlessGUIv.buffer_size_mb)
                start_error = None
                try:
                    start_headless(mm_app_path=headlessGUIv.mm_app_path, config_file=headlessGUIv.config_file, python_backend=python_backend,
                                   buffer_size_mb=(HEADLESS_PLACEHOLDER_BUFFER_MB if python_backend
                                                   else int(headlessGUIv.buffer_size_mb)),
                                   max_memory_mb=int(headlessGUIv.max_memory_mb))
                except Exception as e:
                    # Not fatal by itself; connect_headless_core() reports it if
                    # connecting to the core then fails.
                    start_error = e
                    logging.exception('Micro-Manager reported an error while starting')

                #Also store some settings in shared_data
                shared_data._headless = True
                shared_data.backend = headlessGUIv.backend
                # shared_data.core = core
                shared_data.MILcore = MIL.MicroscopeInterfaceLayer()
                shared_data.MILcore.set_core(connect_headless_core(Core, start_error))
                if headlessGUIv.backend == 'Python':
                    register_resilient_pycromanager_python_engine(shared_data)
            elif headlessGUIv.pyMMCorePlusRadio.isChecked():
                from pymmcore_plus import CMMCorePlus
                logging.info('Headless PyMMCorePlus started')

                shared_data.MILcore = MIL.MicroscopeInterfaceLayer()
                mmc = CMMCorePlus(mm_path=headlessGUIv.mm_app_path)
                mmc.loadSystemConfiguration(headlessGUIv.config_file)
                # Bind after the config load (see the CLI-override branch above).
                shared_data.MILcore.set_core(mmc)
                circular_buffer_mb = int(headlessGUIv.buffer_size_mb)  # allocated on the owner thread below
                register_resilient_mmcore_mda_engine(shared_data.MILcore.get_core(), shared_data)
                #Max memory MB is not settable in PyMMCorePlus, so we don't set it
                logging.warning('max_memory_mb (%s MB) has no effect on the MMCORE_PLUS backend; '
                                 'only buffer_mb (%s MB, circular buffer) is applied.',
                                 headlessGUIv.max_memory_mb, headlessGUIv.buffer_size_mb)
    
    # T-B3: one owner thread for the bound backend, started as soon as the
    # backend selection above has settled and before any worker exists. Every
    # branch above ends with a MILcore bound, so this is the single place that
    # needs to know. Callers that do not use the service keep talking to MIL
    # directly -- T-B1's re-entrant lock still makes that safe.
    startup_timeline.mark('backend up')
    try:
        shared_data.start_microscope_service()
    except Exception:
        logging.exception('Could not start the MicroscopeService; '
                          'falling back to direct MIL access')
    startup_timeline.mark('MicroscopeService started')
    _allocate_circular_buffer(shared_data, circular_buffer_mb)

    #Open JSON file with MM settings
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'MM_PycroManager_JSON.json')) as f:
            MM_JSON = json.load(f)
    except Exception as e:
        logging.warning(f'Try/exception occured! {e}')
        MM_JSON = None
        
        
    shared_data.mainApp = app

    def _on_startup_ready():
        if splash is not None:
            splash.done()
        logging.info('Startup timeline (from process start):\n%s',
                     startup_timeline.format_report())
        _warn_if_install_is_stale()
        if args.startup_exit:
            _write_startup_report(args)
            from PyQt5.QtCore import QTimer
            QTimer.singleShot(0, app.quit)
            return
        # Pre-warm a blank RT-analysis subprocess so its spawn + package-tree (+ diplib)
        # import is paid while the user sets up, not when the first subprocess-isolated
        # node starts (AnalysisClass.AnalysisProcess_customFunction, subprocess_pool.py).
        # Only now: during startup that child competed for the same cores (L2.2 of
        # claude_launcher_project.md).
        try:
            shared_data._rt_subprocess_pool.start()
        except Exception:
            logging.exception('Could not pre-warm the RT-analysis subprocess pool')
        # zarr off the GUI thread, before the first MDA frame needs it, and
        # napari's one-off cost of a first image layer before the first MDA.
        from glados_pycromanager.GUI.napariGlados import (
            prewarm_display_imports,
            warm_up_napari_image_layer,
        )
        prewarm_display_imports()
        if getattr(shared_data, 'napariViewer', None) is not None:
            warm_up_napari_image_layer(shared_data.napariViewer)
        _start_external_api(shared_data, args)
    call_when_startup_ready(_on_startup_ready)

    worker = Worker()
    thread = QThread()
    worker.moveToThread(thread)
    thread.started.connect(lambda: worker.runNapariPycroManagerWrap(MM_JSON, shared_data))
    if splash is not None:
        # From here on Glados' own events are queued; the splash only repaints.
        splash.pump = False
    thread.start()

    worker.finished.connect(thread.quit)
    worker.finished.connect(worker.deleteLater)
    thread.finished.connect(thread.deleteLater)

    # --- Optional auto-profile (Phase 13.1) ----------------------------------
    # When --profile-runtime SECS is set, we wait for the napari live-mode
    # handler to be initialised by the worker thread, then enable cProfile,
    # toggle live mode on for SECS seconds, dump top-25 cumulative stats to
    # docs/perf-runtime.txt, and quit. Designed for unattended profiling
    # against `--auto-demo`; not used in normal operation.
    if args.profile_runtime is not None and args.profile_runtime > 0:
        import time as _time

        from PyQt5.QtCore import QTimer  # safe: QApplication already exists

        from glados_pycromanager.observability.perf_capture import PerformanceCapture

        _profile_source = ('--auto-demo' if args.auto_demo
                           else f'--backend {args.backend} --config {args.config}')
        _capture =PerformanceCapture(get_thread_registry=lambda: dict(shared_data.perfThreadLabels))
        _state = {'started': False}
        _secs = float(args.profile_runtime)

        def _dump_profile(reason: str) -> None:
            if _state.get('dumped'):
                return
            _state['dumped'] = True
            if not _state.get('started'):
                print(f'[profile_runtime] quit before capture started (reason={reason}), nothing to dump')
                return
            report = _capture.stop()
            from pathlib import Path as _Path
            out_file = _Path(__file__).resolve().parents[2] / 'docs' / 'perf-runtime.txt'
            out_file.parent.mkdir(parents=True, exist_ok=True)
            header = (
                f"\n=== Runtime profile {_time.strftime('%Y-%m-%d %H:%M:%S')} "
                f"({report.duration_s:.2f}s sample, ended via {reason}, {_profile_source}) ===\n"
                f"napariUpdateLive calls observed: {report.frames_rendered}\n\n"
            )
            from glados_pycromanager.observability.perf_capture import format_report_text
            with out_file.open('a', encoding='utf-8') as f:
                f.write(header)
                # Per-thread CPU first: cProfile's cumulative times are not
                # trustworthy across threads (time spent on other threads gets
                # charged to whatever the profiled one had on its stack).
                f.write(format_report_text(report))
                f.write('\n')
                f.write(report.hotspots_text)
            print(f'[profile_runtime] wrote {out_file} ({report.frames_rendered} frames, {report.duration_s:.2f}s, reason={reason})')

        def _profile_stop_and_dump():
            # Best-effort: turn live mode off so the worker shuts cleanly. If
            # it's already off (crash), the setter is a no-op.
            try:
                shared_data.liveMode = False
            except Exception as exc:
                logging.warning('profile_runtime: stop liveMode failed: %r', exc)
            _dump_profile('timer')
            QTimer.singleShot(0, app.quit)

        def _profile_poll_livemode():
            """Watchdog: if live mode self-terminates (crash, MDA exhaustion),
            dump immediately and quit — we keep whatever frames we captured."""
            if _state.get('dumped'):
                return
            if not getattr(shared_data, 'liveMode', False):
                _dump_profile('liveMode-auto-stop')
                QTimer.singleShot(0, app.quit)
                return
            QTimer.singleShot(250, _profile_poll_livemode)

        def _profile_try_start():
            handler = getattr(shared_data, '_livemodeNapariHandler', None)
            milcore = getattr(shared_data, 'MILcore', None)
            viewer = getattr(shared_data, 'napariViewer', None)
            if handler is None or milcore is None or viewer is None:
                QTimer.singleShot(250, _profile_try_start)
                return
            if _state['started']:
                return
            _state['started'] = True
            _state['t_started'] = _time.time()
            _capture.start()
            print(f'[profile_runtime] handler ready; profiling live mode for up to {_secs:.1f}s')
            # Mirror the LiveModeButton click path (MMcontrols.changeLiveMode):
            # exposure must be applied to the core BEFORE liveMode flips, else
            # the demo cam races and the MDA can crash. 50 ms is a benign default.
            try:
                milcore.set_exposure(50.0)
            except Exception as exc:
                logging.warning('profile_runtime: set_exposure(50) failed: %r', exc)
            if getattr(shared_data, 'mdaMode', False):
                logging.warning('profile_runtime: mdaMode is True at start — cannot start live mode safely; aborting')
                _dump_profile('mdaMode-conflict')
                QTimer.singleShot(0, app.quit)
                return
            try:
                shared_data.liveMode = True
            except Exception as exc:
                logging.warning('profile_runtime: start liveMode failed: %r', exc)
                _dump_profile('start-failed')
                QTimer.singleShot(0, app.quit)
                return
            QTimer.singleShot(int(_secs * 1000), _profile_stop_and_dump)
            # Watchdog: dump as soon as live mode self-terminates so we don't
            # lose frames if the worker dies before the timer fires. Give the
            # worker 1500 ms to flip liveMode on first (was 500 ms — increased
            # to reduce false-positive dumps when the demo cam completes its
            # first 999-frame batch and the worker briefly has acqstate=True
            # while the next batch restarts).
            QTimer.singleShot(1500, _profile_poll_livemode)

        # 5 s grace lets the worker construct napariHandler, MILcore, the
        # napari viewer, and wire up the dock widgets — flipping liveMode
        # earlier can race the GUI setup and crash the demo cam thread.
        QTimer.singleShot(5000, _profile_try_start)
        # Final safety net: dump on app teardown, in case neither path fired.
        app.aboutToQuit.connect(lambda: _dump_profile('aboutToQuit'))
    # -------------------------------------------------------------------------

    # Terminate any parked/warm RT-analysis subprocesses before the forced exit
    # below -- they now outlive a single node's stop() call (that's the whole
    # point of the warm-restart cache in AnalysisClass.py), so without this
    # they'd otherwise be orphaned rather than dying with their daemon-process
    # parent. Non-blocking (.terminate(), no .join()) to match the no-hang
    # intent of the os._exit(0) below.
    def _terminate_rt_subprocesses():
        try:
            from glados_pycromanager.GUI.AnalysisClass import terminate_all_rt_subprocesses
            terminate_all_rt_subprocesses(shared_data)
        except Exception:
            logging.exception('Failed to terminate RT-analysis subprocesses on quit')
    app.aboutToQuit.connect(_terminate_rt_subprocesses)

    # Same reason, for scratch stores: every multiDstack zarr array and the
    # NDTiff scratch dataset live in a tempfile.TemporaryDirectory, and the
    # os._exit(0) below runs no finalizers -- so without this each session
    # leaves its stores behind in the OS temp directory (T-D7).
    def _remove_temp_stores():
        try:
            shared_data.release_all_temp_dirs()
        except Exception:
            logging.exception('Failed to remove temporary stores on quit')
    app.aboutToQuit.connect(_remove_temp_stores)

    # Same reason again, for the hardware owner thread (T-B3): it is a daemon
    # thread, so os._exit(0) would take it down mid-call. Stopping it first
    # lets an in-flight request finish and fails every queued one, rather than
    # leaving a caller blocked on a reply that can never arrive.
    def _stop_microscope_service():
        try:
            shared_data.stop_microscope_service()
        except Exception:
            logging.exception('Error stopping the MicroscopeService')

    # The external API first: in-flight requests may still be waiting on the
    # owner thread, so it must stop while that thread can still answer them.
    def _stop_external_api():
        try:
            from glados_pycromanager.api.runtime import stop_api
            stop_api(shared_data)
        except Exception:
            logging.exception('Error stopping the external API')

    app.aboutToQuit.connect(_stop_external_api)
    app.aboutToQuit.connect(_stop_microscope_service)

    # Force-exit to avoid the ~10-20 s hang + STATUS_ACCESS_VIOLATION that
    # happens when pyjavaz bridge threads or the CMMCorePlus destructor try
    # to clean up after the Qt event loop ends.  The OS reclaims all resources,
    # so skipping Python's atexit / C-extension destructors is safe here.
    app.aboutToQuit.connect(lambda: os._exit(0))

    #Run the app until closed
    app.exec_()


if __name__ == "__main__":
    main()
