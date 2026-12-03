"""The arm-once acquisition loop (`Core.arm_once.run_arm_once`) against a scripted camera.

The fake camera inserts frames into its "circular buffer" at scripted times on a fake
clock; the loop's idle sleep advances that clock. That makes the property the loop
exists for testable: a block's hardware transition goes out as soon as the block's last
frame has *landed*, before the backlog is popped.
"""
from __future__ import annotations

import useq

from glados_pycromanager.Core.arm_once import (
    ArmOnceSchedule,
    ArmOnceStats,
    MILArmOnceHardware,
    run_arm_once,
)


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += max(dt, 1e-4)


class _Camera:
    """`ArmOnceHardware` whose frames land at `arrivals[i]` (seconds on `clock`)."""

    def __init__(self, clock, arrivals, *, stops_after=None, failing_transition=None):
        self.clock = clock
        self.arrivals = list(arrivals)
        self.stops_after = stops_after
        self.failing_transition = failing_transition
        self.starts = []
        self.stops = 0
        self.popped = 0
        self.transitions = []          # (next block start, frames popped, frames inserted)
        self.running = False

    def _inserted(self):
        n = sum(1 for a in self.arrivals if a <= self.clock.t)
        return n if self.stops_after is None else min(n, self.stops_after)

    def start(self, n):
        self.starts.append(n)
        self.running = True

    def remaining(self):
        return self._inserted() - self.popped

    def pop(self):
        i = self.popped
        self.popped += 1
        return f"img{i}", {"ImageNumber": str(i)}

    def is_running(self):
        if not self.running:
            return False
        limit = len(self.arrivals) if self.stops_after is None else self.stops_after
        return self._inserted() < limit

    def stop(self):
        self.stops += 1
        self.running = False

    def apply_transition(self, prev, nxt):
        if nxt.start == self.failing_transition:
            raise RuntimeError("stage error")
        self.transitions.append((nxt.start, self.popped, self._inserted()))


def _schedule(z=3, t=3):
    seq = useq.MDASequence(z_plan={"range": z - 1, "step": 1},
                           time_plan={"interval": 0, "loops": t}, axis_order="zt")
    return ArmOnceSchedule.from_events(list(seq))


def _run(schedule, camera, clock, **kw):
    stats = ArmOnceStats()
    out = list(run_arm_once(schedule, camera, clock=clock, sleep=clock.sleep, stats=stats,
                            idle_sleep_s=0.001, **kw))
    return out, stats


def test_one_sequence_for_all_frames_and_frame_i_is_event_i():
    clock = _Clock()
    schedule = _schedule()
    camera = _Camera(clock, [0.01 * i for i in range(9)])
    frames, stats = _run(schedule, camera, clock)
    assert camera.starts == [9]
    assert [f.index for f in frames] == list(range(9))
    assert [f.image for f in frames] == [f"img{i}" for i in range(9)]
    assert all(f.event is schedule.events[f.index] for f in frames)
    assert stats.received == 9 and stats.transitions == 2 and not stats.timed_out


def test_the_transition_goes_out_before_the_backlog_is_popped():
    """Block 0's three frames land at once: the Z move must not wait for the pops."""
    clock = _Clock()
    camera = _Camera(clock, [0.0, 0.0, 0.0, 0.1, 0.1, 0.1, 0.2, 0.2, 0.2])
    _frames, stats = _run(_schedule(), camera, clock)
    assert camera.transitions == [(3, 0, 3), (6, 3, 6)]
    assert stats.max_transition_lag_frames == 0
    assert stats.max_backlog == 3


def test_a_late_look_reports_the_transition_lag():
    clock = _Clock()
    # Everything has landed by the first look: the next blocks' moves are late.
    camera = _Camera(clock, [0.0] * 9)
    _frames, stats = _run(_schedule(), camera, clock)
    assert camera.transitions[0] == (3, 0, 9)
    assert stats.max_transition_lag_frames == 6


