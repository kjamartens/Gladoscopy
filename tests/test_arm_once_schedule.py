"""Arm-once schedules and the plans it refuses (Core/arm_once.py). Pure, no hardware."""
from __future__ import annotations

import useq

from glados_pycromanager.Core.arm_once import (
    PROBLEM_PREFIX,
    ArmOnceSchedule,
    HardwareState,
    arm_once_problems,
    changed_fields,
    frame_metadata,
    ArmOnceFrame,
    state_of,
)
from glados_pycromanager.Core.mda_plan import build_plan, plan_events


def _zt(loops=13, interval=0):
    return useq.MDASequence(z_plan={"range": 6, "step": 1},
                            time_plan={"interval": interval, "loops": loops}, axis_order="zt")


def test_r1_z_t_gives_one_block_per_z_plane_and_keeps_the_repeat_key():
    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": {"count": 5}})
    events = list(plan_events(plan))
    schedule = ArmOnceSchedule.from_events(events)
    assert schedule.n_frames == 455
    # 5 repeats x 7 z-planes, 13 frames each; a repeat boundary also moves Z (3 -> -3)
    assert len(schedule.blocks) == 35
    assert {b.n_frames for b in schedule.blocks} == {13}
    assert [b.state.z_pos for b in schedule.blocks[:8]] == [-3, -2, -1, 0, 1, 2, 3, -3]
    assert schedule.events[13].index["r1"] == 0 and schedule.events[91].index["r1"] == 1
    assert "455 frames in one camera sequence, 35 hardware block(s) of 13" in schedule.describe()


def test_t_outside_z_moves_z_every_frame():
    seq = useq.MDASequence(z_plan={"range": 2, "step": 1},
                           time_plan={"interval": 0, "loops": 4}, axis_order="tz")
    schedule = ArmOnceSchedule.from_events(list(seq))
    assert len(schedule.blocks) == 12 and {b.n_frames for b in schedule.blocks} == {1}


def test_channels_and_positions_make_blocks():
    seq = useq.MDASequence(
        channels=[{"config": "DAPI", "group": "Channel"}, {"config": "FITC", "group": "Channel"}],
        stage_positions=[(0, 0, 1), (10, 20, 1)],
        time_plan={"interval": 0, "loops": 3}, axis_order="pct")
    schedule = ArmOnceSchedule.from_events(list(seq))
    assert [(b.state.x_pos, b.state.channel[1], b.n_frames) for b in schedule.blocks] == [
        (0, "DAPI", 3), (0, "FITC", 3), (10, "DAPI", 3), (10, "FITC", 3)]
    first, second = schedule.blocks[1], schedule.blocks[2]
    assert changed_fields(first.state, second.state) == {"x_pos", "y_pos", "channel"}


def test_changed_fields_of_a_first_block_lists_what_it_sets():
    assert changed_fields(None, HardwareState(z_pos=1.0)) == {"z_pos"}
    assert changed_fields(None, HardwareState()) == set()


def test_a_plain_time_lapse_is_a_single_block():
    schedule = ArmOnceSchedule.from_events(list(useq.MDASequence(time_plan={"interval": 0, "loops": 50})))
    assert len(schedule.blocks) == 1 and schedule.blocks[0].n_frames == 50


def test_a_plan_with_no_interval_has_no_problems():
    assert arm_once_problems(_zt()) == []
    assert arm_once_problems(build_plan(_zt(), ["r1", "z", "t"], {"r1": {"count": 5}})) == []


def test_a_time_interval_is_refused():
    problems = arm_once_problems(_zt(interval=0.5))
    assert len(problems) == 1 and problems[0].startswith(PROBLEM_PREFIX)
    assert "interval" in problems[0]


def test_a_repeat_interval_is_refused():
    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": {"count": 5, "interval_s": 0.5}})
    [problem] = arm_once_problems(plan)
    assert "interval" in problem


def test_mixed_exposures_and_autofocus_are_refused():
    seq = useq.MDASequence(channels=[{"config": "DAPI", "exposure": 10},
                                     {"config": "FITC", "exposure": 20}])
    assert any("exposure" in p for p in arm_once_problems(seq))
    af = useq.MDASequence(time_plan={"interval": 0, "loops": 2},
                          autofocus_plan={"autofocus_device_name": "Z", "autofocus_motor_offset": 0,
                                          "axes": ("t",)})
    events = list(af)
    if any(getattr(e.action, "type", "acquire_image") != "acquire_image" for e in events):
        assert any("autofocus" in p for p in arm_once_problems(af))


def test_state_of_reads_the_event():
    event = useq.MDAEvent(z_pos=1.5, x_pos=2, y_pos=3,
                          channel={"config": "DAPI", "group": "Channel"},
                          properties=[("Camera", "Gain", "2")])
    state = state_of(event)
    assert state == HardwareState(1.5, 2, 3, ("Channel", "DAPI"), (("Camera", "Gain", "2"),))


def test_frame_metadata_is_pymmcore_plus_shaped():
    event = useq.MDAEvent(index={"t": 3, "z": 1}, z_pos=-2.0, exposure=5)
    frame = ArmOnceFrame(7, None, {"TimeReceivedByCore": "x", "ImageNumber": "7"}, event, 2)
    md = frame_metadata(frame, t0=0.0, pixel_size_um=0.1, now=lambda: 1.5)
    assert md["mda_event"] is event and md["hardware_triggered"] is True
    assert md["camera_metadata"]["ImageNumber"] == "7" and md["TimeReceivedByCore"] == "x"
    assert md["runner_time_ms"] == 1500.0 and md["exposure_ms"] == 5.0
    assert md["position"] == {"z": -2.0} and md["images_remaining_in_buffer"] == 2
