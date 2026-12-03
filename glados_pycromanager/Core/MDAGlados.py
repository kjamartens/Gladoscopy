"""
Main function of the multi-dimensional acquisitions in glados-pycromanager.

Handles the GUI as well as the logic of the multi-dimensional acquisitions.
Includes classes for Interactive Lists such as the Channels, XY positions.
"""
import itertools
import logging
import math
import copy
import os
import sys
import time
from collections.abc import Iterable

import appdirs
from PyQt5.QtCore import (
    QTimer,
    pyqtSignal,
)
from PyQt5.QtGui import (
    QDoubleValidator,
    QIntValidator,
)
from PyQt5.QtWidgets import (
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

#Sys insert to allow for proper importing from module via debug
if 'glados_pycromanager' not in sys.modules and 'site-packages' not in __file__:
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

import glados_pycromanager.Core.microscopeInterfaceLayer as MIL
import glados_pycromanager.GUI.utils as utils
from glados_pycromanager.GUI.MMcontrols import ConfigInfo
from glados_pycromanager.GUI.utils import CustomMainWindow
from glados_pycromanager.Core.mda_plan import (
    build_plan,
    is_plan,
    is_repeat_key,
    plan_event_count,
    plan_problems,
)
from glados_pycromanager.ui.widgets.loop_order_table import LoopOrderTable
from glados_pycromanager.ui.layout import (
    LANDSCAPE,
    PORTRAIT,
    ROLE_PRIMARY,
    ROLE_WARNING,
    TALL,
    WIDE,
    FlowRow,
    ListEditor,
    Placement,
    ResponsiveGrid,
    Section,
    classify_shape,
    set_role,
)


#region Section arrangement
#: Rows the XY and channel tables always show. Fewer than the theme's default, so
#: the MDA tab fits in the height the Controls tab is sized to at startup.
MDA_LIST_MIN_ROWS = 3

#: Where each MDA section goes per dock shape (`ui.layout.classify_shape`).
#: "mda.storagebar" is Storage + Acquire; "mda.setup" stacks Dimensions (with
#: the order), Exposure and Time. Stretch is per section: spare width goes to the tables.
_SQUARISH = [
    Placement("mda.storagebar", 0, 0, 1, 2),
    Placement("mda.setup", 1, 0),
    Placement("mda.z", 1, 1),
    Placement("mda.xy", 2, 0),
    Placement("mda.channel", 2, 1),
]
MDA_SECTION_PLACEMENTS = {
    WIDE: [
        Placement("mda.storagebar", 0, 0, 1, 4),
        Placement("mda.setup", 1, 0),
        Placement("mda.xy", 1, 1),
        Placement("mda.z", 1, 2),
        Placement("mda.channel", 1, 3),
    ],
    LANDSCAPE: _SQUARISH,
    PORTRAIT: _SQUARISH,
    TALL: [
        Placement("mda.storagebar", 0, 0),
        Placement("mda.setup", 1, 0),
        Placement("mda.z", 2, 0),
        Placement("mda.xy", 3, 0),
        Placement("mda.channel", 4, 0),
    ],
}
MDA_COLUMN_STRETCH = {
    WIDE: {"mda.xy": 2, "mda.z": 1, "mda.channel": 2},
    LANDSCAPE: {"mda.xy": 1, "mda.channel": 1},
    PORTRAIT: {"mda.xy": 1, "mda.channel": 1},
    TALL: {"mda.setup": 1},
}


def _bucketFromGridWidth(value):
    """A layout bucket from a bucket, a stored list (JSON), or a legacy column count (10 / 2 / 1)."""
    if isinstance(value, list):
        return tuple(value)
    if isinstance(value, bool) or not isinstance(value, int):
        return value
    if value == 1:
        return TALL
    return WIDE if value > 2 else LANDSCAPE
#endregion

#region List Widgets
#: `shared_data` predating per-acquisition dataset tracking (T-D8): fall back to mdaDatasets[-1].
_DATASET_NOT_TRACKED = object()


class InteractiveListWidget(QTableWidget):
    """
    Creation of an interactive list widget, initially created for a nice XY list (similar to POS list in micromanager)
    """
    def __init__(self,fontsize=None,columnCount=2,parent=None):
        """
        Initializes an InteractiveListWidget.

        Sizing (column widths, minimum height) is done by the `ui.layout.ListEditor`
        that hosts it, and fonts by the theme.

        Args:
            fontsize: Ignored; kept for callers passing it.
            columnCount (int): The number of columns to be displayed in the widget. Default is 2.

        Returns:
            None
        """
        
        logging.debug('init InteractiveListWidget')
        self.parent = parent #type: ignore
        super().__init__(rowCount=0, columnCount=columnCount) #type: ignore
        self.parentWidget=None #type:ignore
            
    def setColumNames(self, names):
        """
        Set column names for the interactive list table.
        
        Args:
            names (list): A list of column names to be set.
        
        Returns:
            None
        """
        
        self.setColumnCount(len(names))
        self.setHorizontalHeaderLabels(names)
        
    def deleteSelected(self):
        """
        Deletes selected rows from the table.
        
        Args:
            None
        
        Returns:
            None
        """
        
        selectedRows = sorted(set(index.row() for index in self.selectedIndexes()), reverse=True)
        for row in selectedRows:
            self.removeRow(row)

    def deleteAll(self):
        """
        Deletes all rows in the table.
        
        Args:
            None
        
        Returns:
            None
        """
        for row in range(self.rowCount() - 1, -1, -1):
            self.removeRow(row)

    def moveUp(self):
        """
        Moves the current row up by swapping it with the row above.
        
            Args:
                None
        
            Returns:
                None
        """
        row = self.currentRow()
        if row > 0:
            self.swapRows(row, row - 1)
            
    def moveDown(self):
        """
        Moves the current row down by swapping it with the row below.
        
        Args:
            None
        
        Returns:
            None
        """
        row = self.currentRow()
        if row < self.rowCount() - 1 and row != -1:
            self.swapRows(row, row + 1)

    def moveToPos(self):
        """ 
        Move to the position specified by the current selected entry gridA
        """
        currRow = self.currentRow()
        #get the info of the curRow:
        xpos_goto = float(self.item(currRow,2).text())
        ypos_goto = float(self.item(currRow,3).text())
        #Move the stage to this position
        logging.debug(f"Moving stage {self.XYstageName()} to pos {xpos_goto},{ypos_goto}")
        self.parent.core.set_xy_position(self.XYstageName(),xpos_goto,ypos_goto)

    def disconnectFunGUIConnection(self):
        self.itemChanged.disconnect()
    
    def reconnectFunGUIConnection(self,runOnce=True):
        self.itemChanged.connect(lambda: self.parent.scheduleMDAEventsUpdate())
        if runOnce:
            self.parent.get_MDA_events_from_GUI()

class ChannelList(InteractiveListWidget):
    """
    Creation of an interactive list widget, initially created for a nice channel list
    Extends InteractiveListWidget
    """
    def __init__(self,parent=None):
        """
        Initializes the channellist class within the given parent widget.
        
        Args:
            parent: The parent widget to set for the current instance.
        
        Returns:
            None
        """
        super().__init__(parent=parent,columnCount=2)
        self.channelName = ''
        self.parentWidget=parent #type:ignore
        
    def setChannelName(self, channelName):
        """
        Set the name of the channel.
        
        Args:
            channelName: A string representing the name of the channel.
        
        Returns:
            None
        """
        self.channelName = channelName
        
    def swapRows(self, row1, row2):
        """
        Swap rows in the table.
        
        Args:
            row1 (int): The index of the first row to swap.
            row2 (int): The index of the second row to swap.
        
        Returns:
            None
        """
        for col in range(self.columnCount()):
            if col == 0:
                combobox1 = self.cellWidget(row1, col)
                combobox2 = self.cellWidget(row2, col)
                
                chosenEntry1 = combobox1.currentText()
                chosenEntry2 = combobox2.currentText()
                
                combobox1.setCurrentText(chosenEntry2)
                combobox2.setCurrentText(chosenEntry1)
            else:
                item1 = self.takeItem(row1, col)
                item2 = self.takeItem(row2, col)
                self.setItem(row1, col, item2)
                self.setItem(row2, col, item1)
        self.setCurrentCell(row2, 1)
        
    def addNewEntry(self,channelEntry=None,exposureEntry=None):
        """
        Add a new entry to the table.
        
        Args:
            channelEntry (str): The channel entry to be added to the table.
            exposureEntry (str): The exposure entry to be added to the table.
        
        Returns:
            None
        """
        #Add the current exposure time as text as textentry:
        if 'channelDropdown' in dir(self.parentWidget):
            rowPosition = self.rowCount()
            self.insertRow(rowPosition)
            #Create a dropbox with two options:
            newdropbox = QComboBox()
            #Currently selected channel: self.parentWidget.channelDropdown.currentText()
            #Find the corresponding options:
            currentChannel = self.parentWidget.channelDropdown.currentText()
            nrConfigs = len(self.parentWidget.shared_data.MILcore.get_available_configs(currentChannel))
            for i in range(nrConfigs):
                newdropbox.addItem(self.parentWidget.shared_data.MILcore.get_available_configs(currentChannel)[i])
            if channelEntry is not None:
                try:
                    newdropbox.setCurrentText(channelEntry)
                except (AttributeError, RuntimeError) as exc:
                    logging.warning('Wrong mix of channel and entries: %s', exc)
            self.setCellWidget(rowPosition, 0, newdropbox)
            # self.setItem(rowPosition, 1, QTableWidgetItem(textEntry))
            if exposureEntry == None:
                currentexposure = self.parentWidget.shared_data.MILcore.get_exposure()
                self.setItem(rowPosition, 1, QTableWidgetItem(str(currentexposure)))
            else:
                self.setItem(rowPosition, 1, QTableWidgetItem(exposureEntry))

class XYStageList(InteractiveListWidget):
    """
    Creation of an interactive list widget, initially created for a nice XY list (similar to POS list in micromanager)
    Extends InteractiveListWidget
    """
    def __init__(self,parent=None):
        """
        Initializes the XY stage, only setting the name to empty
        
        Args:
            None
        
        Returns:
            None
        """
        super().__init__(parent=parent,columnCount=4)
        self.XYstageName = ''
        
    def setXYStageName(self, XYstageName):
        """
        Set the name of the XY stage.
        
        Args:
            XYstageName (str): The name of the XY stage to be set.
        
        Returns:
            None
        """
        self.XYstageName = XYstageName
    
    def getPositionsArray(self):
        """
        Return an array of the positions for pycromanager to work with
        """
        if self.rowCount() == 0:
            return None
        elif self.rowCount() > 0:
            posArray = []
            for row in range(self.rowCount()):
                posArray.append([float(self.item(row, 2).text()),float(self.item(row, 3).text())])
            return posArray
    
    def getSaveInfoPositionsArray(self):
        """
        Return an array of the positions for pycromanager to work with, with all info (i.e. name, id)
        """
        if self.rowCount() == 0:
            return None
        elif self.rowCount() > 0:
            infoArray = []
            for row in range(self.rowCount()):
                infoArray.append([self.item(row, 0).text(),self.item(row, 1).text(),self.item(row, 2).text(),self.item(row, 3).text()])
            return infoArray
    
    def swapRows(self, row1, row2):
        """
        Swap rows in the table widget.
        
        Args:
            row1 (int): The index of the first row to swap.
            row2 (int): The index of the second row to swap.
        
        Returns:
            None
        """
        for col in range(self.columnCount()):
            item1 = self.takeItem(row1, col)
            item2 = self.takeItem(row2, col)
            self.setItem(row1, col, item2)
            self.setItem(row2, col, item1)
        self.setCurrentCell(row2, 0)
        
    def addNewEntry(self,textEntry="New Entry",id=None,setxy:str|Iterable="Pos"):
        """
        Add a new entry to the table.
        
        Args:
            textEntry (str): The text entry to be added. Default is "New Entry".
            id (int): The ID of the new entry. If not provided, it will be automatically generated based on existing IDs.
        
        Returns:
            None
        """
        if id is None:
            if self.rowCount() == 0:
                id = 1
            else:
                try:
                    #add the new ID to be the max existing ID + 1
                    existing_ids = [int(self.item(row, 1).text()) for row in range(self.rowCount())]
                    id = max(existing_ids) + 1
                except (ValueError, TypeError, AttributeError):
                    id = self.rowCount() + 1
        rowPosition = self.rowCount()
        self.insertRow(rowPosition)
        self.setItem(rowPosition, 0, QTableWidgetItem(textEntry))
        self.setItem(rowPosition, 1, QTableWidgetItem(str(id)))
        if setxy == "Pos":
            self.setItem(rowPosition, 2, QTableWidgetItem(str(self.parent.core.get_xy_stage_position().x)))
            self.setItem(rowPosition, 3, QTableWidgetItem(str(self.parent.core.get_xy_stage_position().y)))
        elif len(setxy) == 2: #type:ignore
            self.setItem(rowPosition, 2, QTableWidgetItem(str(setxy[0]))) #type:ignore
            self.setItem(rowPosition, 3, QTableWidgetItem(str(setxy[1]))) #type:ignore
#endregion

def build_absolute_z_plan(z_start, z_end, z_step):
    """Build a useq "top"/"bottom" (absolute range) z_plan dict.

    `z_start`/`z_end` are absolute positions of the selected z-stage --
    `MDAGlados.setZStart()`/`setZEnd()` capture the stage's current absolute
    position, and a typed-in value is meant the same way. useq's "relative"
    z_plan key instead treats a value list as literal offsets from wherever the
    stage happens to be when the MDA actually starts, which silently turned a
    z-stack set up around an absolute position (e.g. 53-55) into a request to
    jump ~53 and ~55 units *away* from the stage's position at acquisition
    start -- the likely cause of z-stage moves timing out / behaving
    unexpectedly during MDA.

    useq's ZTopBottom requires top >= bottom and a positive step, so those are
    derived from min/max/abs of the panel values; `go_up` carries the
    direction the panel's start->end order implied.
    """
    z_bottom = min(z_start, z_end)
    z_top = max(z_start, z_end)
    z_step_magnitude = abs(z_step) if z_step else 1
    go_up = z_step is None or z_step >= 0
    return {"top": z_top, "bottom": z_bottom, "step": z_step_magnitude, "go_up": go_up}

def claim_mda_done_signal(shared_data, slot):
    """Make ``slot`` the *only* listener of ``shared_data.mda_acq_done_signal``.

    Every acquisition node owns its own MDAGlados, and each connected its
    ``MDA_acq_finished`` per acquisition, relying on that slot to disconnect
    itself. A connection left behind by an acquisition that never reported
    then also fired on the *next* acquisition, finishing the stale node with
    the new node's data and re-running its downstream graph. The previous
    listener - whichever instance it belongs to - is dropped here instead.
    """
    signal = shared_data.mda_acq_done_signal
    previous = getattr(shared_data, '_mdaDoneSlot', None)
    if previous is not None:
        try:
            signal.disconnect(previous)
        except TypeError:
            pass #It had already disconnected itself
    signal.connect(slot)
    shared_data._mdaDoneSlot = slot


def start_mda(shared_data, events, useq_sequence, save_loc, layer_name=None, *,
              done_slot=None, active_object=None, acquisition_id=None,
              store_metadata=True, arm_once=False, trigger_timeout_s=None):
    """Hand an MDA plan to the acquisition machinery and start it. GUI thread.

    The part of starting an MDA that does not depend on the MDA panel: where to
    save, the event list (pycromanager dicts, or a `useq.MDASequence` that
    `_mdaModeParams` converts lazily), the done listener, the `mdaMode` flip and
    the multiDstack visualisation. Exposure and focus device are the caller's
    job, *before* this, on the hardware owner thread.

    Args:
        save_loc: ``[folder, name]``; ``['', '']`` acquires without saving.
        layer_name: napari layer to visualise into; None for no visualisation.
        done_slot: becomes the sole `mda_acq_done_signal` listener
            (`claim_mda_done_signal`). Other code may still connect directly.
        active_object: recorded as `shared_data.activeMDAobject`.
        acquisition_id: the id the ``mda.started`` / ``mda.armed`` events carry;
            a fresh one when None (`api.mda_armed.begin_mda_run`).
        store_metadata: record per-frame metadata and write the side-car files
            (`Core/acquisition_metadata.py`).
        arm_once: acquire the whole plan as one camera sequence, for an
            externally triggered camera (`Core/arm_once.py`). The caller refuses
            plans `arm_once_problems` objects to.
        trigger_timeout_s: arm-once only; seconds to wait for the next trigger
            (None: `MDAConfig.arm_once_trigger_timeout_s`).

    `useq_sequence` (and `events`) may be an `MDAPlan` (repeat loops) instead of a
    `useq.MDASequence`.
    """
    _reset_mda_cancel_state(shared_data)
    shared_data._mdaStoreMetadata = bool(store_metadata)
    shared_data._mdaArmOnce = bool(arm_once)
    shared_data._mdaTriggerTimeoutS = trigger_timeout_s
    shared_data._mdaModeSaveLoc = list(save_loc)
    shared_data._mdaModeParams = events
    shared_data._mdaModeParams_useq = useq_sequence
    shared_data.activeMDAobject = active_object
    if done_slot is not None:
        claim_mda_done_signal(shared_data, done_slot)
    try:
        from glados_pycromanager.api.events import publish
        from glados_pycromanager.api.mda_armed import begin_mda_run
        run_id = begin_mda_run(shared_data, acquisition_id)
        shared_data._mdaLayerName = layer_name
        from glados_pycromanager.Core.mda_plan import plan_to_dict
        publish(shared_data, 'mda', 'started', id=run_id, layer_name=layer_name,
                save_folder=save_loc[0], save_name=save_loc[1],
                loop_order=plan_to_dict(useq_sequence)['loop_order'],
                alternate=plan_to_dict(useq_sequence).get('alternate', []),
                store_metadata=bool(store_metadata), arm_once=bool(arm_once))
    except ImportError:
        pass
    shared_data.mdaMode = True
    if layer_name is not None:
        #Import here to prevent circular import
        from glados_pycromanager.GUI.napariGlados import startMDAVisualisation
        startMDAVisualisation(shared_data, layerName=layer_name)


def _reset_mda_cancel_state(shared_data) -> None:
    """Forget the previous MDA's cancel request and pycromanager Acquisition.

    Called by every MDA start site before `mdaMode` goes True. A stale
    `_mdaCancelRequested` would make the acquisition worker skip the new run
    (`napariHandler._run_pycromanager_mda`), and a stale `_mdaModeAcqData` would
    point an early Stop at the previous, finished Acquisition.
    """
    shared_data._mdaCancelRequested = False
    shared_data._mdaModeAcqData = None
    shared_data.mdaMetadataPaths = None
    shared_data.mdaFijiHyperstack = None
    # Per-run options: each start site sets the ones it uses after this.
    shared_data._mdaArmOnce = False
    shared_data._mdaTriggerTimeoutS = None
    shared_data._mdaArmOnceStats = None


def cancel_mda(shared_data) -> bool:
    """Cancel the MDA in flight, on whichever backend runs it. Any thread.

    Its worker still reports done -- with success=True, which is why the request
    is also recorded in `shared_data._mdaCancelRequested` for listeners that need
    to tell a cancel from a completed run. Returns False when no MDA runs.

    A pycromanager Acquisition is aborted *and* marked finished: `abort()`
    clears the Acquisition's event queue, and when that happens before its
    event thread has taken the end-of-events sentinel (`None`, put by the
    context manager's exit), the sentinel is lost and the worker waits in
    `await_completion()` forever. A second sentinel is harmless.
    """
    if not getattr(shared_data, 'mdaMode', False):
        return False
    shared_data._mdaCancelRequested = True
    try:
        if shared_data.MILcore.MI() == MIL.MicroscopeInstance.MMCORE_PLUS:
            shared_data.MILcore.core.mda.cancel()
        else:
            acq = getattr(shared_data, '_mdaModeAcqData', None)
            if acq is not None:
                acq.abort()
                acq.mark_finished()
            else:
                # Not started yet: the worker sees _mdaCancelRequested and skips it
                shared_data.MILcore.stop_sequence_acquisition()
    except Exception:
        logging.exception('Cancelling the running acquisition failed')
    return True


class MDAGlados(CustomMainWindow):
    """
    Class that handles the multi-Dimensional acquisition of Pycromanager
    """
    #Pysignal should be outside the functions for proper init
    MDA_completed = pyqtSignal(bool)
    # T-H1: every GUI-edit signal restarts this single-shot timer, so typing
    # "100000" into a field builds the plan once, not six times.
    MDA_EVENTS_DEBOUNCE_MS = 200
    # The glados_state.json write is debounced on its own, decoupled from the
    # plan rebuild. An edit made within this window of quitting is not saved
    # (the app leaves via os._exit(0) on aboutToQuit).
    MDA_STATE_SAVE_DEBOUNCE_MS = 500

    @property
    def mda(self):
        """The MDA plan as pycromanager event dicts, converted lazily (T-H2).

        `mda_useq` is the source of truth: `get_MDA_events_from_GUI` builds it and
        only invalidates this cache, because `to_pycromanager()` materialises and
        pydantic-validates one dict per event. The conversion runs on first read and
        is cached until the next rebuild. An explicit assignment (`setMDAparams`, a
        recipe load) is stored as-is.

        The constructor's initial plan is built on first read as well, from the
        arguments `_pendingInitialMDAKwargs` holds: `multi_d_acquisition_events` lives in
        pycromanager, whose import (dask.array via ndstorage, ~2.7 s) must not run while
        the MDA dock is built (L2.3 of claude_launcher_project.md).
        """
        events = getattr(self, '_mda', None)
        if events is None and getattr(self, '_pendingInitialMDAKwargs', None) is not None:
            from pycromanager import multi_d_acquisition_events
            events = multi_d_acquisition_events(**self._pendingInitialMDAKwargs)  # type:ignore
            self._mda, self._pendingInitialMDAKwargs = events, None
        if events is None:
            sequence = getattr(self, 'mda_useq', None)
            if sequence is not None:
                if hasattr(sequence, 'to_pycromanager'):  # an MDAPlan (repeat loops)
                    events = sequence.to_pycromanager()
                else:
                    from useq.pycromanager import to_pycromanager
                    events = to_pycromanager(sequence)
                self._mda = events
        return events

    @mda.setter
    def mda(self, value):
        self._mda = value
        self._pendingInitialMDAKwargs = None

    def _mdaEventsForAcquisition(self):
        """What an acquire path assigns to `shared_data._mdaModeParams`.

        The event list if one is already materialised (an explicit assignment, or
        something already read `self.mda`), otherwise the raw `useq.MDASequence` --
        which `Shared_data._mdaModeParams` converts lazily on first read, i.e. on the
        acquisition worker for the pycromanager backends rather than on the GUI thread.
        """
        if getattr(self, '_pendingInitialMDAKwargs', None) is not None:
            return self.mda  # the constructor's plan, still unbuilt
        events = getattr(self, '_mda', None)
        return events if events is not None else getattr(self, 'mda_useq', None)

    def __init__(self,core,MM_JSON,layout,
                shared_data,
                hasGUI=False,
                num_time_points: int | None = 10, 
                time_interval_s: float | list[float] = 0, 
                time_interval_s_or_ms: str = 'ms',
                z_start: float | None = 0, 
                z_end: float | None = 1, 
                z_step: float | None = None, 
                z_stage_sel : str | None = None,
                z_nr_steps: float | None = 2,
                z_step_distance: float | None = None,
                z_nrsteps_radio_sel: bool | None = None,
                z_stepdistance_radio_sel: bool | None = None,
                channel_group: str | None = None, 
                channels: list | None = None, 
                channel_exposures_ms: list | None = None, 
                xy_positions: Iterable | None = None, 
                xyz_positions: Iterable | None = None, 
                position_labels: list[str] | None = None, 
                order: str = 'tpcz', 
                exposure_ms: float | None = 90, 
                exposure_s_or_ms: str = 'ms',
                storage_folder: str | None = None,
                storage_file_name: str | None = None,
                GUI_show_exposure = True, 
                GUI_show_xy = True, 
                GUI_show_z = True, 
                GUI_show_channel = True, 
                GUI_show_time = True, 
                GUI_show_order = True, 
                GUI_show_storage = True, 
                GUI_acquire_button = True,
                GUI_xy_pos_fullInfo: Iterable | None = None,
                autoSaveLoad = False,
                parent=None,
                node = None,
                loop_order: list | None = None,
                repeats: dict | None = None,
                store_metadata: bool = True,
                arm_once: bool = False,
                alternate: list | None = None):
        """
        Initializes the MDAGlados class with the provided parameters.
        
        Args:
            core: Core object for communication with the microscope.
            MM_JSON: JSON object containing metadata.
            layout: Layout object for GUI layout.
            shared_data: Shared data object for communication between modules.
            hasGUI: Boolean indicating whether GUI should be displayed (default is False).
            num_time_points: Number of time points (default is 10).
            time_interval_s: Time interval in seconds between acquisitions (default is 0).
            z_start: Starting position of the Z-stack (default is None).
            z_end: Ending position of the Z-stack (default is None).
            z_step: Step size for Z-stack acquisition (default is None).
            z_stage_sel: Selected Z-stage for acquisition (default is None).
            z_nr_steps: Number of steps in the Z-stack (default is None).
            z_step_distance: Distance between Z-stack steps (default is None).
            z_nrsteps_radio_sel: Boolean indicating whether number of steps is selected (default is None).
            z_stepdistance_radio_sel: Boolean indicating whether step distance is selected (default is None).
            channel_group: Group of channels to acquire (default is None).
            channels: List of channels to acquire (default is None).
            channel_exposures_ms: List of exposure times for each channel in milliseconds (default is None).
            xy_positions: Iterable of XY positions to acquire (default is None).
            xyz_positions: Iterable of XYZ positions to acquire (default is None).
            position_labels: List of labels for positions (default is None).
            order: Order of acquisition (default is 'tpcz').
            exposure_ms: Exposure time in milliseconds (default is 90).
            storage_folder: Folder path for storing data (default is None).
            storage_file_name: Name of the storage file (default is None).
            GUI_show_exposure: Boolean indicating whether to show exposure settings in GUI (default is True).
            GUI_show_xy: Boolean indicating whether to show XY settings in GUI (default is True).
            GUI_show_z: Boolean indicating whether to show Z settings in GUI (default is True).
            GUI_show_channel: Boolean indicating whether to show channel settings in GUI (default is True).
            GUI_show_time: Boolean indicating whether to show time settings in GUI (default is True).
            GUI_show_order: Boolean indicating whether to show order settings in GUI (default is True).
            GUI_show_storage: Boolean indicating whether to show storage settings in GUI (default is True).
            GUI_acquire_button: Boolean indicating whether to show the acquisition button in GUI (default is True).
            GUI_xy_pos_fullInfo: Full info (including naming, id) of the XY position list
            autoSaveLoad: Boolean indicating whether to automatically save and load settings (default is False).
        
        Returns:
            None
        """
        
        super().__init__()
        
        #If run as plugin, we need to specify the globals like this:
        if parent is not None:
            global livestate, napariViewer
            livestate = parent.livestate
            napariViewer = parent.napariViewer
        
        self.nodeInfo = node
        self.num_time_points = num_time_points
        self.time_interval_s = time_interval_s
        self.time_interval_s_or_ms = time_interval_s_or_ms
        self.z_start = z_start
        self.z_end = z_end
        self.z_step = z_step
        self.z_stage_sel = z_stage_sel
        self.z_nr_steps = z_nr_steps
        self.z_step_distance = z_step_distance
        self.z_nrsteps_radio_sel = z_nrsteps_radio_sel
        self.z_stepdistance_radio_sel = z_stepdistance_radio_sel
        self.channel_group = channel_group
        self.channels = channels
        self.channel_exposures_ms = channel_exposures_ms
        self.storage_folder = storage_folder
        self.storage_file_name = storage_file_name
        self.xy_positions = xy_positions
        self.xyz_positions = xyz_positions
        self.position_labels = position_labels
        self.order = order
        # Repeat loops (Core/mda_plan.py). `loop_order` is outermost first and mixes
        # dimension letters with repeat keys; `order` stays its dimension letters, so
        # state files and recipes written before repeats existed still load.
        self.repeats = {str(k): dict(v) for k, v in dict(repeats or {}).items()}
        self.loop_order = list(loop_order) if loop_order else list(order or '')
        # Loops that snake (reverse on every other pass of the loops around them)
        self.alternate = [str(t) for t in (alternate or [])]
        self.store_metadata = bool(store_metadata)
        # One camera sequence for the whole plan (externally triggered camera): Core/arm_once.py
        self.arm_once = bool(arm_once)
        self.plan_problems = []
        self.exposure_ms = exposure_ms
        self.exposure_s_or_ms = exposure_s_or_ms
        self.GUI_show_exposure = GUI_show_exposure
        self.GUI_show_xy = GUI_show_xy
        self.GUI_show_z = GUI_show_z
        self.GUI_show_channel = GUI_show_channel
        self.GUI_show_time = GUI_show_time
        self.GUI_show_order = GUI_show_order
        self.GUI_show_storage = GUI_show_storage
        self.GUI_xy_pos_fullInfo = GUI_xy_pos_fullInfo
        self.autoSaveLoad = autoSaveLoad
        
        self.GUI_exposure_enabled = GUI_show_exposure
        self.GUI_xy_enabled = GUI_show_xy
        self.GUI_z_enabled = GUI_show_z
        self.GUI_channel_enabled = GUI_show_channel
        self.GUI_time_enabled = GUI_show_time
        self.GUI_order_enabled = GUI_show_order
        self.GUI_storage_enabled = GUI_show_storage
        
        self.GUI_acquire_button = GUI_acquire_button
        self.has_GUI = False
        self.core = core
        self.mda_analysis_thread = None
        self.MM_JSON = MM_JSON
        self.layout = layout
        self.shared_data = shared_data
        self.gui = {}
        self.lastTimeUpdateSize = time.time()
        self._GUI_grid_width = None
        self.data = None
        self.GUI_orientation='Horizontal'
        
        self.fully_started = False
        
        #Initiate GUI if wanted
        if hasGUI:
            self.initGUI(GUI_show_exposure=self.GUI_show_exposure,GUI_show_xy=self.GUI_show_xy, GUI_show_z=self.GUI_show_z, GUI_show_channel=self.GUI_show_channel, GUI_show_time=self.GUI_show_time, GUI_show_order=self.GUI_show_order, GUI_show_storage=self.GUI_show_storage, GUI_acquire_button=self.GUI_acquire_button)
            self.has_GUI = True
        
        #initiate with an empty mda, or mda based on GUI. Built on first read of `mda`
        #(see that property): building it here would import pycromanager during startup.
        self._mda = None
        self._pendingInitialMDAKwargs = copy.deepcopy(dict(num_time_points=self.num_time_points, time_interval_s=self.time_interval_s,z_start=self.z_start,z_end=self.z_end,z_step=self.z_step,channel_group=self.channel_group,channels=self.channels,channel_exposures_ms=self.channel_exposures_ms,xy_positions=self.xy_positions,xyz_positions=self.xyz_positions,position_labels=self.position_labels,order=self.order))
        
        self.fully_started = True
        #check if mda_state.json exists:
        # if os.path.isfile('mda_state.json'):
        #     if self.autoSaveLoad:
        #         self.load_state('mda_state.json')
    
    #region properties
    @property
    def GUI_grid_width(self):
        """
        How the sections are arranged: a `ui.layout.classify_shape` bucket.

        Kept under its historical name; it used to be a column count (10, 2 or 1),
        and an int is still accepted and mapped to the matching bucket.

        Returns:
            tuple: The current bucket, or None before the dock was first sized.
        """

        return self._GUI_grid_width

    @GUI_grid_width.setter
    def GUI_grid_width(self, value):
        """
        Rearranges the sections for a new bucket. Moves widgets only; builds nothing.

        Args:
            value: A `ui.layout` bucket, or a legacy column count.

        Returns:
            None
        """
        value = _bucketFromGridWidth(value)
        if value == self._GUI_grid_width:
            return
        self._GUI_grid_width = value
        grid = getattr(self, 'sectionGrid', None)
        if grid is not None and value is not None:
            grid.apply(value)
    #endregion
    
    #region GUI
    def initGUI(self, GUI_show_exposure=True, GUI_show_xy = True, GUI_show_z=True, GUI_show_channel=True, GUI_show_time=True, GUI_show_order=True, GUI_show_storage=True, GUI_showOptions=True,GUI_acquire_button=True):
        """
        Initiate the GUI.

        Every box is a `ui.layout.Section`, built once and placed by the
        `ResponsiveGrid` `self.sectionGrid` according to the dock's shape (see
        `MDA_SECTION_PLACEMENTS`). `self.gui` stays the QGridLayout hosts embed
        (`addLayout` / `setLayout`); it holds only that grid. Fonts, spacing and
        colours come from the theme, never from here.

        Args:
            GUI_show_exposure (bool): Whether to show the exposure widget. Default is True.
            GUI_show_xy (bool): Whether to show the XY widget. Default is True.
            GUI_show_z (bool): Whether to show the Z widget. Default is True.
            GUI_show_channel (bool): Whether to show the Channel widget. Default is True.
            GUI_show_time (bool): Whether to show the Time widget. Default is True.
            GUI_show_order (bool): Whether to show the Order widget. Default is True.
            GUI_show_storage (bool): Whether to show the Storage widget. Default is True.
            GUI_showOptions (bool): Whether to show the Options widget. Default is True.
            GUI_acquire_button (bool): Whether to show the Acquire button. Default is True.

        Returns:
            None
        """
        self.gui = QGridLayout()
        self.gui.setContentsMargins(0, 0, 0, 0)
        self.sectionGrid = ResponsiveGrid(default_bucket=LANDSCAPE)
        self.gui.addWidget(self.sectionGrid, 0, 0)

        self.exposureGroupBox = Section("Exposure", "mda.exposure")
        self.xyGroupBox = Section("XY", "mda.xy")
        self.zGroupBox = Section("Z", "mda.z")
        self.channelGroupBox = Section("Channel", "mda.channel")
        self.timeGroupBox = Section("Time", "mda.time")
        self.storageGroupBox = Section("Storage", "mda.storage", layout=QGridLayout())
        # The dimension switches and the order they are acquired in share one box.
        self.showOptionsGroupBox = Section("Dimensions", "mda.options")

        # --------------- Exposure widget -----------------------------------------------
        #Exposure: add a label, an entry field, and a dropdown between 'ms' and 's':
        self.exposureLabel = QLabel("Exposure:")
        self.exposureEntry = QLineEdit()
        if self.exposure_ms is not None:
            if self.exposure_s_or_ms == 'ms':
                self.exposureEntry.setText(str(self.exposure_ms))
            elif self.exposure_s_or_ms == 's':
                self.exposureEntry.setText(str(self.exposure_ms/1000))
        #ensure thatexposureEntry can only be a float:
        self.exposureEntry.setValidator(QDoubleValidator())
        self.exposureDropdown = QComboBox()
        self.exposureDropdown.addItem("ms")
        self.exposureDropdown.addItem("s")
        self.exposureDropdown.setCurrentText(self.exposure_s_or_ms)
        self.exposureGroupBox.body.add_row(self.exposureLabel, self.exposureEntry, self.exposureDropdown)
        #run get_MDA_events_from_GUI when the text or dropdown is changed:
        self.exposureEntry.textChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.exposureEntry.editingFinished.connect(self.flushMDAEventsUpdate)
        self.exposureDropdown.currentIndexChanged.connect(lambda: self.scheduleMDAEventsUpdate())

        #--------------- Time widget -----------------------------------------------
        #Time: add labels for time points and time intervals, and integer-based entry fields:
        self.timePointLabel = QLabel("Time points:")
        self.timePointEntry = QLineEdit()
        if self.num_time_points is not None:
            self.timePointEntry.setText(str(self.num_time_points))
        self.timePointEntry.setValidator(QIntValidator())
        self.timeIntervalLabel = QLabel("Interval:")
        self.timeIntervalEntry = QLineEdit()
        if self.time_interval_s is not None:
            if self.time_interval_s_or_ms == 's':
                self.timeIntervalEntry.setText(str(self.time_interval_s))
            elif self.time_interval_s_or_ms == 'ms':
                self.timeIntervalEntry.setText(str(self.time_interval_s*1000))
        self.timeIntervalEntry.setValidator(QDoubleValidator())
        self.timeIntervalDropdown = QComboBox()
        self.timeIntervalDropdown.addItem("ms")
        self.timeIntervalDropdown.addItem("s")
        self.timeIntervalDropdown.setCurrentText(self.time_interval_s_or_ms)
        self.timeGroupBox.body.add_row(self.timePointLabel, self.timePointEntry)
        self.timeGroupBox.body.add_row(self.timeIntervalLabel, self.timeIntervalEntry, self.timeIntervalDropdown)
        #run get_MDA_events_from_GUI when the text or dropdown is changed:
        self.timePointEntry.textChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.timePointEntry.editingFinished.connect(self.flushMDAEventsUpdate)
        self.timeIntervalEntry.textChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.timeIntervalEntry.editingFinished.connect(self.flushMDAEventsUpdate)
        self.timeIntervalDropdown.currentIndexChanged.connect(lambda: self.scheduleMDAEventsUpdate())

        #--------------- storage widget -----------------------------------------------
        # One row -- folder, '...', file name -- in a bar across the whole dock,
        # so a long path has room; stacked into two rows when the dock is tall
        # (`_arrangeStorageBar`). The folder field takes most of the spare width.
        self.storageFolderLabel = QLabel("Folder:")
        self.storageFolderEntry = QLineEdit()
        if self.storage_folder is not None:
            self.storageFolderEntry.setText(self.storage_folder)
        self.storageFolderButton = QPushButton('...')
        #add a lambda function when this is pressed to search for a folder:
        self.storageFolderButton.clicked.connect(lambda: self.storageFolderEntry.setText(QFileDialog.getExistingDirectory()))
        self.storageFileNameLabel = QLabel("File name:")
        self.storageFileNameEntry = QLineEdit()
        if self.storage_file_name is not None:
            self.storageFileNameEntry.setText(self.storage_file_name)
        # Per-frame metadata (ns timestamps, camera tags) into the dataset and into
        # metadata files in its folder: Core/acquisition_metadata.py.
        self.storeMetadataCheckbox = QCheckBox("Store metadata")
        self.storeMetadataCheckbox.setChecked(bool(self.store_metadata))
        self.storeMetadataCheckbox.setToolTip(
            "Save per-frame metadata (nanosecond timestamps, camera tags, axes) and a "
            "snapshot of all device properties:\ninside the dataset where possible, and "
            "always as <name>_metadata.json and <name>_frames.csv in the acquisition's folder.")
        self.storeMetadataCheckbox.stateChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        # Arm-once (Core/arm_once.py): one camera sequence for the whole plan, for an
        # externally triggered camera whose trigger keeps running through Z moves.
        self.armOnceCheckbox = QCheckBox("Arm camera once (external trigger)")
        self.armOnceCheckbox.setChecked(bool(self.arm_once))
        self.armOnceCheckbox.setToolTip(
            "Acquire the whole plan as one camera sequence: the camera is armed once for "
            "every frame and stays armed while Z, XY and channel change between blocks.\n"
            "Only for an externally triggered camera: the trigger sets all timing, so the "
            "Time interval and repeat intervals must be 0, and every frame uses one exposure.\n"
            "Without a trigger the camera free-runs through the stage moves. Never waits for "
            "Z to settle; leave enough time between trigger blocks for the move.")
        self.armOnceCheckbox.stateChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.armOnceCheckbox.toggled.connect(self._updateZSettleCheckboxForArmOnce)
        self.storageFolderEntry.textChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.storageFolderEntry.editingFinished.connect(self.flushMDAEventsUpdate)
        self.storageFileNameEntry.textChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.storageFileNameEntry.editingFinished.connect(self.flushMDAEventsUpdate)

        #--------------- XY widget widget -----------------------------------------------
        #Adding a list widget to add a list of xy positions
        self.xypositionListWidget = XYStageList(parent=self)
        self.xypositionListWidget.setColumNames(["Name", "ID","xPos","yPos"])

        self.xy_stagesDropdownLabel = QLabel("XY Stage:")
        self.xy_stagesDropdown = QComboBox()
        XYstages = self.getDevicesOfDeviceType('XYStageDevice')
        #add the options to the dropdown:
        for stage in XYstages:
            self.xy_stagesDropdown.addItem(stage)
        #Add a callback if we change this dropdown:
        self.xy_stagesDropdown.currentIndexChanged.connect(lambda: self.xypositionListWidget.setXYStageName(self.xy_stagesDropdown.currentText()))

        #Initisalise the XY position list
        self.xypositionListWidget.setXYStageName(self.xy_stagesDropdown.currentText)
        #Buttons for the xy position list, beside the table
        self.xypositionListEditor = ListEditor(self.xypositionListWidget, stretch_columns=(0,), min_rows=MDA_LIST_MIN_ROWS)
        self.xypositionListWidget_addButton = self.xypositionListEditor.add_action('Add New Entry')
        self.xypositionListWidget_deleteButton = self.xypositionListEditor.add_action('Delete Selected')
        self.xypositionListWidget_deleteAllButton = self.xypositionListEditor.add_action('Delete All')
        self.xypositionListWidget_moveUpButton = self.xypositionListEditor.add_action('Move Up')
        self.xypositionListWidget_moveDownButton = self.xypositionListEditor.add_action('Move Down')
        self.xypositionListWidget_moveToButton = self.xypositionListEditor.add_action('Move to Pos')
        self.xypositionListWidget_createGridButton = self.xypositionListEditor.add_action('Create Grid')
        #Intialise a gridManager
        self.xypositionListWidget_XYGridManager = utils.XYGridManager(core=self.core,parent=self)
        #Adding callbacks to the xy position list buttons
        self.xypositionListWidget_deleteButton.clicked.connect(self.xypositionListWidget.deleteSelected)
        self.xypositionListWidget_deleteAllButton.clicked.connect(self.xypositionListWidget.deleteAll)
        self.xypositionListWidget_moveUpButton.clicked.connect(self.xypositionListWidget.moveUp)
        self.xypositionListWidget_moveDownButton.clicked.connect(self.xypositionListWidget.moveDown)
        self.xypositionListWidget_moveToButton.clicked.connect(self.xypositionListWidget.moveToPos)
        self.xypositionListWidget_addButton.clicked.connect(lambda: self.xypositionListWidget.addNewEntry(textEntry="Your Text Entry"))

        #Open the GridManager GUI
        self.xypositionListWidget_createGridButton.clicked.connect(lambda: self.xypositionListWidget_XYGridManager.openGUI())

        xyLayout = self.xyGroupBox.body
        xyLayout.add_row(self.xy_stagesDropdownLabel, self.xy_stagesDropdown)
        xyLayout.setRowStretch(xyLayout.add_full_row(self.xypositionListEditor), 1)

        #Pre-load entries if they exist:
        if self.GUI_xy_pos_fullInfo != None:
            for entry in self.GUI_xy_pos_fullInfo:
                self.xypositionListWidget.addNewEntry(textEntry=entry[0],id=int(entry[1]),setxy=[float(entry[2]),float(entry[3])])

        #Add a callback lambda
        self.xypositionListWidget.itemChanged.connect(lambda: self.scheduleMDAEventsUpdate())

        #--------------- Z widget widget -----------------------------------------------
        #First a dropdown to select the 1d stage:
        self.z_oneDstageDropdownLabel = QLabel("Z Stage:")
        self.z_oneDstageDropdown = QComboBox()
        oneDstages = self.getDevicesOfDeviceType('StageDevice')
        #add the options to the dropdown:
        for stage in oneDstages:
            self.z_oneDstageDropdown.addItem(stage)
        if self.z_stage_sel is not None:
            if self.z_stage_sel in oneDstages:
                self.z_oneDstageDropdown.setCurrentText(self.z_stage_sel)
        #Create all other buttons/lineedits
        self.z_startLabel = QLabel("Start:")
        self.z_startEntry = QLineEdit()
        if self.z_start is not None:
            self.z_startEntry.setText(str(self.z_start))
        self.z_startEntry.setValidator(QDoubleValidator())
        self.z_startSetButton = QPushButton('Set')
        self.z_startSetButton.clicked.connect(lambda: self.setZStart())
        self.z_endLabel = QLabel("End:")
        self.z_endEntry = QLineEdit()
        if self.z_end is not None:
            self.z_endEntry.setText(str(self.z_end))
        self.z_endEntry.setValidator(QDoubleValidator())
        self.z_endSetButton = QPushButton('Set')
        self.z_endSetButton.clicked.connect(lambda: self.setZEnd())

        #add radio buttons:
        self.z_nrsteps_radio= QRadioButton("Number of steps:")
        self.z_stepdistance_radio= QRadioButton("Step distance:")
        #preselect the nr of steps one:
        if self.z_nrsteps_radio_sel == True:
            self.z_nrsteps_radio.setChecked(True)
        elif self.z_stepdistance_radio_sel == True:
            self.z_stepdistance_radio.setChecked(True)
        else:
            self.z_nrsteps_radio.setChecked(True)
        #add edit boxes for number of steps and step distance:
        self.z_nrsteps_entry = QLineEdit()
        if self.z_nr_steps is not None:
            self.z_nrsteps_entry.setText(str(self.z_nr_steps))
        self.z_nrsteps_entry.setValidator(QIntValidator())
        self.z_stepdistance_entry = QLineEdit()
        if self.z_step_distance is not None:
            self.z_stepdistance_entry.setText(str(self.z_step_distance))
        self.z_stepdistance_entry.setValidator(QDoubleValidator())
        # Labels showing the value the other field would compute to, kept live-updated (see _updateZStepLabels)
        self.z_nrsteps_computedLabel = QLabel("")
        self.z_stepdistance_computedLabel = QLabel("")

        # Toggles the backend's Z-settle-wait-before-arming-camera behaviour live.
        # MMCORE_PLUS: GUI_napari.register_resilient_mmcore_mda_engine / ZSettleSkippingMDAEngine.
        # PYCROMANAGER_PYTHON: GUI_napari.register_resilient_pycromanager_python_engine.
        # PYCROMANAGER_JAVA: no equivalent lever exists (AcqEngJ runs compiled inside
        # the JVM), so the checkbox is disabled there. See the CLAUDE.md note on the
        # free-running-trigger-vs-z-settle race for why this exists.
        self.z_waitForSettle_checkbox = QCheckBox("Wait for Z to settle")
        try:
            mi = self.shared_data.MILcore.MI()
        except (AttributeError, RuntimeError):
            mi = None
        if mi == MIL.MicroscopeInstance.PYCROMANAGER_JAVA:
            self.z_waitForSettle_checkbox.setEnabled(False)
            self.z_waitForSettle_checkbox.setToolTip(
                "Not available for the PYCROMANAGER_JAVA backend: its acquisition "
                "engine (AcqEngJ) runs compiled inside the JVM and cannot be patched "
                "from Python. Switch to the MMCORE_PLUS or PYCROMANAGER_PYTHON "
                "backend to use this.")
        else:
            self.z_waitForSettle_checkbox.setToolTip(
                "Checked (default OFF) restores the normal behaviour of waiting for "
                "the Z stage to report settled before arming the camera for the next "
                "triggered burst -- more accurate Z positioning, but every wait is a "
                "window where a free-running external trigger's pulses can be "
                "silently lost (more z-steps = more chances to fall out of sync, up "
                "to losing the whole acquisition). Unchecked arms the camera "
                "immediately after issuing the Z move instead, so no trigger pulses "
                "are missed, at the cost of the leading frame(s) of a burst possibly "
                "being captured while Z is still in motion.")
        self.z_waitForSettle_checkbox.setChecked(str(self._zWaitForSettleConfigValue(mi)) == 'True')
        self.z_waitForSettle_checkbox.toggled.connect(self._onZWaitForSettleToggled)
        self._zSettleToolTip = self.z_waitForSettle_checkbox.toolTip()
        self._zSettleEnabled = self.z_waitForSettle_checkbox.isEnabled()
        self._updateZSettleCheckboxForArmOnce()

        zLayout = self.zGroupBox.body
        zLayout.add_row(self.z_oneDstageDropdownLabel, self.z_oneDstageDropdown)
        #Start and End share a row to keep the section short.
        zStartEnd = QHBoxLayout()
        zStartEnd.setContentsMargins(0, 0, 0, 0)
        for widget in (self.z_startEntry, self.z_startSetButton, self.z_endLabel, self.z_endEntry, self.z_endSetButton):
            zStartEnd.addWidget(widget, 1 if isinstance(widget, QLineEdit) else 0)
        zLayout.add_row(self.z_startLabel, zStartEnd)
        zLayout.add_row(self.z_nrsteps_radio, self.z_nrsteps_entry, self.z_nrsteps_computedLabel)
        zLayout.add_row(self.z_stepdistance_radio, self.z_stepdistance_entry, self.z_stepdistance_computedLabel)
        zLayout.add_row(self.z_waitForSettle_checkbox)
        zLayout.add_stretch()

        #run get_MDA_events_from_GUI when the text or dropdown is changed:
        self.z_oneDstageDropdown.currentIndexChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.z_startEntry.textChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.z_startEntry.editingFinished.connect(self.flushMDAEventsUpdate)
        self.z_endEntry.textChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.z_endEntry.editingFinished.connect(self.flushMDAEventsUpdate)
        self.z_nrsteps_radio.toggled.connect(lambda: self.scheduleMDAEventsUpdate())
        self.z_stepdistance_radio.toggled.connect(lambda: self.scheduleMDAEventsUpdate())
        self.z_nrsteps_entry.textChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.z_nrsteps_entry.editingFinished.connect(self.flushMDAEventsUpdate)
        self.z_stepdistance_entry.textChanged.connect(lambda: self.scheduleMDAEventsUpdate())
        self.z_stepdistance_entry.editingFinished.connect(self.flushMDAEventsUpdate)
        #Keep the computed-value labels live: any field feeding the computation triggers a refresh
        self.z_startEntry.textChanged.connect(self._updateZStepLabels)
        self.z_endEntry.textChanged.connect(self._updateZStepLabels)
        self.z_nrsteps_entry.textChanged.connect(self._updateZStepLabels)
        self.z_stepdistance_entry.textChanged.connect(self._updateZStepLabels)
        self._updateZStepLabels()

        # --- Loop order widget ---
        # One row per enabled dimension and per repeat loop, outermost at the top.
        # Built once; `_syncLoopRows` (from updateGUIwidgets) only changes which
        # dimension rows it shows.
        self.loopOrderGroupBox = Section("Loop order", "mda.loops")
        self.loopOrderTable = LoopOrderTable()
        self.loopOrderTable.set_state(self.loop_order, self.repeats, self.alternate)
        self.loopOrderEditor = ListEditor(self.loopOrderTable, stretch_columns=(0,),
                                          min_rows=MDA_LIST_MIN_ROWS)
        self.loopOrder_moveUpButton = self.loopOrderEditor.add_action('Move Up', self.loopOrderTable.moveUp)
        self.loopOrder_moveDownButton = self.loopOrderEditor.add_action('Move Down', self.loopOrderTable.moveDown)
        self.loopOrder_addRepeatButton = self.loopOrderEditor.add_action('Add repeat', self.loopOrderTable.addRepeat)
        self.loopOrder_removeRepeatButton = self.loopOrderEditor.add_action('Remove repeat', self.loopOrderTable.removeSelectedRepeat)
        self.loopOrder_addRepeatButton.setToolTip(
            "Add a repeat above the selected loop: it runs that loop, and everything "
            "inside it, 'Count' times.")
        self.planSummaryLabel = QLabel("")
        self.planSummaryLabel.setWordWrap(True)
        self.planProblemLabel = QLabel("")
        self.planProblemLabel.setWordWrap(True)
        set_role(self.planProblemLabel, ROLE_WARNING)
        self.planProblemLabel.setVisible(False)
        loopLayout = self.loopOrderGroupBox.body
        loopLayout.setRowStretch(loopLayout.add_full_row(self.loopOrderEditor), 1)
        loopLayout.add_full_row(self.planSummaryLabel)
        loopLayout.add_full_row(self.planProblemLabel)
        self.loopOrderTable.changed.connect(lambda: self.scheduleMDAEventsUpdate())

        #--------------- Channel widget -----------------------------------------------
        #Adding a list widget to add a list of channels
        self.channelListWidget = ChannelList(parent=self)
        self.channelListWidget.setColumNames(["Channel Setting", "Exposure"])

        #Add possible channels
        self.channelDropdownLabel = QLabel("Channel:")
        self.channelDropdown = QComboBox()

        #Figure out from all config groups which ones are "dropdown"
        nrconfiggroups = len(self.shared_data.MILcore.get_available_config_groups())
        allConfigGroups={}
        for config_group_id in range(nrconfiggroups):
            allConfigGroups[config_group_id] = ConfigInfo(self.core,self.shared_data,config_group_id)
        comboboxindexes = []
        for config_group_id in range(nrconfiggroups):
            if allConfigGroups[config_group_id].isDropDown():
                comboboxindexes.append(config_group_id)
        ComboBoxes = {key: allConfigGroups[key] for key in comboboxindexes}
        ComboBoxNames = {allConfigGroups[key].configGroupName() for key in comboboxindexes}

        #add the options to the dropdown:
        for combobox in ComboBoxes:
            self.channelDropdown.addItem(allConfigGroups[combobox].configGroupName())
        #Add a callback if we change this dropdown:
        self.channelDropdown.currentIndexChanged.connect(lambda: self.channelListWidget.setChannelName(self.channelDropdown.currentText()))
        #Also delete all the current entries
        self.channelDropdown.currentIndexChanged.connect(lambda: self.channelListWidget.deleteAll())

        #Initisalise the channel  list
        self.channelListWidget.setChannelName(self.channelDropdown.currentText)

        #Buttons for the channel list, beside the table
        self.channelListEditor = ListEditor(self.channelListWidget, stretch_columns=(0,), min_rows=MDA_LIST_MIN_ROWS)
        self.channelListWidget_addButton = self.channelListEditor.add_action('Add New Entry')
        self.channelListWidget_deleteButton = self.channelListEditor.add_action('Delete Selected')
        self.channelListWidget_deleteAllButton = self.channelListEditor.add_action('Delete All')
        self.channelListWidget_moveUpButton = self.channelListEditor.add_action('Move Up')
        self.channelListWidget_moveDownButton = self.channelListEditor.add_action('Move Down')
        #Adding callbacks to the channel list buttons
        self.channelListWidget_deleteButton.clicked.connect(self.channelListWidget.deleteSelected)
        self.channelListWidget_deleteAllButton.clicked.connect(self.channelListWidget.deleteAll)
        self.channelListWidget_moveUpButton.clicked.connect(self.channelListWidget.moveUp)
        self.channelListWidget_moveDownButton.clicked.connect(self.channelListWidget.moveDown)
        self.channelListWidget_addButton.clicked.connect(lambda: self.channelListWidget.addNewEntry())

        channelLayout = self.channelGroupBox.body
        channelLayout.add_row(self.channelDropdownLabel, self.channelDropdown)
        channelLayout.setRowStretch(channelLayout.add_full_row(self.channelListEditor), 1)

        #Add the pre-set channels:
        if self.channel_group in ComboBoxNames:
            if self.channel_group is not None:
                self.channelDropdown.setCurrentText(self.channel_group)
        if self.channels is not None and self.channel_exposures_ms is not None:
            for entry in range(len(self.channels)):
                self.channelListWidget.addNewEntry(channelEntry=self.channels[entry],exposureEntry=str(self.channel_exposures_ms[entry]))

        #Change MDA events when adapted
        self.channelListWidget.itemChanged.connect(lambda: self.scheduleMDAEventsUpdate())

        #--------------- Show options widget -----------------------------------------------
        #Checkboxes that switch whole dimensions on/off. A strip that wraps when narrow.
        self.GUI_show_exposure_chkbox = QCheckBox("Exposure") #Note: created but never rendered
        self.GUI_show_xy_chkbox = QCheckBox("XY")
        self.GUI_show_z_chkbox = QCheckBox("Z")
        self.GUI_show_channel_chkbox = QCheckBox("Channel")
        self.GUI_show_time_chkbox = QCheckBox("Time")
        self.GUI_show_storage_chkbox = QCheckBox("Storage")
        #initialise the checkboxes based on the values in this GUI:
        self.GUI_show_exposure_chkbox.setChecked(self.GUI_show_exposure) #Note: created but never rendered
        self.GUI_show_xy_chkbox.setChecked(self.GUI_show_xy)
        self.GUI_show_z_chkbox.setChecked(self.GUI_show_z)
        self.GUI_show_channel_chkbox.setChecked(self.GUI_show_channel)
        self.GUI_show_time_chkbox.setChecked(self.GUI_show_time)
        self.GUI_show_storage_chkbox.setChecked(self.GUI_show_storage)
        #Add lambda functions to all of them that all run the same function: showOptionChanged():
        self.GUI_show_xy_chkbox.stateChanged.connect(lambda: self.showOptionChanged())
        self.GUI_show_z_chkbox.stateChanged.connect(lambda: self.showOptionChanged())
        self.GUI_show_channel_chkbox.stateChanged.connect(lambda: self.showOptionChanged())
        self.GUI_show_time_chkbox.stateChanged.connect(lambda: self.showOptionChanged())
        self.GUI_show_storage_chkbox.stateChanged.connect(lambda: self.showOptionChanged())
        self.showOptionsGroupBox.body.add_full_row(FlowRow([
            self.GUI_show_time_chkbox, self.GUI_show_xy_chkbox, self.GUI_show_z_chkbox,
            self.GUI_show_channel_chkbox, self.GUI_show_storage_chkbox]))

        # ---------- Acquire button -----------------------------------------------
        # T-F7: built once for the life of the object, so toggling options never
        # stacks up buttons (each with its own `clicked` connection).
        #
        # The widget is held on `_acquireButton`: `self.GUI_acquire_button`
        # starts life as the *boolean* set in __init__ and is only replaced by
        # the widget here, and callers (updateShowHideGUI) pass it back in as the
        # flag, so it cannot double as the "already built?" test.
        self._acquireButton = None
        if GUI_acquire_button:
            self._acquireButton = QPushButton("Acquire")
            set_role(self._acquireButton, ROLE_PRIMARY)
            self._acquireButton.setMinimumWidth(self._acquireButton.fontMetrics().horizontalAdvance("Acquire") * 3)
            self._acquireButton.clicked.connect(lambda index: self.MDA_acq_from_GUI(mdaLayerName='MDA'))
            self.GUI_acquire_button = self._acquireButton

        # ---------- Arranging the sections -----------------------------------------
        # Storage and Acquire share one bar across the top; the small settings
        # stack into a single "setup" column.
        storageBar = QWidget()
        self._storageBarLayout = QBoxLayout(QBoxLayout.LeftToRight, storageBar)
        self._storageBarLayout.setContentsMargins(0, 0, 0, 0)
        self._storageBarLayout.addWidget(self.storageGroupBox, 1)
        if self._acquireButton is not None:
            self._storageBarLayout.addWidget(self._acquireButton)
        self._arrangeStorageBar(None)
        self.sectionGrid.bucketChanged.connect(self._arrangeStorageBar)
        setupColumn = QWidget()
        setupLayout = QVBoxLayout(setupColumn)
        setupLayout.setContentsMargins(0, 0, 0, 0)
        for section in (self.showOptionsGroupBox, self.exposureGroupBox, self.timeGroupBox,
                        self.loopOrderGroupBox):
            setupLayout.addWidget(section)
        setupLayout.addStretch(1)
        self.sectionGrid.register("mda.storagebar", storageBar)
        self.sectionGrid.register("mda.setup", setupColumn)
        for section in (self.xyGroupBox, self.zGroupBox, self.channelGroupBox):
            self.sectionGrid.register(section.key, section)
        self.sectionGrid.set_placements(MDA_SECTION_PLACEMENTS, MDA_COLUMN_STRETCH)

        # Enable/disable per option, fill the order dropdown, and place everything:
        self.updateGUIwidgets(GUI_show_exposure=GUI_show_exposure,GUI_show_xy=GUI_show_xy, GUI_show_z=GUI_show_z, GUI_show_channel=GUI_show_channel, GUI_show_time=GUI_show_time, GUI_show_storage=GUI_show_storage,GUI_showOptions=GUI_showOptions,GUI_acquire_button=GUI_acquire_button)
        # Build the plan from the filled-in panel. This used to happen as a side
        # effect of the order dropdown being re-created and set (a synchronous
        # rebuild while `fully_started` is False); the refill now blocks signals.
        self.get_MDA_events_from_GUI()

        if self.layout is not None:
            #Add the layout to the main layout
            try:
                self.layout.addLayout(self.gui,0,0)
            except (AttributeError, RuntimeError, TypeError) as exc:
                logging.debug('addLayout failed, falling back to setLayout: %s', exc)
                self.setLayout(self.gui)
                self.mainLayout = self.gui

    def _arrangeStorageBar(self, bucket):
        """Storage fields and Acquire on one row, or stacked when the dock is tall."""
        stacked = bucket == TALL
        grid = self.storageGroupBox.body
        for widget in (self.storageFolderLabel, self.storageFolderEntry, self.storageFolderButton,
                       self.storageFileNameLabel, self.storageFileNameEntry,
                       self.storeMetadataCheckbox, self.armOnceCheckbox):
            grid.removeWidget(widget)
        for col in range(6):
            grid.setColumnStretch(col, 0)
        grid.addWidget(self.storageFolderLabel, 0, 0)
        grid.addWidget(self.storageFolderEntry, 0, 1)
        grid.addWidget(self.storageFolderButton, 0, 2)
        if stacked:
            grid.addWidget(self.storageFileNameLabel, 1, 0)
            grid.addWidget(self.storageFileNameEntry, 1, 1, 1, 2)
            grid.addWidget(self.storeMetadataCheckbox, 2, 0, 1, 3)
            grid.addWidget(self.armOnceCheckbox, 3, 0, 1, 3)
            grid.setColumnStretch(1, 1)
        else:
            grid.addWidget(self.storageFileNameLabel, 0, 3)
            grid.addWidget(self.storageFileNameEntry, 0, 4)
            grid.addWidget(self.storeMetadataCheckbox, 0, 5)
            grid.addWidget(self.armOnceCheckbox, 1, 0, 1, 6)
            grid.setColumnStretch(1, 3)
            grid.setColumnStretch(4, 1)
        self._storageBarLayout.setDirection(QBoxLayout.TopToBottom if stacked else QBoxLayout.LeftToRight)
        if self._acquireButton is not None:
            vertical = QSizePolicy.Fixed if stacked else QSizePolicy.Expanding
            self._acquireButton.setSizePolicy(QSizePolicy.Preferred, vertical)

    def _configuredHiddenSections(self):
        """Section keys the (hidden) `layout_config.hidden_sections` setting leaves out."""
        try:
            keys = self.shared_data.config.layout_config.hidden_section_keys()
        except AttributeError:
            return set()
        return keys if isinstance(keys, set) else set()

    def handleSizeChange(self, size):
        """
        Rearrange the sections for the dock's new shape (see `ui.layout.classify_shape`).

        Args:
            size: The new size of the GUI window.

        Returns:
            None
        """
        self.GUI_grid_width = classify_shape(size.width(), size.height())
    
    def getDevicesOfDeviceType(self,devicetype):
        """
        #Find all devices that have a specific devicetype
        #Look at https://javadoc.scijava.org/Micro-Manager-Core/mmcorej/DeviceType.html and https://github.com/micro-manager/mmCoreAndDevices/blob/main/MMDevice/MMDevice.cpp 
        #for all devicetypes
        """
        #Get devices
        devices = self.shared_data.MILcore.get_loaded_devices()
        # if self.shared_data.backend == 'Python':
        devices = [devices[i] for i in range(len(devices))]
        devicesOfType = []
        deviceTypeArray = {}
        deviceTypeArray[1] = 'GenericDevice' #Unknown really
        deviceTypeArray[2] = 'CameraDevice'
        deviceTypeArray[3] = 'ShutterDevice'
        deviceTypeArray[4] = 'StateDevice'
        deviceTypeArray[5] = 'StageDevice'
        deviceTypeArray[6] = 'XYStageDevice'
        deviceTypeArray[7] = 'GenericDevice' #Unknown, like a controller-type of device? HubDevice-ish
        deviceTypeArray[8] = 'GenericDevice' #Unknown really
        deviceTypeArray[9] = 'AutoFocusDevice'
        deviceTypeArray[10] = 'CoreDevice'
        deviceTypeArray[11] = 'GenericDevice' #Unknown really
        deviceTypeArray[12] = 'GenericDevice' #Unknown really
        deviceTypeArray[13] = 'GenericDevice' #Unknown really
        deviceTypeArray[14] = 'GenericDevice' #Unknown really
        deviceTypeArray[15] = 'HubDevice'
        #Loop over devices
        for device in devices:
            device_found_type = deviceTypeArray[self.shared_data.MILcore.get_device_type(device)]
            if device_found_type == devicetype: #type:ignore
                logging.debug("found " + device + " of type " + devicetype)
                devicesOfType.append(device)
        return devicesOfType
    
    def _syncLoopRows(self, GUI_show_channel, GUI_show_time, GUI_show_xy, GUI_show_z):
        """
        Show exactly the enabled dimensions in the loop-order table.

        The table is built once in initGUI. The order survives a dimension being
        switched off or on: the remaining rows (repeats included) keep their order
        and a newly enabled dimension goes innermost.
        """
        letters = ''
        if GUI_show_channel:
            letters += 'c'
        if GUI_show_time:
            letters += 't'
        if GUI_show_xy:
            letters += 'p'
        if GUI_show_z:
            letters += 'z'
        self.loopOrderTable.set_physical_axes(letters)

    def showOptionChanged(self):
        """
        Updates the GUI widgets based on the checkbox values.
        
        This function will be called when the checkboxes are clicked. It will update the GUI accordingly.
        
        Args:
            None
        
        Returns:
            None
        """
        
        self.setAllCheckBoxEnableValues()
        #This function will be called when the checkboxes are clicked. It will update the GUI accordingly:
        self.updateGUIwidgets(GUI_show_exposure=self.GUI_show_exposure_chkbox.isChecked(), GUI_show_xy = self.GUI_show_xy_chkbox.isChecked(), GUI_show_z=self.GUI_show_z_chkbox.isChecked(), GUI_show_channel=self.GUI_show_channel_chkbox.isChecked(), GUI_show_time=self.GUI_show_time_chkbox.isChecked(), GUI_show_storage=self.GUI_show_storage_chkbox.isChecked(),GUI_showOptions=True,GUI_acquire_button=self.GUI_acquire_button)
        
        self.get_MDA_events_from_GUI()
    
    def setAllCheckBoxEnableValues(self):
        """
        Set the enable values for all the checkboxes.
        
        Args:
            None
        
        Returns:
            None
        """
        
        self.GUI_exposure_enabled = self.GUI_show_exposure_chkbox.isChecked()
        self.GUI_xy_enabled = self.GUI_show_xy_chkbox.isChecked()
        self.GUI_z_enabled = self.GUI_show_z_chkbox.isChecked()
        self.GUI_channel_enabled = self.GUI_show_channel_chkbox.isChecked()
        self.GUI_time_enabled = self.GUI_show_time_chkbox.isChecked()
        self.GUI_storage_enabled = self.GUI_show_storage_chkbox.isChecked()
        self.GUI_show_exposure = self.GUI_show_exposure_chkbox.isChecked()
        self.GUI_show_xy = self.GUI_show_xy_chkbox.isChecked()
        self.GUI_show_z = self.GUI_show_z_chkbox.isChecked()
        self.GUI_show_channel = self.GUI_show_channel_chkbox.isChecked()
        self.GUI_show_time = self.GUI_show_time_chkbox.isChecked()
        self.GUI_show_storage = self.GUI_show_storage_chkbox.isChecked()
    
    def updateGUIwidgets(self,GUI_show_exposure=True, GUI_show_xy = False, GUI_show_z=True, GUI_show_channel=False, GUI_show_time=True, GUI_show_storage=True,GUI_showOptions=True,gridWidth=4,GUI_acquire_button=True):
        """
        Apply the option checkboxes to the (already built) sections and place them.

        Nothing is constructed here: sections are enabled/disabled in place (a
        disabled section is left out of the acquisition -- `get_MDA_events_from_GUI`
        reads `isEnabled()`), the order dropdown is refilled, and the section grid
        is arranged for the current dock shape.

        Args:
            GUI_show_exposure (bool): Whether to enable the exposure section. Default is True.
            GUI_show_xy (bool): Whether to enable the XY section. Default is False.
            GUI_show_z (bool): Whether to enable the Z section. Default is True.
            GUI_show_channel (bool): Whether to enable the channel section. Default is False.
            GUI_show_time (bool): Whether to enable the time section. Default is True.
            GUI_show_storage (bool): Whether to enable the storage section. Default is True.
            GUI_showOptions (bool): Unused; the options section is always enabled.
            gridWidth (int): Unused; the arrangement follows `GUI_grid_width`.
            GUI_acquire_button (bool): Whether to show the acquire button (if one was built). Default is True.

        Returns:
            None
        """
        self.showOptionsGroupBox.set_active(True)
        self.storageGroupBox.set_active(GUI_show_storage)
        self.exposureGroupBox.set_active(GUI_show_exposure)
        self.timeGroupBox.set_active(GUI_show_time)
        self.xyGroupBox.set_active(GUI_show_xy)
        self.zGroupBox.set_active(GUI_show_z)
        self.channelGroupBox.set_active(GUI_show_channel)
        self._syncLoopRows(GUI_show_channel, GUI_show_time, GUI_show_xy, GUI_show_z)
        if self._acquireButton is not None:
            self._acquireButton.setVisible(bool(GUI_acquire_button))
            self._acquireButton.setEnabled(True)

        self.sectionGrid.set_hidden(self._configuredHiddenSections())
        self.sectionGrid.apply(self.GUI_grid_width)

        # T-F7: ask the parent dock to relayout, *after* this rebuild returns.
        #
        # This used to synthesise a QEvent.Resize at the parent's current size,
        # send it, and then call QCoreApplication.processEvents(). Pumping the
        # event loop from inside a widget-tree rebuild allowed re-entrant
        # delivery of showOptionChanged / currentTextChanged straight back into
        # updateGUIwidgets, and could run napariUpdateLive slots mid-rebuild.
        # A zero-delay singleShot gets the relayout without ever re-entering.
        mdawidget_object = self.gui.parent() #type:ignore
        if mdawidget_object is not None and hasattr(mdawidget_object, 'requestRelayout'):
            logging.debug('scheduling parent relayout')
            QTimer.singleShot(0, mdawidget_object.requestRelayout)
        else:
            logging.debug('did not attempt to update parent')

        #redraw the self.gui:
        self.gui.update()
    
    def getEvents(self):
        """
        Get the MDA events from the object.
        
        Returns:
            The MDA events stored in the object.
        """
        self.flushMDAEventsUpdate()
        return self.mda
    
    def getGui(self):
        """
        Returns the GUI object.
        
        Args:
            None
        
        Returns:
            The GUI object.
        """
        return self
    
    #endregion
    
    #region Multi-D acquisition logic
    def _resolve_finished_acquisition_data(self):
        """The acquisition's data object, or None if nothing was captured.

        Two shapes. The pycromanager backends append an NDTiff `Dataset` to
        `shared_data.mdaDatasets`, and so does MMCORE_PLUS when its save format is
        'ndtiff' (T-D8). Otherwise MMCORE_PLUS has only the `zarr.Array` it
        rendered into, in `shared_data.mdaZarrData`, keyed by the napari layer
        name. `shared_data.mdaCurrentDataset` says which dataset, if any, belongs
        to *this* acquisition.

        T-D6: this used to be `zarr.open(shared_data.mdaZarrData['MDA'])`, which
        could not work. `mdaZarrData[...]` is an already-open `zarr.Array`, not a
        store path, and zarr 3.x rejects one with
        `TypeError: Unsupported type for store_like: 'Array'` -- swallowed by the
        `except (KeyError, Exception)` right below it, so `self.data` came back
        None on *every* MMCORE_PLUS acquisition and every downstream Nodz node
        consuming `variablesNodz['data']` got None. The key was wrong too: 'MDA'
        is only the default layer name, and a Nodz-driven acquisition names the
        layer after its node.

        No try/except is needed now that nothing is re-opened: an empty
        `mdaDatasets` and a missing zarr entry are both ordinary "nothing here"
        answers rather than exceptions.
        """
        # T-D8: MMCORE_PLUS can append an NDTiff dataset too now, so mdaDatasets[-1]
        # may belong to an *earlier* acquisition (an NDTiff run, then an OME-Zarr
        # one). `mdaCurrentDataset` is reset at each acquisition's start and set by
        # appendNewMDAdataset, so None means "this acquisition produced none".
        current = getattr(self.shared_data, 'mdaCurrentDataset', _DATASET_NOT_TRACKED)
        if current is _DATASET_NOT_TRACKED:
            datasets = getattr(self.shared_data, 'mdaDatasets', None)
            if datasets:
                return datasets[-1]
        elif current is not None:
            return current

        # MMCORE_PLUS: the zarr array the visualisation path created and wrote.
        layer_name = getattr(self.shared_data, 'newestLayerName', '')
        data = self.shared_data.mdaZarrData.get(layer_name)
        if data is not None:
            logging.info('MDA data loaded from zarr store for layer %r', layer_name)
            return data

        logging.warning(
            'MDA dataset not available in mdaDatasets, and no zarr store for layer %r; '
            'data not accessible for downstream analysis nodes.',
            layer_name,
        )
        return None

    def _acquisition_storage_path(self):
        """Filesystem location of the acquired data, for `variablesNodz['storage_path']`.

        An NDTiff `Dataset` exposes `.path`, the directory it wrote to. A
        `zarr.Array` also has a `.path`, but it means something else entirely --
        the array's path *within* its store, which is `''` for a root array -- so
        reading `.path` blindly would hand downstream nodes an empty string
        (T-D6). The array's real location is its store root.

        Falls back to the path the acquisition was *asked* to write to when there
        is no data object to ask.

        `shared_data.mdaSavedPath` wins when set. On MMCORE_PLUS the data the
        user keeps is in their Storage folder -- written by pymmcore-plus' output
        handler, or by Glados' NDTiff writer; `self.data` can be the scratch display zarr, whose store root
        is a `TemporaryDirectory` deleted on exit. Reporting that as the
        acquisition's location would hand downstream nodes a path that stops
        existing.
        """
        saved_path = getattr(self.shared_data, 'mdaSavedPath', None)
        if saved_path:
            return str(saved_path)
        store_root = getattr(getattr(self.data, 'store', None), 'root', None)
        if store_root is not None:
            return str(store_root)
        dataset_path = getattr(self.data, 'path', None)
        if dataset_path:
            return dataset_path
        return self.storage_folder + os.sep + self.storage_file_name + '_1//'

    def MDA_acq_finished(self, success=True):
        """
        Signal that MDA acquisition has finished.
        
        Disconnects the signal, stores the acquired data, and updates the status of connected nodes in the nodz-coupled visualization and real-time analysis.
        
        Args:
            self: The object instance.
            success: False when the acquisition raised or was refused to start
                (``mda_acq_done_signal`` carries it). The node is then marked as
                errored and its downstream graph is *not* triggered.
        
        Returns:
            None
        """
        
        try:
            self.shared_data.mda_acq_done_signal.disconnect(self.MDA_acq_finished)
        except TypeError:
            pass #Already disconnected
        if not success:
            self._MDA_acq_failed()
            return
        self.data = self._resolve_finished_acquisition_data()
        logging.info('MDA acq data finished and data stored!')
        self.shared_data._mdaMode = False
        
        #Remove any existing nodz-coupled real-time analyses:
        if 'nodz_analysis_threads' in vars(self):
            for analysis_thread in self.nodz_analysis_threads:
                analysis_thread.stop()
        
        #Set the status of the nodz-coupled vis and real-time to finished, and add nodz-based variables:
        if 'nodeInfo' in vars(self) and self.nodeInfo is not None:
            logging.debug('This MDA acq data was connected to node: ' + self.nodeInfo.name)
            self.updateNodzVariables()
            self.nodeInfo.status='finished'
            self.nodeInfo.flowChart.update()

        #Look at the 'Visual' bottom attribute:
            visualAttr = self.nodeInfo.bottomAttrs['Visual']
            if len(visualAttr.connections) > 0:
                visual_connected_node_name = visualAttr.connections[0].socketNode
                for node in self.nodeInfo.flowChart.nodes:
                    if node.name == visual_connected_node_name:
                        visual_connected_node = node
                        visual_connected_node.status = 'finished'
            
            #Look at the 'Real-time' bottom attribute:
            RealTimeAttr = self.nodeInfo.bottomAttrs['Real-time']
            if len(RealTimeAttr.connections) > 0:
                self.nodz_analysis_threads = []
                rt_analysis_connected_node_name = RealTimeAttr.connections[0].socketNode
                for node in self.nodeInfo.flowChart.nodes:
                    if node.name == rt_analysis_connected_node_name:
                        rt_analysis_connected_node = node
                        rt_analysis_connected_node.status = 'finished'
        
        #reset the MDA button in the GUI
        self.resetMDAbutton(mdaLayerName='MDA')
        logging.debug('about to emit MDA_completed')

        self.MDA_completed.emit(True)
    
    def _MDA_acq_failed(self):
        """Tear down after a failed/refused MDA without continuing a recipe."""
        logging.error('MDA acquisition failed or was refused')
        self.shared_data._mdaMode = False
        for analysis_thread in vars(self).get('nodz_analysis_threads', []):
            analysis_thread.stop()
        self.resetMDAbutton(mdaLayerName='MDA')
        node = vars(self).get('nodeInfo')
        if node is not None:
            flowChart = node.flowChart
            if hasattr(flowChart, '_nodeFailed'):
                flowChart._nodeFailed(node, 'acquisition failed or could not start (see log)')
            else:
                node.status = 'error'

    def _applyFocusDevice(self):
        """Set the focus device this plan's z-stack moves (T-H3).

        The selected z stage when the z widget is enabled (`GUI_show_z`, which is what
        enables `zGroupBox`), otherwise the session default -- and the default too if
        the selected stage is rejected. This used to run inside every plan rebuild,
        i.e. a hardware call per keystroke; it is only needed once, before acquiring.
        It reads `z_stage_sel` rather than the dropdown, so a Nodz node's widget-free
        `mdaData` applies its own stage.
        """
        mil = self.shared_data.MILcore
        default = self.shared_data._defaultFocusDevice
        if self.GUI_show_z and self.z_stage_sel is not None:
            try:
                mil.set_focus_device(self.z_stage_sel)
                return
            except (RuntimeError, OSError, AttributeError) as exc:
                logging.warning('set_focus_device(%s) failed, reverting to default: %s', self.z_stage_sel, exc)
        mil.set_focus_device(default)

    def MDA_acq_from_Node(self, nodeInfo):
        """MDA_acq_from_Node(self, nodeInfo)
        
        Basically the same as MDA_from_GUI, but with the NodeInfo.
        
        Args:
            self: The object itself.
            nodeInfo: Information about the node.
        
        Returns:
            None
        
        Raises:
            None
        
        This function acquires data from a node and performs various operations based on the node information provided.
        """
        logging.debug('At MDA_acq_from_node')
        #Apply any GUI edit still waiting on the debounce before the plan is read
        self.flushMDAEventsUpdate()
        self.flushMDAStateSave()
        nodeName = nodeInfo.name
        
        self.nodeInfo = nodeInfo

        problems = getattr(self, '_planProblems', lambda: [])()
        if problems:
            reason = 'the MDA plan cannot be acquired: ' + ' '.join(problems)
            logging.error('Not starting acquisition node %s: %s', nodeName, reason)
            flowChart = nodeInfo.flowChart
            if hasattr(flowChart, '_nodeFailed'):
                flowChart._nodeFailed(nodeInfo, reason)
            else:
                nodeInfo.status = 'error'
            return

        #Never start on top of a running MDA: acqModeChanged would defer the
        #start until the old worker stops, and the *old* acquisition's done
        #signal would then finish this node with the old node's data.
        if self.shared_data.mdaMode:
            reason = 'another MDA acquisition is still running'
            logging.error('Not starting acquisition node %s: %s', nodeName, reason)
            flowChart = nodeInfo.flowChart
            if hasattr(flowChart, '_nodeFailed'):
                flowChart._nodeFailed(nodeInfo, reason)
            else:
                nodeInfo.status = 'error'
            return
        
        #The layer (and zarr store) this acquisition writes to. Without a Visual
        #node this used to stay whatever the *previous* acquisition set, so the
        #frames went into another node's store - which could also be discarded
        #on a shape mismatch while that node's layer still showed it.
        self.shared_data.newestLayerName = nodeName

        #Look at the 'Visual' bottom attribute:
        visualAttr = nodeInfo.bottomAttrs['Visual']
        if len(visualAttr.connections) > 0:
            for connection in visualAttr.connections:
                if connection.plugAttr is not None and connection.socketAttr is not None and connection.plugItem is not None and connection.socketItem is not None and connection.plugNode is not None and connection.socketNode is not None:
                    visual_connected_node_name = connection.socketNode
                    #Defaults for a connection whose node cannot be found (was UnboundLocalError)
                    layerName, colormap = nodeName, 'gray'
                    for node in nodeInfo.flowChart.nodes:
                        if node.name == visual_connected_node_name:
                            visual_connected_node = node
                            if 'layerName' in visual_connected_node.visualisation_currentData and visual_connected_node.visualisation_currentData['layerName'] is not None:
                                layerName = visual_connected_node.visualisation_currentData['layerName']
                            else:
                                visual_connected_node.visualisation_currentData['layerName'] = nodeName
                                layerName = nodeName
                                
                            if 'colormap' in visual_connected_node.visualisation_currentData and visual_connected_node.visualisation_currentData['colormap'] is not None:
                                colormap = visual_connected_node.visualisation_currentData['colormap']
                            else:
                                visual_connected_node.visualisation_currentData['colormap'] = 'gray'
                                colormap = 'gray'
                            
                            visual_connected_node.status = 'running'
                            break
                
                    logging.debug('Starting Nodz-MDA visualisation')
                    #Prepare layerName for shared_data to order the layers later.
                    #Import here to prevent circular import
                    from glados_pycromanager.GUI.napariGlados import startMDAVisualisation
                    self.shared_data.newestLayerName = layerName
                    startMDAVisualisation(self.shared_data,layerName=layerName,layerColorMap=colormap)
        
        #And try to get real-time analysis attributes at bottom:
        
        #Look at the 'Real-time' bottom attribute:
        RealTimeAttr = nodeInfo.bottomAttrs['Real-time']
        if len(RealTimeAttr.connections) > 0:
            self.nodz_analysis_threads = []
            rt_analysis_connected_node_name = RealTimeAttr.connections[0].socketNode
            for node in nodeInfo.flowChart.nodes:
                if node.name == rt_analysis_connected_node_name:
                    rt_analysis_connected_node = node
                    rt_analysis_info = rt_analysis_connected_node.real_time_analysis_currentData
                    
                    from glados_pycromanager.GUI.AnalysisClass import create_real_time_analysis_thread
                    new_analysis_thread = create_real_time_analysis_thread(self.shared_data,analysisInfo = rt_analysis_info,delay=None,nodzInfo=nodeInfo.flowChart)
                    self.nodz_analysis_threads.append(new_analysis_thread)
                    rt_analysis_connected_node.status = 'running'
                    
        
        #Set the exposure time:
        self.core.set_exposure(self.exposure_ms)
        #And the focus device the z-plan moves, before the acquisition worker starts
        self._applyFocusDevice()
        
        #Set the location where to save the mda
        Evaled_storage_file_name = utils.attemptToEvaluateVariables(self.storage_file_name,nodeInfo.flowChart)
        Evaled_storage_folder = utils.attemptToEvaluateVariables(self.storage_folder,nodeInfo.flowChart)
        
        self.shared_data._mdaModeSaveLoc = [Evaled_storage_folder,Evaled_storage_file_name]
        _reset_mda_cancel_state(self.shared_data)
        self.shared_data._mdaStoreMetadata = bool(getattr(self, 'store_metadata', True))
        self.shared_data._mdaArmOnce = bool(getattr(self, 'arm_once', False))
        #Set whether the napariviewer should (also) try to connect to the mda
        # self.shared_data._mdaModeNapariViewer = self.shared_data.napariViewer
        #Set the mda parameters
        self.shared_data._mdaModeParams = self._mdaEventsForAcquisition()
        self.shared_data._mdaModeParams_useq = self.mda_useq
        #Set this MDA object as the active MDA object in the shared_data
        self.shared_data.activeMDAobject = self
        claim_mda_done_signal(self.shared_data, self.MDA_acq_finished)
        from glados_pycromanager.api.mda_armed import begin_mda_run
        begin_mda_run(self.shared_data)
        self.shared_data._mdaLayerName = self.shared_data.newestLayerName
        #And set the mdamode to be true
        self.shared_data.mdaMode = True
        logging.debug('ended setting mdamode params')
        
        pass
    
    def MDA_acq_from_GUI(self, mdaLayerName=None):
        """
        The MDA_acq_from_GUI function is called when the user presses the 'Start MDA' button in the GUI.
        It sets all of the parameters for an MDA acquisition, and then starts it by calling startMDAacq()
        
        Args:
            self: Refer to the instance of the class
            mdaLayerName: Set the name of the napari layer that will be created for this mda
        
        Returns:
            Nothing
        
        Doc Author:
            Trelent
        """
        logging.debug('At MDA_acq_from_GUI')
        #Apply any GUI edit still waiting on the debounce before the plan is read
        self.flushMDAEventsUpdate()
        self.flushMDAStateSave()
        self.shared_data._mdaMode = False
        if self._refusePlanWithProblems():
            return
        
        #Set the exposure time:
        self.core.set_exposure(self.exposure_ms)
        #And the focus device the z-plan moves, before the acquisition worker starts
        self._applyFocusDevice()
        
        #Set the location where to save the mda
        if self.GUI_storage_enabled:
            saveLoc = [self.storage_folder,self.storage_file_name]
        else:
            saveLoc = ['','']
        start_mda(self.shared_data, self._mdaEventsForAcquisition(), self.mda_useq,
                  saveLoc, mdaLayerName, done_slot=self.MDA_acq_finished,
                  active_object=self, store_metadata=self.store_metadata,
                  arm_once=getattr(self, 'arm_once', False))
        logging.debug('ended setting mdamode params')
        
        if self.has_GUI:
            #Set the Acquire button to say 'stop'
            self.GUI_acquire_button.setText('Stop Acquisition') #type:ignore
            #Remove active clicked-connect-calls:
            self.GUI_acquire_button.clicked.disconnect() #type:ignore
            self.GUI_acquire_button.clicked.connect(lambda index: self.stopMDA(mdaLayerName='MDA')) #type:ignore
        pass
    
    def resetMDAbutton(self,mdaLayerName='MDA'):
        """
        Function that resets the Acquire button (i.e. if acq is running, it shows 'stop acquisition', this should go back to 'acquire' and the connected call)
        """
        #ATM, first just update the button back and show that we can access this:
        if self.GUI_acquire_button is not None:
            if type(self.GUI_acquire_button) is not bool:
                try:
                    self.GUI_acquire_button.setText('Acquire') #type:ignore
                    #Remove active clicked-connect-calls:
                    self.GUI_acquire_button.clicked.disconnect() #type:ignore
                    self.GUI_acquire_button.clicked.connect(lambda index: self.MDA_acq_from_GUI(mdaLayerName=mdaLayerName)) #type:ignore
                except RuntimeError:
                    pass #C/C++ object has been deleted if called from Nodz.
    
    def stopMDA(self,mdaLayerName='MDA'):
        """
        The stopMDA function is called when the user presses the 'Stop Acquisition' button in the GUI.
        It stops the MDA acquisition.
        """
        
        logging.info('Attempting to stop MDA')
        #Abort the mda: MMCORE_PLUS cancels its runner, the pycromanager backends
        #abort their Acquisition (stop_sequence_acquisition alone left those running)
        if not cancel_mda(self.shared_data):
            self.shared_data.MILcore.stop_sequence_acquisition()
        #Reset the button
        self.resetMDAbutton(mdaLayerName=mdaLayerName)
    
    def get_MDA_events_from_GUI(self):
        """
        The get_MDA_events_from_GUI function rebuilds the MDA plan from the GUI widgets.
        GUI edits reach it through scheduleMDAEventsUpdate() (debounced); a direct call runs
        immediately and supersedes any pending debounced rebuild.
        It will then update all variables that are used to create an MDA object, which can be used to run a multi-dimensional acquisition.
        
        
        Args:
            self: Refer to the object itself
        """
        logging.debug('starting get_MDA_events_from_GUI')
        pendingUpdate = getattr(self, '_mdaEventsUpdateTimer', None)
        if pendingUpdate is not None:
            pendingUpdate.stop()
        #Make this somewhat readable:
        if self.exposureGroupBox.isEnabled():
            try:
                self.exposure_ms = float(self.exposureEntry.text())
                self.exposure_s_or_ms = 'ms'
                if self.exposureDropdown.currentText() == 's':
                    self.exposure_ms *= 1000
                    self.exposure_s_or_ms = 's'
            except (ValueError, TypeError):
                self.exposure_ms = None
                self.exposure_s_or_ms = 'ms'
        
        if self.timeGroupBox.isEnabled():
            try:
                self.num_time_points = int(self.timePointEntry.text())
                self.time_interval_s = float(self.timeIntervalEntry.text())
                self.time_interval_s_or_ms = 's'
                if self.timeIntervalDropdown.currentText() == 'ms':
                    self.time_interval_s_or_ms = 'ms'
                    self.time_interval_s /= 1000
            except (ValueError, TypeError):
                self.num_time_points = None
                self.time_interval_s = None
                self.time_interval_s_or_ms = 'ms'
                
        # if self.orderGroupBox.isEnabled():
        self.loop_order = self.loopOrderTable.loop_order()
        self.repeats = self.loopOrderTable.repeats()
        self.alternate = self.loopOrderTable.alternate()
        self.order = ''.join(token for token in self.loop_order if not is_repeat_key(token))
        self.store_metadata = self.storeMetadataCheckbox.isChecked()
        self.arm_once = self.armOnceCheckbox.isChecked()
        
        if self.storageGroupBox.isEnabled():
            self.storage_folder = self.storageFolderEntry.text()
            self.storage_file_name = self.storageFileNameEntry.text()
        
        if self.zGroupBox.isEnabled():
            #The focus device itself is applied at acquisition start (_applyFocusDevice, T-H3)
            self.z_stage_sel = self.z_oneDstageDropdown.currentText()
            
            if self.z_startEntry.text() != '':
                self.z_start = (float(self.z_startEntry.text()))
            else:
                self.z_start = None
                
            if self.z_endEntry.text() != '':
                self.z_end = (float(self.z_endEntry.text()))
            else:
                self.z_end = None
                
            if self.z_nrsteps_radio.isChecked():
                if (self.z_nrsteps_entry.text() != '') and self.z_start is not None and self.z_end is not None:
                    self.z_step = float((self.z_end-self.z_start)/int(self.z_nrsteps_entry.text()))
                    self.z_step_distance = None
                    self.z_nr_steps = int(self.z_nrsteps_entry.text())
                else:
                    self.z_step = None
                    self.z_step_distance = None
                    self.z_nr_steps = None
            elif self.z_stepdistance_radio.isChecked():
                if self.z_stepdistance_entry.text() != '' and self.z_start is not None and self.z_end is not None:
                    self.z_step = float(self.z_stepdistance_entry.text())
                    self.z_step_distance = float(self.z_stepdistance_entry.text())
                    self.z_nr_steps = None
                    if self.z_start < self.z_end:
                        if self.z_step < 0:
                            self.z_step*=-1
                    elif self.z_start > self.z_end:
                        if self.z_step > 0:
                            self.z_step*=-1
                else:
                    self.z_step = None
                    self.z_step_distance = None
                    self.z_nr_steps = None
            self.z_nrsteps_radio_sel = self.z_nrsteps_radio.isChecked()
            self.z_stepdistance_radio_sel = self.z_stepdistance_radio.isChecked()
            logging.info('MDA z-panel values: z_start=%s z_step=%s z_end=%s (stage=%s)',
                         self.z_start, self.z_step, self.z_end,
                         getattr(self, 'z_stage_sel', None))

        #Get the xy positions
        if self.xyGroupBox.isEnabled():
            try:
                self.xy_positions = self.xypositionListWidget.getPositionsArray()
                self.xy_positions_saveInfo = self.xypositionListWidget.getSaveInfoPositionsArray()
            except (AttributeError, RuntimeError) as exc:
                logging.debug('xy positions widget unavailable: %s', exc)
                self.xy_positions = None
                self.xy_positions_saveInfo = None
        else:
            self.xy_positions = None
            self.xy_positions_saveInfo = None
        
        if self.channelGroupBox.isEnabled():
            try:
                
                self.channel_group = self.channelDropdown.currentText()
                
                self.channels = []
                self.channel_exposures_ms = []
                for row in range(self.channelListWidget.rowCount()):
                    for column in range(self.channelListWidget.columnCount()):
                        if column == 0:
                            self.channels.append(self.channelListWidget.cellWidget(row,0).currentText())
                        elif column == 1:
                            item = self.channelListWidget.item(row, column)
                            try: #Check if it will be float-value:
                                if item is not None:
                                    self.channel_exposures_ms.append(float(item.text()))
                                else:
                                    self.channel_exposures_ms.append("")  # Add an empty string for empty cells
                            except ValueError:  # Add an empty string for non-float
                                self.channel_exposures_ms.append("")

            except (AttributeError, RuntimeError, KeyError) as exc:
                logging.debug('channel widget parse failed: %s', exc)
                self.channel_group = None
                self.channels = None
                self.channel_exposures_ms = None
        
        #Do a small catch in case z_start, z_step or z_end is None:
        if self.z_start is None or self.z_step is None or self.z_end is None:
            if self.zGroupBox.isEnabled() and self.GUI_show_z:
                #Only a warning if we actually want Z, if we don't, it's just a debug info.
                logging.info("z_start, z_step or z_end is None. These are adapted to 0/1/1.")
            else:
                logging.debug("z_start, z_step or z_end is None. These are adapted to 0/1/1.")
            self.z_start = 0
            self.z_step = 1
            self.z_end = 1
        
        #Also update the nodz variables info:
        self.updateNodzVariables()
        
        # self.mda = self.shared_data.MILcore.create_mda(num_time_points=self.num_time_points, time_interval_s=self.time_interval_s,z_start=self.z_start,z_end=self.z_end,z_step=self.z_step,channel_group=self.channel_group,channels=self.channels,channel_exposures_ms=self.channel_exposures_ms,xy_positions=self.xy_positions,xyz_positions=self.xyz_positions,position_labels=self.position_labels,order=self.order)
        
        self._buildPlanFromAttributes()
        self._showPlanSummary()

        logging.debug('mda_useq: %s', self.mda_useq)
        if self.fully_started and self.autoSaveLoad:
            self._scheduleMDAStateSave()
        logging.debug('ended get_MDA_events_from_GUI')

    def _buildPlanFromAttributes(self):
        """Build `mda_useq` from this object's plain attributes; no widget is read.

        `mda_useq` becomes a `useq.MDASequence`, or an `MDAPlan` (Core/mda_plan.py)
        when repeat loops are defined. Called by the GUI rebuild and after a recipe
        load, which restores the attributes but used to leave `mda_useq` at the plan
        the node was created with (the plan PyMMCorePlus actually runs).
        """
        import useq

        channel_group = self.channel_group or "Channel"
        channel_data = []
        exposures = self.channel_exposures_ms or []
        for i, channel_name in enumerate(self.channels or []):
            if i < len(exposures) and exposures[i] is not None:
                channel_data.append({"config": channel_name, "group": channel_group, "exposure": exposures[i]})
            else:
                channel_data.append({"config": channel_name, "group": channel_group, "exposure": self.exposure_ms})

        if self.xy_positions is None:
            xy_pos = []
        else:
            xy_pos = [tuple(pos) for pos in self.xy_positions]

        z_plan = build_absolute_z_plan(self.z_start, self.z_end, self.z_step)
        logging.info('MDA z_plan about to be used: %s', z_plan)
        repeats = dict(getattr(self, 'repeats', None) or {})
        order = self.order or ''
        loop_order = [token for token in (getattr(self, 'loop_order', None) or [])
                      if token in order or token in repeats]
        loop_order += [letter for letter in order if letter not in loop_order]
        self.loop_order = loop_order
        alternate = [t for t in (getattr(self, 'alternate', None) or []) if t in loop_order]
        sequence = useq.MDASequence(
            axis_order = ''.join(t for t in loop_order if not is_repeat_key(t)),
            time_plan = {"interval": self.time_interval_s, "loops": self.num_time_points},
            z_plan = z_plan,
            channels = channel_data,
            stage_positions=xy_pos
        )
        try:
            self.mda_useq = build_plan(sequence, loop_order, repeats, alternate or None)
            problems = []
        except ValueError as exc:
            self.mda_useq = sequence
            problems = [str(exc)]
        self.plan_problems = problems + self._planProblems()
        #Invalidate the pycromanager event list; the `mda` property converts on first read (T-H2)
        self._mda = None
        self._pendingInitialMDAKwargs = None
        return self.mda_useq

    def _planProblems(self):
        """Why the current plan cannot run on this backend / save format (repeat loops only)."""
        try:
            pycro = self.shared_data.MILcore.MI() != MIL.MicroscopeInstance.MMCORE_PLUS
        except Exception:  # noqa: BLE001 -- no backend bound yet (tests, early startup)
            pycro = False
        save_format = None
        if not pycro and getattr(self, 'storage_folder', None):
            save_format = getattr(getattr(getattr(self.shared_data, 'config', None), 'mda_config', None),
                                  'mmcore_save_format', None)
        problems = plan_problems(getattr(self, 'mda_useq', None), pycromanager_backend=pycro,
                                 save_format=save_format)
        if getattr(self, 'arm_once', False) and getattr(self, 'mda_useq', None) is not None:
            from glados_pycromanager.Core.arm_once import arm_once_problems
            problems = problems + arm_once_problems(self.mda_useq)
        return problems

    def _showPlanSummary(self):
        """Refresh the loop table's counts and the summary / problem lines under it."""
        if not hasattr(self, 'loopOrderTable'):
            return
        plan = self.mda_useq
        try:
            if is_plan(plan):
                counts = {lvl.key: lvl.count for lvl in plan.levels()}
                summary = plan.describe()
            else:
                sizes = {str(getattr(k, 'value', k)): int(v) for k, v in plan.sizes.items()}
                counts = {k: sizes[k] for k in self.order if k in sizes}
                total = 1
                for value in counts.values():
                    total *= value
                chain = ' > '.join(f'{k}\u00d7{counts[k]}' for k in self.order if k in counts)
                frames = f"{total:,}".replace(',', '\u202f')
                summary = f"{chain} = {frames} frame{'s' if total != 1 else ''}" if chain else '1 frame'
        except Exception as exc:  # noqa: BLE001 -- a summary line must never break the panel
            logging.debug('Could not summarise the MDA plan: %s', exc)
            counts, summary = {}, ''
        self.loopOrderTable.set_counts(counts)
        self.planSummaryLabel.setText(summary)
        self.planProblemLabel.setText('\n'.join(self.plan_problems))
        self.planProblemLabel.setVisible(bool(self.plan_problems))

    def _refusePlanWithProblems(self):
        """True (after telling the user) when the current plan cannot be acquired."""
        # Re-checked here: the backend or save format may have changed since the rebuild.
        current = self._planProblems()
        problems = [p for p in self.plan_problems if p not in current] + current \
            if not is_plan(self.mda_useq) else current
        if not problems:
            return False
        message = 'This MDA cannot be acquired: ' + ' '.join(problems)
        logging.error(message)
        try:
            from napari.utils.notifications import show_warning
            show_warning(message)
        except Exception:  # noqa: BLE001 -- no napari (tests, headless)
            pass
        return True

    def scheduleMDAEventsUpdate(self):
        """Debounced entry point for every GUI-edit signal (T-H1).

        Restarts a single-shot MDA_EVENTS_DEBOUNCE_MS timer; the plan is rebuilt once
        the edits stop. During construction (`fully_started` False) it rebuilds
        synchronously, exactly as the signals did before, so a freshly built panel has
        its plan in place.
        """
        if not self.fully_started:
            self.get_MDA_events_from_GUI()
            return
        timer = getattr(self, '_mdaEventsUpdateTimer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(self.MDA_EVENTS_DEBOUNCE_MS)
            timer.timeout.connect(self.get_MDA_events_from_GUI)
            self._mdaEventsUpdateTimer = timer
        timer.start()

    def flushMDAEventsUpdate(self):
        """Run a pending debounced rebuild now; a no-op when nothing is pending.

        Connected to each QLineEdit's editingFinished, and called before anything
        reads self.mda to acquire, so the plan can never lag the widgets.
        """
        timer = getattr(self, '_mdaEventsUpdateTimer', None)
        if timer is not None and timer.isActive():
            self.get_MDA_events_from_GUI()

    def _scheduleMDAStateSave(self):
        timer = getattr(self, '_mdaStateSaveTimer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(self.MDA_STATE_SAVE_DEBOUNCE_MS)
            timer.timeout.connect(self._saveMDAStateNow)
            self._mdaStateSaveTimer = timer
        timer.start()

    def flushMDAStateSave(self):
        """Write a pending glados_state.json save now; a no-op when nothing is pending."""
        timer = getattr(self, '_mdaStateSaveTimer', None)
        if timer is not None and timer.isActive():
            timer.stop()
            self._saveMDAStateNow()

    def _saveMDAStateNow(self):
        #Store in appdata
        appdata_folder = appdirs.user_data_dir()#os.getenv('APPDATA')
        if appdata_folder is None:
            raise OSError("APPDATA environment variable not found")
        app_specific_folder = os.path.join(appdata_folder, 'Glados-PycroManager')
        os.makedirs(app_specific_folder, exist_ok=True)
        self.save_state_MDA(os.path.join(app_specific_folder, 'glados_state.json'))
    
    def setZStart(self):
        """
        Set the starting Z position based on the selected zstage.
        
        Args:
            None
        
        Returns:
            None
        """
        
        zstage = self.z_oneDstageDropdown.currentText()
        #zstage value limited to 2 decimal places:
        zstagePos = round(float(self.core.get_position(zstage)),2)
        self.z_startEntry.setText(str(zstagePos))
    
    def setZEnd(self):
        """
        Set the end position of the Z stage.
        
        Args:
            None
        
        Returns:
            None
        """
        
        zstage = self.z_oneDstageDropdown.currentText()
        #zstage value limited to 2 decimal places:
        zstagePos = round(float(self.core.get_position(zstage)),2)
        self.z_endEntry.setText(str(zstagePos))
        
    def _updateZStepLabels(self):
        """
        Refresh the labels next to the z nr-of-steps/step-distance entries
        with the value the *other* field would compute to, so the user can
        see e.g. how many steps a given step distance takes without having to
        switch the radio button. Mirrors the formulas in get_MDA_events_from_GUI.
        """
        try:
            z_start = float(self.z_startEntry.text()) if self.z_startEntry.text() != '' else None
            z_end = float(self.z_endEntry.text()) if self.z_endEntry.text() != '' else None
        except ValueError:
            z_start = None
            z_end = None

        #Step distance implied by the entered number of steps
        self.z_nrsteps_computedLabel.setText("")
        if z_start is not None and z_end is not None and self.z_nrsteps_entry.text() != '':
            try:
                nr_steps = int(self.z_nrsteps_entry.text())
                if nr_steps > 0:
                    step_distance = abs(z_end - z_start) / nr_steps
                    self.z_nrsteps_computedLabel.setText(f"({step_distance:.4g} /step)")
            except (ValueError, ZeroDivisionError):
                pass

        #Number of z-positions implied by the entered step distance.
        #useq's ZTopBottom.positions() is np.arange(bottom, top + step/2, step),
        #i.e. floor(range/step) + 1 positions -- the top is "encompassed" but not
        #always precisely visited when step does not divide the range evenly, so
        #this is floored (with a small epsilon so an exact division, e.g.
        #range=10/step=2, doesn't fall just under the next integer and get
        #floored down to one fewer position than it actually produces).
        self.z_stepdistance_computedLabel.setText("")
        if z_start is not None and z_end is not None and self.z_stepdistance_entry.text() != '':
            try:
                step_distance = float(self.z_stepdistance_entry.text())
                if step_distance != 0:
                    nr_steps = math.floor(abs(z_end - z_start) / abs(step_distance) + 1e-9) + 1
                    self.z_stepdistance_computedLabel.setText(f"({nr_steps} steps)")
            except (ValueError, ZeroDivisionError):
                pass

    def _zWaitForSettleConfigValue(self, mi):
        """The MDAConfig field backing the Z-settle checkbox for the given
        MicroscopeInstance (mmcore_wait_for_z_settle / pycromanager_wait_for_z_settle),
        or 'True' (the safe/no-op default) for a backend with no such lever."""
        if mi == MIL.MicroscopeInstance.MMCORE_PLUS:
            return getattr(self.shared_data.config.mda_config, 'mmcore_wait_for_z_settle', 'False')
        if mi == MIL.MicroscopeInstance.PYCROMANAGER_PYTHON:
            return getattr(self.shared_data.config.mda_config, 'pycromanager_wait_for_z_settle', 'False')
        return 'True'

    def _updateZSettleCheckboxForArmOnce(self, *_):
        """Arm-once never waits for Z: grey out the (global) Z-settle checkbox meanwhile."""
        box = getattr(self, 'z_waitForSettle_checkbox', None)
        arm = getattr(self, 'armOnceCheckbox', None)
        if box is None or arm is None:
            return
        if arm.isChecked():
            box.setEnabled(False)
            box.setToolTip("Not used with \"Arm camera once\": the camera stays armed and "
                           "Z moves between trigger blocks without waiting to settle.")
        else:
            box.setEnabled(getattr(self, '_zSettleEnabled', True))
            box.setToolTip(getattr(self, '_zSettleToolTip', ''))

    def _onZWaitForSettleToggled(self, checked):
        """
        Persist the backend-appropriate MDAConfig field and apply the change
        immediately so it takes effect for the next MDA without restarting
        the app. See GUI_napari.register_resilient_mmcore_mda_engine /
        register_resilient_pycromanager_python_engine.
        """
        try:
            mi = self.shared_data.MILcore.MI()
        except (AttributeError, RuntimeError) as exc:
            logging.warning('Could not determine backend for Z-settle toggle: %s', exc)
            return
        value = 'True' if checked else 'False'
        if mi == MIL.MicroscopeInstance.MMCORE_PLUS:
            self.shared_data.config.mda_config.mmcore_wait_for_z_settle = value
        elif mi == MIL.MicroscopeInstance.PYCROMANAGER_PYTHON:
            self.shared_data.config.mda_config.pycromanager_wait_for_z_settle = value
        else:
            logging.warning('Z-settle toggle has no effect on this backend (%s)', mi)
            return
        try:
            from glados_pycromanager.io.appdata import storeSharedData_GlobalData
            storeSharedData_GlobalData(self.shared_data)
        except Exception as exc:
            logging.warning('Could not persist Z-settle setting: %s', exc)
        try:
            if mi == MIL.MicroscopeInstance.MMCORE_PLUS:
                from glados_pycromanager.GUI.GUI_napari import register_resilient_mmcore_mda_engine
                register_resilient_mmcore_mda_engine(self.shared_data.MILcore.get_core(), self.shared_data)
            elif mi == MIL.MicroscopeInstance.PYCROMANAGER_PYTHON:
                from glados_pycromanager.GUI.GUI_napari import register_resilient_pycromanager_python_engine
                register_resilient_pycromanager_python_engine(self.shared_data)
        except Exception as exc:
            logging.warning('Could not apply Z-settle toggle to the running engine: %s', exc)

    #endregion
    
    #region Nodz-based
    def updateNodzVariables(self):
        """
        Update Nodz variables (variablesNodz) with current data.
        """
        if 'nodeInfo' in vars(self) and self.nodeInfo is not None:
            utils.updateNodzVariablesTime(self.nodeInfo)
            self.nodeInfo.variablesNodz['data']['data'] = self.data
            self.nodeInfo.variablesNodz['order']['data'] = self.order
            if 'n_frames_total' in self.nodeInfo.variablesNodz:
                self.nodeInfo.variablesNodz['loop_order']['data'] = list(getattr(self, 'loop_order', []) or [])
                self.nodeInfo.variablesNodz['n_frames_total']['data'] = plan_event_count(getattr(self, 'mda_useq', None))
            self.nodeInfo.variablesNodz['exposure_ms']['data'] = self.exposure_ms
            self.nodeInfo.variablesNodz['n_timepoints']['data'] = self.num_time_points
            self.nodeInfo.variablesNodz['time_interval_ms']['data'] = self.time_interval_s*1000 #type: ignore
            if self.GUI_show_xy == True and self.xy_positions is not None:
                self.nodeInfo.variablesNodz['xy_positions']['data'] = self.xy_positions
                self.nodeInfo.variablesNodz['n_xy_positions']['data'] = len(self.xy_positions) #type: ignore
            else:
                self.nodeInfo.variablesNodz['xy_positions']['data'] = None
                self.nodeInfo.variablesNodz['n_xy_positions']['data'] = None
            if self.GUI_show_z == True:
                self.nodeInfo.variablesNodz['z_positions']['data'] = [self.z_start, self.z_step, self.z_end]
                self.nodeInfo.variablesNodz['n_z_positions']['data'] = self.z_nr_steps
            else:
                self.nodeInfo.variablesNodz['z_positions']['data'] = None
                self.nodeInfo.variablesNodz['n_z_positions']['data'] = None
            if self.GUI_show_channel == True:
                self.nodeInfo.variablesNodz['channel_group']['data'] = self.channel_group
                self.nodeInfo.variablesNodz['channels']['data'] = self.channels
                self.nodeInfo.variablesNodz['n_channels']['data'] = len(self.channels) #type: ignore
            else:
                self.nodeInfo.variablesNodz['channel_group']['data'] = None
                self.nodeInfo.variablesNodz['channels']['data'] = None
                self.nodeInfo.variablesNodz['n_channels']['data'] = None
            if self.GUI_storage_enabled == True:
                #Update to the actually-stored path, falling back to the expected one.
                self.nodeInfo.variablesNodz['storage_path']['data'] = self._acquisition_storage_path()
            else:
                self.nodeInfo.variablesNodz['storage_path']['data'] = None
    #endregion