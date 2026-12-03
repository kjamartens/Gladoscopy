# 2026-12-02 — External API on the PyMMCorePlus backend: `/mda/last` 500 and zero exposure/pixel size

- **Asked:** "The external API doesn't work with pymmcoreplus backend. Investigate and fix." No symptom given.
- **Not reproduced on the bundled demo:** `--auto-demo --api-port 8799` passed everything I tried. Reproduced on the
  user's own PyMMCorePlus instance (real camera, port 8765) after the user started it and sent a screenshot.

![Glados start dialog with PyMMCore+ backend and a real hardware .cfg selected](img/2026-12-02_start-dialog_pymmcoreplus-real-config.png)
*Figure 1: the user's start dialog for the instance where both bugs showed up: backend PyMMCore+, MicroManager path C:/Program Files/Micro-Manager-2.0, a real-hardware config (Kinetix_XYZ.cfg), buffer 4096 MB. This is the setup, not the bug itself.*

- **Bug 1 (reproduced on the user's instance):** `GET /api/v1/mda/last` was HTTP 500 after any MDA that saved to disk.
  `NDTiffDataset.axes` values are `sortedcontainers.SortedSet`s, which the `set`/`list` check in
  `api/ops/acquisition.py` missed. NDTiff is the `MMCORE_PLUS` default save format, so it showed up there first.
  Fix: `_axis_values` returns a sorted list (numeric order for numbers).

![NDTiff axes SortedSet causing HTTP 500 on GET /mda/last](img/2026-12-02_ndtiff-axes-sortedset-500.svg)
*Figure 2: Bug 1. The SortedSet axes value slipped past the set/list check and the response failed with a 500; _axis_values now always returns a sorted list.*

- **Bug 2 (verified on the demo core and from the frame metadata, not on the real camera):** `/exposure` and
  `/pixel-size` read `0.0` while the frame metadata said `0.07786`. `GUI_napari` called `set_core(CMMCorePlus(...))`
  *before* `loadSystemConfiguration`. `set_core` fires the `Shared_data` hardware-mirror callback, which reads
  exposure/pixel size/ROI through MIL, and MIL caches them. With no camera yet, the zeros stuck (napari also logged
  "Pixel size in MM set to 1"). Fix: load the config first, bind after, at both `CMMCorePlus` construction sites.

![PyMMCorePlus launch order: set_core before versus after loadSystemConfiguration](img/2026-12-02_pymmcoreplus-bind-order.svg)
*Figure 3: Bug 2. Binding the core to MIL before the config is loaded cached zeros; loading first fills the caches with real values.*

- **Tests:** 289 passed in 39.8 s (`-m "not slow" -k "api or hardware_mirror or startup or mil or mmcore"`), later 28 passed
  for the touched files. Not the whole suite.
- **Shipped:** commit `e9df596` on `fix/pint-cache-per-install`, PR #26 to `main` (merged as `6f8df9c`). CLAUDE.md
  has the note under External API ("Two PyMMCorePlus/saved-MDA bugs").

## Details

### Diagnosis path
- Read `api/context.py`, `api/ops/hardware.py`, `api/runtime.py`, `api/server.py`, `GUI_napari._start_external_api`
  before touching the app.
- First launch attempts were blocked: a second launch hit the single-instance check ("already running"), and the
  next one stalled before the napari viewer. Cause was the stale pint unit cache (`FileNotFoundError` under
  `...\pint\default_en.txt\constants_en.txt`), because the checkout had moved from `fix/pint-cache-per-install` to
  `feat/mda-repeats-metadata`. Worked around with a scratchpad launcher and a throwaway pint cache, not by touching the
  user's cache. The stuck processes were stopped.
- Demo sweep through the `GladosClient` and curl: snap, live on/off, exposure (also while live), ROI set/clear, XY/Z
  moves, config groups, device properties, napari layers, plain MDAs with z and channels, RT activate/deactivate,
  recipe load. All OK. Two sweeps were killed before finishing. Saving, cancelling an MDA and the events stream were
  not covered on the demo.
- The only oddity on the demo was exposure/pixel size `0.0` before the first exposure write; it was parked as
  unexplained until the user's instance showed the same zeros with a real pixel size in the frame metadata.
- User asked to switch back to the old branch first (`git checkout fix/pint-cache-per-install`, tree was clean), then to
  start Glados with the real camera. On that instance reads, snap, live and a 20-frame time-lapse MDA worked. The MDA
  *saved* (NDTiff) and `GET /mda/last` then returned 500. That was confirmed against an `NDTiffDataset` read from disk
  (`type(d.axes)`, `SortedSet`).

### Changes
- `glados_pycromanager/api/ops/acquisition.py`: `_axis_values` (any non-string iterable becomes a sorted list).
- `glados_pycromanager/GUI/GUI_napari.py`: both PyMMCorePlus launch paths (CLI/`--auto-demo` and start dialog) now do
  `loadSystemConfiguration` then `MILcore.set_core(mmc)`.
- `CLAUDE.md`: note added.

### Tests
- `tests/test_api_routes.py::test_last_acquisition_reports_ndtiff_axes_as_json`: fails on the stashed (unfixed) code,
  passes with the fix (checked by `git stash` round trip).
- `tests/test_mmcore_bind_after_config_load.py` (2 tests): pins the order at both sites in the source and shows the
  zero-caching on the demo core. A standalone MIL test showed no difference, which is what pointed at the
  `Shared_data` mirror rather than MIL's own caches.

### Git / PR
- Briefly tried a separate `fix/api-pixel-size-ndtiff-axes` branch off `origin/main` to keep the PR focused; the user
  wanted the pint fix to ship in the same PR, so that branch was deleted and the work went on `fix/pint-cache-per-install`.
- The pint commit `0b81c8b` had not been pushed or PR'd before, so PR #26 carries both commits.

### Open items
- Not retested on the real camera after the fix; the user has to restart Glados from the branch and check
  `/pixel-size` (about 0.0779) and `/mda/last` after a saved MDA.
- No `CHANGELOG.md` entry for these two fixes.
- The user's original failure was never described, so the 500 is the only error actually reproduced. Same `SortedSet`
  bug would hit any backend saving NDTiff. Follow-up the same day: externally triggered MDAs hanging on this backend
  (see `2026-12-02_api-mda-armed-event.md`).
