# 2026-12-02 — `mda.armed` event for hardware-triggered MDAs (MATLAB client)

- **Asked (committed straight to `main`):** an external client (MATLAB) must know when an MDA's camera is armed and
  waiting for hardware triggers, since an earlier trigger is lost. Clients waited for the MDA napari layer, which
  PycroManager creates at MDA start but PyMMCorePlus only on the first frame. So an externally triggered MDA hung
  (log 2026-12-02 14:49: "Expected 130, got 0"). Spec: publish `mda.armed` once per MDA, payload
  `{id, layer_name, save_path_expected, n_images_expected}`, via the same `publish(shared_data, 'mda', ...)` as
  `mda.started`; build the plan-shaped MDA layer at sequence start on PyMMCorePlus; tests for both backends; docs.

![Externally triggered MDA hang before and the mda.armed fix after](img/2026-12-02_mda-armed-hang-before-after.svg)
*Figure 1: before, client and camera waited on each other (layer only appears on the first frame, which needs a trigger); now the client waits for mda.armed.*

- **Done:** event on PyMMCorePlus and both pycromanager engines; named plan-shaped layer built before `run_mda()` on
  PyMMCorePlus; docs, client docs, CHANGELOG, CLAUDE.md ("`mda.armed`" bullet in the External API section).
- **Commit:** `8cae9dd` "feat(api): mda.armed event when the camera is ready for hardware triggers" (11 files,
  +782/-16), made on `main` when asked, not pushed. It is also reachable from `feat/mda-repeats-metadata`.
- **Tests:** new `tests/test_api_mda_armed.py`, 22 passed, including the slow demo-core runs. Non-slow suite 1614 passed.
- **Not verified:** nothing run on real hardware or against a real MATLAB client, so the trigger hang is not confirmed fixed.

## Details

### Design (see CLAUDE.md for the full rules)
- `glados_pycromanager/api/mda_armed.py`: `begin_mda_run` assigns `_mdaRunId` (the API's `acquisition_id`) and clears
  the expected save path/image count; `prepare_expected` computes them (only when the API is on). `mda.started` now
  also carries `id`. Called from `MDAGlados.start_mda` and the Nodz acquisition path.
- **PyMMCorePlus:** `GUI_napari._build_armed_publishing_mda_engine_class` wraps whichever engine
  `register_resilient_mmcore_mda_engine` picks. `post_sequence_started` (right after `startSequenceAcquisition`) or
  `exec_single_event` (before the first `snapImage`) publishes once per `setup_sequence`, only while `mdaMode`.
  Found the hooks by reading pymmcore-plus `_engine.py`.
- **PycroManager (Python and Java):** read `acq_eng_py/internal/engine.py` and `acq_notification.py`; the Python
  engine has no post-arm hook, and AcqEngJ's notifications are pre-arm and asynchronous. So
  `_run_pycromanager_mda` starts `watch_pycromanager_armed`, polling `is_sequence_running()` / the latest-frame
  counter, with a 30 s fallback (logged as a warning).

![Timeline of where mda.armed is published per backend and when an external trigger is safe](img/2026-12-02_mda-armed-timeline-per-backend.svg)
*Figure 2: PyMMCorePlus publishes from an engine hook right after arming; pycromanager polls, so its event is a confirmation (or the 30 s fallback), not a hook.*

- **Named layer on PyMMCorePlus (a late request in the spec):** `_precreate_mda_layer(..., wait=True)` called by the
  worker after `_preinit_mda_zarr` and before `run_mda()`; builds inline through the napari bridge with
  `_build_mda_layer(wait_for_writer=False)`. No frame exists yet, so napari cannot read a chunk mid-write, and it does
  not wait on a writer's first write (that would block the GUI thread for an externally triggered MDA). The Acquire-click
  call (`wait=False`) still skips PyMMCorePlus.

### Tests
- Engine hook on the demo core (real pymmcore-plus), the watcher against a fake core, layer build against a fake bridge.
- One test failure on the way: the fake bridge's `submit` did not accept the `timeout` kwarg the real one takes
  (the layer was logged "not pre-created"); fixed in the test fake, not the code.

### Deliberate limitations (also in the docs' "Hardware-triggered MDAs" section)
- **First burst only.** A z-stack with several hardware bursts publishes once; a free-running trigger generator can
  still lose pulses between bursts (the known deaf window, see the z-settle notes in CLAUDE.md).

![Limitation: mda.armed is published once, not per hardware burst](img/2026-12-02_mda-armed-first-burst-only.svg)
*Figure 3: with several hardware bursts (one per z-step) the event marks only the first; pulses in the z-move gaps can still be lost.*

- Not published for live mode's legacy 999-frame MDA, which runs on the same engine (gated on `mdaMode`).
- **Weakest spot, pycromanager:** a plan that snaps one image per event never reports a running sequence, so the event
  waits for the first frame or the 30 s fallback.
- The Java backend has not been run (no Micro-Manager on the dev machine).

### Open items
- Run an externally triggered z/t MDA on the real PyMMCorePlus rig and confirm `mda.armed` arrives before the first
  trigger and the hang is gone.
- Per-burst arming (one event per z-step) is not implemented.
- The commit was made on `main`, unpushed, with a `feat/mda-repeats-metadata` branch built on top of it.
