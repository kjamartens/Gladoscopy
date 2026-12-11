# 2026-12-11 — NeNA/FRC no longer waits for AIM; RT image layers auto-contrast "continuous"

- **Asked (1):** make every image layer an RT node creates use napari's "continuous" auto-contrast.
  Done with `layer_group.set_continuous_auto_contrast`, which also ticks napari's "continuous"
  button. napari never reads the flag, so before this "once" could not turn it off.
  The user then had the live, MDA and album layers switched to the same helper.
  Tested against napari's real controls; not checked in the running app.
- **Bug reported mid-task:** `NeNA / FRC: collecting (0/0 frames)` with AIM on. The user asked
  to go back to the previous commit. The cause was in the uncommitted AIM work from earlier
  today, not the auto-contrast edit. Everything was **stashed** (not hard-reset), then popped
  back once the user asked for a fix instead.
- **Cause:** with `aimDrift` + `nenaFrc`, `_frc_release` held each frame until AIM's
  `committed_frame` passed it (two scored segments). Frames released before the camera shape
  (`SMLMdebug['shape']`) had arrived were also **dropped**.
- **User decision:** AIM must never hold NeNA/FRC back. Feed AIM-corrected locs when AIM has a
  drift, and raw locs when it has none.
- **Fix:** each frame is queued as soon as AIM has seen it, corrected by `drift_at` as it is
  then. Only a missing frame size holds frames (state `no frame size`). Simulated 600 nm drift:
  FRC 28.8 nm (hold-until-final was 25.0, raw 69). Tests: 126 passed in 31 s.

![Before/after flow of the AIM → NeNA/FRC feed](img/2026-12-11_nena-frc-aim-feed_flow.svg)
*Before: frames waited for a final drift and could be dropped. After: every frame goes in at
once, raw until AIM has matched a segment; only a missing frame size makes frames wait.*

## Details

### Reproduction

![User's readout: NeNA / FRC: collecting (0/0 frames)](img/2026-12-11_nena-frc-aim-feed_user-0of0.png)
*The user's screenshot of the pSMLM live text overlay with AIM on: the estimator had received
no frames at all (`aim_precision_progress` never set).*

Not reproduced in the app. Diagnosed from the code: `_frc_release` returned without queuing
while `committed_frame` was `-inf` (fewer than two segments scored). When the shape was unknown,
the frames had already been removed from `_frc_hold` and were lost. Which of the two hit the
user's run is not known.

### Revert / restore

- `git stash push -u` saved all 39 uncommitted/untracked paths and left a clean `c1e49dd`.
  A hard reset would have deleted the day's AIM/conditional-kwargs/node-help work.
- `git stash pop` restored everything (including the auto-contrast edit) before the fix.

### Changes

- `Real_Time_Analysis/pSMLM_live.py`:
  - `_aim_process` calls `_frc_release(tracker)` after every `tracker.add`, not only when the
    estimate changed.
  - `_frc_release(tracker)`: no `everything`/`committed_frame` limit. It keeps frames while the
    shape or pixel size is missing (states `no frame size` / `no pixel size`), and counts frames
    fed before `tracker.n_matched > 0` in `_frc_raw`.
  - The status dict gains `raw_frames`. The FRC line reads `drift-corrected (first N frames raw)`.
  - `_frc_flush_idle` / `end()` only release what is waiting for the frame size.
- `GUI/layer_group.py`: `set_continuous_auto_contrast(viewer, layer)` sets `_keep_auto_contrast`
  **and** checks napari's `AutoScaleButtons._auto_btn`. napari builds that button unchecked and
  never reads the flag, so setting only the flag shows "continuous" off. "once" (which just
  unchecks the button) then cannot turn it off. It is called from `create_layer` (image specs)
  and `napariOverlay.imageOverlay_init`.
- Docs: `pSMLM_live.md` (NeNA/FRC bullet), CLAUDE.md (NeNA/FRC paragraph), revision paragraph
  in `2026-12-11_rt-conditional-kwargs.md`.

### Tests

- `test_with_aim_nena_gets_every_frame_at_once_raw_until_aim_has_a_drift`: the hold is
  empty, and all 600 frames are queued. Frames before the first match are byte-identical to the
  input. Later ones lie on the sites (median 0.097 px, raw 0.57 px).
- `test_with_aim_frames_wait_for_the_frame_size_instead_of_being_dropped`.
- `test_psmlm_live_node.py`, `test_aim_drift.py`, `test_nena_frc_live.py`,
  `test_layer_group.py`, `test_rt_snapshot_received_hook.py`: **126 passed in 31 s**.

| Feed to NeNA/FRC (600 frames, 8908 locs) | FRC | NeNA |
|---|---|---|
| raw | 69 nm | 8.8 nm |
| AIM, held until final (earlier today) | 25.0 nm | 8.7 nm |
| AIM, fed at once (now; first 200 frames raw) | 28.8 nm | 8.8 nm |

### Open items

- Not tried in the running app: neither the NeNA/FRC feed nor the auto-contrast button state.
- ~~`set_continuous_auto_contrast` has no test~~ Done after the NeNA fix: three tests in
  `test_layer_group.py`. The real one builds napari's own controls
  (`create_qt_layer_controls`) for a real `Image`. It checks that the button gets checked and
  that "once" then turns continuous off. With the RT tests, 70 + 149 passed (25 s + 51 s).
  Measurement-node visualisation layers (`executor._replace_visualisation_layer`) are recipe
  nodes, not RT-analysis nodes, and were left alone.
- ~~Live/MDA/album sites~~ Done on the user's go-ahead: `napariGlados` (frameByFrame live
  layer, `_build_mda_layer`) and `napariHelperFunctions` (both album/new-layer sites) call
  `set_continuous_auto_contrast`. A source pin in `test_contrast_throttle.py` now looks for the
  helper. 109 display/album/MDA-layer/import tests passed (~50 s). Not checked in the app.
  Before that change, the four live/MDA/album sites in `napariGlados.py` / `napariHelperFunctions.py`
  set only the flag, so the same button desync (and the "once" button not turning it off)
  applies there. They were not changed.
- A frame's AIM correction is never revised (the estimator is additive). Rebuilding the
  estimator after a large drift revision would recover the ~4 nm FRC gap; not done.
