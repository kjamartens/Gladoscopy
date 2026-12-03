"""Arm-once acquisition: one camera sequence for a whole externally triggered MDA.

Every engine Glados drives (pymmcore-plus' `MDAEngine`, pycromanager's Python engine,
AcqEngJ) runs a hardware-triggered z-stack as one sequence acquisition *per z-plane*:
stop the camera, move Z, arm the camera again. Between the last trigger of one block and
the next ``startSequenceAcquisition`` the camera is deaf; on the cryoNano rig that window
measured 60-137 ms (setup ~48 ms, plus popping the backlog under GIL contention). A
trigger generator that free-runs through that window (a DAQ waveform with a fixed gap
per z-step) loses the start of a block, and from there on every frame carries the next
block's label -- silently -- while the last burst waits for triggers that never come.

Arm-once never disarms. The camera gets **one** finite sequence of N frames (N = every
event of the plan); frame *i* belongs to event *i*; whenever the hardware state changes
between consecutive events (Z, XY, channel preset, properties) the change is applied
while the camera stays armed, as soon as the previous block's last frame has *landed* in
the circular buffer -- not when it has been popped, so pop lag does not delay a Z move.

This module is the backend-neutral part (no Qt, no napari, no hardware): the schedule,
the reasons a plan cannot run this way, and the acquisition loop, which talks to the
hardware through a small adapter (`ArmOnceHardware`). The pymmcore-plus engine
(`GUI/GUI_napari.py`) and the pycromanager path (`GUI/napariGlados.py`) each supply one.

The trigger sets all timing, so plans with an interval (Time axis or a repeat loop) are
refused, and nothing here waits for a stage to settle: the camera is already armed, so a
wait would only delay the next block's move.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator, Protocol

logger = logging.getLogger(__name__)

#: Seconds the loop sleeps when the buffer is empty and the camera still runs.
IDLE_SLEEP_S = 0.0005
#: Before the first frame, a backend may briefly report the sequence as not running yet;
#: only after this many seconds does "not running, nothing buffered" mean it stopped.
START_GRACE_S = 1.0
#: Default seconds to wait for the next trigger (MDAConfig.arm_once_trigger_timeout_s).
DEFAULT_TRIGGER_TIMEOUT_S = 60.0

#: What the panel / API show in front of every problem.
PROBLEM_PREFIX = "Arm camera once: "


@dataclass(frozen=True)
class HardwareState:
    """Everything arm-once may change between two frames of one camera sequence."""
    z_pos: float | None = None
    x_pos: float | None = None
    y_pos: float | None = None
    channel: tuple | None = None          # (group, config)
    properties: tuple = ()               # ((device, property, value), ...)


def state_of(event) -> HardwareState:
    """The `HardwareState` a `useq.MDAEvent` asks for."""
    ch = getattr(event, "channel", None)
    channel = (ch.group, ch.config) if ch is not None else None
    props = tuple(tuple(p) for p in (getattr(event, "properties", None) or ()))
    return HardwareState(event.z_pos, event.x_pos, event.y_pos, channel, props)


def changed_fields(prev: HardwareState | None, nxt: HardwareState) -> set:
    """Names of the `HardwareState` fields that differ (all set ones for a first block)."""
    names = ("z_pos", "x_pos", "y_pos", "channel", "properties")
    if prev is None:
        return {n for n in names if getattr(nxt, n) not in (None, ())}
    return {n for n in names if getattr(prev, n) != getattr(nxt, n)}


def block_key(event):
    """What starts a new block: the hardware state, plus the event's index on every loop
    except time. So a block is one trigger block (one pass of the innermost non-time
    loops) even when two consecutive ones ask for the same state -- a repeat of a plan
    without Z, or the turnaround of an alternating ("snake") Z loop, where the
    transition between them changes nothing (`changed_fields` is empty)."""
    index = getattr(event, "index", None) or {}
    loops = tuple(sorted((str(getattr(k, "value", k)), int(v)) for k, v in dict(index).items()
                         if str(getattr(k, "value", k)) != "t"))
    return state_of(event), loops


@dataclass(frozen=True)
class Block:
    """Consecutive frames ``[start, end)`` acquired in one hardware state and one
    combination of the non-time loops (`block_key`)."""
    start: int
    end: int
    state: HardwareState
    event: object            # the block's first useq.MDAEvent

    @property
    def n_frames(self) -> int:
        return self.end - self.start


@dataclass
class ArmOnceSchedule:
    """The frames of one arm-once run and the blocks they fall into."""
    events: tuple
    blocks: tuple

    @classmethod
    def from_events(cls, events) -> "ArmOnceSchedule":
        events = tuple(events)
        blocks = []
        start = 0
        for i in range(1, len(events) + 1):
            if i == len(events) or block_key(events[i]) != block_key(events[start]):
                blocks.append(Block(start, i, state_of(events[start]), events[start]))
                start = i
        return cls(events, tuple(blocks))

    @property
    def n_frames(self) -> int:
        return len(self.events)

    @property
    def exposure(self):
        """The one exposure all events ask for, or None when none sets it."""
        values = {e.exposure for e in self.events if e.exposure is not None}
        return next(iter(values)) if len(values) == 1 else None

    def describe(self) -> str:
        sizes = sorted({b.n_frames for b in self.blocks})
        size = (f"{sizes[0]}" if len(sizes) == 1 else f"{sizes[0]}-{sizes[-1]}")
        return (f"{self.n_frames} frames in one camera sequence, {len(self.blocks)} "
                f"hardware block(s) of {size} frame(s)")


# ------------------------------------------------------------- per-run settings


def requested(shared_data) -> bool:
    """Whether the MDA now starting asked for arm-once (`MDAGlados.start_mda` sets
    ``_mdaArmOnce``). Live mode's legacy 999-frame MDA runs with ``mdaMode`` off and
    never qualifies. Only a real ``True`` counts: a mocked shared_data (tests) answers
    every attribute with a truthy object."""
    return bool(shared_data is not None and getattr(shared_data, "mdaMode", False)
                and getattr(shared_data, "_mdaArmOnce", False) is True)


def trigger_timeout_s(shared_data) -> float:
    """Seconds to wait for the next trigger: the run's own value (API
    ``trigger_timeout_s``), else ``MDAConfig.arm_once_trigger_timeout_s``."""
    value = getattr(shared_data, "_mdaTriggerTimeoutS", None)
    if value is None:
        config = getattr(getattr(shared_data, "config", None), "mda_config", None)
        value = getattr(config, "arm_once_trigger_timeout_s", None)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TRIGGER_TIMEOUT_S
    return value if value > 0 else DEFAULT_TRIGGER_TIMEOUT_S


def cancel_requested(shared_data) -> Callable[[], bool]:
    """A `cancelled` callable for `run_arm_once`: `MDAGlados.cancel_mda` sets the flag."""
    return lambda: bool(getattr(shared_data, "_mdaCancelRequested", False))


# ------------------------------------------------------------------ validation


def arm_once_problems(plan) -> list:
    """Why `plan` (a `useq.MDASequence` or a `Core.mda_plan.MDAPlan`) cannot be acquired
    as one camera sequence; empty when it can."""
    from glados_pycromanager.Core.mda_plan import AXIS_TITLES, is_plan, plan_events
    out = []
    try:
        events = list(plan_events(plan))
    except Exception as exc:  # noqa: BLE001 -- a broken plan reports itself elsewhere
        return [PROBLEM_PREFIX + f"the plan cannot be expanded ({exc})."]
    if not events:
        return [PROBLEM_PREFIX + "the plan has no events."]
    timed = []
    if is_plan(plan):
        timed = [AXIS_TITLES.get(lvl.key, lvl.key) for lvl in plan.timed_levels()]
    elif any(e.min_start_time for e in events):
        timed = [AXIS_TITLES["t"]]
    for name in timed:
        out.append(PROBLEM_PREFIX + f"{name} has an interval. With an external trigger "
                   f"the trigger sets the timing; set the interval to 0.")
    exposures = {e.exposure for e in events if e.exposure is not None}
    if len(exposures) > 1:
        out.append(PROBLEM_PREFIX + "the exposure changes between frames ("
                   + ", ".join(f"{x:g}" for x in sorted(exposures))
                   + " ms); one camera sequence has one exposure.")
    if any(getattr(getattr(e, "action", None), "type", "acquire_image") != "acquire_image"
           for e in events):
        out.append(PROBLEM_PREFIX + "the plan contains hardware autofocus or another "
                   "non-imaging action.")
    if any(getattr(e, "slm_image", None) is not None for e in events):
        out.append(PROBLEM_PREFIX + "SLM images per event are not supported.")
    if any(getattr(e, "roi", None) is not None for e in events):
        out.append(PROBLEM_PREFIX + "an ROI per event is not supported.")
    return out


# -------------------------------------------------------------------- the loop


class ArmOnceHardware(Protocol):
    """What the loop needs from a backend."""

    def start(self, n_frames: int) -> None: ...
    def remaining(self) -> int: ...
    def pop(self): ...                      # -> (image, metadata) as the backend gives them
    def is_running(self) -> bool: ...
    def stop(self) -> None: ...
    def apply_transition(self, prev: Block, nxt: Block) -> None: ...


@dataclass
class ArmOnceFrame:
    index: int
    image: object
    metadata: object
    event: object
    remaining: int            # frames still waiting in the buffer after this one


@dataclass
class ArmOnceStats:
    expected: int = 0
    received: int = 0
    transitions: int = 0
    cancelled: bool = False
    timed_out: bool = False
    stopped_early: bool = False
    #: Most frames already past a block boundary when its transition went out (0 is ideal:
    #: the move was issued before the next block's first frame landed).
    max_transition_lag_frames: int = 0
    max_backlog: int = 0
    transition_errors: list = field(default_factory=list)

    def summary(self) -> str:
        how = ("cancelled" if self.cancelled else "timed out waiting for a trigger"
               if self.timed_out else "camera stopped early" if self.stopped_early else "done")
        return (f"arm-once acquisition {how}: {self.received}/{self.expected} frames, "
                f"{self.transitions} hardware transition(s), max transition lag "
                f"{self.max_transition_lag_frames} frame(s), max backlog {self.max_backlog}")


def run_arm_once(schedule: ArmOnceSchedule, hw: ArmOnceHardware, *,
                 trigger_timeout_s: float = DEFAULT_TRIGGER_TIMEOUT_S,
                 cancelled: Callable[[], bool] = lambda: False,
                 on_started: Callable[[], None] | None = None,
                 stats: ArmOnceStats | None = None,
                 idle_sleep_s: float = IDLE_SLEEP_S,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> Iterator:
    """Acquire `schedule` as one camera sequence; yields an `ArmOnceFrame` per frame.

    The caller must have applied the first block's state (and waited for it) before
    iterating. A generator so pymmcore-plus' runner can ``send("cancel")`` into it;
    `cancelled` is polled as well, which is what ends a run that waits for triggers
    that never come (no frame, so no ``send``). Frames that never arrived are yielded
    as ``None`` at the end (not after a cancel), as pymmcore-plus' engine does.
    """
    stats = stats if stats is not None else ArmOnceStats()
    n = schedule.n_frames
    stats.expected = n
    blocks = schedule.blocks
    next_block = 1
    popped = 0
    hw.start(n)
    if on_started is not None:
        try:
            on_started()
        except Exception:  # noqa: BLE001 -- a notification must not end the run
            logger.exception("arm-once: on_started callback failed")
    logger.info("arm-once: armed for %s", schedule.describe())
    started_at = clock()
    deadline = started_at + trigger_timeout_s
    try:
        while popped < n:
            if cancelled():
                stats.cancelled = True
                break
            remaining = hw.remaining()
            stats.max_backlog = max(stats.max_backlog, remaining)
            inserted = popped + remaining
            # Every block whose predecessor has fully landed gets its state now, before
            # the backlog is popped: pop lag must not delay the move.
            while next_block < len(blocks) and inserted >= blocks[next_block].start:
                prev, nxt = blocks[next_block - 1], blocks[next_block]
                stats.max_transition_lag_frames = max(
                    stats.max_transition_lag_frames, inserted - nxt.start)
                try:
                    hw.apply_transition(prev, nxt)
                except Exception as exc:  # noqa: BLE001 -- keep acquiring; report it
                    logger.exception("arm-once: transition to frame %d failed", nxt.start)
                    stats.transition_errors.append(f"frame {nxt.start}: {exc}")
                stats.transitions += 1
                next_block += 1
            if remaining:
                image, metadata = hw.pop()
                deadline = clock() + trigger_timeout_s
                signal = yield ArmOnceFrame(popped, image, metadata,
                                            schedule.events[popped], remaining - 1)
                popped += 1
                stats.received = popped
                if signal == "cancel":
                    stats.cancelled = True
                    break
                continue
            if (popped or clock() - started_at > START_GRACE_S) and not hw.is_running():
                if hw.remaining():
                    continue  # the last frames landed as the sequence ended
                stats.stopped_early = True
                break
            if clock() >= deadline:
                stats.timed_out = True
                break
            sleep(idle_sleep_s)
    finally:
        try:
            if hw.is_running():
                hw.stop()
        except Exception:  # noqa: BLE001
            logger.exception("arm-once: stopping the camera sequence failed")
    if stats.received < n and not stats.cancelled:
        logger.warning("arm-once: expected %d frames, got %d (%s)", n, stats.received,
                       "no trigger within %.1f s" % trigger_timeout_s if stats.timed_out
                       else "the camera sequence stopped")
        for _ in range(n - stats.received):
            yield None
    log = logger.warning if (stats.timed_out or stats.stopped_early
                             or stats.transition_errors) else logger.info
    log("%s", stats.summary())
    return stats


# ---------------------------------------------------------------- MIL adapter


class MILArmOnceHardware:
    """`ArmOnceHardware` over a `MicroscopeInterfaceLayer` (or its proxy).

    The pycromanager backends' path (`napariHandler._run_arm_once_mda`): their engines
    cannot keep the camera armed across a Z move, so Glados drives the camera itself.
    Z goes to the core's focus device, read once (the MDA panel set it at Acquire),
    absolutely, as the pycromanager engines move it.
    """

    def __init__(self, mil):
        self.mil = mil
        self._focus = None
        self._xy = None

    def _focus_device(self):
        if self._focus is None:
            self._focus = self.mil.get_focus_device()
        return self._focus

    def _xy_device(self):
        if self._xy is None:
            self._xy = self.mil.get_xy_stage_device()
        return self._xy

    def start(self, n_frames):
        self.mil.start_sequence_acquisition(int(n_frames), 0, True)

    def remaining(self):
        return int(self.mil.get_remaining_image_count())

    def pop(self):
        return self.mil.pop_next_image_and_metadata()

    def is_running(self):
        return bool(self.mil.is_sequence_running())

    def stop(self):
        self.mil.stop_sequence_acquisition()

    def apply_state(self, state: HardwareState, changed) -> None:
        """Set the `changed` fields of `state`; Z first (the move a z-stack waits on)."""
        if "z_pos" in changed and state.z_pos is not None:
            self.mil.set_position(self._focus_device(), float(state.z_pos))
        if changed & {"x_pos", "y_pos"} and state.x_pos is not None and state.y_pos is not None:
            self.mil.set_xy_position(self._xy_device(), float(state.x_pos), float(state.y_pos))
        if "channel" in changed and state.channel is not None:
            self.mil.set_config(*state.channel)
        if "properties" in changed:
            for device, prop, value in state.properties:
                self.mil.set_property(device, prop, value)

    def apply_transition(self, prev, nxt):
        self.apply_state(nxt.state, changed_fields(prev.state, nxt.state))

    def apply_initial_state(self, schedule: ArmOnceSchedule) -> None:
        """Exposure and the first block's state, then one wait for the hardware -- before
        arming, so it costs no trigger (a client waits for ``mda.armed``)."""
        if schedule.exposure is not None:
            self.mil.set_exposure(float(schedule.exposure))
        if schedule.blocks:
            first = schedule.blocks[0].state
            self.apply_state(first, changed_fields(None, first))
        self.mil.wait_for_system()


def frame_metadata(frame: ArmOnceFrame, *, t0: float, exposure_ms=None,
                   pixel_size_um=None, now: Callable[[], float] = time.perf_counter) -> dict:
    """A pymmcore-plus-shaped metadata dict for a frame of the MIL path.

    `grab_image_liveVis_PyMMCore`, `utils.metadata_refactor` (``mda_event`` gives the
    axes) and the "Store metadata" recorder (``camera_metadata``, ``runner_time_ms``,
    ``hardware_triggered``) then treat it exactly as a PyMMCorePlus frame.
    """
    tags = dict(frame.metadata) if isinstance(frame.metadata, dict) else {}
    event = frame.event
    md = {
        "mda_event": event,
        "camera_metadata": tags,
        "hardware_triggered": True,
        "runner_time_ms": (now() - t0) * 1000.0,
        "images_remaining_in_buffer": frame.remaining,
        "arm_once_frame": frame.index,
    }
    exposure = event.exposure if event.exposure is not None else exposure_ms
    if exposure is not None:
        md["exposure_ms"] = float(exposure)
    if pixel_size_um is not None:
        md["pixel_size_um"] = float(pixel_size_um)
    position = {k: v for k, v in (("x", event.x_pos), ("y", event.y_pos), ("z", event.z_pos))
                if v is not None}
    if position:
        md["position"] = position
    for key in ("TimeReceivedByCore", "ElapsedTime-ms", "ImageNumber", "Camera"):
        if key in tags:
            md[key] = tags[key]
    return md
