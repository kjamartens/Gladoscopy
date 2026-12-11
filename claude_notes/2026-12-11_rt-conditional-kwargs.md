# 2026-12-11 — Conditional RT-analysis parameters, Help button, one "pSMLM live" node, AIM drift correction

- **Asked:** checkboxes and dropdowns in the RT-analysis panel that show/hide other parameters,
  declared by the node's own kwargs; then use it to consolidate the pSMLM live scripts
  (localizations, SR render, NeNA/FRC as toggles whose settings only appear when on).
  Mid-task addition: a **Help** button that shows a `.md` next to the node's script, else an
  "About" box from the node's metadata.
- **User decisions:** merge into one node and **delete** `pSMLM_live_precision.py`; flipping a
  layer-deciding toggle on a running analysis **auto-restarts** it.
- **Built:** three new kwarg keys, `choices` (dropdown), `visible_if` (conditional row) and
  `restart_on_change`; rules in `autonomous/kwarg_conditions.py`, widgets in `GUI/utils.py`,
  panel support plus Help in `GUI/rt_analysis_panel.py` + `GUI/node_help.py`, API metadata and
  web console. `pSMLM_live.py` is now the single node, with a `pSMLM_live.md` help page.
- **Tests:** 7 new pure-rule tests (0.2 s); 17 new panel tests incl. Nodz-dialog mode (panel file
  36 tests, 21 s); 7 new node tests (node + NeNA + replay + migration files: 118 tests, 30 s);
  1 API test. Full suite: 1737 passed, 4 failed (see Tests below; 3 of the 4 explained/fixed).
- **Follow-up ask: AIM drift correction** (Picasso's `aim.py`) as an option for the SR render,
  XY only. Added `aimDrift` (+ `aimSegmentation`, `aimIntersectNm`, `aimSearchRadiusNm`) under
  `srRender`; `smlm_drift/aim.py` is an incremental port (Picasso round 1 only, linear
  interpolation so frames become final). Found on the way: the SR render only ever got the
  frames `visualise()` drew; it is now fed every analysed frame through a new node hook,
  `snapshot_received`. `visible_if` now also takes a list of dicts (OR), for `pixelSizeNm`.
  Simulated 250 nm drift recovered to 1.5 nm RMS (figure in Details).
- **AIM debugging on the user's inSiliScope DNA-PAINT run** (details in the follow-up sections):
  - `debugInfo` readout. It first rendered at a NaN position: the placement of an empty Points
    layer, fixed in `layer_group`.
  - Scoring moved to an AIM thread: on the hand-off thread it dropped frames (0.56 s per
    segment).
  - Growing reference and an optional chance test, `aimMinSigma`, off by default at the
    user's request.
  - Root cause of "does nothing": the drift per segment exceeded the 100 nm search radius.
    The user found that 500 nm works. New defaults are **50 nm intersection and 500 nm
    radius**; searches are centred on the extrapolated drift, and the box widens at its edge.
- **NeNA/FRC now use the AIM-corrected localizations** (AIM on). FRC under simulated 600 nm
  drift: 69 → 25 nm; NeNA unchanged.
- **Not done:** the AIM fixes and the corrected FRC were not verified in the user's running app
  after the last changes (the user ran earlier versions; their 500 nm radius test worked). Not
  committed.

![Panel with defaults](img/2026-12-11_rt-conditional-kwargs_defaults.png)
*Defaults: `detection` is a dropdown, only the B-spline threshold `stdmult` is shown, `srSigma`
shows because SR render is on, and none of the NeNA/FRC settings show while `nenaFrc` is off.
Help sits next to Restore defaults.*

## Details

### What a node declares

```python
{"name": "srRender", "type": bool, "default": True, "restart_on_change": True},
{"name": "srSigma", "type": float, "default": 1.0, "visible_if": {"srRender": True}},
{"name": "detection", "type": str, "default": "B-spline wavelet",
 "choices": ["B-spline wavelet", "Raw threshold"]},
```

`visible_if` keys are ANDed, a list value is any-of, values are compared after coercion to the
controller's type, a hidden controller hides its dependents, and a controller in Nodz
Variable/Advanced mode counts as met. Hidden kwargs keep their value and are still passed to
the node. Reference: `docs/developer/rt-analysis-parameters.md` §5 (and CLAUDE.md's RT panel
paragraph).

![Flow](img/2026-12-11_rt-conditional-kwargs_flow.svg)
*Metadata → Qt-free rules → widget show/hide, and what triggers a pass. A restart_on_change edit
on a running method resets it after a 300 ms debounce.*

![NeNA/FRC on](img/2026-12-11_rt-conditional-kwargs_nena-on.png)
*`nenaFrc` ticked (highlighted as modified): its nine settings appear, including the
`frcSmoothing` dropdown and `frcSmoothSigma`, which only shows for Gaussian smoothing.*

![Raw detection, no SR](img/2026-12-11_rt-conditional-kwargs_raw-no-sr.png)
*Detection = Raw threshold swaps `stdmult` for `stdmultRaw`; SR render off hides `srSigma`;
webSMLM smoothing hides `frcSmoothSigma`.*

### Changes

- `autonomous/kwarg_conditions.py` (new): `visibility_map`, `kwarg_choices`, `controller_kwargs`,
  `conditional_kwargs`, `restarts_on_change`.
- `GUI/utils.py`: `createValueEditWidget` makes a `QComboBox` for `choices` (object name stays
  `LineEdit#f#k`); `wireValueEditWidget` QComboBox branch; new `applyKwargVisibility`,
  `wireKwargVisibility`, `_functionIsSelected`; `layout_init` wires controllers per function;
  `layout_changedDropdown` applies visibility last (after `resetLayout` re-shows everything).
  **Bug fixed on the way:** `preLoadOptions_analysis` called `setText("True")` on bool
  checkboxes in Nodz dialogs, relabelling them instead of checking them.
- `GUI/rt_analysis_panel.py`: QComboBox in `widget_value`/`set_widget_value` (ValueError for a
  non-choice) /`default_widget_value`; stale saved choices are logged and skipped;
  `_restartTimer` + `reset(function)`; Help button → `showHelp`.
- `GUI/node_help.py` (new): `node_help_file` (`<Module>.<Function>.md`, then `<Module>.md`),
  `node_about_markdown`, `NodeHelpDialog` (QTextBrowser.setMarkdown, "Open file" button).
  Qt's Markdown import puts `code` spans in a point-sized fixed font that is much larger than
  the dock stylesheet's pixel-sized text; `_match_code_font_size` re-fonts them (first attempt
  keyed on `fontFixedPitch()` and on point size, both wrong: the spans carry an explicit family
  instead, and the stylesheet font has no point size).
