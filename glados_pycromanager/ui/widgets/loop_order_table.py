"""The MDA panel's loop order: which loop is outermost, and the repeat loops.

One row per loop, outermost at the top. A row is either an acquisition dimension
(``t``, ``p``, ``c``, ``z``; its count comes from that dimension's own section and
is read-only here) or a repeat (``r1``, ``r2``, ...; count and interval are edited
here). See `Core/mda_plan.py` for what the order means.
"""
from __future__ import annotations

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import QAbstractItemView, QTableWidget, QTableWidgetItem

from glados_pycromanager.Core.mda_plan import (
    AXIS_TITLES,
    is_repeat_key,
    next_repeat_key,
)

COLUMN_LOOP, COLUMN_COUNT, COLUMN_INTERVAL = 0, 1, 2
HEADERS = ["Loop (outer to inner)", "Count", "Interval (s)"]
DEFAULT_REPEAT_COUNT = 2


class LoopOrderTable(QTableWidget):
    """Editable loop order. `changed` fires after any edit made by the user."""

    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(0, len(HEADERS), parent)
        self.setHorizontalHeaderLabels(HEADERS)
        self.verticalHeader().setVisible(False)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        # Column 0 stretches, so sideways scrolling would only ever hide the interval.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._order: list[str] = []
        self._repeats: dict[str, dict] = {}
        self._counts: dict[str, int] = {}
        self._filling = False
        self.itemChanged.connect(self._onItemChanged)

    # ------------------------------------------------------------- state

    def loop_order(self) -> list:
        return list(self._order)

    def repeats(self) -> dict:
        return {k: dict(self._repeats[k]) for k in self._order if is_repeat_key(k)}

    def set_state(self, loop_order, repeats) -> None:
        """Show `loop_order` (outermost first) with `repeats` ({key: {count, interval_s}})."""
        self._repeats = {str(k): {"count": int(v.get("count", 1)),
                                  "interval_s": float(v.get("interval_s", 0.0))}
                         for k, v in dict(repeats or {}).items()}
        self._order = [str(t) for t in loop_order
                       if not is_repeat_key(t) or t in self._repeats]
        self._rebuild()

    def set_physical_axes(self, letters) -> None:
        """Keep exactly these dimensions: the surviving rows keep their order, a newly
        enabled one goes innermost. Repeats are untouched."""
        letters = list(letters)
        order = [t for t in self._order if is_repeat_key(t) or t in letters]
        order += [letter for letter in letters if letter not in order]
        if order != self._order:
            self._order = order
            self._rebuild()

    def set_counts(self, counts) -> None:
        """The read-only counts of the dimension rows ({letter: n})."""
        counts = {str(k): int(v) for k, v in dict(counts or {}).items()}
        if counts == self._counts:
            return
        self._counts = counts
        self._filling = True
        try:
            for row, token in enumerate(self._order):
                if not is_repeat_key(token):
                    item = self.item(row, COLUMN_COUNT)
                    if item is not None:
                        item.setText(self._countText(token))
        finally:
            self._filling = False

    # ----------------------------------------------------------- actions

    def selectedRow(self) -> int:
        rows = self.selectionModel().selectedRows() if self.selectionModel() else []
        return rows[0].row() if rows else -1

    def moveSelected(self, delta: int) -> None:
        row = self.selectedRow()
        target = row + delta
        if row < 0 or not 0 <= target < len(self._order):
            return
        self._order[row], self._order[target] = self._order[target], self._order[row]
        self._rebuild(select=target)
        self.changed.emit()

    def moveUp(self) -> None:
        self.moveSelected(-1)

    def moveDown(self) -> None:
        self.moveSelected(1)

    def addRepeat(self) -> str:
        """A new repeat directly above the selected row (so it repeats that loop and
        everything inside it); outermost when nothing is selected."""
        key = next_repeat_key(self._repeats)
        self._repeats[key] = {"count": DEFAULT_REPEAT_COUNT, "interval_s": 0.0}
        row = max(self.selectedRow(), 0)
        self._order.insert(row, key)
        self._rebuild(select=row)
        self.changed.emit()
        return key

    def removeSelectedRepeat(self) -> None:
        row = self.selectedRow()
        if row < 0 or not is_repeat_key(self._order[row]):
            return
        self._repeats.pop(self._order.pop(row), None)
        self._rebuild(select=min(row, len(self._order) - 1))
        self.changed.emit()

    # ---------------------------------------------------------- internals

    def _countText(self, token) -> str:
        count = self._counts.get(token)
        return "" if count is None else str(count)

    def _rebuild(self, select: int | None = None) -> None:
        self._filling = True
        try:
            self.setRowCount(len(self._order))
            for row, token in enumerate(self._order):
                repeat = is_repeat_key(token)
                title = f"Repeat {token}" if repeat else f"{AXIS_TITLES.get(token, token)} ({token})"
                name = QTableWidgetItem(title)
                name.setData(Qt.UserRole, token)
                name.setFlags(name.flags() & ~Qt.ItemIsEditable)
                if repeat:
                    count = QTableWidgetItem(str(self._repeats[token]["count"]))
                    interval = QTableWidgetItem(f"{self._repeats[token]['interval_s']:g}")
                else:
                    count = QTableWidgetItem(self._countText(token))
                    interval = QTableWidgetItem("")
                    for item in (count, interval):
                        item.setFlags(item.flags() & ~(Qt.ItemIsEditable | Qt.ItemIsEnabled))
                    interval.setToolTip("Set in this dimension's own section.")
                self.setItem(row, COLUMN_LOOP, name)
                self.setItem(row, COLUMN_COUNT, count)
                self.setItem(row, COLUMN_INTERVAL, interval)
            if select is not None and 0 <= select < len(self._order):
                self.selectRow(select)
        finally:
            self._filling = False

    def _onItemChanged(self, item) -> None:
        if self._filling:
            return
        row = item.row()
        if not 0 <= row < len(self._order):
            return
        token = self._order[row]
        if not is_repeat_key(token):
            return
        level = self._repeats[token]
        text = item.text().strip().replace(",", ".")
        try:
            if item.column() == COLUMN_COUNT:
                level["count"] = max(1, int(float(text)))
            elif item.column() == COLUMN_INTERVAL:
                level["interval_s"] = max(0.0, float(text or 0))
        except ValueError:
            pass
        # Show what was understood (a rejected entry snaps back to the stored value).
        self._filling = True
        try:
            if item.column() == COLUMN_COUNT:
                item.setText(str(level["count"]))
            elif item.column() == COLUMN_INTERVAL:
                item.setText(f"{level['interval_s']:g}")
        finally:
            self._filling = False
        self.changed.emit()
