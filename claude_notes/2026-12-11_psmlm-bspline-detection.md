# 2026-12-11 — pSMLM live: B-spline spot detection for varying background

- **Ask:** spot detection in *pSMLM live + SR* is bad on a frame with a strong background gradient.
- **Cause:** the live node never used B-spline. `run()` called `getLocalPeaks_rawIm`: local maxima of
  the **raw** frame above one global `median + stdmult·std`. That finds nothing on the dark side and
  floods the bright side with noise peaks.
- **Fix (user's choice):** ThunderSTORM-style B-spline wavelet detection, `pSMLM.getLocalPeaks_bspline`
  (F2 maxima > `stdmult`·std(F1)), used by `pSMLM_live` and so by `pSMLM_live_precision`.
  `stdmult` is now a **float** in all four pSMLM nodes. Its default is **1.25** in the two live nodes
  (the user set it; the old pSMLM nodes keep 2.0 and their raw detector).
- **Tests:** 3 new in `tests/test_psmlm_live_node.py`; two runs of related tests (pSMLM/RT/discovery: 152 passed, 25 s; NeNA/precision: 106 passed, 23 s; some files overlap).

![before/after](img/2026-12-11_psmlm-bspline-detection.png)
*The user's frame (an 8-bit screenshot). Left: the old detector puts 144 detections in the bright
blob on the right and none on the dark side. Right: B-spline at 1.25 gives 84 detections spread
over the whole field.*

## Details

### Comparison (synthetic, 5 frames of 256², background 20→400 photons/px, Poisson, 150 spots)

| detector | recall dark | recall bright | FP dark / bright |
|---|---|---|---|
| raw median + 2·std (old live) | 0.00 | 0.31 | 0 / 73 |
| DoG σ1/σ3, global std | 0.94 | 0.91 | 0 / 21 |
| B-spline, k=1.0 / 1.2 / 1.5 / 2.0 | 0.90 / 0.85 / 0.76 / 0.59 | 0.89 / 0.83 / 0.76 / 0.60 | 0 / 3.6, 0.4, 0, 0 |
| DoG ÷ local MAD noise, k=4 | 0.94 | 0.87 | 0.2 / 0 |
| Anscombe + DoG, k=4 | 0.96 | 0.88 | 0.6 / 1.2 |

The user turned down Anscombe: the √ transform removes no background. It only evens out the noise,
which grows with the background. The DoG is what removes the background.

### Changes
- `pSMLM.py`: `bsplineWaveletPlanes`, `getLocalPeaks_bspline` (returns no peaks on a constant frame).
- `pSMLM_live.py`, `pSMLM_live_precision.py`: B-spline detection, `stdmult` float 1.25.
- `pSMLM_live_precision` (the NeNA/FRC node) needs no code of its own: its `run()` starts with
  `super().run()`. `test_the_nena_frc_node_detects_with_the_bspline_too` pins that.
- `pSMLM.py`, `pSMLM_image.py`: `stdmult` float (default 2.0) and parsed with `float()` instead of `int()`.

### Follow-up: "NeNA / FRC error: RuntimeError: 25th-percentile NN distance exceeds r_max"
- The user saw this in the precision node's overlay after the switch to B-spline detection.
- **Cause:** `IncrementalNeNAFRC.nena_histogram` stores only next-frame NN distances < `r_max`
  (150 nm), and raised when the 25th percentile of *all* pairs lay beyond it. That happens whenever
  fewer than 25 % of locs have their own molecule in the next frame: sparse blinking, and detections
  spread over the whole field, which the new detector now produces. The exception came out of
  `update()`, so FRC was lost too. Latent second bug: for p25 > 37.5 nm the 4·p25 range ran past
  `r_max`, and its top bins read as zero.
- **Fix:** cap the range at `r_max` and fit anyway; the model's linear term absorbs the random pairs.
  Synthetic stream (80 random locs/frame over 25.6 µm, 10 nm precision), before → after:

  | fraction of molecules seen again next frame | before | after |
  |---|---|---|
  | 0 % | RuntimeError | NeNA n/a, FRC reported |
  | 20 % | RuntimeError | NeNA 10.03 ± 0.03 nm |
  | 50 % | 10.02 nm | 10.02 nm (range not capped) |
- `tests/test_nena_frc_live.py` (4 tests, ~2 s; they fail with the user's error on the old code).
  146 related tests pass (21 s). The subprocess's own log lines (pair counts) don't reach the app's
  log files, so the user's run was diagnosed by reproduction, not from their log.

### Open items
- The phasor fit subtracts no background. In the gradient test, positions came out ~0.5 px toward
  the bright side (x=40 → 40.5, 110 → 110.5).
- Not run in the live app or on raw camera data.
- The example recipes still store `stdmult: "2"` for pSMLM_live. That is a valid float, but with the
  new detector it is a stricter threshold than the new default.
