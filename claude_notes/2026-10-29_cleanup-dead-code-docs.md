# 2026-10-29: Cleanup of dead code and stale docs, and the MkDocs site

## Key points

- Phase 0, on `main` and pushed: merged `fix/reload-custom-nodes-rt-kwargs` and `docs/uv-install`. Committed the session notes; `/claude_notes` is no longer git-ignored.
- Deleted these branches: `ui_improvements`, `feature/one-click-launch`, `docs/uv-install` (all already merged) and `fix/reload-custom-nodes-rt-kwargs`.
- Branch `chore/cleanup-dead-code-docs` has 10 commits:
  - dead files;
  - the SMIPC laser UI;
  - dead functions, shims and commented-out code, plus the RT eval escape hatch;
  - dependencies;
  - the CC BY-NC-SA 4.0 licence;
  - repo hygiene;
  - `Core/__init__.py`;
  - the MkDocs site;
  - archived plans plus CLAUDE.md;
  - stardist.
- **Bug found:** `Core/` had no `__init__.py`, so a non-editable wheel (`packages.find`) left out MIL, MDAGlados and the service. Editable installs hid it. Fixed.
- **Docs:** a MkDocs Material site set up like inSiliScope's, built from `docs/` and deployed by `.github/workflows/pages.yml`. The API reference comes from mkdocstrings (static analysis). `make docs` runs a strict build. The Help buttons open `docs_links.DOCS_URL`.
- **stardist cannot be a dependency on py3.13.** It has no wheel, and building from source needs `numpy.distutils`. It was never installed; the StarDist node imports it lazily, so the node can't run in this env.
- **The PR is not to be merged yet.** The user is testing it and reports errors to fix on the same branch.
- **First reported error fixed:** Add to Album crashed with a napari `IndexError`. The fix is in commit 3b38254; the rule now in CLAUDE.md is never to change a napari layer's ndim after it is created.
- **Second reported error fixed (commit 0d89cb0):** a fast MDA (10 ms, 500 t × 3 z, Python backend, inSiliScope) stuttered for 5–15 s at the start, and one run displayed nothing. There were three causes:
  - **stale store reuse:** about 1100 frames failed with `BoundsCheckError`;
  - **`import zarr` on the GUI thread:** about 4 s;
  - **store deletion on the GUI thread:** 3.3 s for 1500 files.

  The first display update went from 6.9 s to 2.1 s; the rest is napari's own `add_image`. Repro: `scratchpad/repro_mda.py` (a runpy launcher, a copied AppData, and a GUI-thread stall sampler).
- **Third round, implemented in commit 871a728 (user: "do it"):**
  - Real-app repro, same MDA: first display update **0.042 s** (was 2.1 s); the layer is built at the Acquire click (one 1.0 s GUI gap there, while the camera is still starting).
  - After a scrub to (z=1, t=400) at MDA end, that slice was filled after **0.23 s**; the corner slices after 18.7 s.
  - Tests: new `test_mda_layer_build.py` (10, ~15 s) and `test_napari_layer_list.py` (7), plus 5 cursor-order tests in `test_mda_backfill.py`. Fast suite: 1478 passed in 82 s.
  - Follow-up: the spinner still showed, on top of a working thumbnail, because an MDA layer stays "unloaded" for the whole acquisition. The spinner now also needs the thumbnail to be unchanged for 1 s. Repro: unloaded in 67 of 96 samples, spinner due in 0. Layer-list tests: 8 passed (~32 s, mostly imports).
  - The three items, as designed:
  - **Layer-list thumbnail spinner.** napari 0.7 marks every layer as loading on each async slice request. During an MDA, each displayed frame moves the dims and cancels the pending request, so `loaded` stays False and the delegate draws the spinner instead of the thumbnail (`_layer_delegate._paint_loading` / `_paint_thumbnail`). Fix: patch the delegate to always draw the thumbnail and to show the spinner only after more than 1 s unloaded. Also refresh the thumbnail periodically.
  - **Backfill order.** `_backfill_missing_slices` runs on the vis worker thread in event order and refreshes once at the end. Fix: fill in nearest-to-cursor order, keeping the cursor from `dims.events.current_step` and re-sorting only when it moves. Refresh the layer when the current slice is filled.
  - **Layer build.** Create the MDA layer at the Acquire click; Acquire to first frame is 1–5 s in practice. Swap `layer.data` when the ndim matches instead of rebuilding. Warm napari's first image layer at startup-ready (first `add_image` 0.71 s vs 0.26 s afterwards).
