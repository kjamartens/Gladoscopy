# 2026-11-26: SMLM z focus lock (vectorial PSF) and Zernike estimation script

## Key results
- New RT node **`SMLM_ZFocusLock`**. It fits each blink with a vectorfit_py vectorial PSF and holds
  emitters (e.g. DNA-PAINT nanorulers) at a target z by moving the focus stage.
- New standalone script **`scripts/estimate_psf_aberrations.py`**. From a z-sweep movie it estimates
  FOV-averaged Zernikes plus the z/stage slope and focus, and writes `*_psf.json` and `*_report.png`.
- The library lives in `Real_Time_Analysis/smlm_psf/` (a subpackage, so it is never discovered as a
  node). All PSF maths goes through `vectorfit_py` 0.3.4, now pinned in `pyproject.toml`.
- Python works around three vectorfit_py 0.3.4 binding gaps: no `set_theta` (a ctypes writable view
  is used), an unconvertible `dmudtheta` (finite differences are used), and `update()` holding the
  GIL (fitting runs in a spawned subprocess worker).
- Without astigmatism, each spot is fitted on both z branches, and their ΔLL gives the sign. Near
  focus the controller falls back to direction finding.
- Synthetic end-to-end run: the Zernikes came back within ~1.5 nm of the true values, with slope
  −0.975 (true −1), focus 4994 nm (true 5000) and a 27 nm residual. The run took 3m19s for 600 spots.
- 2026-12-01: committed as `3cebafa` on a new branch, `feat/smlm-zfocus-lock`, and pushed to origin.
  `chore/cleanup-dead-code-docs` had no commits beyond main. No PR is open yet, and the
  `claude_notes/` files are not committed. The user was given a quick-start guide in chat; the
  same steps are in `docs/user-guide/focus-lock.md`.
- 2026-12-01: **the script did not converge on the user's real bead sweep, now fixed (not committed).**
  The movie: 41 frames, 50 nm steps, 1 frame per step, ~168 beads, NA 1.35, 560 nm, 77.86 nm px.
  - Bug 1: every global step was rejected (Zernikes stayed 0). The trial's local Newton response
    H_ll^-1 g_l blew up for spots near focus (H_ll near-singular in z). The fix drops g_l (locals
    are converged) and uses a scale-normalised damped inverse.
  - Bug 2 (physics): beads are not points. In-focus spots were 155 nm wide (moment sigma) against
    109 nm for the model, so every spot near focus was fitted at ±300 nm. New `stack_model.py`: a
    spline of a vectorfit stack convolved with a sphere, plus a vectorised LM. The bead diameter is
    fitted by default and came out at 353 nm.
  - Spherical aberration was ruled out twice (point model and bead model): Z40 = 0 gave the best logL.
  - Result: Zernikes ≤ 6 nm (17 mλ RMS total), residual 130 → 74 nm, deviance 1.33/px, 2m20s.
  - `ROI_NPUPIL[27]` 38 → 70: the old value was 11 % off at 800 nm defocus.
  - The Zernikes are now also shown in mλ (user request).

## Details

### Design decisions (user)
- Calibration uses a z-sweep movie only. The detection path has no astigmatism.
- The library goes in the RTA folder, not `glados_pycromanager/smlm/`.
- vectorfit_py is used rather than reimplementing the PSF. The global Zernike step is a Python LM
  on top of it.

### Files
- `smlm_psf/`:
  - `zernike.py`, `psf_file.py` (versioned JSON), `vf.py` (the adapter);
  - `detection.py`, `movie_io.py` (TIFF/OME/MM metadata, NDTiff, CLI z override);
  - `aberration_retrieval.py`, `simulate.py`;
  - `fit_worker.py` (spawn subprocess), `controller.py`.
- The node `Real_Time_Analysis/SMLM_ZFocusLock.py`, the script `scripts/estimate_psf_aberrations.py`
  and the docs page `docs/user-guide/focus-lock.md` (in the mkdocs nav).
- Tests: `test_smlm_vf_adapter.py`, `test_smlm_controller.py`, `test_smlm_movie_io.py`,
  `test_smlm_aberration_retrieval.py`, `test_smlm_zfocus_lock_node.py`.
- The node-contract tests are extended: `test_subprocess_node_migration.py`,
  `test_rt_replay_recording.py`, `test_node_packages_import_light.py`.
- CLAUDE.md has a new "SMLM z focus lock" section.

### Errors hit and fixes
- Fits started at vectorfit's z=0 got stuck. A coarse z scan against a cached PSF stack now gives
  two-sided starts: 97.5% of signs correct, 15 nm z error.
