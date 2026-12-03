"""The MDA panel's loop-order table and the repeat loops it defines.

The table replaced the axis-order dropdown: one row per enabled dimension plus one per
repeat, outermost at the top. The panel turns it into `loop_order` / `repeats` (plain
JSON attributes, so state files and recipes store them) and a plan.
"""
from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("PyQt5.QtWidgets")

from glados_pycromanager.Core.mda_plan import is_plan  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtCore import QCoreApplication, Qt
    from PyQt5.QtWidgets import QApplication

    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts, True)
    return QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ the table


@pytest.fixture
def table(qapp):
    from glados_pycromanager.ui.widgets.loop_order_table import LoopOrderTable

    widget = LoopOrderTable()
    widget.set_state(["t", "z"], {})
    yield widget
    widget.deleteLater()


def test_add_repeat_goes_above_the_selected_row(table):
    fired = []
    table.changed.connect(lambda: fired.append(1))
    table.selectRow(1)
    assert table.addRepeat() == "r1"
    assert table.loop_order() == ["t", "r1", "z"]
    assert table.repeats() == {"r1": {"count": 2, "interval_s": 0.0}}
    table.clearSelection()
    assert table.addRepeat() == "r2"
    assert table.loop_order() == ["r2", "t", "r1", "z"]
    assert len(fired) == 2


def test_move_and_remove(table):
    table.set_state(["r1", "t", "z"], {"r1": {"count": 3}})
    table.selectRow(0)
    table.moveDown()
    assert table.loop_order() == ["t", "r1", "z"] and table.selectedRow() == 1
    table.moveUp()
    table.moveUp()  # already at the top
    assert table.loop_order() == ["r1", "t", "z"]
    table.selectRow(1)
    table.removeSelectedRepeat()  # a dimension row is not removable
    assert table.loop_order() == ["r1", "t", "z"]
    table.selectRow(0)
    table.removeSelectedRepeat()
    assert table.loop_order() == ["t", "z"] and table.repeats() == {}


def test_editing_count_and_interval(table):
    from glados_pycromanager.ui.widgets.loop_order_table import COLUMN_COUNT, COLUMN_INTERVAL

    table.set_state(["r1", "t"], {"r1": {"count": 2}})
    table.item(0, COLUMN_COUNT).setText("7")
    table.item(0, COLUMN_INTERVAL).setText("2,5")
    assert table.repeats() == {"r1": {"count": 7, "interval_s": 2.5}}
    table.item(0, COLUMN_COUNT).setText("nonsense")
    assert table.item(0, COLUMN_COUNT).text() == "7", "a rejected entry snaps back"
    table.item(0, COLUMN_COUNT).setText("0")
    assert table.repeats()["r1"]["count"] == 1


def test_dimension_rows_are_read_only_and_show_their_counts(table):
    from PyQt5.QtCore import Qt

    from glados_pycromanager.ui.widgets.loop_order_table import COLUMN_COUNT

    table.set_counts({"t": 13, "z": 5})
    assert table.item(0, COLUMN_COUNT).text() == "13"
    assert not table.item(0, COLUMN_COUNT).flags() & Qt.ItemIsEditable


def test_dimensions_come_and_go_without_disturbing_repeats(table):
    table.set_state(["r2", "z", "r1", "t"], {"r1": {"count": 2}, "r2": {"count": 3}})
    table.set_physical_axes(["t"])
    assert table.loop_order() == ["r2", "r1", "t"]
    table.set_physical_axes(["t", "z", "c"])
    assert table.loop_order() == ["r2", "r1", "t", "z", "c"]


# ------------------------------------------------------------------ the panel


@pytest.fixture
def make_panel(qapp, monkeypatch):
    from unittest.mock import MagicMock

    import glados_pycromanager.Core.MDAGlados as mda_mod
    from glados_pycromanager.GUI.sharedFunctions import LayoutConfig

    class _Group:
        def __init__(self, core, shared_data, index):
            self.index = index

        def isDropDown(self):
            return True

        def configGroupName(self):
            return ["Fluorophore", "Channel"][self.index]

    monkeypatch.setattr(mda_mod, "ConfigInfo", _Group)
    made = []

    def make(**kwargs):
        mil = MagicMock()
        mil.get_loaded_devices.return_value = ["XY", "Z"]
        mil.get_device_type.side_effect = lambda d: {"XY": 6, "Z": 5}[d]
        mil.get_available_config_groups.return_value = ["Fluorophore", "Channel"]
        mil.get_available_configs.side_effect = lambda g: ["488", "561"]
        mil.get_exposure.return_value = 25.0
        shared = MagicMock()
        shared.MILcore = mil
        shared.config.layout_config = LayoutConfig()
        shared.config.mda_config.mmcore_save_format = "ndtiff"
        params = dict(hasGUI=True, GUI_acquire_button=True, order="zt", GUI_show_z=True,
                      GUI_show_time=True, GUI_show_channel=False, GUI_show_xy=False,
                      num_time_points=4, z_start=0, z_end=2, z_step=1)
        params.update(kwargs)
        widget = mda_mod.MDAGlados(mil, None, None, shared, **params)
        made.append(widget)
        return widget

    yield make
    for widget in made:
        widget.deleteLater()