- `pSMLM_live.py`: merged node, display name "pSMLM live". Toggles `showLocalizations`,
  `srRender`, `nenaFrc` (default off) read in `__init__`; layers follow them; `detection`
  dropdown (B-spline / raw with its own `stdmultRaw`); new `frcSmoothing` dropdown +
  `frcSmoothSigma` passed to `IncrementalNeNAFRC`. `pSMLM_live_precision.py` deleted.
- `pSMLM_live.md` (new help page); `pyproject.toml` package-data `AutonomousMicroscopy/*/*.md`
  (not part of the install fingerprint, so no "run make dev" warning).
- `api/ops/rt.py`: kwargs carry `choices`, `visible_if`, `restart_on_change`;
  `api/static/console.js`: `<select>` for choices and a JS mirror of the visibility rule.
- Docs: `rt-analysis-parameters.md` §5, `writing-nodes.md`, CHANGELOG, CLAUDE.md.

![Help from the node's .md](img/2026-12-11_rt-conditional-kwargs_help-file.png)
*Help for pSMLM live renders `pSMLM_live.md`; "Open file" opens it in the default editor.*

![About fallback](img/2026-12-11_rt-conditional-kwargs_help-about.png)
*A node without a help file (FFT) gets an About page from `display_name`, `help_string` and the
kwarg list.*

### Tests

| File | Result | Runtime |
|---|---|---|
| `test_kwarg_conditions.py` (new) | 7 passed | 0.2 s |
| `test_rt_analysis_panel.py` | 36 passed (17 new) | 21 s |
| `test_psmlm_live_node.py`, `test_nena_frc_live.py`, `test_rt_replay_recording.py`, `test_subprocess_node_migration.py` | 118 passed | 30 s |
| `test_api_rt_kwargs_meta.py` (new) | 1 passed | 0.6 s |
| all touched files + `test_plugin_discovery.py`, after the fix | 171 passed | 10 s |
| full suite (`pytest`, slow included) | 1737 passed, 4 failed, 3 skipped | 8 min 43 s* |

\* Over the 5-minute budget only because `mkdocs build` and the screenshot script ran at the same
time (normally ~2.5 min). The 4 failures:
- `test_psmlm_live_node.py::test_a_fractional_stdmult_is_not_truncated` and
  `::test_raw_detection_uses_its_own_threshold`: **order-dependent**. After
  `test_plugin_discovery.py` reloads the node modules, `sys.modules` holds a new `pSMLM_live` module
  while the class imported at the top of the test file still uses the old one's globals, so
  patching `live.getLocalPeaks_*` patched the wrong module. The first test already failed this way
  on the untouched tree. Fixed: both now patch `pSMLM_live._detect.__globals__`.
- `test_acq_transition_nonblocking.py::test_the_gui_thread_returns_immediately`: a timing test,
  passes on its own (load-related).
- `test_api_glados_hooks.py::test_mda_done_and_mode_hooks`: pre-existing, see open items.

`fastapi`/`uvicorn` are not installed in this `.venv`, so the API route tests and
`test_api_console_coverage.py` skip; the console JS was only syntax-checked (`node --check`).

### AIM drift correction (follow-up)

![AIM before/after](img/2026-12-11_rt-conditional-kwargs_aim-sr.png)
*Produced by the node itself (`snapshot_received` + `visualise`, no napari) on simulated data: 40
3x3 grids of sites at 40 nm pitch, 3000 frames, 250 nm drift in x with a wobble and -150 nm in y.
Uncorrected, each grid is a streak; with AIM (150-frame segments) the nine sites resolve. Right:
AIM's per-segment drift on the simulated drift, 1.5 nm RMS. Canvas peak 9.9 vs 20.3.*

![Panel with AIM on](img/2026-12-11_rt-conditional-kwargs_aim-panel.png)
*Offscreen `RTAnalysisPanel` on the real metadata with `aimDrift` ticked: its three settings and
`pixelSizeNm` appear (pixelSizeNm shows when NeNA/FRC **or** AIM is on).*

- **Picasso read:** `picasso/aim.py` (MIT, checked via the GitHub API). Round 1: segments of
  `segmentation` frames, first = reference, coordinates binned at `intersect_d`, each segment
  scored over a `(2*ceil(roi_r/intersect_d)+1)^2` box of shifts around the running drift,
  sub-bin peak from the phase of the first Fourier coefficient. Round 2: the whole corrected
  dataset as reference, each segment excluded from it. Then a cubic spline through segment
  midpoints with one linearly extrapolated knot per end.
- **Ported** (`Real_Time_Analysis/smlm_drift/aim.py`, a subpackage so discovery skips it): the
  bin encoding (int64 with an offset so negative bins cannot wrap; Picasso uses int32 with a
  non-integer row width), the intersection count (numpy `searchsorted` per shift instead of
  numba; ~1 ms per segment) and `fft_peak` line for line. `LiveAIM` scores a segment when a
  frame past its end arrives.
- **Deliberately different, for live use:** round 1 only; linear interpolation (a spline would
  move every frame's drift with each new segment, so nothing could be rendered final); a
  segment with zero intersections keeps the previous drift (Picasso's peak finder would read
  an all-zero map as a jump to the box corner); an empty first segment is not the reference.
- **Rendering:** frames up to `committed_frame` (the last segment midpoint) are stamped final;
  later ones are stamped provisionally at the extrapolated drift, and those stamps are
  subtracted and redone when `LiveAIM.version` changes. Bug found by the test comparing
  "visualise every 7 frames" with "visualise once": provisional stamps were dropped from
  tracking when the estimate had not changed between two calls (same mass, different
  positions). Fixed by carrying them over.
- **Why the hook:** the visualisation thread takes one payload per ~100 ms from a 10-deep deque
  and drops payloads while the GUI thread is busy, so the old per-`visualise()` stamping only
  ever rendered a fraction of the localizations. Both analysis paths in `AnalysisClass` now
  call `node.snapshot_received(state, metadata)` before that gate.
- **Tests:** `test_aim_drift.py` (9, 1.0 s: brute-force intersection count, FFT peak, drift
  recovery, committed frame, empty segments, extrapolation, not a node);
  `test_rt_snapshot_received_hook.py` (5); 8 new in `test_psmlm_live_node.py` (52 total, 8 s);
  1 OR test in `test_kwarg_conditions.py`. All related files: 220 passed in 13 s.
  Full suite after AIM: 1788 passed, 1 failed (`test_launcher.py::test_second_launch_activates_the_first`,
  a single-instance socket timing test; 24/24 launcher tests pass alone) in 7 min 42 s on a
  loaded machine (shell fork failures at the time; normally ~2.5 min), with the known
  `test_api_glados_hooks` failure deselected.

### AIM debug readout (follow-up)

The user reported AIM "doesn't work" for them (no details) and asked for debug text in the
node. Not diagnosed: no access to their run. Added `debugInfo` (bool, restart, last in the
list): a cyan text layer `pSMLM: debug` over the SR render plus an INFO log of it every 5 s,
and one log line per AIM segment. `LiveAIM` now records `last_score` (locs, reference size,
best overlap and where, overlap at zero shift, peak shift, result) and `filling`; `run()`
publishes `SMLMdebug` (frame source, raw frame, renumbering offset, frames analysed). Always
on, whatever `debugInfo`: an INFO line when the SR render receives its first frame, and a
warning when it has been drawn 20 times without receiving any (the likely failure if the
running Glados or a reused analysis process still has the old node). Example readout,
produced by the node on simulated drifting data:

```
SR feed: 450 frames, 6726 locs received; last frame 449
SR canvas 640x640: 5259 locs drawn, 1467 provisional, 0 off the canvas; 1 draws, inbox 0 (max 450)
analysis: frame source ImageNumber, raw frame 449, offset 0, 450 frames analysed, 0 locs in the shown frame
AIM: pixel 100.0 nm, 100 frames/segment, bin 20.0 nm, search 7x7 bins
AIM: 4 segments (3 matched, 0 kept the drift), filling #4 (712 locs so far), final up to frame 350
AIM segment 3: scored; 1517 locs vs 1510 in the reference, best overlap 623 (41.1%) at (-1, 1) bins (no shift: 337), peak shift (-20.2, +10.4) nm; drift now (+60.4, -29.7) nm
```

A *low overlap* hint (< 5 % of a segment's locs) covers data AIM cannot match, e.g. emitters
that never blink at the same site twice (tested). The help page explains each line. Tests: 5
new in `test_psmlm_live_node.py`; related files 198 passed in 28 s. Not tried in napari
(the text layer uses the same one-point text mechanism as the NeNA/FRC overlay).

### Debug text not visible (follow-up)

The user ticked debugInfo: "the layer builds, just no text visible". Unit tests passed
because they use fake layers. Rendering the node's layers in a real napari viewer with
`NAPARI_ASYNC=1`, placed as the app places them, showed the debug layer's `translate` was
`[0, nan]`:

- `create_layer` adds the Points layer empty, and napari's extent of an empty Points layer
  is `[[nan, nan], [nan, nan]]` (verified).
- `layer_group.compute_placement_offset` turned that into a NaN translate for the `right`
  placement; `apply_placement` recorded the base extent as placed anyway, so it never
  retried. NeNA/FRC text and the rings are `overlay` layers (never translated): the debug
  layer was the first non-overlay Points layer.
- Fix (generic): no offset for a non-finite extent, and the placement is retried on the next
  `refreshPlacement` (after every `visualise()`) until every layer is placed.
- Second problem, seen in the first (sync) render: anchored `upper_left`, the text grew
  *upward* from the SR render's top edge, over the NeNA text and off-screen in a fitted view.
  It now hangs below the SR render (`lower_left` at the canvas' bottom edge) and wraps at
  ~90 characters.

![Debug text in napari](img/2026-12-11_rt-conditional-kwargs_debug-text.png)
*Real napari viewer (sync slicing, zoomed out), node fed simulated drifting localizations: the
cyan readout under the SR render, the yellow NeNA/FRC text above the analysed frame. "frame
source None" because `run()` was not called in this script.*

Tests: `test_layer_group.py::test_an_empty_points_layer_is_placed_once_it_has_data_not_given_a_nan_offset`
(real napari layers), `test_psmlm_live_node.py::test_the_debug_text_hangs_below_the_sr_render_and_wraps`;
related files 187 passed in 11 s. Not yet confirmed by the user in the app.

**Regression I introduced, reported by the user** ("Could not start the analysis:
_wrap_debug_line() got an unexpected keyword argument 'core'"): the wrap helper was inserted
directly above `class pSMLM_live:`, i.e. between `@register("pSMLM_live.pSMLM_live")` and the
class, so the registry dispatched the node to the helper. Node tests construct the class
directly and could not see it. Decorator moved back; new guard
`test_plugin_discovery.py::test_every_registered_node_name_points_at_the_object_of_that_name`
(every registered `Mod.Name` in the three node folders is the object named `Name`). Related
files: 265 passed in 24 s.

### AIM: growing reference, chance-level rejection (follow-up)

The user's readout (pasted screenshot, live data): reference 272 locs (first segment after a
restart, ~2 analysed frames), later segments 4000-8000 locs; best overlap 17 vs 8 at zero
shift; 7 of 33 segments "scored", 25 "kept the drift"; drift +911 nm. They asked whether x/y
were swapped or a sign flipped. Answer: no. The recovery tests use different x and y drift,
and the readout showed chance-level overlap (~9 expected per shift at that density; 17 is the
typical best of 289 shifts), so AIM was taking noise peaks and adding them up. The user chose:
a growing reference, rejection of chance matches, and split counts in the readout.

![AIM on data without repeated sites](img/2026-12-11_rt-conditional-kwargs_aim-chance.png)
*`LiveAIM` on 1700 frames of 150 random positions per frame (true drift 0), settings as in
the user's run (50 frames/segment, 40 nm bins, 320 nm radius). Left: with the new checks
turned off, the estimate random-walks (to -430 nm, ending 165 nm off). Right: with them on,
all 33 segments are rejected and the drift stays 0. Simulated, not the user's data.*

- `LiveAIM(min_reference=1000, min_significance=5, min_matches=10)`. Segments are pooled
  into the reference until it holds `min_reference` locs. After that, a segment is accepted
  when `cc_max - median(cc) >= 5 * sqrt(max(median, 1))` and `cc_max >= 10`. An accepted
  segment's corrected locs join the reference (np.unique merge with bincount). A rejected one
  keeps the drift and is not added. The sub-bin peak is fitted on `clip(cc - median, 0)`.
- Counters: `n_building`, `n_matched`, `n_rejected`, `n_empty` (`n_scored` removed). The
  readout shows `best overlap N at (i, j) bins vs chance M (S sigma, needs 5 and >= 10)`,
  plus a "mostly no clear match" hint.
- The 250 nm simulation (figure above in the AIM section) still recovers: 1.3 nm RMS (was 1.5).
- Tests: 4 new in `test_aim_drift.py` (pooling, reference growth at corrected positions,
  chance rejection, empty-start), plus updated node readout tests; 70 passed in 9 s.
- Not known: whether the user's sample has repeatedly blinking sites at all. FRC 385 nm with
  NeNA 20 nm and a uniform render suggest it may not. In that case AIM now just does nothing.

### AIM: why most segments were empty (follow-up)

The user's second readout: 27 segments, 1 matched, 3 no clear match, **21 empty**, 2
building; 472 of 2726 frame numbers analysed (source `time`); segment 26 held 15114 locs,
i.e. ~93 analysed frames in a 100-frame segment. So the analysis ran in bursts of nearly
every frame with long stretches of none, not an even 1-in-6. The drop gate
(`put_data_in_visualisation_and_analysis_queues`, queue depth 1) by itself would spread
analysed frames evenly.

- **Cause I introduced, measured:** scoring one segment at those sizes (15114 locs vs a 25435
  reference, 50 nm bins, 23x23 box) took **0.56 s**. It ran inside `snapshot_received`, on
  the subprocess proxy thread. That thread is what passes frames to the analysis child, so
  every frame in that time was dropped. `_update_sr` also blocked the GUI on `_sr_lock`.
- **Fix:** AIM runs on its own thread (details in CLAUDE.md). It publishes read-only `AimView`s.
  Stamping treats a generation the thread has not reached yet as provisional (uncorrected
  for now, redone once a drift is known).
- **Probably not the whole story:** 0.5-1 s per scored segment empties ~4-8 segments at
  typical rates, not 21. New readout line
  `analysed frames: typically every Nth frame number; largest jump N (a -> b, s); longest wait s; k jumps longer than a segment`
  (`_note_frame_step`), plus an `AIM thread:` timing line, so the next screenshot shows
  where the rest goes.
- Also seen: the one *matched* segment moved the drift by ~370 nm. With dense data, the
  overlap map has a broad structural hill (2305 vs 2138 median in segment 26). The Poisson
  test treats the map as flat, so such a hill can pass it. Not addressed.

Tests: `test_aim_scoring_never_holds_up_the_frame_hand_off_or_the_gui` (closes made to block,
250 frames handed off + a draw in < 2 s), `test_the_readout_reports_jumps_between_analysed_frames`,
`test_the_aim_thread_exits_when_idle_and_comes_back`; node tests run 3x, stable; related files
282 passed in 26 s.

### AIM threshold made a setting (follow-up)

The user is on inSiliScope (simulated DNA-PAINT of microtubules), which should suit AIM. With
the 5-sigma test, most segments were rejected; one segment did match at 7.2 sigma
(1837 vs a chance level of 1555, peak shift +77 / +60 nm). The user asked to lower or remove
the threshold. It is now the node setting `aimMinSigma`, default **0 = off**: always take the
best shift, as Picasso does, provided it lines up at least `AIM_MIN_MATCHES` (10)
localizations. The minimum reference size (1000 locs) stays. I had started a headless
inSiliScope probe to look at the localizations; the user stopped it and said not to run it.
So whether the localizations sit on the microtubules was not checked here. Tests:
`test_aim_min_sigma_defaults_to_off_and_reaches_the_tracker`; the readout test that needs
rejection sets `aimMinSigma=5`. 200 passed in 32 s.

### AIM: drift faster than the search radius (follow-up)

"It fucking doesn't do shit." The user asked me to look at the running Glados. The API was
off (no `api_runtime.json`), so I read the INFO log (`Glados_logpath_INFO_20261211_115916.log`)
instead. In the run after the node reload, every segment matched with its best shift at
**(-2, -2) bins**, the corner of the ±100 nm box, and the drift grew by the box's maximum
each segment (+81 → +159 → +234 → +311 nm). The user then said there was "clear diagonal
drift", with a screenshot of a structured SR render. inSiliScope simulates xy drift
(`DriftPreset`: 0/2/5/25/250 nm/s, `inSiliScope_2/adapter/.../Registry/PropertyTable.cpp`;
I read the source only). The sign convention was checked and is right:
`count_intersections` shifts the target, and `_rel += peak`.

- Cause: the drift per segment exceeded the search radius, so AIM could follow at most
  ~80 nm per segment and fell further behind each time.
- The user raised `aimSearchRadiusNm` to 500, which fixed it, and asked for defaults of
  `aimIntersectNm` 50 and `aimSearchRadiusNm` 500 (done: `AIM_DEFAULT_INTERSECT_NM`,
  `AIM_DEFAULT_SEARCH_RADIUS_NM`).
- Kept as well:
  - the search is centred on the extrapolated drift;
  - the box widens while the best shift is on its edge;
  - the sub-bin fit runs in a 5x5 window around the best bin.
  The readout's segment line now shows the box size and the expected drift.
- Simulation: filaments with rebinding sites, 70 % random detections, 250 nm/segment
  diagonal drift, 1,500 frames:

| version | radius 100 nm | radius 500 nm |
|---|---|---|
| search around the last drift (before) | 3,753 nm behind at the end | 182 nm (= segment 0's own drift) |
| extrapolated centre + widening (now) | 183 nm (= segment 0's own drift) | 185 nm |

  With 10 % real detections, the simulation had too little signal for either version (best
  overlap 689 vs chance 594), so it says nothing about the algorithm.

Tests: `test_drift_faster_than_the_search_radius_is_followed`, and
`test_the_box_widens_when_the_best_shift_is_on_its_edge` (a 250/-200 nm jump with a ±100 nm
box; sparse random points gave no slope toward the true shift, so the first version of this
test failed and was rewritten on filaments). Related files: 286 passed in 42 s.

### NeNA/FRC on drift-corrected localizations (follow-up)

The user asked whether FRC used the drift-corrected SR image. It did not: the estimator was
fed from the child's raw localizations. They then asked for the fix.
With `aimDrift` + `nenaFrc` the main process now feeds the estimator:
- The AIM thread holds each frame until its drift is final (`committed_frame`), then queues
  it corrected, in nm (`_frc_release`).
- The child feeds nothing in this mode.
- The status goes to `aim_precision_status`, which the display reads through `_status()`.
- `end()` and the AIM thread's 30 s idle exit release the frames still held.
- The readout lags the live view by ~1.5 segments, and the FRC line says *drift-corrected*.

Simulated 600 nm drift (300 sites, 600 frames, 8908 locs):

| feed | FRC | NeNA |
|---|---|---|
| raw (before) | 69.0 nm | 8.8 nm |
| AIM-corrected, held until final | 25.0 nm | 8.7 nm |
| AIM-corrected, fed at once (final version, below) | 28.8 nm | 8.8 nm |

**Revised: AIM never holds NeNA/FRC back.** The user saw `NeNA / FRC: collecting (0/0 frames)`
and asked for a revert (all work stashed, then popped back). Holding each frame until its
drift was final meant nothing reached the estimator until AIM had scored two segments, and a
release before the camera shape had arrived dropped those frames. Their call: give NeNA/FRC
AIM-corrected locs when AIM has a drift, raw locs when it has none. `_frc_release` now queues
every frame as soon as AIM has seen it, with `drift_at` as it is then; only a missing frame
size holds frames (state `no frame size`). The first 200 frames (AIM building its reference)
go in raw, which costs ~4 nm of FRC on the simulation (table). Tests: 126 passed in 31 s
(`test_psmlm_live_node.py`, `test_aim_drift.py`, `test_nena_frc_live.py`, `test_layer_group.py`,
`test_rt_snapshot_received_hook.py`). Not tried in the running app.

Tests: `test_with_aim_the_analysis_side_does_not_feed_nena`,
`test_with_aim_nena_gets_corrected_locs_once_their_drift_is_final`,
`test_frc_of_the_corrected_localizations_beats_the_raw_ones` (FRC < 0.5x raw). Related files:
289 passed in 36 s. Not tried in the running app.

### Open items


- AIM can accept a structural (non-drift) overlap hill as a match on dense data; a
  peak-sharpness test (peak vs its ring of neighbours) would be the next safeguard.

- AIM "doesn't work" for the user: cause unknown until they run with `debugInfo` and share
  the readout or log.

- AIM: Picasso's round 2 is not done; NeNA/FRC and the localization rings are not drift
  corrected; the last ~1.5 segments stay provisional when an acquisition ends (nothing tells
  the main-process shadow it ended). Not tried on real drifting data.

- Pre-existing, unrelated failure: `tests/test_api_glados_hooks.py::test_mda_done_and_mode_hooks`
  expects `mda.finished` without the `fiji_hyperstack` key (fails identically without these
  changes).
- Lesson for other node tests: after `test_plugin_discovery.py` reloads the node modules, the
  module in `sys.modules` is no longer the one a class imported at the top of a test file uses.
  Patch `<Class>.<method>.__globals__`, not the module object. Other node tests that patch a
  module attribute may be order-dependent the same way (not audited).
- Not tried in the running app: activate "pSMLM live" during live mode, flip SR render (should
  restart without the SR layer), tick NeNA/FRC (text overlay appears).
- Recipes or saved panel state that used `pSMLM_live_precision` no longer resolve; the panel
  drops its saved values silently.
