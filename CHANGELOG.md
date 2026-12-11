# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
There are no tagged releases yet; `main` is the current version.

## [Unreleased]

Changes since May 2026. Design notes and per-step decisions from this period are archived in
`docs/plans/`.

### Added

- **Conditional node parameters**: a node's kwarg can be a dropdown (`choices`), can show only
  while another kwarg has a given value (`visible_if`), and can restart a running RT analysis
  when changed (`restart_on_change`). Works in the Controls dock, the Nodz node dialogs and the
  web console. See *Developer → Node parameters*, section 5.
- **Help button** in the Controls dock's real-time analysis section: shows the node's Markdown
  help file (`<Module>.md` next to its script), or an About page from its metadata.
- **One `pSMLM live` node** replaces `pSMLM_live` ("pSMLM live + SR") and
  `pSMLM_live_precision` ("pSMLM live + NeNA/FRC"): switches for the localization overlay, the
  SR render and the NeNA/FRC readout, each showing its settings only while on; a detection
  dropdown (B-spline wavelet / raw threshold) and an FRC smoothing choice. Saved settings of
  the removed `pSMLM_live_precision` are dropped.
- **AIM drift correction for the pSMLM live SR render** (`aimDrift`, XY only): adaptive
  intersection maximization (Ma et al. 2024), adapted from Picasso and made incremental, so the
  render is drift corrected while the acquisition runs. The reference grows with every
  matched segment; each search is centred on where the drift is heading and widens when the
  best shift lies on its edge, so drift faster than the search radius is still followed.
  Defaults: 50 nm intersection distance, 500 nm search radius. An optional chance test
  (`aimMinSigma`) leaves data AIM cannot match uncorrected rather than smeared. With AIM on,
  NeNA/FRC are computed from the drift-corrected localizations too. A `debugInfo` switch shows
  what the SR render and AIM receive and do. The pSMLM live SR render now also
  includes every analysed frame, not only those the overlay drew (new node hook
  `snapshot_received`). `visible_if` accepts a list of conditions (OR).
- **NDTiff acquisitions open in Fiji as hyperstacks**: after an MDA saved as NDTiff, Glados
  makes each `.tif` an ImageJ hyperstack (axes as sliders, pixel size and Z step set), without
  changing the pixels, the metadata or `NDTiff.index`, and reversibly. On by default; see
  *User guide → Multi-D acquisition → Opening an NDTiff acquisition in Fiji*. API capability
  `mda.fiji_hyperstack`; `mda.finished` carries the outcome.
- **Alternating ("snake") loops** in Multi-D acquisition: a loop can reverse direction on every
  other pass of the loops around it, e.g. a z-stack that goes bottom-top, top-bottom, ... between
  repeats, with no move at a turnaround. Indices still name the position, so the data and the
  frames table are unchanged apart from the order. A **Snake** column in the loop-order table,
  `alternate` on `POST /mda` (capability `mda.alternate`; Python, MATLAB clients), stored in
  `<name>_metadata.json` as `plan.alternate`. Works with arm-once.
- **Arm camera once (external trigger)** for Multi-D acquisition: the whole plan runs as one
  camera sequence, and Z / XY / channel change between trigger blocks while the camera stays
  armed. Without it, every backend re-armed the camera per z-plane, and a free-running trigger
  (e.g. a DAQ waveform) lost the pulses that fell in that 60–140 ms gap. The frames were then
  silently mislabelled, and the run hung for 60 s waiting for its last block. All three backends.
  It is a checkbox in the Storage section and `arm_once` on `POST /mda` (Python, MATLAB and web
  clients).
- **Repeat loops in Multi-D acquisition**: the order dropdown is now a **Loop order** table in
  which you can add any number of counted repeats and place them anywhere among the dimensions,
  for example "the z-stack 10 times at each position, the tour of positions 3 times". Each repeat
  is an axis of the data (a napari slider, an NDTiff axis) and can have an interval. Works on all
  three backends; see *User guide → Multi-D acquisition → Loop order and repeats* for the two
  limits on intervals. On the External API: `repeats` and `loop_order` on `POST /mda`.

- **Store metadata** option for saved acquisitions (on by default): `<name>_metadata.json` (plan,
  hardware state, Glados version and commit, every device property) and `<name>_frames.csv` (one
  row per frame with its axes and nanosecond timestamps) in the acquisition's folder, plus the timestamps in each NDTiff frame's own
  metadata. On the External API: `store_metadata` on `POST /mda`, and `GET /mda/last/metadata`.

- **External control API**: drive a running Glados from Python, MATLAB or a web page.
  HTTP + WebSocket on `127.0.0.1:8765` (`--api`, or Advanced settings → *External API: enable*):
  hardware, live mode, MDAs (useq-schema), image data, autonomous recipes, real-time analysis,
  napari layers and signals in; pushed events and frames out. Ships a Python client, a MATLAB
  client (`clients/matlab`), a JS client and a web test console at `/` that covers every
  endpoint. See *Developer guide → External API*.

