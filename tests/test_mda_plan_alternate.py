"""Alternating ("snake") loops in MDA plans (`Core/mda_plan.py`, `MDAPlan.alternate`).

A listed loop runs in reverse on every other pass of the loops enclosing it. Pass parity
is the linear index over *all* enclosing loops, so the direction flips on every
consecutive pass. Event indices keep the useq index of the position, so only the order
changes: the data's ``z`` axis, the frames.csv ``z`` column and ``z_pos`` still name the
physical plane, and the event count is unchanged.
"""
from __future__ import annotations

import json

import pytest
import useq

from glados_pycromanager.Core.arm_once import (
    ArmOnceSchedule,
    MILArmOnceHardware,
    arm_once_problems,
    changed_fields,
)
from glados_pycromanager.Core.mda_plan import (
    MDAPlan,
    build_plan,
    is_plan,
    normalise_alternate,
    plan_event_count,
    plan_problems,
    plan_to_dict,
)


def _zt(z=3, t=2, interval=0):
    return useq.MDASequence(z_plan={"absolute": [float(i) for i in range(z)]},
                            time_plan={"interval": interval, "loops": t}, axis_order="zt")


def _order(plan, *keys):
    return [tuple(e.index[k] for k in keys) for e in plan.events()]


# ------------------------------------------------------------------ event order


def test_r1x3_z3_t2_snakes_z_and_keeps_t_forwards():
    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": 3}, ["z"])
    assert is_plan(plan) and plan.alternate == ("z",)
    assert _order(plan, "r1", "z", "t") == [
        (0, 0, 0), (0, 0, 1), (0, 1, 0), (0, 1, 1), (0, 2, 0), (0, 2, 1),   # bottom -> top
        (1, 2, 0), (1, 2, 1), (1, 1, 0), (1, 1, 1), (1, 0, 0), (1, 0, 1),   # top -> bottom
        (2, 0, 0), (2, 0, 1), (2, 1, 0), (2, 1, 1), (2, 2, 0), (2, 2, 1),   # bottom -> top
    ]


def test_indices_name_the_position_and_the_count_is_unchanged():
    plain = build_plan(_zt(z=41, t=5), ["r1", "z", "t"], {"r1": 4})
    snake = build_plan(_zt(z=41, t=5), ["r1", "z", "t"], {"r1": 4}, ["z"])
    assert snake.n_events == plain.n_events == plan_event_count(snake) == 4 * 41 * 5
    # z_pos always matches the z index: the label is the physical plane.
    assert all(e.z_pos == float(e.index["z"]) for e in snake.events())
    reversed_pass = [e.index["z"] for e in snake.events() if e.index["r1"] == 1 and e.index["t"] == 0]
    assert reversed_pass == list(range(40, -1, -1))
    key = lambda e: tuple(sorted(e.index.items()))   # noqa: E731
    assert sorted(map(key, snake.events())) == sorted(map(key, plain.events()))
    assert snake.sizes() == plain.sizes() == {"r1": 4, "z": 41, "time": 5}


def test_parity_runs_over_all_enclosing_levels():
    """r2 > r1 (odd count) > z: the pass after (r2=0, r1=2) is (r2=1, r1=0) and must still
    flip. Parity of r1 alone would run that pass forwards twice in a row."""
    plan = build_plan(_zt(t=1), ["r2", "r1", "z", "t"], {"r1": 3, "r2": 2}, ["z"])
    passes = {}
    for e in plan.events():
        passes.setdefault((e.index["r2"], e.index["r1"]), []).append(e.index["z"])
    up, down = [0, 1, 2], [2, 1, 0]
    assert list(passes) == [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1), (1, 2)]
    assert list(passes.values()) == [up, down, up, down, up, down]
    # Every turnaround stays on the plane: no move between consecutive passes.
    zs = [e.index["z"] for e in plan.events()]
    assert all(zs[i] == zs[i + 1] for i in range(2, len(zs) - 1, 3))


def test_levels_inside_the_alternating_one_are_unaffected():
    plan = build_plan(_zt(t=3), ["r1", "z", "t"], {"r1": 2}, ["z"])
    for e_pass in (0, 1):
        for z in range(3):
            ts = [e.index["t"] for e in plan.events()
                  if e.index["r1"] == e_pass and e.index["z"] == z]
            assert ts == [0, 1, 2]