def test_cancel_flag_stops_the_camera_and_yields_no_placeholders():
    clock = _Clock()
    camera = _Camera(clock, [0.01 * i for i in range(9)])
    seen = []
    frames, stats = [], ArmOnceStats()
    gen = run_arm_once(_schedule(), camera, clock=clock, sleep=clock.sleep, stats=stats,
                       idle_sleep_s=0.001, cancelled=lambda: len(seen) >= 4)
    for f in gen:
        seen.append(f)
    assert len(seen) == 4 and None not in seen
    assert stats.cancelled and camera.stops == 1


def test_runner_cancel_signal_ends_the_run():
    clock = _Clock()
    camera = _Camera(clock, [0.01 * i for i in range(9)])
    gen = run_arm_once(_schedule(), camera, clock=clock, sleep=clock.sleep, idle_sleep_s=0.001)
    next(gen)
    next(gen)
    try:
        gen.send("cancel")
    except StopIteration as stop:
        stats = stop.value
    assert stats.cancelled and stats.received == 2 and camera.stops == 1


def test_missing_triggers_time_out_and_yield_none_for_the_rest():
    clock = _Clock()
    camera = _Camera(clock, [0.01 * i for i in range(5)] + [1e9] * 4)
    frames, stats = _run(_schedule(), camera, clock, trigger_timeout_s=2.0)
    assert [f.index for f in frames if f is not None] == [0, 1, 2, 3, 4]
    assert frames[5:] == [None] * 4
    assert stats.timed_out and camera.stops == 1
    assert clock.t >= 2.0


def test_a_camera_that_stops_early_ends_the_run_without_waiting_for_the_timeout():
    clock = _Clock()
    camera = _Camera(clock, [0.01 * i for i in range(9)], stops_after=5)
    frames, stats = _run(_schedule(), camera, clock, trigger_timeout_s=60.0)
    assert stats.stopped_early and stats.received == 5 and frames.count(None) == 4
    assert clock.t < 5.0


def test_a_failed_transition_is_reported_and_acquisition_continues():
    clock = _Clock()
    camera = _Camera(clock, [0.01 * i for i in range(9)], failing_transition=3)
    frames, stats = _run(_schedule(), camera, clock)
    assert stats.received == 9 and len(stats.transition_errors) == 1
    assert "frame 3" in stats.transition_errors[0]


def test_on_started_runs_after_the_start():
    clock = _Clock()
    camera = _Camera(clock, [0.0] * 9)
    order = []
    real_start = camera.start
    camera.start = lambda n: (order.append("start"), real_start(n))
    list(run_arm_once(_schedule(), camera, clock=clock, sleep=clock.sleep,
                      on_started=lambda: order.append("armed")))
    assert order == ["start", "armed"]


class _MIL:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("get_"):
            return lambda *a: {"get_focus_device": "Z", "get_xy_stage_device": "XY"}.get(name, 0)
        return lambda *a: self.calls.append((name,) + a)


def test_mil_adapter_applies_only_what_changes_z_first():
    seq = useq.MDASequence(
        channels=[{"config": "DAPI", "group": "Channel", "exposure": 5}],
        stage_positions=[(0, 0, 1), (10, 20, 1)], z_plan={"range": 1, "step": 1},
        axis_order="pcz")
    schedule = ArmOnceSchedule.from_events(list(seq))
    mil = _MIL()
    hw = MILArmOnceHardware(mil)
    hw.apply_initial_state(schedule)
    assert mil.calls[0] == ("set_exposure", 5.0)
    assert ("set_position", "Z", schedule.blocks[0].state.z_pos) in mil.calls
    assert ("set_config", "Channel", "DAPI") in mil.calls and mil.calls[-1] == ("wait_for_system",)
    mil.calls.clear()
    hw.apply_transition(schedule.blocks[1], schedule.blocks[2])   # next position
    assert [c[0] for c in mil.calls] == ["set_position", "set_xy_position"]
    mil.calls.clear()
    hw.apply_transition(schedule.blocks[0], schedule.blocks[1])   # next z only
    assert [c[0] for c in mil.calls] == ["set_position"]
    hw.start(4)
    assert ("start_sequence_acquisition", 4, 0, True) in mil.calls
