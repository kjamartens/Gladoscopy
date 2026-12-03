# 2026-12-03 — NDTiff datasets open in Fiji as hyperstacks

- **Asked:** port SIMController's `+gladosacq/fiji_hyperstack.m` into Gladoscopy, so every NDTiff
  MDA opens in Fiji as a correct ImageJ hyperstack. Written by Glados after the files are closed
  and before `mda.finished`, on by default, with the same on-disk format (MATLAB reads, skips and
  undoes it).
- **Done:** `glados_pycromanager/Core/fiji_hyperstack.py` (pure file I/O), called from the
  acquisition worker on both backends (`napariHandler._apply_fiji_hyperstack`). Setting
  `MDAConfig.fiji_hyperstack`; result in `<name>_metadata.json`, in `mda.finished` and as API
  capability `mda.fiji_hyperstack`.
- **Verified in real ImageJ 1.54p** (headless Fiji on this laptop): a patched `r1 > z > time`
  dataset opens with File > Open as **c=4 z=3 t=2**, every plane where its coordinates say,
  pixel size 0.1 µm, spacing 0.25 µm. A snake dataset is correct as a TIFF Virtual Stack. File >
  Open stops after 4 planes there, as the MATLAB note found.
- **Not verified:** a live MDA in the running app, and the Java backend.

![ImageJ readout of the two patched test datasets](img/2026-12-03_fiji-hyperstack-imagej.svg)
*Plane means read by an ImageJ 1.54p macro from two datasets written with `ndstorage` and patched
by the new module. Left: File > Open puts time on channels, z on slices and r1 on frames. Right:
the snake dataset in file order (z reversed for r1=1) and as the TIFF Virtual Stack shows it.*

## Details

### What the patch writes

![File layout before and after](img/2026-12-03_fiji-hyperstack-layout.svg)
*Everything up to `ndtiff_length` stays byte-identical except header bytes 4-7. The appended
description, rationals and IFD copies are what `undo_dataset` truncates away.*

The format rules (no `images=`, mapping by nesting, the `ndtiff_*` keys, the per-file rule for
split datasets) are in CLAUDE.md, *NDTiff as a Fiji hyperstack*. Two small departures from the
MATLAB code, neither of which changes the format:
- channel axes (string values, e.g. `"DAPI"`) are mapped to indices in order of first appearance;
  MATLAB rejects non-numeric axes;
- `spacing=` is written only when ImageJ's slice axis is the `z` axis. MATLAB writes the z step
  whenever slices > 1, which would label a time axis with a z step (e.g. `time > z`).

A re-run on a file that already carries `ndtiff_ifd0` undoes first, so it is byte-identical
(tested). A file that is a hyperstack without those keys (not undoable) is left alone.

### When it runs

![Order of the end-of-MDA steps](img/2026-12-03_fiji-hyperstack-timing.svg)
*The patch sits between closing the files and the metadata side-car, so the json records it, and
before `mdaacqdonefunction()`, which emits `mda_acq_done_signal` and so `mda.finished`.*

- Glados-written NDTiff: in `_end_glados_frame_pipeline`, after `_finish_ndtiff_store()`, when a
  store was open. That covers MMCORE_PLUS `ndtiff` saves and PR #29's pycromanager arm-once path
  (merged into this branch from `main`; the first version of this change called it inline in
  the MMCORE_PLUS branch).
- pycromanager (Python and Java): after `_run_pycromanager_mda` returns, on
  `acq.get_dataset().path`. `get_dataset()` used to be called there only with Store metadata on;
  it is now always called, in a `try`.
- Not on the worker's failure `finally` path: a failed run is never patched. A cancelled run
  usually has an incomplete grid and is skipped by the grid check.

### Reproduction / verification

- `main` moved twice during the session (PR #29 arm-once, PR #30 snake loops); both were merged
  into this branch. `test_glados_snake_plan_end_to_end` builds a real PR #30 `alternate=("z",)`
  plan and patches what Glados' coordinates produce: `index (virtual stack)`, z bottom -> top.
- `tests/test_fiji_hyperstack.py` (12 tests, ~10 s): plain `r1 > z > time` (pages read back with
  tifffile in chain order, calibration tags, index unchanged, ndstorage still reads every frame);
  snake z; one axis, dropped frame and 4 axes (skipped, files byte-identical); undo byte-exact and
  re-run idempotent; header/description keys; multi-file split into whole stacks (patched per
  file) and mid-plane (skipped), by monkeypatching `SingleNDTiffWriter.has_space_to_write`;
  `apply_after_mda` honours the setting and writes into the recorder summary; capability listed.
- Also run: `test_api_routes.py`, `test_mda_cancel_pycromanager.py`,
  `test_mmcore_ndtiff_saving.py` (not slow): 60 passed. Full suite not run (user's request).
- Fiji check: `C:\Users\...\Desktop\Fiji\fiji-windows-x64.exe --headless -batch check.ijm`. That
  launcher prints nothing to the console, so the macro writes with `File.append`. *Make Montage*
  produced nothing headless or in `-batch`, hence the diagram instead of a Fiji screenshot.

### Open items

- Run one real MDA per backend through the app (PyMMCorePlus demo, Python backend) and open the
  result in Fiji.
- Java backend: confirm AcqEngJ has released the `.tif` files when the `Acquisition` context
  exits. Otherwise the patch fails, which is logged and recorded as `failed: ...`.
- No GUI button to undo; it is `fiji_hyperstack.undo_dataset(folder)` (or MATLAB's `'Undo'`).
