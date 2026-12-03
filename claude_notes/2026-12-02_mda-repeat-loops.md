# 2026-12-02 — MDA repeat loops in the loop order

- **Asked:** let the MDA repeat inner loops a variable number of times, anywhere in the loop order. The user's examples:
  a zt volume repeated N times (NZT), and `OCMPNZT` (outer channels `O`, middle xy positions `M`, inner N z-volumes of
  10 snapshots each). External API changes were required too ("dont forget the external API changes").
- **Result:** the order dropdown is now a **Loop order** table. A counted repeat (`r1`, `r2`, ...) can be added and placed
  anywhere. Each repeat is a real data axis (napari slider, NDTiff axis, zarr dim). Merged as PR #27 (commit `662950a`,
  branch `feat/mda-repeats-metadata`). CLAUDE.md, section "MDA plans with repeat loops, and Store metadata", documents the
  result; this note holds the session story and the rationale.
- **Decisions the user made** (via `AskUserQuestion`):
  - Loop-order UI: a reorderable table (the recommended option), not "keep the dropdown + a typed text field".
  - Repeat timing: **"Count + interval"**, NOT the recommended "Count only". The assistant had warned that only one clock
    exists per run in pymmcore-plus and none can be reset in pycromanager, so nested intervals work only on PyMMCorePlus,
    and only one timed level per plan. The user accepted that limit.
- **Verified:** full suite 1702 passed; `r1x3 > z5 > t13` run in the real app (PyMMCorePlus demo and Python backend) through the
  API. **Java backend NOT tested** (no running Micro-Manager on the dev laptop).

![MDA panel with the new Loop order table](img/2026-12-02_mda-loop-order_default.png)
*The Loop order table in the MDA panel (bottom left): Repeat r2 (count 3), XY positions (p), Repeat r1 (count 10), more rows below the scrollbar. The line under it reads `r2×3 > r1×10 > z×3 > t×13 = 1170 frames`. The Storage bar at the top has the "Store metadata" box ticked (next note).*

## Details

### Why the plan model looks the way it does
Exploration (three read-only `Explore` agents, then two library checks) found:
- The panel holds one `useq.MDASequence` (`MDAGlados.mda_useq`). PyMMCorePlus gets it directly; the pycromanager backends get
  `useq.pycromanager.to_pycromanager(...)`.
- Everything downstream (zarr shape, napari axes, slice index, `getDimensionsFromAcqData`, `_axes_key`, `ndtiff_coordinates`) is
  already generic over each event's `axes` dict. Only three places were closed to extra axes:
  1. useq-schema 0.9.2's `MDASequence` accepts only axes `t p g c z`.
  2. `to_pycromanager` silently drops index keys other than `t p z c`.
  3. `_backfill_missing_slices` read NDTiff frames with six hardcoded axis keywords (now `dataset.read_image(**expected_axes)`).
- So the repeat is **not** a useq feature. `Core/mda_plan.py`'s `MDAPlan` walks `itertools.product` over all levels in `loop_order`
  and copies the base sequence's event for each hit, adding the repeat index. A plan is therefore one flat event list, one
  acquisition, one dataset. (The user asked on 12-03 whether it is "1 big mda or many stitched together"; answer: one big one, no
  stop/start between repeats.)
- Repeat keys are used verbatim as the index key, the pycromanager `axes` key, the NDTiff axis and the napari axis label; no name
  mapping.
- With no repeats, `build_plan` returns the plain `MDASequence`, so every existing plan keeps its old code path.

![Plan model: loop_order, product over levels, flat event list, repeat key as axis name](img/2026-12-02_repeat-plan-model.svg)
*`loop_order` (outermost first) goes through `MDAPlan._generate()`, which walks `itertools.product` over every level and copies the base sequence's event per hit; the result is one flat event list for one acquisition. The repeat key is the axis name in every layer.*

### Timing rules (the accepted limitation)
- At most one timed level per plan (the Time axis or one repeat with an interval). `MDAPlan.problems(...)` explains why a plan
  cannot run; the panel shows it and refuses Acquire, the API answers 400.

![Panel message when Time and repeat r2 both have an interval](img/2026-12-02_mda-loop-order_two-timed-loops-refused.png)
*The refused case: Time has Interval 1000 ms and Repeat r2 has Interval 5 s, so the panel prints "Only one loop can have an interval; r2, Time all have one." under the plan line.*

![Timing rules: min_start_time per pass, combiner fusion, refusals](img/2026-12-02_repeat-timing-rules.svg)
*The rules below as a picture: per-pass start times, why the stock combiner would fuse the passes, and what `problems()` refuses per backend.*

