# 2026-12-03 — Arm-once MDA for externally triggered z-stacks

- **Asked:** fast `r1 > z > t` MDAs (0.75 ms frames, external DAQ trigger, 5 × 7 × 13) "crash" or
  lose frames, while 10k-frame t-only runs work. The user suspected the z-settle wait, wanted it
  exposed via the API, and wanted to know what to tell the MATLAB agent.
- **Not the cause:** the z-settle wait. `mmcore_wait_for_z_settle` was already `False` on the rig.
- **Cause:** every engine re-arms the camera **per z-plane** (one sequence acquisition per burst).
  The camera is deaf from a block's last trigger until the next `startSequenceAcquisition`. That
  gap was **60–137 ms**, against DAQ z-gaps of 120–140 ms. Missed block starts mislabel every later
  frame without any warning, and the last burst waits 60 s (`timeout_first_frame`): the "stuck".
- **Fix (the user chose the structural one):** arm the camera **once** for the whole plan and change
  Z / XY / channel between blocks while it stays armed. It covers PyMMCorePlus and both
  pycromanager backends, behind a panel checkbox and `arm_once` on `POST /mda`. Plans with any
  interval are refused (the user's decision).
- **Verified:** on the demo cores (PyMMCorePlus, and pycromanager Python with `MMConfig_demo.cfg`),
  a 24-frame `r1 > z > t` plan makes **1** `startSequenceAcquisition` call instead of 6, delivers
  24/24 frames with the right axes, and shows max transition lag 0. **Not** run on the rig yet.
  Java is untested.

![Before / after timeline](img/2026-12-03_arm-once-timeline.svg)
*Schematic, not to scale. Top: today, the camera stops and re-arms per z-plane, and the pulses
that land in that window are lost (red); the window measured 60–137 ms on the rig. Bottom: arm-once
keeps the camera armed and only moves Z between blocks.*

## Details

### Diagnosis (rig data, previous part of this session)

- PVCAM `TimeStampBOF` vs the DAQ waveform in `daq_events.json`: re-arm ≈ 48 ms median setup + arm,
  plus 15–85 ms to pop the backlog. The pop lag is GIL contention with the zarr (~9 ms Python per
  frame), NDTiff and display threads.
- A "392 frames" dataset was a red herring: Glados was killed while stuck, and NDTiff's buffered
  index lost its tail.
- Cancel did not help either: nothing checked it while the engine waited for a burst.

### Changes

![Code paths](img/2026-12-03_arm-once-paths.svg)
*Both backends end in the same Qt-free loop. pycromanager bypasses `Acquisition` and feeds the
PyMMCorePlus frame pipeline.*

- `Core/arm_once.py` (new):
  - `ArmOnceSchedule` (blocks of equal `HardwareState`) and `arm_once_problems(plan)`;
  - `run_arm_once` (one `start(N)`; a transition once `popped + remaining` reaches a block start;
    cancel and trigger-timeout handling);
  - `MILArmOnceHardware` and `frame_metadata`.
- `GUI/GUI_napari.py`: `ArmOnceEvent`, `_MMCoreArmOnceHardware`, and an arm-once branch in
  `ArmedPublishingMDAEngine` (`event_iterator`, `setup_event`, `exec_event`).
- `GUI/napariGlados.py`:
  - `_run_arm_once_mda`;
  - `_begin_glados_frame_pipeline` / `_end_glados_frame_pipeline`, factored out of the
    PyMMCorePlus branch;
  - `_camera_dtype` / `_open_ndtiff_store` now go through `MIL.get_bytes_per_pixel()`, so
    pycromanager cores no longer fall back to uint16;
  - `mmcore_output_path(fmt=)`.
- MIL: `start_sequence_acquisition`, `get_bytes_per_pixel`, `get_number_of_camera_channels`.
- `MDAGlados`:
  - `start_mda(arm_once=, trigger_timeout_s=)`; the Nodz path; `_reset_mda_cancel_state`;
  - `_planProblems`;
  - `armOnceCheckbox`, which greys out the Z-settle box;
  - restore sites in `napariGlados`, `Analysis_dockWidgets` and `FlowChart_dockWidgets`.
- Settings, API, clients and metadata:
  - hidden `MDAConfig.arm_once_trigger_timeout_s` (60);
  - API: `MdaBody.arm_once` / `trigger_timeout_s`, capability `mda.arm_once`, `arm_once` in
    `mda.started`;
  - clients: Python `run_mda`, MATLAB `runMda` (`'arm_once'`, `'trigger_timeout_s'`), console
    checkbox;
  - metadata summary: `arm_once`, `arm_once_blocks`.

![Storage section](img/2026-12-03_arm-once-storage-checkbox.png)
*The new checkbox in the Storage section (offscreen grab of the panel with a mocked core).*

![Refused plan](img/2026-12-03_arm-once-refused-interval.png)
*Arm-once on with a Time interval: the loop-order section reports the problem, and Acquire is
refused.*

![Z section](img/2026-12-03_arm-once-z-settle-greyed.png)
*With arm-once on, "Wait for Z to settle" is greyed out (arm-once never waits).*

### Tests

- `test_arm_once_schedule.py`: blocks, refusals and metadata shape.
- `test_arm_once_loop.py`: a scripted fake camera. A transition happens before the backlog is
  popped; cancel, timeout, early stop, failed transition, and the MIL adapter are covered.
- `test_arm_once_real_cores.py` (slow):
  - the demo-core PyMMCorePlus run, against the stock engine's 6 starts;
  - pycromanager Python in a subprocess, writing an NDTiff with axes `r1/z/time`.
- Additions to `test_api_routes.py` and `test_mda_loop_order_ui.py`.
- `test_mda_zarr_store_creation.py` (MIL dtype) and `test_mda_events_debounce.py` (debounced
  connection count 19 → 20) were adjusted.

### Open items

- Rig run (5 × 7 × 13, z-gap 120 ms, `arm_once: true`): expect 455/455, and that every block's
  host-time start matches the DAQ block start. Then lower the z-gap to find the real floor, which
  is now the Z move.
- Java backend: same code path, no Micro-Manager GUI available here to test.
- Nothing committed (branch `feat/mda-arm-once`).
