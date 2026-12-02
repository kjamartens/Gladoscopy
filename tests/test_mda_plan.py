"""MDA plans with repeat loops (`Core/mda_plan.py`).

A repeat level is a counted loop that can sit anywhere in the loop order. These tests
pin the event order, the index keys the data axes are named after, the timing fields
each backend gets, and the rules for what cannot run.
"""
from __future__ import annotations

import pytest
import useq

from glados_pycromanager.Core.mda_plan import (
    MDAPlan,
    build_plan,
    is_plan,
    next_repeat_key,
    normalise_loop_order,
    normalise_repeats,
    plan_event_count,
    plan_events,
    plan_problems,
    plan_to_dict,
)


def _zt(z=3, t=4, interval=0):
    return useq.MDASequence(axis_order="zt", time_plan={"interval": interval, "loops": t},
                            z_plan={"range": z - 1, "step": 1})


def _index(event):
    return {str(getattr(k, "value", k)): v for k, v in event.index.items()}


# ------------------------------------------------------------------ no repeats


def test_no_repeats_gives_the_plain_sequence_back():
    sequence = _zt()
    assert build_plan(sequence) is sequence
    assert build_plan(sequence, None, {}) is sequence
    assert not is_plan(build_plan(sequence, ["z", "t"], {}))
    assert plan_events(sequence) is sequence
    assert plan_problems(sequence) == []
    assert plan_event_count(sequence) == 12


def test_a_loop_order_without_repeats_sets_the_axis_order():
    plain = build_plan(_zt(), ["t", "z"], None)
    assert "".join(str(a) for a in plain.axis_order).startswith("tz")
    assert plan_to_dict(plain)["repeats"] == {}


# ------------------------------------------------------------ order and count


def test_a_repeat_around_a_volume_repeats_the_whole_block():
    plan = build_plan(_zt(z=3, t=4), ["r1", "z", "t"], {"r1": 5})
    assert is_plan(plan)
    assert plan.n_events == 5 * 3 * 4
    assert plan.sizes() == {"r1": 5, "z": 3, "time": 4}
    indices = [_index(e) for e in plan.events()]
    assert indices[0] == {"z": 0, "t": 0, "r1": 0}
    assert indices[11] == {"z": 2, "t": 3, "r1": 0}
    assert indices[12] == {"z": 0, "t": 0, "r1": 1}, "the block restarts for the next pass"
    assert len({tuple(sorted(i.items())) for i in indices}) == plan.n_events


def test_nested_repeats_follow_the_loop_order():
    sequence = useq.MDASequence(
        time_plan={"interval": 0, "loops": 2}, z_plan={"range": 1, "step": 1},
        channels=["DAPI", "FITC"], stage_positions=[(0, 0), (10, 0), (20, 0)])
    order = ["r3", "c", "r2", "p", "r1", "z", "t"]
    plan = build_plan(sequence, order, {"r1": 2, "r2": 3, "r3": 2})
    assert [lvl.key for lvl in plan.levels()] == order
    assert plan.n_events == 2 * 2 * 3 * 3 * 2 * 2 * 2
    assert plan.describe().startswith("r3×2 > c×2 > r2×3 > p×3 > r1×2 > z×2 > t×2 = ")
    events = plan.events()
    # Innermost changes fastest, the outermost only once over the whole run.
    assert [_index(e)["t"] for e in events[:4]] == [0, 1, 0, 1]
    assert [_index(e)["z"] for e in events[:4]] == [0, 0, 1, 1]
    assert [_index(e)["r1"] for e in events[:8]] == [0] * 4 + [1] * 4
    half = plan.n_events // 2
    assert {_index(e)["r3"] for e in events[:half]} == {0}
    assert {_index(e)["r3"] for e in events[half:]} == {1}
    # The hardware each event asks for is the base sequence's.
    assert events[0].channel.config == "DAPI" and events[-1].channel.config == "FITC"


def test_repeats_left_out_of_the_loop_order_go_outermost():
    assert normalise_loop_order(["z", "t"], normalise_repeats({"r1": 2}), "zt") == ("r1", "z", "t")
    assert normalise_loop_order("r2 p r1 zt", normalise_repeats({"r1": 2, "r2": 2}), "tpgcz") \
        == ("r2", "p", "r1", "z", "t", "g", "c")


def test_events_useq_skips_stay_skipped():
    sequence = useq.MDASequence(
        axis_order="tcz", time_plan={"interval": 0, "loops": 4}, z_plan={"range": 2, "step": 1},
        channels=[{"config": "DAPI"}, {"config": "FITC", "acquire_every": 2, "do_stack": False}])
    base = len(list(sequence))
    plan = build_plan(sequence, ["r1", "t", "c", "z"], {"r1": 3})
    assert plan.n_events == 3 * base < 3 * 4 * 2 * 3


@pytest.mark.parametrize("repeats, order, message", [
    ({"x1": 2}, None, "not a repeat key"),
    ({"r1": 0}, None, "at least 1"),
    ({"r1": {"count": 2, "interval_s": -1}}, None, "negative"),
    ({"r1": 2}, ["r1", "r1", "t"], "twice"),
    ({"r1": 2}, ["r2", "t"], "not defined"),
    ({"r1": 2}, ["q", "t"], "unknown loop"),
])
def test_bad_definitions_raise(repeats, order, message):
    with pytest.raises(ValueError, match=message):
        build_plan(_zt(), order, repeats)