def test_the_panel_shows_one_row_per_enabled_dimension(make_panel):
    panel = make_panel()
    panel.get_MDA_events_from_GUI()
    assert panel.loopOrderTable.loop_order() == ["z", "t"]
    assert panel.loop_order == ["z", "t"] and panel.repeats == {}
    assert not is_plan(panel.mda_useq)
    assert panel.planSummaryLabel.text().startswith("z×3 > t×4 = 12")


def test_adding_a_repeat_makes_a_plan(make_panel):
    panel = make_panel()
    panel.loopOrderTable.selectRow(0)
    panel.loopOrderTable.addRepeat()
    panel.flushMDAEventsUpdate()
    assert panel.loop_order == ["r1", "z", "t"]
    assert panel.repeats == {"r1": {"count": 2, "interval_s": 0.0}}
    assert panel.order == "zt", "the plain axis order stays for old readers"
    assert is_plan(panel.mda_useq) and panel.mda_useq.n_events == 24
    assert panel.planSummaryLabel.text().startswith("r1×2 > z×3 > t×4 = 24")
    assert panel.mda[0]["axes"] == {"r1": 0, "time": 0, "z": 0}
    assert panel.plan_problems == [] and not panel.planProblemLabel.text()
    json.dumps({"loop_order": panel.loop_order, "repeats": panel.repeats})


def test_a_second_interval_is_reported_and_blocks_acquiring(make_panel):
    panel = make_panel(time_interval_s=1, loop_order=["r1", "z", "t"],
                       repeats={"r1": {"count": 2, "interval_s": 5}})
    panel.get_MDA_events_from_GUI()
    assert any("Only one loop" in p for p in panel.plan_problems)
    assert "Only one loop" in panel.planProblemLabel.text()
    assert panel._planProblems()


def test_saved_loop_order_and_repeats_come_back(make_panel):
    panel = make_panel(loop_order=["z", "r1", "t"], repeats={"r1": {"count": 5, "interval_s": 0}})
    assert panel.loopOrderTable.loop_order() == ["z", "r1", "t"]
    panel.get_MDA_events_from_GUI()
    assert panel.mda_useq.n_events == 3 * 5 * 4
    assert [lvl.key for lvl in panel.mda_useq.levels()] == ["z", "r1", "t"]


def test_a_state_from_before_loop_orders_still_loads(make_panel):
    panel = make_panel(order="tz")  # no loop_order, no repeats: an old glados_state.json
    panel.get_MDA_events_from_GUI()
    assert panel.loop_order == ["t", "z"] and panel.repeats == {}
    assert "".join(str(a) for a in panel.mda_useq.axis_order).startswith("tz")


def test_disabling_a_dimension_keeps_the_repeats(make_panel):
    panel = make_panel(loop_order=["r1", "z", "t"], repeats={"r1": {"count": 2}})
    panel.GUI_show_z_chkbox.setChecked(False)
    panel.flushMDAEventsUpdate()
    assert panel.loop_order == ["r1", "t"] and panel.mda_useq.n_events == 8


def test_restored_attributes_rebuild_the_plan(make_panel):
    """Recipe load sets the attributes and then calls `_buildPlanFromAttributes`; before,
    `mda_useq` stayed the plan the node was created with."""
    panel = make_panel()
    panel.get_MDA_events_from_GUI()
    panel.num_time_points = 2
    panel.loop_order = ["r1", "z", "t"]
    panel.repeats = {"r1": {"count": 4, "interval_s": 0.0}}
    panel._buildPlanFromAttributes()
    assert is_plan(panel.mda_useq) and panel.mda_useq.n_events == 4 * 3 * 2
    assert len(panel.mda) == 24


def test_the_state_file_stores_loop_order_and_repeats(make_panel):
    """`save_state_MDA` writes every JSON-encodable attribute not in `storingExceptions`."""
    panel = make_panel(loop_order=["r1", "z", "t"], repeats={"r1": {"count": 2}})
    panel.get_MDA_events_from_GUI()
    stored = {key: value for key, value in vars(panel).items()
              if key in ("loop_order", "repeats", "store_metadata", "arm_once")
              and key not in panel.storingExceptions}
    assert json.loads(json.dumps(stored)) == {
        "loop_order": ["r1", "z", "t"],
        "repeats": {"r1": {"count": 2, "interval_s": 0.0}},
        "store_metadata": True,
        "arm_once": False,
    }
    assert {"plan_problems", "loopOrderEditor"} <= set(panel.storingExceptions)
    assert not is_plan(vars(panel).get("mda_useq")) or "mda_useq" in panel.storingExceptions