- **Verification:**
  - full pytest: 1463 passed in 84 s; fast suite 1448 in ~91 s;
  - `mkdocs build --strict` passes;
  - `npe2 validate` passes;
  - `--auto-demo --startup-exit` is clean (ready 30.9 s);
  - the Help buttons open the right URLs.

## Details

### Decisions (user)

- Licence: CC BY-NC-SA 4.0, with the official legal code in `LICENCE`. The vendored Nodz code keeps MIT (`GUI/nodz/LICENSE.txt`).
- Deleted: the SMIPC laser stack and the `GLADOS_RT_EVAL_DISPATCH` hatch.
- Kept: the 'mda' live path and the `napariOverlay.draw*` helpers.
- Plan files moved to `docs/plans/`, and the "continue" protocol was removed from CLAUDE.md.
- Dependencies:
  - dropped torchvision, segment-anything, mobile-sam, timm, flask, slackeventsapi, bioio and markdown;
  - kept keras/h5py/tqdm as transitive pins;
  - added torch and scikit-image;
  - replaced `slack` with `slack-sdk` (`notify/slack.make_slack_client`);
  - package-data now ships `GUI/*.json` and `ExampleRecipes/*`.
- Docs: the inSiliScope-style site. The `docs/` snapshots were deleted, the walkthrough trimmed to `ExampleRecipes/01-04`, and in-app help opens the site. Contact is koenjamartens@gmail.com.
- `demo_settings.mk` is now untracked; `demo_settings.mk.example` is tracked (the tests read it).

### Errors hit

- **Split commit:** laser files `git rm`'d early landed in the wrong commit. Fixed by resetting and recommitting.
- **Removed imports:** deleting the `HelperFunctions` import also removed the binding of the name `glados_pycromanager` in utils, which the help methods used. Fixed when the help methods were rewritten.
- **conftest:** it patched `utils.appdirs`, which is no longer imported, and that caused 63 errors. Fixed by dropping the patch.
- **mkdocstrings:**
  - it could not collect `Core.*` (namespace package), which is how the wheel bug above was found;
  - griffe wanted annotations on `*args`/`**kwargs` in `registry.dispatch`.
- **`make dev` and stardist:** failed on stardist's source build; removed from the dependencies.

### Open items / follow-ups for the user

- Enable Pages once: Settings → Pages → Source: GitHub Actions.
- The StarDist node cannot run: stardist is not installable on py3.13. Its threshold kwargs *are* passed through; an earlier "ignored" suspicion was only unused local variables.
- `nodz_openScoringEndVarDialog` is referenced but not defined: double-clicking a *Scoring end* node.
- `make lint`/`ci` cannot pass: about 1700 ruff findings; CI uses `--exit-zero`.
- `Code-cleanup` branch still exists (not asked to delete).
- `stash@{0}` (FFT_im debug hack) and older stashes were left alone.

### Errors reported while testing the PR

- **Add to Album → `IndexError: tuple index out of range`** in napari's `_on_matrix_change` (`_vispy/layers/base.py:202`). The Album layer was created 2-D and became 3-D on the second snap. napari 0.7.0 sizes `_world_to_layer_units_scale` to ndim at creation only. This bug predates the cleanup. Fix: the layer is 3-D from the first snap (commit 3b38254). Album tests: 13 passed in 0.5 s; fast suite: 1449 passed in 137 s.
- **Layer-list spinner drawn over the thumbnail (commit b1e311d).** After 871a728 the thumbnail showed, but the spinner sat on top of it during an MDA. Cause: napari marks a layer unloaded on every slice request, and every displayed frame moves the dims, so an MDA layer is unloaded for the whole acquisition. The "1 s unloaded" rule was therefore always met. Fix (`napari_layer_list._spinner_due`): the spinner also needs the thumbnail to have been unchanged for `SPINNER_DELAY_S`. Progress is detected by the identity of `layer.thumbnail`, since napari's setter assigns a new array; FastImage throttles thumbnails to 0.5 s, under the 1 s delay.
  - Verified by sampling the MDA layer every 250 ms in the real-app repro (10 ms, 500 t × 3 z): unloaded in 67 of 96 samples, spinner due in 0. First display update 0.034 s; the slice under the cursor filled in 0.32 s.
  - Tests: `tests/test_napari_layer_list.py`, 8 passed in 32 s (mostly import time). It adds `test_no_spinner_while_the_thumbnail_keeps_changing`. Not re-run: the full fast suite, since only this module and its test changed.
  - The user confirmed it looks good in the real app.
