# 2026-12-01 — Failed/stopped MDA closed the app; MDA time slider stuck at the previous MDA's size

Two requests in one session, both fixed and committed on `feat/external-api` (later merged to `main` via PR #25).

![Exception path of a failing MDA worker: PyQt5 abort before, logged exception after](img/2026-12-01_mda-failure-exception-path.svg)
*Figure 1: the failed MDA closed the app because nothing caught the exception in the Qt slot; the installed hook logs it instead.*

## 1. "Gladoscopy often crashes with this if too much is going on"

- **Asked:** the user pasted the microscope's log: `MDA layer 'MDA' ready: (10400, 200, 200)`, `Attempting to stop MDA`
  1 s later, then `IndexError: Circular buffer is empty` -> `Exception: Expected images did not arrive in circular
  buffer` (pycromanager Python-backend engine), `MDA acquisition failed or was refused`, and the log just stops.
- **What actually killed the app:** not the traceback. The MDA worker's exception reached the GUI thread through napari's
  `@thread_worker` with no `errored` handler connected (superqt's default `reraise`), and PyQt5 then aborts the process
  (exit 127, `WARNING: Traceback ...`, nothing in the Glados log). `observability/exception_hook.py`
  (`install_exception_hooks`, written in Phase 10.13) was never called anywhere.
- **Fix:**
  - `GUI_napari.main()` now calls `install_exception_hooks()` right after `set_up_logger()`; an uncaught exception is
    logged as "Uncaught exception" and the app lives.
  - `run_MILCoreAcquisition_worker` (`napariGlados.py`) catches and logs its own exceptions (its `finally` still reports
    a failed MDA). Pycromanager MDA is now run through `napariHandler._run_pycromanager_mda`: it reads `_mdaModeParams`
    before constructing the `Acquisition`, skips `acquire()` if a cancel is already flagged, and once a cancel is flagged
    logs an engine exception as a cancel (warning) instead of a failure.
  - `MDAGlados.cancel_mda` sets `_mdaCancelRequested`, then `acq.abort()` **and** `acq.mark_finished()`; every MDA start
    site calls `_reset_mda_cancel_state`.
  - See CLAUDE.md, "Stopping a pycromanager-backend MDA" and "An exception escaping a Qt slot kills the app".

![Stop sequence: abort clears the end sentinel, cancel_mda also calls mark_finished](img/2026-12-01_mda-cancel-abort-sentinel.svg)
*Figure 2: a Stop before the event thread took the end sentinel hung await_completion(); cancel_mda now also calls mark_finished().*

- **Reproduced (not just reasoned):**
  - Pycromanager Python backend + `MMConfig_demo.cfg` in a bare script: stopping the camera sequence directly gives the
    user's exact error; `acq.abort()` within the first ~0.1 s (pycromanager still merging the 10400 events) **hangs
    forever**, because `abort()` clears the event queue including the end sentinel.
  - A throwaway second Glados instance (demo camera, `--api`, `--allow-second-instance`) driven over the API with several
    cancel timings: the 4th cancel (0.5 s in) hit "MDA acquisition ended abnormally" and the process exited with 127.
    A standalone napari `thread_worker` that raises: dies without the hook, "STILL ALIVE" with it.
- **Verified after the fix:** Stop at 0, 0.05, 0.2, 0.5 and 1.5 s plus the user's error case (camera stopped under the
  engine) all end as a clean cancel on the real engine; an uncancelled 200-frame run still records all 200 frames.
- **Tests:** new `tests/test_mda_cancel_pycromanager.py` (9 tests, incl.
  `test_a_raising_thread_worker_kills_the_app_unless_the_hook_is_installed`,
  `test_engine_error_after_a_cancel_ends_as_a_cancel`, `test_engine_error_without_a_cancel_is_a_real_failure`).
  54 targeted tests and a 341-test subset passed. The full suite was **not** run (the user's microscope session was
  running on the same machine).
- **Commit:** `edbec3c` on `feat/external-api`, **one commit together with the (previously uncommitted) external control
  API work**, because both touched the same files and splitting meant hand-staging hunks.

## 2. "when changing from 4k to 10k frames, the MDA shown in napari still only shows 4k"

Follow-up to `2026-11-26_repeated-mda-stale-view.md` (the layer re-point / fresh-store work).

- **Cause:** napari 0.7.0 under `NAPARI_ASYNC=1`. `Layer.refresh()` only emits `events.reload` and leaves the layer's
  cached `extent` stale until the async slice lands, but `layer.data = x` fires `events.data` ->
  `ViewerModel._on_layers_change` -> `dims.range` immediately, computed from that stale extent. Nothing recomputes it
  afterwards, so the layer held 10400 frames while the slider ended at 4000. A bare `ViewerModel` did **not** reproduce
  it (sync slicer clears the extent first), which is why the first isolated attempt "looked correct".

![Stale dims range: layer holds 10400 frames, slider ends at 4000, before and after the extent patch](img/2026-12-01_stale-dims-slider-extent.svg)
*Figure 3: before, dims.range came from a stale cached extent (4000 frames); the patch clears the extent before the data event fires.*

- **Reproduced in the app:** demo camera, `--api`, plan sizes 40 then 104 frames: layer shape `[104,...]` but
  `/napari/dims` nsteps stuck at `[40,...]`.
- **Fix:** `glados_pycromanager/GUI/napari_extent_patch.py`, `install_extent_patch()` wraps `Layer._update_dims` (every
  layer type's data setter goes through it) to call `Layer._clear_extent()` first. Installed next to
  `install_layer_list_patches()` in `napariHelperFunctions.InitateNapariUI` and in `_dock_widget.MainWidget`. Also covers
  album growth, live ROI changes, RT layers and the API. See CLAUDE.md, "Resizing a layer by assignment needs
  `GUI/napari_extent_patch.py`".
- **Verified after the fix, in the app:** 40 -> 104 -> 25 frames each gave a slider of the right length; frames 39, 40,
  100, 103 of the 104-frame layer hold real data.
- **Tests:** `tests/test_napari_extent_patch.py`, 7 tests, forcing the viewer's slicer async like the app does. The
  unpatched case reproduces the stale 40-step slider and also pins napari's behaviour, so an upstream fix fails it
  loudly. 547 related tests (`-m "not slow"`: extent patch, fast image layer, layer-list, MDA/napari files) passed; full
  suite not run.
- **Commit:** `c5c1425` "fix(display): dims sliders follow a layer whose data changes size" on `feat/external-api`.

## Details

### Open items
- The root cause of the camera stopping before Stop took effect at 15:51:24 on the user's rig was **not found**; the log
  has no line pointing to it. It now ends as a cancel instead of a crash. (That log also showed the SMLM z-focus lock node
  moving the stage during live mode earlier; nothing tied it to the failure.)
- Every cancelled Python-backend MDA still logs a harmless "Backfilling MDA layer MDA failed" traceback (backfill reads
  frames that were never acquired).
- Live-mode-on-then-MDA was checked as a suspect (0.2 s sleep before starting) and ruled out, since live was off in the
  user's log.
- Java backend untested; neither fix was present in the user's microscope checkout
  (`C:\Programs\tudelft-anaconda\Github\Gladoscopy`) at the end of the session.
- For repro, two extra Glados instances ran briefly on the user's machine (separate demo camera, own process); they wrote
  their own logs and `api_runtime.json` into the shared AppData folder.