# ------------------------------------------------------------------ arm-once


def test_the_arm_once_checkbox_sets_the_attribute_and_greys_out_z_settle(make_panel):
    panel = make_panel()
    assert panel.arm_once is False and panel.z_waitForSettle_checkbox.isEnabled()
    panel.armOnceCheckbox.setChecked(True)
    panel.flushMDAEventsUpdate()
    assert panel.arm_once is True
    assert not panel.z_waitForSettle_checkbox.isEnabled()
    assert panel.plan_problems == []          # interval 0: fine
    panel.armOnceCheckbox.setChecked(False)
    assert panel.z_waitForSettle_checkbox.isEnabled()


def test_arm_once_with_a_time_interval_is_reported_and_blocks_acquiring(make_panel):
    panel = make_panel(time_interval_s=1, arm_once=True)
    assert panel.armOnceCheckbox.isChecked()
    panel.get_MDA_events_from_GUI()
    assert any("Arm camera once" in p for p in panel.plan_problems)
    assert "Arm camera once" in panel.planProblemLabel.text()
    assert panel._planProblems()
    panel.armOnceCheckbox.setChecked(False)
    panel.flushMDAEventsUpdate()
    assert not any("Arm camera once" in p for p in panel.plan_problems)


def test_the_gui_acquire_passes_arm_once_to_start_mda(make_panel, monkeypatch):
    import glados_pycromanager.Core.MDAGlados as mda_mod

    calls = []
    monkeypatch.setattr(mda_mod, "start_mda", lambda *a, **k: calls.append(k))
    panel = make_panel(arm_once=True)
    monkeypatch.setattr(panel, "_applyFocusDevice", lambda: None)
    panel.MDA_acq_from_GUI()
    assert calls and calls[0]["arm_once"] is True


# ----------------------------------------------------- alternating ("snake") loops


def test_the_snake_checkbox_marks_a_loop_alternating(table):
    from PyQt5.QtCore import Qt

    from glados_pycromanager.ui.widgets.loop_order_table import COLUMN_SNAKE

    table.set_state(["r1", "z", "t"], {"r1": {"count": 3}})
    fired = []
    table.changed.connect(lambda: fired.append(1))
    assert table.alternate() == []
    assert not table.item(0, COLUMN_SNAKE).flags() & Qt.ItemIsEnabled, "outermost: nothing to alternate"
    table.item(1, COLUMN_SNAKE).setCheckState(Qt.Checked)
    assert table.alternate() == ["z"] and fired == [1]
    table.selectRow(1)
    table.moveDown()                      # the tick moves with its loop
    assert table.loop_order() == ["r1", "t", "z"] and table.alternate() == ["z"]
    assert table.item(2, COLUMN_SNAKE).checkState() == Qt.Checked
    table.item(2, COLUMN_SNAKE).setCheckState(Qt.Unchecked)
    assert table.alternate() == []


def test_removing_a_snaking_repeat_drops_it_from_alternate(table):
    table.set_state(["r2", "r1", "z"], {"r1": {"count": 2}, "r2": {"count": 2}}, ["r1", "z"])
    assert table.alternate() == ["r1", "z"]
    table.selectRow(1)
    table.removeSelectedRepeat()
    assert table.alternate() == ["z"]


def test_the_panel_builds_a_snake_plan_and_stores_alternate(make_panel):
    from PyQt5.QtCore import Qt

    from glados_pycromanager.ui.widgets.loop_order_table import COLUMN_SNAKE

    panel = make_panel(loop_order=["r1", "z", "t"], repeats={"r1": {"count": 3}})
    panel.loopOrderTable.item(1, COLUMN_SNAKE).setCheckState(Qt.Checked)
    panel.flushMDAEventsUpdate()
    assert panel.alternate == ["z"]
    assert is_plan(panel.mda_useq) and panel.mda_useq.alternate == ("z",)
    assert panel.mda_useq.n_events == 3 * 3 * 4
    assert "z×3 (snake)" in panel.planSummaryLabel.text()
    assert json.loads(json.dumps(panel.alternate)) == ["z"]
    assert "alternate" not in panel.storingExceptions


def test_saved_alternate_comes_back(make_panel):
    panel = make_panel(loop_order=["r1", "z", "t"], repeats={"r1": {"count": 2}}, alternate=["z"])
    assert panel.loopOrderTable.alternate() == ["z"]
    panel.get_MDA_events_from_GUI()
    zs = [e.index["z"] for e in panel.mda_useq.events() if e.index["t"] == 0]
    assert zs == [0, 1, 2, 2, 1, 0]


def test_a_state_without_alternate_and_without_repeats_stays_a_plain_sequence(make_panel):
    panel = make_panel(order="zt")
    panel.get_MDA_events_from_GUI()
    assert panel.alternate == [] and not is_plan(panel.mda_useq)
