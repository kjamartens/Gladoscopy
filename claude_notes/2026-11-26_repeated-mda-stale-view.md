# 2026-11-26 — Repeated MDAs: the real-time view showed the previous MDA

- **Asked:** "Ensure you're at main. When running multiple MDAs after another, the real-time view is often still of the
  old MDA. Fix this." The user came back later: "its still doing this, esp if the mda is a different size than the
  previous one (i.e. different window xy size)".
- **Setup:** the repo was on `docs/uv-install`; `git checkout main && git pull --ff-only` fast-forwarded `main`, which
  was **476 commits behind** `origin/main`.
- **Cause (first round):** two shape/dtype-only checks let a back-to-back MDA with the same dimensions through.
  1. The previous MDA's zarr store, still full of its frames, was reused.
  2. `_layer_matches_plan` accepted a layer of the right shape even when it still displayed the **old** store while
     new frames went to a new one (e.g. the pre-created store on `MMCORE_PLUS`).
- **Fix 1:** each store records the `_mdaModeParamsGeneration` it was made for (`_mda_zarr_store_generation`, set in
  `_create_mda_zarr`); `_discard_mismatched_mda_zarr` also drops a store from an older generation (the same acquisition
  keeps its store, so early `MMCORE_PLUS` writes survive). `_layer_matches_plan(..., store=)` requires
  `layer.data is store`; both reuse sites pass `_current_store(...)`.
- **Cause (second round, different XY size):** `_build_mda_layer` re-pointed any existing layer of the same `ndim`
  (`old_layer.data = store`). The explanation given (napari 0.7 does not reliably rebuild the slice/texture for a
  same-ndim, different-shape data swap) is from the session's code comment and was **not reproduced**.
- **Fix 2:** re-point only when shape **and** dtype are identical (plus `refresh()`); any other shape removes and
  re-adds the layer (~2 s of napari work, only when the shape changed).
- **Tests:** 1483 passed, 15 deselected (`-m "not slow"`, 78.5 s). **Not tried in the GUI or on hardware.**
- **Shipped:** one commit `e00e240` ("fix(display): a new MDA never shows the previous one's frames") on the new
  branch `fix/repeated-mda-stale-view`, pushed on the user's "push all". `gh` is not installed on that machine, so the
  session could not open the PR (it gave the compare URL and a suggested title/body). Git now shows the commit in
  `main` (merge `955eebe` of the branch into `feat/external-api`, which merged as PR #25).

![Before and after flow for a second MDA with the same dimensions](img/2026-11-26_stale-view_store-generation.svg)
*Fix 1: a store is stamped with the plan generation, and a layer must display that very store.*

## Details

![Timeline of the store generation stamp over two acquisitions](img/2026-11-26_stale-view_generation-timeline.svg)
*The generation stamp across two Acquire clicks: S1 is dropped, S2 is created.*

### Changes (`glados_pycromanager/GUI/napariGlados.py`)
- `_create_mda_zarr` stamps the generation per layer name; `_discard_mismatched_mda_zarr(shared_data, layer_name,
  expected_shape, dtype)` discards on a shape/dtype mismatch **or** an older generation.
- `_NO_STORE` / `_current_store(shared_data, layer_name)` give `_layer_matches_plan` a store to compare against.
- `_build_mda_layer`: exact shape+dtype -> reuse the layer (`data = store` if different, then `refresh()`); otherwise
  log "Replacing layer ..." and rebuild. This replaced the `old_layer.ndim == len(expected)` condition.
- `CLAUDE.md`: notes added under "Acquisition storage and scratch directories" (generation per store, `layer.data is store`,
  re-point only on identical shape/dtype).

![Decision flow of _build_mda_layer](img/2026-11-26_stale-view_layer-reuse-rule.svg)
*Fix 2: re-point on an exact shape and dtype match, otherwise remove and re-add the layer.*

### Tests
- New `tests/test_repeated_mda_fresh_store.py`:
  - `test_preinit_recreates_same_shaped_store_for_a_new_acquisition` (same acquisition keeps its store; a new
    generation gets a fresh zeroed one; reuses helpers from `test_preinit_mda_zarr_reset.py`).
  - `test_layer_showing_an_old_store_does_not_match`.
- `tests/test_mda_layer_build.py`: the test expecting layer reuse across sizes (`test_same_ndim_reuses_the_layer_object`)
  was replaced by one for "same shape reuses the layer on a fresh store" and one for "different size replaces the
  layer". They run against a napari `ViewerModel`, so they pin which layer and store are used, not what is drawn.

### Open items
- Never confirmed in the real app with two MDAs of different XY size in a row; the napari re-slice explanation for
  round two is a hypothesis.
- The later repeats/metadata work (`feat/mda-repeats-metadata`, `MDAPlan`) builds on these layer-build rules; not
  re-checked here.
- To let a session open PRs, install the GitHub CLI (`winget install --id GitHub.cli`, then `gh auth login`).
