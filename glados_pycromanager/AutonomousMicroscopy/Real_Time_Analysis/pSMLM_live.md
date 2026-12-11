# pSMLM live

Real-time phasor SMLM (single-molecule localization microscopy). Every analysed
frame is searched for blinking spots, each spot is localized with the phasor
method (pSMLM), and the result is shown next to the live image.

The node always adds one layer, **pSMLM: analysed frame**: the camera frame the
localizations were found in. The live layer moves on while the analysis runs, so
the localizations would otherwise appear to lag one frame behind.

Three switches decide what else it does (and a fourth, AIM, sits under SR render). Each one's settings only appear in the
panel while it is ticked. Flipping a switch while the analysis runs restarts it,
because the switches decide which layers exist.

## Detection

| Parameter | Meaning |
|---|---|
| **ROIradius** | Radius (px) of the fitting window around each spot. 3 suits a PSF of ~1.5 px sigma. |
| **detection** | *B-spline wavelet*: local maxima of wavelet plane F2 (ThunderSTORM-style). Works on an uneven, vignetted background. *Raw threshold*: local maxima of the raw frame above median + k x std; faster, but misses spots on the dark side of an uneven field. |
| **stdmult** | (B-spline) threshold, in standard deviations of wavelet plane F1. Lower finds dimmer spots and more noise. 1.0 to 1.5 is typical. |
| **stdmultRaw** | (Raw) threshold, in standard deviations of the frame. |

## Show localizations

Draws each localization as a red ring (**pSMLM: localizations**) on the analysed
frame. While scrubbing through a finished acquisition the rings replay frame by
frame.

## SR render

Builds a super-resolution image (**pSMLM: SR render**) beside the analysed frame,
10x finer than the camera pixels. Each localization adds a small Gaussian.

| Parameter | Meaning |
|---|---|
| **srSigma** | Width of that Gaussian, in SR pixels (1 SR px = camera px / 10). |

The render is cumulative: it holds every localization of every analysed frame
(also the frames the overlay skipped drawing), refreshes about twice a second, and
does not rewind when you scrub back through an acquisition.

### AIM drift correction

Tick **aimDrift** to correct sample drift in the SR render (in x and y only) with
AIM, adaptive intersection maximization (Ma et al., *Sci. Adv.* 2024), adapted from
Picasso's implementation:

- Localizations are cut into segments of **aimSegmentation** camera frames. The
  first segments form the reference, pooled until it holds 1000 localizations.
- Each later segment is shifted, within **aimSearchRadiusNm** of where the drift is
  heading (extrapolated from the last two matched segments), to the offset where most
  of its localizations land within **aimIntersectNm** of a reference localization.
  When the best shift lies on the edge of that search box, the box is widened (up to
  101 bins) until it does not, so a drift faster than the radius is still followed.
- The best shift must line up at least 10 localizations. With **aimMinSigma** above 0
  it must also beat the median over the whole search box (what any shift gets by
  coincidence) by that many standard deviations; otherwise the drift is left where it
  was. Off (0) by default, as in Picasso. Turn it on (3-5) on data without repeatedly
  blinking sites, where the best shift is noise and the drift would wander off.
- A matched segment is added to the reference at its corrected positions, so each new
  segment is compared with everything corrected so far.
- A localization is drawn at its corrected position. Its frame's drift is
  interpolated between segment midpoints; for the newest ~1.5 segments it is still
  extrapolated, so those localizations are drawn provisionally and move when the
  next segment is scored.