def test_alternating_a_physical_axis_inside_another_without_repeats():
    seq = useq.MDASequence(z_plan={"absolute": [0.0, 1.0, 2.0]},
                           time_plan={"interval": 0, "loops": 3}, axis_order="tz")
    plan = build_plan(seq, None, None, ["z"])
    assert is_plan(plan) and not plan.repeats
    assert _order(plan, "t", "z") == [(0, 0), (0, 1), (0, 2), (1, 2), (1, 1), (1, 0),
                                       (2, 0), (2, 1), (2, 2)]
    assert "z×3 (snake)" in plan.describe()


def test_two_alternating_levels():
    seq = useq.MDASequence(channels=["DAPI", "FITC"], z_plan={"absolute": [0.0, 1.0]},
                           axis_order="cz")
    plan = build_plan(seq, ["r1", "c", "z"], {"r1": 2}, ["c", "z"])
    # c flips per r1 pass; z flips per (r1, c) pass, i.e. on every consecutive pass.
    assert _order(plan, "r1", "c", "z") == [
        (0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0),
        (1, 1, 0), (1, 1, 1), (1, 0, 1), (1, 0, 0)]


def test_the_outermost_loop_has_nothing_to_alternate():
    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": 3}, ["r1"])
    plain = build_plan(_zt(), ["r1", "z", "t"], {"r1": 3})
    assert [e.index for e in plan.events()] == [e.index for e in plain.events()]


def test_without_alternate_nothing_changes():
    seq = _zt()
    assert build_plan(seq, ["z", "t"]) is not None and not is_plan(build_plan(seq, ["z", "t"]))
    assert not is_plan(build_plan(seq, ["z", "t"], None, []))
    assert not is_plan(build_plan(seq, ["z", "t"], None, None))
    with_r = build_plan(seq, ["r1", "z", "t"], {"r1": 2})
    assert with_r.alternate == ()
    assert [e.index for e in with_r.events()] == [
        e.index for e in build_plan(seq, ["r1", "z", "t"], {"r1": 2}, []).events()]


# -------------------------------------------------------------------- validation


@pytest.mark.parametrize("alternate, message", [
    (["q"], "not a loop of this plan"),
    (["r2"], "not a loop of this plan"),
    ([3], "list of loop names"),
    (5, "list of loop names"),
])
def test_invalid_alternate_is_a_value_error(alternate, message):
    with pytest.raises(ValueError, match=message):
        build_plan(_zt(), ["r1", "z", "t"], {"r1": 2}, alternate)


def test_normalise_alternate_accepts_a_single_token_and_keeps_loop_order():
    order = ("r1", "c", "z", "t")
    assert normalise_alternate("z", order) == ("z",)
    assert normalise_alternate(["z", "c"], order) == ("c", "z")
    assert normalise_alternate("z, c", order) == ("c", "z")
    assert normalise_alternate(None, order) == ()


def test_alternate_without_repeats_is_refused_for_flat_save_formats():
    plan = build_plan(_zt(), ["t", "z"], None, ["z"])
    [problem] = plan_problems(plan, save_format="ome-zarr")
    assert "Alternating loops" in problem
    assert plan_problems(plan, save_format="ndtiff") == []


# ------------------------------------------------------------------------ timing


def test_timed_outer_repeat_with_snaking_z():
    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": {"count": 3, "interval_s": 5}}, ["z"])
    starts = {e.index["r1"]: e.min_start_time for e in plan.events()}
    assert starts == {0: 0.0, 1: 5.0, 2: 10.0}
    assert not any(e.reset_event_timer for e in plan.events())
    assert plan_problems(plan, pycromanager_backend=True) == []


def test_a_snaking_timed_loop_still_runs_forwards_in_time():
    """Reversed indices, ascending start times, the clock reset on every fresh pass."""
    seq = useq.MDASequence(time_plan={"interval": 0.5, "loops": 3})
    plan = build_plan(seq, ["r1", "t"], {"r1": 2}, ["t"])
    got = [(e.index["r1"], e.index["t"], e.min_start_time, e.reset_event_timer)
           for e in plan.events()]
    assert got == [(0, 0, 0.0, True), (0, 1, 0.5, False), (0, 2, 1.0, False),
                   (1, 2, 0.0, True), (1, 1, 0.5, False), (1, 0, 1.0, False)]


def test_a_snaking_timed_repeat_inside_another_repeat():
    plan = build_plan(_zt(z=1, t=1), ["r2", "r1", "z", "t"],
                      {"r2": 2, "r1": {"count": 3, "interval_s": 1}}, ["r1"])
    got = [(e.index["r2"], e.index["r1"], e.min_start_time, e.reset_event_timer)
           for e in plan.events()]
    assert got == [(0, 0, 0.0, True), (0, 1, 1.0, False), (0, 2, 2.0, False),
                   (1, 2, 0.0, True), (1, 1, 1.0, False), (1, 0, 2.0, False)]