- `init()` was slow, so it is skipped and the start theta is written directly (identical mu, 3.3x faster).
- Alternating retrieval converged slowly, at ~2 nm per iteration. A profiled Newton/LM step (Schur
  complement) fixed that; it converges in ~5 iterations.
- The sharpest-stage metric was biased by the ROI-median background. It now uses rim background and
  Σs²/(Σs)².
- The report's Zernike bar labels overlapped. They are now on one line and rotated.
- The full suite caught a required `psfFile` with an empty default. Required kwargs must have a
  non-empty default (`test_every_shipped_rt_node_binds_from_its_declared_defaults`). Otherwise
  `buildBoundNode` refuses with "NOT ALL KWARGS PROVIDED" and the panel cannot activate the node.
  - Fix: the default is now the placeholder `C:/path/to/sweep_psf.json`, so the node binds and
    reports "PSF file not found" in its overlay.
  - The two affected test files were rerun: 15 passed in 21.8 s. The whole suite was not rerun.

### Test runtimes
| Tests | Result | Time |
|---|---|---|
| controller + adapter | 14 passed | 3.9 s |
| movie_io | 6 passed | 1.4 s |
| aberration retrieval | 2 passed | 91 s |
| node | 9 passed, incl. the `slow` real-worker test (3 s) | 24.8 s |
| existing node-contract tests | 74 passed | 27.7 s |
| full `pytest -m "not slow"` | 1510 passed, 1 failed (`test_every_shipped_rt_node_binds_from_its_declared_defaults`: empty required `psfFile` default; fixed with a placeholder path, rerun passes) | 2m46s |

### Synthetic report
![report](img/2026-11-26_demo_sweep_psf_report.png)

### 2026-12-01 bead sweep: diagnosis and results
- The user's report, before the fix: Zernikes all 0, a step at focus, residual 130 nm.
  ![before](img/2026-12-01_bead_sweep_report_before_fix.png)
- The user's command used NA 1.35, λ 560 nm, n_med 1.51, pixel 77.86 nm, offset 100 and
  0.25 e⁻/ADU. The rerun output is in the scratchpad (`beads_psf.json`); the user's files on U:
  were not overwritten.
- Instrumented global step, before the fix: ll0 → trials all about −9.5e4, even at lambda 1e12.
  So the local response was the problem, not the Zernike step.
- Per-level table, point model: |z| never below ~250 nm near focus, deviance ~4/px there and ~1 far out.
- Point-model spots vs data (individual in-focus beads, with radial profiles):
  ![spots](img/2026-12-01_bead_vs_point_model_spots.png)
- Scans with full local fits, 1007 spots:

  | Scan | Values | Best logL | Notes |
  |---|---|---|---|
  | Bead diameter | 0–500 | 350–400 | Residual 152 → 86 |
  | Z40, point model | ±150 | 0 | |
  | Z40, bead model | ±60 | 0 | |

- A sphere and a lateral Gaussian (σ ≈ 100 nm) cannot be told apart, so only the diameter was
  kept. It is an effective blur (it may include cryo-stage vibration).
- Remaining:
  - Near-focus deviance ~2.6 at ~8400 photons. It is small in relative terms, and at DNA-PAINT
    photon counts it would not be visible.
  - The fits saturate at ~−600 nm beyond +650 nm stage. That side has few good spots; the robust
    line excludes them.
- New report: ![report](img/2026-12-01_bead_sweep_psf_report.png)
- Tests:

  | Test file | Result | Runtime |
  |---|---|---|
  | `test_smlm_stack_model.py` (new) | 6 passed | 60 s |
  | `test_smlm_aberration_retrieval.py` | 3 passed | 75 s (was ~90 s) |
  | Other SMLM files | 31 passed in total | 106 s |
  | Node contracts + movie_io | 80 passed | 10.5 s |

  `mkdocs build --strict` is clean.

### Open items
- The bead-model fix (2026-12-01) is not committed yet. The user was asked whether to commit and
  push it to `feat/smlm-zfocus-lock`.
- The user should check whether 353 nm matches the nominal bead size. If it is clearly larger,
  the extra blur is likely vibration or drift on the cryo stage.
- The node's live fits still use a point model. That is correct for DNA-PAINT, but a lock on
  beads would need the bead model in the node too.
- Confirm closed-loop behaviour on real hardware and real nanoruler data.
- The node has not been activated in the live GUI.
- vectorfit_py upstream wishes:
  - `Fitter.set_theta`;
  - register `npView<double,5>` for `dmudtheta`;
  - release the GIL in `update()`;
  - a cheap mu evaluation.
- The vectorfit-py PyPI classifier says GPLv3, but the repo's LICENSE says Apache-2.0.
