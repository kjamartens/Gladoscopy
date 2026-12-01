# SMLM z focus lock

The **SMLM z focus lock** real-time analysis keeps a single-molecule sample in focus using the
molecules themselves. It fits the z position of every blink with a *vectorial* PSF model, which
includes your objective's aberrations, and moves the focus stage to hold those molecules at a target
z. It is made for samples whose emitters all sit at one height. DNA-PAINT nanorulers on the
coverslip are the reference case.

It works in two steps:

1. **Calibrate once:** record a z-sweep movie and run `scripts/estimate_psf_aberrations.py`. This
   estimates your microscope's aberrations, averaged over the field of view, and how the fitted z
   follows the stage. The result is a small `*_psf.json` file.
2. **Lock:** activate *SMLM z focus lock (vectorial PSF)* in the Controls tab's real-time analysis
   panel, or as a Real-Time analysis node in a recipe, and point its `psfFile` at that JSON.

All PSF modelling and fitting is done by [vectorfit](https://gitlab.tudelft.nl/imphys/ci/vectorfit)
(`vectorfit-py`; Droste et al., *Optica* 12(8):1220, 2025).

## 1. Record the calibration sweep

Use the same sample type, objective, emission filter and camera settings you will lock on.

- In the Multi-D acquisition tab, set up a **z stack with time points at every z**. Use *z* as the
  outer loop and *time* as the inner loop.
- Suggested sweep: −1 µm to +1 µm around focus in 100 nm steps, with 100–200 frames per step.
- Record it quickly. Drift during the sweep ends up in the calibration.
- The stage z of every frame is read from the saved metadata, which works for NDTiff and OME-TIFF.
  For a plain TIFF, give it on the command line (see below).
- **Beads work too**, and are quicker: one frame per z step (e.g. 50 nm steps) is enough. A bead
  is not a point, though. Its size widens and lengthens the focus, and a point model would then
  place every in-focus bead ~300 nm out of focus. The script therefore fits the bead diameter
  by default and divides it out, so the stored PSF is still that of a point emitter.

## 2. Estimate the aberrations

```powershell
.venv/Scripts/python.exe -m scripts.estimate_psf_aberrations D:\data\sweep_1 --pixel-size-nm 108 --na 1.45 --wavelength-nm 670 --n-imm 1.515 --n-med 1.33 --offset 100 --e-per-adu 0.5
```

Settings you have to provide:

| Option | Meaning |
|---|---|
| `--pixel-size-nm` | Pixel size in the sample plane |
| `--na`, `--wavelength-nm` | Objective NA, and the emission peak |
| `--n-imm`, `--n-med`, `--n-cov` | Refractive indices of the immersion medium, the sample and the coverslip |
| `--offset`, `--e-per-adu` | Camera offset (ADU) and conversion (electrons per ADU). Note: Vermeer's and vectorfit's "gain" is the inverse |
| `--z-start-nm --z-step-nm --frames-per-step` | Stage z for a TIFF without metadata. `--z-csv` also works: one z (nm) per frame |

Optional settings:

| Option | Meaning |
|---|---|
| `--roi` | ROI size in pixels (13 by default). Pick a size that holds the PSF at ±1 µm defocus |
| `--threshold` | Detection threshold, in photons per pixel above background |
| `--max-spots` | How many spots are fitted (1500 by default). More spots give a better estimate but take longer |
| `--modes` | Which Zernike modes are fitted. The default is astigmatism, coma and spherical aberration. Defocus is never fitted, because it cannot be told apart from z |
| `--bead-diameter-nm` | `fit` (default), a number to hold the diameter fixed, or `0` for point emitters such as DNA-PAINT. A fitted diameter is an *effective* blur: it also absorbs stage vibration or drift during the exposure, so it can come out larger than the nominal bead size |

A run takes a few minutes (2.5 min for ~1000 bead spots on a laptop). It writes `sweep_psf.json`
and `sweep_psf_report.png`. Check the report:

- **Zernike coefficients** in nm RMS and in mλ RMS (thousandths of the emission wavelength).
  The total is in the title. Below the Maréchal criterion, ~72 mλ RMS, the system counts as
  diffraction-limited.
- **Model fit** (printed, and stored in the JSON's `stats`): the deviance per pixel, which is ~1
  when the model fits to shot noise. Bright beads show a little more, because a small model error
  is already visible at thousands of photons.
- **Fitted vs stage z:** this should be a straight line. Its slope is close to ±1, and the sign
  depends only on your stage's direction. A large residual means drift, too few spots, or wrong
  optics settings.
- **Data vs model mean spot** at several stage positions. These should look alike.
- **CRLB z and expected ΔLL above vs below focus.** This shows how precisely z can be measured, and
  where the lock can tell *above* from *below* focus. The dotted line marks the default
  `signThreshold`.

## 3. Lock

Activate the analysis and set `psfFile`. The overlay shows the fitted spots, plus a status text:

- the current z estimate and the number of spots it is based on;
- the target z;
- whether the direction is **signed** or found by **direction finding** (see below);
- the moves made so far.

| Parameter | Default | Meaning |
|---|---|---|
| `lockEnabled` | on | Turned off, the node only measures z |
| `targetZnm` | 0 | Target z of the emitters, in the model's z. 0 is in focus |
| `cameraOffset`, `electronsPerADU` | 100, 1 | As for the script |
| `detectionThreshold`, `maxSpotsPerFrame` | 10, 30 | Spot detection |
| `windowS`, `minSpots` | 2 s, 20 | One z estimate uses the spots of the last `windowS` seconds, and needs at least `minSpots` of them |
| `loopGain` | 0.5 | Fraction of the error corrected per move |
| `deadbandNm` | 30 | No move while the error is smaller than this |
| `maxStepNm` | 200 | Largest single move |
| `minIntervalS`, `settleMs` | 1 s, 300 ms | Time between moves, and spots ignored right after a move |
| `maxCrlbZnm` | 100 | Spots with a less precise z are not used |
| `signThreshold` | 6 | Summed log-likelihood difference needed to trust above vs below |
| `zStage` | (focus device) | Stage to move |
| `fitThreads` | 4 | CPU threads used for fitting |

The node moves the stage only while live mode or an MDA is running. While an MDA steps z itself,
the node pauses. It never moves the stage while you scrub through a finished acquisition. Fitting runs
in a separate process, so the GUI stays responsive.

### Without astigmatism: direction finding

Without a cylindrical lens, a PSF above focus looks almost the same as one below focus. The two
are told apart only by the objective's own spherical aberration and by supercritical-angle
fluorescence. Every spot is therefore fitted twice, once above focus and once below, and the
likelihood difference is summed over the window:

- When the evidence is clear, typically a few hundred nm out of focus, the node corrects with the
  signed z.
- Close to focus the evidence fades, and the node switches to **direction finding**. It moves,
  re-measures, and reverses if the error grew. After three reversals in a row it pauses, because the
  data cannot tell the direction there.

A target z of a few hundred nm away from focus, in the region the report shows as signed, avoids the
ambiguity altogether, at the cost of imaging slightly out of focus.