def test_to_pycromanager_axes_carry_the_position():
    plan = build_plan(_zt(t=1), ["r1", "z", "t"], {"r1": 2}, ["z"])
    axes = [d["axes"] for d in plan.to_pycromanager()]
    assert [(a["r1"], a["z"]) for a in axes] == [(0, 0), (0, 1), (0, 2), (1, 2), (1, 1), (1, 0)]
    assert [d["z"] for d in plan.to_pycromanager()][3:] == [2.0, 1.0, 0.0]


# ---------------------------------------------------------------------- persistence


def test_to_dict_round_trip():
    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": 3}, ["z"])
    data = json.loads(json.dumps(plan.to_dict()))
    assert data["alternate"] == ["z"]
    back = MDAPlan.from_dict(data)
    assert back.alternate == ("z",)
    assert [e.index for e in back.events()] == [e.index for e in plan.events()]
    assert plan_to_dict(plan)["alternate"] == ["z"]
    assert plan_to_dict(_zt())["alternate"] == []


def test_a_dict_from_before_alternate_still_loads():
    data = build_plan(_zt(), ["r1", "z", "t"], {"r1": 2}).to_dict()
    data.pop("alternate")
    back = MDAPlan.from_dict(data)
    assert back.alternate == () and back.n_events == 12


def test_the_metadata_summary_records_the_alternate_loops():
    from types import SimpleNamespace

    from glados_pycromanager.Core.acquisition_metadata import build_summary

    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": 2}, ["z"])
    sd = SimpleNamespace(MILcore=None, _mdaArmOnce=True, _mdaModeSaveLoc=None)
    summary = build_summary(sd, plan=plan)
    assert summary["plan"]["alternate"] == ["z"]
    assert summary["arm_once_blocks"] == [[i, i + 2] for i in range(0, 12, 2)]


# ------------------------------------------------------------------------- arm-once


def test_arm_once_blocks_across_a_turnaround():
    """R=3, Nz=3, F=4: blocks stay F frames each and R*Nz of them; at a turnaround two
    consecutive blocks share the plane and the transition between them changes nothing."""
    plan = build_plan(_zt(t=4), ["r1", "z", "t"], {"r1": 3}, ["z"])
    assert arm_once_problems(plan) == []
    schedule = ArmOnceSchedule.from_events(plan.events())
    assert schedule.n_frames == plan_event_count(plan) == 36
    assert len(schedule.blocks) == 9 and {b.n_frames for b in schedule.blocks} == {4}
    assert [b.state.z_pos for b in schedule.blocks] == [0, 1, 2, 2, 1, 0, 0, 1, 2]
    turnarounds = [i for i in range(1, 9)
                   if schedule.blocks[i].state == schedule.blocks[i - 1].state]
    assert turnarounds == [3, 6]
    for i in turnarounds:
        assert changed_fields(schedule.blocks[i - 1].state, schedule.blocks[i].state) == set()


def test_arm_once_turnaround_transition_issues_no_hardware_call():
    class _MIL:
        def __init__(self):
            self.calls = []

        def __getattr__(self, name):
            if name.startswith("get_"):
                return lambda *a: "Z"
            return lambda *a: self.calls.append((name,) + a)

    plan = build_plan(_zt(t=2), ["r1", "z", "t"], {"r1": 2}, ["z"])
    schedule = ArmOnceSchedule.from_events(plan.events())
    mil = _MIL()
    hw = MILArmOnceHardware(mil)
    hw.apply_transition(schedule.blocks[2], schedule.blocks[3])   # z=2 -> z=2
    assert mil.calls == []
    hw.apply_transition(schedule.blocks[3], schedule.blocks[4])   # z=2 -> z=1
    assert mil.calls == [("set_position", "Z", 1.0)]


def test_repeats_without_z_are_one_block_per_pass():
    """The block key includes the repeat index, so a repeat of a time-lapse is its own
    trigger block (with a no-op transition) rather than merging into one."""
    plan = build_plan(useq.MDASequence(time_plan={"interval": 0, "loops": 5}),
                      ["r1", "t"], {"r1": 3})
    schedule = ArmOnceSchedule.from_events(plan.events())
    assert [(b.start, b.end) for b in schedule.blocks] == [(0, 5), (5, 10), (10, 15)]
