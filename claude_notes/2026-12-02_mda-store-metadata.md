# 2026-12-02 — MDA "Store metadata" option (and follow-ups)

- **Asked:** a "store metadata" option like normal Micro-Manager, "which stores the frametime (in ns) of each frame, etc etc".
- **Finding:** Glados had no metadata setting, no side-car file and no device-state snapshot. Per-frame metadata reached disk only as
  far as each engine wrote it: PyMMCorePlus NDTiff got pymmcore-plus' frame dict plus a stub summary, OME-Zarr/TIFF kept almost
  nothing, and Java AcqEngJ writes its own tags that Glados never sees.
- **Decision (user, `AskUserQuestion`):** "Dataset + side-car files" (the recommended option): ns stamps inside the NDTiff frame
  metadata where Glados controls it, plus always `<acq>_metadata.json` and `<acq>_frames.csv`, so every backend and save format gets
  the same files.
- **Built:** `Core/acquisition_metadata.py`'s `AcquisitionMetadataRecorder` (`stamp` / `record` / `finish`); CLAUDE.md section "MDA
  plans with repeat loops, and Store metadata" has the final design. A "Store metadata" checkbox sits in the Storage bar, default on.
- **User corrections after the first delivery** (all fixed the same day, merged in PR #27 / commit `662950a`):
  1. Add the git commit next to the Glados version in the summary.
  2. Put the two files **inside** the MDA folder, not next to it (the user's screenshot showed them beside `test_1`).
  3. **Elapsed time looked wrong** (a spreadsheet screenshot showed it restarting at each z step).
- **Verified:** full suite 1702 passed. In the real app on PyMMCorePlus (demo) and the Python backend (`MMConfig_demo.cfg`): 195 rows
  for a 195-frame plan, stamps present in the NDTiff frame metadata, 13 devices in the property snapshot. Java and MATLAB not tested.

![Recorder hooks per backend](img/2026-12-02_metadata-recorder-flow.svg)
*Per backend, where `stamp` / `record` hook in, what ends up in the NDTiff frame metadata, which side-car files `finish()` writes, and the finish-time read-back used for Java and the Python `saved` path.*

![MDA panel with the Store metadata checkbox](img/2026-12-02_mda-loop-order_default.png)
*The Storage bar at the top of the MDA panel (Folder, File name, "Store metadata" ticked, Acquire). The option is on by default.*

## Details

### Design as planned
- The summary holds Glados version, backend, plan (`to_dict`), exposure, pixel size, ROI and a device-property snapshot. New
  `MIL.get_system_state_cache()` (`@_hardware_locked`, one call, three-way branch; the Java branch parses the Configuration's verbose
  dump because walking it costs three bridge round trips per property). Checked on the demo core (13 devices).
- Per-backend hooks in `napariGlados.py`:
  - PyMMCorePlus NDTiff: `stamp` + `record` in `grab_image_liveVis_PyMMCore` before `submit_ndtiff_frame`, and `open_ndtiff_store`
    takes the real summary instead of the stub.
  - Python backend `image_process_fn` path: stamp the dict before returning it (pycromanager stores it as returned).
  - Python `saved` path and Java: engine-written tags only; at finish the recorder reads each frame's tags back from the finished
    NDTiff (`fill_from_dataset`).
  - PyMMCorePlus OME formats: side-car files only (ome-writers drops extra tags).
- Honest limit, stated in the docs: `Glados_ReceivedTime_ns` is when Glados got the frame, not the exposure instant; camera/core tags
  are passed through unchanged and are the precise ones where an adapter sets them.
- Nothing is written for an unsaved run; `finish` is idempotent (it is also called from the worker's `finally`).
- `napariHandler._begin_metadata_recording` / `_finish_metadata_recording`; `shared_data._mdaStoreMetadata` and
  `shared_data.mdaMetadataPaths`. Any test that runs `_run_pycromanager_mda` / `MDA_acq_from_Node` on a `SimpleNamespace` needs
  `_begin_metadata_recording` on it.

### Follow-up 1: commit number
`glados_commit()` reads `.git` directly (HEAD, the ref file or `packed-refs`, worktree `.git` file / `commondir`) instead of running
`git`, so no console flashes under `gladosw`. It returns None outside a checkout. Summary key `glados_commit` sits right after
`glados_version`. Test: `test_the_summary_names_the_commit`.

### Follow-up 2: files inside the dataset folder
The plan had them as siblings ("an `.ome.tiff` is a file; dataset folders are not ours to add to"). The user wanted them in the
folder: `run_1/run_1_metadata.json`, `run_1/run_1_frames.csv`. `sidecar_paths` now decides folder-vs-file off the disk
(`os.path.isdir`), so it is only called at `finish`, once the dataset exists; an `.ome.tiff` still gets them next to it. The NDTiff
reader ignores the two extra files (checked by reopening). Docstrings, API route text, client docstrings and the panel tooltip
changed from "next to it" to "in its folder".

![Explorer showing metadata json and csv files next to the dataset folder test_1](img/2026-12-02_metadata-files-beside-folder.png)
*The user's screenshot that prompted this fix (the "before"): `test_1` is a folder, and `test_1_frames.csv` and `test_1_metadata.json` sit beside it, as does a second pair of files with a longer `cell_..._1_` prefix.*

![Before and after placement of the side-car files](img/2026-12-02_metadata-files-placement.svg)
*Beside the folder before, inside it now; a single-file `.ome.tiff` still gets its two files next to it.*

### Follow-up 3: the elapsed-time bug
The user's data showed `elapsed_time` restarting at every z step (28...118, then 31...122). Cause: the column held Micro-Manager's own
`ElapsedTime-ms` tag, which (like `ImageNumber`) restarts at every sequence acquisition, i.e. every hardware burst (each z step of a
z/t plan on PyMMCorePlus). Fix:
- `_fill_elapsed_times` at `finish` computes `elapsed_time_ns` / `_ms` from `TimeReceivedByCore` relative to the earliest frame (that
  tag was already correct in the user's file). Frame 10 of the user's run: ~200.8 ms instead of 31.
- The raw tag is kept in a new `mm_elapsed_time_ms` column; the summary's `elapsed_time_source` says which source was used (the MM tag
  is only a fallback when no frame has a core time).
- `image_number` was left alone (MM's own counter; `frame` is the continuous one); the docs now say it restarts per burst.
- Files already recorded keep the old columns.
Test: `test_acquisition_metadata.py::test_elapsed_time_runs_across_bursts`.

![Elapsed time restarting at every burst versus continuous from TimeReceivedByCore](img/2026-12-02_elapsed-time-bug.svg)
*Schematic of the bug: Micro-Manager's `ElapsedTime-ms` (red) restarts at every burst (28...118, then 31...122), while elapsed time from `TimeReceivedByCore` (green) keeps running (frame 10: 200.8 ms instead of 31). Only the end values and frame 10 come from the user's file; the points between are interpolated.*

### Tests
- New `test_acquisition_metadata.py` (stamp/record/finish, folder-vs-file side-car paths, `read_sidecars`, elapsed time, commit) and the
  slow `test_mda_repeats_metadata_demo.py` (demo camera, `r1 > z > t` end to end: repeat axis in the NDTiff, stamps in frame metadata,
  device properties in the summary, both files with one row per frame). Three early expectation errors in the new tests (rows from
  `read_sidecars` are lists, numeric formatting, an engine-tag read-back) were test bugs, not code bugs.
- API: `GET /mda/last/metadata` (`?frames=true`), `store_metadata` on `POST /mda`, `metadata_path` on `mda.finished`
  (`test_api_routes.py`, `test_api_glados_hooks.py`).

### Open items
- **Java backend untested**: the finalisation read-back is covered only by a unit test against a real `NDTiffDataset`.
- **MATLAB client** (`runMda` name-value options, `lastAcquisitionMetadata`) never run (no MATLAB on the machine).
- No ns timestamp can be written into OME-Zarr/OME-TIFF frames; those formats only get the side-car files.