def test_next_repeat_key_takes_the_first_free_one():
    assert next_repeat_key([]) == "r1"
    assert next_repeat_key(["r1", "r3"]) == "r2"


# --------------------------------------------------------------- pycromanager


def test_pycromanager_events_lead_with_the_repeat_axes():
    plan = build_plan(_zt(z=2, t=2), ["r1", "z", "t"], {"r1": 2})
    events = plan.to_pycromanager()
    assert len(events) == 8
    assert list(events[0]["axes"]) == ["r1", "time", "z"]
    assert events[-1]["axes"] == {"r1": 1, "time": 1, "z": 1}
    assert all("min_start_time" not in e for e in events), "untimed: nothing to wait for"


def test_the_dimension_map_gains_the_repeat_axis():
    from glados_pycromanager.GUI.utils import getDimensionsFromAcqData

    plan = build_plan(_zt(z=3, t=4), ["r1", "z", "t"], {"r1": 5})
    order, counts, values = getDimensionsFromAcqData(plan.to_pycromanager())
    assert order == ["r1", "time", "z"] and counts == [5, 4, 3]
    assert list(values["r1"]) == [0, 1, 2, 3, 4]


def test_ndtiff_coordinates_carry_the_repeat_axis():
    from glados_pycromanager.GUI.napariGlados import ndtiff_coordinates

    plan = build_plan(_zt(z=2, t=2), ["r1", "z", "t"], {"r1": 2})
    assert ndtiff_coordinates(plan.events()[-1]) == {"z": 1, "time": 1, "r1": 1}


def test_shared_data_converts_a_plan_lazily(tmp_appdata):
    from glados_pycromanager.GUI.sharedFunctions import Shared_data

    shared = Shared_data()
    plan = build_plan(_zt(z=2, t=2), ["r1", "z", "t"], {"r1": 2})
    shared._mdaModeParams = plan
    assert shared._mdaModeParams[0]["axes"] == {"r1": 0, "time": 0, "z": 0}
    assert len(shared._mdaModeParams) == 8


# --------------------------------------------------------------------- timing


def test_untimed_plans_carry_no_start_times():
    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": 2})
    assert plan.timed_levels() == []
    assert all(e.min_start_time is None and not e.reset_event_timer for e in plan.events())


def test_a_timed_outermost_repeat_schedules_each_pass():
    plan = build_plan(_zt(z=2, t=3), ["r1", "z", "t"], {"r1": {"count": 3, "interval_s": 5}})
    events = plan.events()
    assert [e.min_start_time for e in events[::6]] == [0.0, 5.0, 10.0]
    assert all(e.min_start_time == 5.0 for e in events[6:12])
    assert not any(e.reset_event_timer for e in events), "outermost: one clock for the run"
    assert plan.problems() == plan.problems(pycromanager_backend=True) == []
    assert [e["min_start_time"] for e in plan.to_pycromanager()[::6]] == [0.0, 5.0, 10.0]


def test_a_timed_inner_loop_restarts_the_clock_per_pass():
    sequence = useq.MDASequence(axis_order="pt", time_plan={"interval": 2, "loops": 3},
                                stage_positions=[(0, 0), (5, 0)])
    plan = build_plan(sequence, ["r1", "p", "t"], {"r1": 2})
    events = plan.events()
    assert [e.min_start_time for e in events[:3]] == [0.0, 2.0, 4.0]
    resets = [i for i, e in enumerate(events) if e.reset_event_timer]
    assert resets == [0, 3, 6, 9], "first event of every fresh pass through the time loop"
    assert plan.problems() == []
    problems = plan.problems(pycromanager_backend=True)
    assert len(problems) == 1 and "outermost" in problems[0]


def test_only_one_loop_can_be_timed():
    plan = build_plan(_zt(interval=1), ["r1", "z", "t"], {"r1": {"count": 2, "interval_s": 5}})
    problems = plan.problems()
    assert len(problems) == 1 and "Only one loop can have an interval" in problems[0]


def test_a_single_pass_interval_is_not_a_timed_level():
    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": {"count": 1, "interval_s": 5}})
    assert plan.timed_levels() == []


def test_repeats_cannot_be_saved_in_the_flat_formats():
    plan = build_plan(_zt(), ["r1", "z", "t"], {"r1": 2})
    assert plan.problems(save_format="ndtiff") == plan.problems(save_format="none") == []
    for fmt in ("ome-zarr", "ome-tiff"):
        assert "ndtiff" in plan.problems(save_format=fmt)[0]


# ----------------------------------------------------------------------- JSON


def test_dict_round_trip():
    plan = build_plan(_zt(z=2, t=3), ["z", "r1", "t"], {"r1": {"count": 4, "interval_s": 1.5}})
    data = plan.to_dict()
    assert data["loop_order"] == ["z", "r1", "t"]
    assert data["repeats"] == {"r1": {"count": 4, "interval_s": 1.5}}
    again = MDAPlan.from_dict(data)
    assert [_index(e) for e in again.events()] == [_index(e) for e in plan.events()]
    import json
    json.dumps(data)