- **`mda.armed` event** on the External API stream, published once per MDA when the camera is ready
  for hardware triggers (payload `{id, layer_name, save_path_expected, n_images_expected}`), on all
  backends. On PyMMCorePlus the named MDA layer is now also created before the acquisition starts, as
  on PycroManager. See *Developer guide → External API → Hardware-triggered MDAs*.

- **One-click Windows install and launch**: `install_windows.bat` sets up a `.venv` with
  [uv](https://docs.astral.sh/uv/) (Python 3.13 included, no conda), Start Menu shortcuts
  ("Glados", "last setup", "debug console"), a console-less `gladosw` launcher, a startup splash, a
  single running instance per user, `--last` and `--auto-demo` start options, and a readable
  "could not start" dialog with the log.
- **Microscope service**: one owner thread for all microscope access, with a priority queue, so
  hardware calls no longer block the GUI.
- **Live mode from a continuous sequence acquisition** instead of a long MDA, with a selectable
  pull policy.
- **Configurations**: device property browser, config group/preset editor (Micro-Manager's own
  methodology), read-only groups, automatic refresh, and the active preset shown in dropdowns.
- **Controls dock redesign**: a shared layout toolkit (theme, sections, responsive grid), an XY
  stage dial, compact Stages and Configurations, and a new Real-time analysis panel where several
  methods run side by side.
- **Real-time analysis**: subprocess isolation by default (`__runInSubprocess__` /
  `__needsLiveCore__`), a pre-warmed worker pool, several napari layers per node, overlays drawn
  against the frame they belong to, and replay of results while scrolling a finished acquisition.
  New nodes: `pSMLM_live`, `pSMLM_live_precision` (live NeNA/FRC), SIM phase check.
- **Storage**: pymmcore-plus acquisitions are saved (NDTiff by default, or OME-TIFF/OME-Zarr),
  written from a dedicated thread.
- **MDA**: "Wait for Z to settle" toggle (fixes lost external triggers during z-stacks), live
  step count/distance next to the Z fields, a stalled camera burst no longer aborts the
  acquisition.
- **Autonomous microscopy**: node functions are dispatched through a registry
  (`@register("Module.Function")`) instead of `eval`; *Plugins → Reload Glados Custom Nodes*;
  four example recipes for a simulated SMLM microscope in `ExampleRecipes/`.
- **Slack settings…** dialog; credentials are stored per user, not in the source.
- Performance Mode (CPU/memory capture) and a startup timeline profiler.
- Documentation site (MkDocs Material) at <https://kjamartens.github.io/Gladoscopy/>, with an
  API reference generated from the source; the Help buttons open it.
- Test suite (~1450 tests, no hardware needed), ruff/mypy/bandit, pre-commit and CI.

### Changed

- Licence: CC BY-NC-SA 4.0 (`LICENCE`). The vendored Nodz editor keeps its MIT licence.
- Startup is several seconds faster: heavy libraries (pycromanager, dask, pandas, torch…) load on
  first use, and the circular buffer is allocated in the background.
- Live display is faster: frames go through a bounded ring buffer, the display only draws frames
  it can keep up with, and 2-D layers skip napari's asynchronous slicer.
- Recipe runs: nodes hand off through the event loop, failures and *Interrupt run* reliably stop a
  run, and late work from a stopped run cannot drive the next one.
- The process stays off Windows' efficiency cores when the window is not focused.
- Slack messages use `slack_sdk` (the old `slack` package was a different project).

### Removed

- The site-specific laser control UI (`LaserControlScripts.py` and its Qt Designer files).
- Dead code: the old `GUI.py` entry, `MainScripts/Main.py`/`HelperFunctions.py`, the RT-analysis
  `eval` dispatch fallback, unused helpers, and large commented-out blocks.
- Unused dependencies (torchvision, segment-anything, mobile-sam, timm, flask, slackeventsapi,
  bioio, markdown); `torch` and `scikit-image` are now declared, since nodes import them.
- The pdoc HTML pages, the `.docx` manuals and the conda environment files.

### Fixed

- A recipe's acquisition node on the PyMMCorePlus backend now runs the plan saved in the recipe.
  After loading a recipe it used to run the plan the node was created with.
- The MDA time/z sliders now match the acquisition when consecutive MDAs differ in size
  (e.g. 4000 then 10400 frames used to stay at 4000). The same napari fix applies to album
  mode and any other layer whose data changes size.
- Glados no longer closes when an acquisition fails: an exception from a background worker used
  to abort the whole app (PyQt5 kills the process on an unhandled exception in a slot). Stopping
  a Python- or Java-backend MDA is now a cancel, whenever it lands: before the acquisition
  starts, while the camera is still delivering ("Expected images did not arrive in circular
  buffer"), or so early that the stop used to hang the acquisition.
- Non-editable installs left out `Core/` (no `__init__.py`).
- Many acquisition and display bugs: stale zarr stores reused across differently shaped
  acquisitions, black live view during multi-D acquisitions, ROI and exposure changes during live
  mode, races between stopping and starting live mode, crashes when a state file section was
  missing.

## [0.0.2]: earlier

The state of the project before May 2026. No changelog was kept; see `git log` for the history.
