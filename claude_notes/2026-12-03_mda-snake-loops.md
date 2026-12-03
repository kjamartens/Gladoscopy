# 2026-12-03 — Alternating ("snake") loops in MDA plans

- **Asked:** the MATLAB SIMController Experiment tab (one `run_mda` per experiment, NI-DAQ
  triggered, `r1 > z > t` with `arm_once`) wants Z to alternate direction between repeats, so
  the stage never flies back from top to bottom. General (any loop), no renumbering, API +
  capability, MATLAB client, persistence.
- **Done:** `MDAPlan.alternate` (`Core/mda_plan.py`), `alternate` on `POST /mda` (echoed,
  400 on a bad name, capability `mda.alternate`), Python + MATLAB clients, `plan.alternate` in
  `<name>_metadata.json`, a **Snake** column in the loop-order table, docs.
- **Arm-once change:** a block is now keyed on hardware state *plus the non-time index*, so a
  turnaround is two F-frame blocks with a no-op transition instead of one merged 2F block.
- **Branch** `feat/mda-alternate-loops`, stacked on `feat/mda-arm-once` (PR #29, not merged yet).

**Key figure:** `r1×2 > z×3 (snake) > t×4` on pymmcore-plus' demo camera with arm-once: **1**
`startSequenceAcquisition(24)`, Z moves `-1 0 1 0 -1` (none at the turnaround), 24 frames with
`z` index = plane, 5 transitions, 0 errors (`test_mmcore_arm_once_snake_z_stays_put_at_the_turnaround`).

![Stage path with and without snake](img/2026-12-03_snake-stage-path.svg)
*Z plane per F-frame trigger block for `r1×3 > z×3 > t`. Top: today's order, with a full
flyback (red) between repeats. Bottom: `alternate=["z"]`; at each turnaround (green dot) the
next pass starts on the same plane.*

## Details

### Semantics (what the user specified, and how it was resolved)

- **Parity** = linear index of the odometer over *all* enclosing levels
  (`MDAPlan._positions`). With `r2 > r1(3) > z` the pass after `(r2=0, r1=2)` is
  `(r2=1, r1=0)` and still flips; parity of `r1` alone would run it forwards twice.
- **No renumbering:** the event is a copy of useq's event for that position, so `z`, `z_pos`,
  the NDTiff axis and the frames.csv column name the plane. In a reversed pass `z` runs
  `Nz-1 … 0`. Event count unchanged.
- **Timing:** start times use the un-reversed step (`counter`), so a timed loop that alternates
  still runs forwards in time; `reset_event_timer` logic unchanged.
- **Without `alternate`:** `build_plan` returns exactly what it did. With `alternate` and no
  repeats it now returns an `MDAPlan` (needed to carry the order), so OME-Zarr/OME-TIFF saving
  is refused for it just like for repeats.
- **Validation:** a token not in the (normalised) loop order → `ValueError` → API 400. Note the
  normalised loop order always contains every physical axis, so `"p"` on a plan without
  positions is accepted and does nothing; the outermost loop is accepted and does nothing.
- **API leniency (my call):** a bare string `"z"` is accepted as `["z"]`; a non-string,
  non-list is 422 (schema), as other bad types are.

### Arm-once across a turnaround

![Arm-once blocks across a turnaround](img/2026-12-03_snake-arm-once-blocks.svg)
*Blocks of `r1×2 > z×3 (snake) > t` under arm-once: still one camera sequence and one block
per (r1, z), with the turnaround transition (2 → 3) a no-op.*

- Before this change `ArmOnceSchedule.from_events` cut blocks only where the
  `HardwareState` changed, so the two same-z blocks at a turnaround would have merged into one
  block of 2F frames (and `arm_once_blocks` in the metadata would have had R·Nz − (R−1)
  entries). The user asked for blocks to stay F frames each.
- `block_key(event)` = `(state, index without "t")`. Side effect, intentional: a z-less
  `r1 > t` plan is now R blocks with no-op transitions instead of one block. Existing arm-once
  tests were unaffected (35 / 12 / 4 / 1 blocks as before).
- `MILArmOnceHardware.apply_transition` and the pymmcore-plus adapter only act on
  `changed_fields`, which is empty at a turnaround: no call, no re-arm. `n_images_expected` is
  `plan_event_count`, unchanged.

### UI

![Loop-order table with the Snake column](img/2026-12-03_snake-loop-table.png)
*Offscreen grab of `LoopOrderTable` for `r1×3 > z×41 (snake) > t×20`: Snake ticked on Z;
greyed out on the outermost row, where it would do nothing.*

`MDAGlados.alternate` is a plain list attribute (state file and recipes store it with no
`storingExceptions` change); the three other constructors (`napariGlados`, `Analysis_dockWidgets`,
`FlowChart_dockWidgets`) pass `alternate` through with `.get()`/`getattr`.

### MATLAB client

- `runMda(..., 'alternate', 'z')` accepts char, string or cellstr via a new
  `glados.Client.toNameList`. Verified in MATLAB R2025b: `'z'`, `"z"`, `{'z'}` → `["z"]`;
  `{{'r1','z','t'}}`, `{'r1','z','t'}`, `["r1" "z"]` → flat lists.
- **Found in passing:** the existing `loop_order` branch wrapped a 1-element cell again, and
  `jsonencode({{'z'}})` is `[["z"]]`; the documented `{{'r1','z','t'}}` form was a nested list
  too, which the route's `list[str]` would reject (422). `loop_order` now uses the same helper.
  Not tested against a running Glados from MATLAB.

### Tests

- `tests/test_mda_plan_alternate.py` (new, 24): order for r1×3/z×3/t×2, parity with two
  enclosing repeats, unaffected inner loops, two alternating levels, indices/count unchanged
  (z×41), validation, timing (outer timed repeat, alternating timed `t` and `r1`),
  `to_pycromanager`, `to_dict` round trip + old dict, metadata summary, arm-once blocks across
  a turnaround, no MIL call on a no-op transition.
- `test_api_routes.py` (+7): echo, empty default, 400 ×2, string form, 422, capability,
  Python client body.
- `test_mda_loop_order_ui.py` (+5): Snake column, removal, panel plan + persistence, restore.
- `test_arm_once_real_cores.py` (+1, slow): the key figure above.

### Open items

- Not run on the rig, and not through a running Glados + MATLAB end to end.
- Java backend untested (as for arm-once).
- The web console (`api/static/console.js`) has no `alternate` field yet.
- This branch must merge after PR #29 (arm-once).