- PyMMCorePlus: pass k gets `min_start_time = k x interval`, and the first event of each fresh pass gets `reset_event_timer=True`.
- pymmcore-plus' `EventCombiner` keeps two events apart only if their `t` index differs **and** their start time differs, so passes of
  a timed repeat with no time loop inside would be fused into one hardware burst. The registered engine therefore overrides
  `event_iterator` with `GUI_napari.iter_events_split_at_start_times`. The pinning test
  (`test_mda_plan_dimensions.py::test_passes_of_a_timed_repeat_are_not_fused_into_one_burst`) first had a wrong expectation: the stock
  combiner already splits when `t` differs, so it was rewritten around a `t=1` case (stock fuses to 1 burst, ours gives `[1,1,1]`).
- pycromanager (Python and Java): `min_start_time` counts from run start and cannot be reset, so a timed level is accepted only when
  no loop with count > 1 encloses it.
- pymmcore-plus writes a non-`MDASequence` event stream as a flat `(t, y, x)` OME file, so repeats are refused with `ome-zarr` /
  `ome-tiff`; NDTiff and `none` are fine.

### Changes
- New `glados_pycromanager/Core/mda_plan.py` (no Qt, no napari); `GUI/sharedFunctions.py` `_mdaModeParams` getter converts an
  `MDAPlan` lazily.
- New `glados_pycromanager/ui/widgets/loop_order_table.py` (`LoopOrderTable`: Move up/down, Add repeat, Remove repeat; columns
  Loop / Count / Interval). In `Core/MDAGlados.py` the order dropdown is gone (`_refillOrderDropdown` became `_syncLoopRows`);
  `get_MDA_events_from_GUI`'s tail became `_buildPlanFromAttributes()`; the panel shows the plan summary line and any problems.
- `loop_order` / `repeats` are plain JSON attributes, so `glados_state.json` and recipes store them through the generic paths; read
  with `.get()` so an old state file or recipe still loads (`self.order` stays as the physical letters).
- **Bug found on the way:** loading a recipe restored a node's event list but not its `mda_useq`, so a recipe's acquisition node on
  PyMMCorePlus ran its creation-time plan. `nodz_main.py` now calls `_buildPlanFromAttributes()` after the attribute loop.
- `GUI/napariGlados.py`: MMCORE_PLUS branch passes `plan_events(...)` to `run_mda`; the backfill change above.
- API: `repeats` and `loop_order` on `POST /mda`; `mda.started` carries `loop_order`; `GET /mda/last/frame` takes any axis as a
  query parameter; Python, MATLAB, JS clients and the web console updated.

### Tests
- New: `test_mda_plan.py` (event order/count, keys, skips preserved, timing fields, every `problems` rule, dict round trip),
  `test_mda_plan_dimensions.py` (dimensions, zarr shape, backfill with a repeat axis against a real NDTiff, engine chunking on the
  demo core), `test_mda_loop_order_ui.py` (13 tests; one was rewritten because `save_state_MDA` with a MagicMock config raised a
  dataclass `TypeError`, so it now checks `storingExceptions` directly), plus repeat cases in `test_api_routes.py`.
- Existing tests that had to move: `test_mda_gui_rebuild.py` (`orderDropdown` -> `loopOrderTable`), `test_mda_lazy_events.py` and
  `test_lazy_pycromanager.py` (source-text pins moved to `_buildPlanFromAttributes`), `test_mda_events_debounce.py` (connect count
  18 -> 19), `test_mda_cancel_pycromanager.py` and the `test_mda_done_always_fires` tests (fake handler needs
  `_begin_metadata_recording`; `_planProblems` is read with `getattr`).
- First full run: 1694 passed, 6 failed (pinned-code-shape tests, plus one order-flaky `test_dimension_cache` that passed on
  rerun); then 1700, 1701, 1702 passed (~5 min each).

### Open items
- **Java backend untested** end to end (repeat plans, timed outer repeat).
- The loop table's rows are tall (dock stylesheet item padding; `setDefaultSectionSize` / `setMinimumSectionSize` on the vertical
  header had no effect), so about four loops show before it scrolls. Only a horizontal-scrollbar-off policy was kept.

  ![Loop order table scrolled to the Z row](img/2026-12-02_mda-loop-order_scrolled.png)
  *Same table scrolled down: Repeat r2, XY positions, Repeat r1, then the Z (z) row with its count 3 shown greyed. The vertical scrollbar shows the table is longer than the visible area.*

- The panel was checked in an offscreen render and through the API, **not clicked through by hand**.
- A timed repeat inside another loop is impossible on the pycromanager backends (library limit, refused with a message).