| Parameter | Meaning |
|---|---|
| **aimSegmentation** | Camera frames per segment. Shorter follows faster drift, but each segment needs enough localizations to match: a few hundred at least. |
| **aimIntersectNm** | Distance (nm) within which two localizations count as the same site, about the localization precision. Default 50 (Picasso's is 20). |
| **aimSearchRadiusNm** | How far (nm) a segment may lie from where the drift was heading. Default 500 (Picasso's is 60); widened automatically when the best shift is on the edge. |
| **aimMinSigma** | Accept a segment's shift only when its overlap is this many standard deviations above chance. 0 (default) always takes the best shift. |
| **pixelSizeNm** | Camera pixel size in nm; 0 takes it from Micro-Manager. AIM assumes 130 nm if neither is known. |

Differences from Picasso's AIM, which runs on a finished dataset: instead of
Picasso's second round against the whole corrected dataset, the reference grows as
segments are matched; optionally a match must beat chance (aimMinSigma);
and the drift is interpolated linearly instead of with a spline, so a frame's
correction is final after one more segment. The SR render and NeNA/FRC are corrected;
the localization rings are not. Changing an AIM setting restarts the analysis, and with
it the SR render.

### Debugging the SR render and AIM

Tick **debugInfo** (at the bottom of the list) for a cyan text readout just under
the SR render (zoom out if it is below the visible area; without an SR render it sits
under the analysed frame); the same text goes to the log every 5 s, and with AIM on
each segment adds one log line. Example:

```
SR feed: 450 frames, 6726 locs received; last frame 449
SR canvas 640x640: 5259 locs drawn, 1467 provisional, 0 off the canvas; 1 draws, inbox 0 (max 450)
analysis: frame source ImageNumber, raw frame 449, offset 0, 450 frames analysed, 0 locs in the shown frame
AIM: pixel 100.0 nm, 100 frames/segment, bin 20.0 nm, search 7x7 bins
AIM: 4 segments: 3 matched, 0 no clear match, 0 empty, 1 building the reference; reference 6014 locs
AIM: filling #4 (712 locs so far), final up to frame 350
AIM segment 3: matched; 1517 locs vs 4497 in the reference, best overlap 1051 at (-1, 1) bins vs chance 30 (186.4 sigma, needs 5 and >= 10), peak shift (-19.6, +10.0) nm; drift now (+60.3, -29.2) nm
```

What to look for:

- **SR feed stays at 0 frames**: the render receives nothing (the log also warns).
  Restart Glados after updating; an already running Glados, or a reused analysis
  process, keeps the old code.
- **frame source** is `ImageNumber` (camera frames), `time` (the acquisition's time
  axis) or `counter` (analysed frames only). With `counter`, a segment covers
  `aimSegmentation` *analysed* frames.
- **No segment closes** (`filling #0` keeps growing): the frame number does not
  advance past `aimSegmentation`.
- **analysed frames** (`typically every Nth frame number; largest jump ...; longest
  wait ...`): how the analysed frames are spread over the frame numbers. *empty* AIM
  segments mean a jump longer than a segment: the analysis received no frames for that
  stretch (it was busy, or the frame number itself jumped). The longest wait says how
  long, in seconds.
- **AIM thread**: how long scoring segments takes. It runs on its own thread, so it
  does not hold up the analysis or the display; *frames waiting* growing steadily means
  it cannot keep up.
- **pixel**: if it says 130.0 nm and that is wrong, set **pixelSizeNm**: every AIM
  distance is converted with it.
- **segments**: *matched* moved the drift; *no clear match* kept it (the best shift
  was not clearly better than chance); *empty* had no localizations (no analysed frames
  in that frame range); *building the reference* were pooled into the initial
  reference.
- **best overlap vs chance**: localizations within one bin of the reference at the best
  shift, against the median over the search box, in standard deviations. Mostly *no
  clear match* (the readout then says so) means AIM has nothing to lock on to: too few
  localizations per segment (raise aimSegmentation), an intersection distance below the
  localization precision (raise aimIntersectNm), drift faster than the search radius,
  or a sample without sites that blink repeatedly.
- **search box N** in the segment line larger than set by aimSearchRadiusNm: the best
  shift was on the edge and the box was widened; *at the edge* after widening to 101
  bins means the drift jumped further than that within one segment.

## NeNA / FRC

A text overlay (**pSMLM: NeNA / FRC**) in the top-left corner of the analysed frame
with:

- **NeNA**: localization precision from nearest neighbours in consecutive frames
  (Endesfelder et al. 2014);
- **FRC**: image resolution from Fourier ring correlation (Nieuwenhuizen et al. 2013),
  after merging blinks. With **aimDrift** on, NeNA/FRC get the drift-corrected
  localizations (the FRC line then says *drift-corrected*). AIM never holds them back:
  each frame goes in as soon as AIM has seen it, corrected by AIM's drift estimate at that
  moment. Until AIM has matched its first segment (while it builds its reference) that
  estimate is zero, so those frames go in raw; the FRC line then says
  *drift-corrected (first N frames raw)*. A frame's correction is not revised later.
  Without AIM, drift smears the data and the FRC reports a worse resolution than the
  localizations have;
- **locs**: localizations so far, against how many the stop criterion asks for;
- **STOP**: True once there are enough, by
  `locs > 2.71 / (M * 3 * pi) / NeNA_um^2 * width_um * height_um`.
  It is only reported; nothing stops the acquisition.

The text turns green when STOP is True. The values update every
`updateEveryNFrames` analysed frames, in the background. The very first update
compiles code and can take up to a minute; later ones take well under a second.

| Parameter | Meaning |
|---|---|
| **MFactor** | M in the stop criterion. Larger M needs fewer localizations. |
| **updateEveryNFrames** | Analysed frames between two updates. |
| **pixelSizeNm** | Camera pixel size in nm (shared with AIM). 0 takes it from Micro-Manager. If neither is known the overlay says so. |
| **frcMergeNm** | Localizations in consecutive frames closer than this (nm) count as one blink for the FRC. 0 = off. |
| **frcSplits** | Number of random half-splits averaged for the FRC. 1 is fastest and gives no error estimate. |
| **frcPixelNm** | Pixel size (nm) of the images the FRC compares. Too coarse and the FRC reports *finer than Nyquist*. |
| **frcSmoothing** | Smoothing of the FRC curve before its 1/7 crossing is read: *Gaussian* (default), *webSMLM (1-2-1)* to match webSMLM exactly, or *None*. |
| **frcSmoothSigma** | (Gaussian) width of the smoothing, in 1/nm. |
| **restartOnFrameReset** | Start NeNA/FRC over when the frame number goes back (a new acquisition). Off: keep accumulating, which suits live mode, where an exposure change restarts the frame count. |

### Caveats

- NeNA needs localizations in *consecutive* camera frames. In live mode with the
  'latest' pull policy, or when the analysis cannot keep up, frames are skipped;
  that lowers the number of pairs (the overlay shows the analysed fraction) but
  does not bias the value.
- The localization count, and so STOP, counts raw localizations; the FRC uses
  merged ones.
