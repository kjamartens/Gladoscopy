"""Estimate FOV-averaged Zernike aberrations from a z-sweep SMLM movie, for the z focus lock.

Record a movie of a flat sample (e.g. DNA-PAINT nanorulers on the coverslip) while the
stage steps through known z positions, e.g. -1..+1 um in 100 nm steps with 100-200 frames
per step (Glados MDA: z outer, time inner). Then::

    .venv/Scripts/python.exe -m scripts.estimate_psf_aberrations sweep.ome.tif \\
        --pixel-size-nm 108 --na 1.45 --wavelength-nm 670 --n-imm 1.515 --n-med 1.33 \\
        --offset 100 --e-per-adu 0.5

Stage z per frame is read from Micro-Manager / OME metadata; for a plain TIFF give it with
``--z-start-nm -1000 --z-step-nm 100 --frames-per-step 150`` or ``--z-csv z.csv``.

Beads are fine (one frame per step is enough): their size is fitted by default and divided
out (``--bead-diameter-nm``), so the stored PSF is that of a point emitter.

Writes ``<movie>_psf.json`` (load it in the "SMLM z focus lock" RT node via ``psfFile``)
and ``<movie>_psf_report.png``. All PSF modelling is done by ``vectorfit_py``; see
``glados_pycromanager/AutonomousMicroscopy/Real_Time_Analysis/smlm_psf/``. Typical runtime
is several minutes for the default 1500 spots on an 8-core laptop.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np

if __package__ in (None, ''):                            # run as a file, not with -m
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import (  # noqa: E402
    aberration_retrieval, movie_io, psf_file, zernike)


def _bead_arg(text: str):
    if text.strip().lower() in ('fit', 'auto'):
        return None
    value = float(text)
    if value < 0:
        raise argparse.ArgumentTypeError('the bead diameter cannot be negative')
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('movie', help='TIFF / OME-TIFF file or NDTiff directory of the z sweep')
    p.add_argument('--out', help='output JSON (default: <movie>_psf.json)')
    g = p.add_argument_group('optics')
    g.add_argument('--pixel-size-nm', type=float, required=True, help='pixel size in the sample (nm)')
    g.add_argument('--na', type=float, default=1.45)
    g.add_argument('--wavelength-nm', type=float, default=670.0, help='emission peak (nm)')
    g.add_argument('--n-med', type=float, default=1.33, help='sample refractive index')
    g.add_argument('--n-cov', type=float, default=1.52, help='coverslip refractive index')
    g.add_argument('--n-imm', type=float, default=1.515, help='immersion refractive index')
    g.add_argument('--n-imm-nominal', type=float, default=None,
                   help='immersion index the objective is designed for (default: --n-imm)')
    g.add_argument('--working-distance-um', type=float, default=150.0)
    g = p.add_argument_group('camera')
    g.add_argument('--offset', type=float, default=100.0, help='camera offset (ADU)')
    g.add_argument('--e-per-adu', type=float, default=1.0,
                   help='electrons per ADU (vectorfit/Vermeer "gain" is the inverse)')
    g = p.add_argument_group('stage z per frame (overrides metadata)')
    g.add_argument('--z-csv', help='file with one stage z (nm) per frame (last column)')
    g.add_argument('--z-start-nm', type=float, default=None)
    g.add_argument('--z-step-nm', type=float, default=None,
                   help='step between z positions; with --frames-per-step, or for an NDTiff z axis')
    g.add_argument('--frames-per-step', type=int, default=None)
    g = p.add_argument_group('fit')
    g.add_argument('--roi', type=int, default=13, help='ROI size (px): 7, 9, 13, 15, 17, 21 or 27')
    g.add_argument('--threshold', type=float, default=10.0, help='detection threshold (photons/px)')
    g.add_argument('--max-spots', type=int, default=1500)
    g.add_argument('--max-spots-per-frame', type=int, default=30)
    g.add_argument('--frame-stride', type=int, default=1, help='detect in every n-th frame')
    g.add_argument('--outer-iters', type=int, default=8)
    g.add_argument('--modes', default='2,-2 2,2 3,-1 3,1 4,0',
                   help='Zernike (n,m) modes to fit, from 2,-2 2,0 2,2 3,-1 3,1 4,0')
    g.add_argument('--z-range-nm', type=float, default=1000.0, help='fitted z range: +-this')
    g.add_argument('--threads', type=int, default=0, help='vectorfit CPU threads (0 = all)')
    g.add_argument('--bead-diameter-nm', default='fit', type=_bead_arg,
                   help="emitter diameter: 'fit' (default; also absorbs other constant blur), "
                        'a number to hold it fixed, or 0 for point emitters (DNA-PAINT)')
    g.add_argument('--seed', type=int, default=0)
    p.add_argument('--no-report', action='store_true', help='skip the PNG report')
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    movie_path = Path(args.movie)
    out = Path(args.out) if args.out else movie_path.with_name(
        movie_path.name.split('.')[0] + '_psf.json')
    optics = psf_file.Optics(
        na=args.na, wavelength_nm=args.wavelength_nm, n_med=args.n_med, n_cov=args.n_cov,
        n_imm=args.n_imm, n_imm_nominal=args.n_imm_nominal, pixel_size_nm=args.pixel_size_nm,
        working_distance_nm=args.working_distance_um * 1000.0)
    settings = aberration_retrieval.RetrievalSettings(
        roi_size=args.roi, threshold=args.threshold, max_spots=args.max_spots,
        max_spots_per_frame=args.max_spots_per_frame, frame_stride=args.frame_stride,
        n_outer=args.outer_iters, fitted_orders=zernike.parse_orders(args.modes),
        z_range_nm=(-abs(args.z_range_nm), abs(args.z_range_nm)), n_threads=args.threads,
        bead_diameter_nm=args.bead_diameter_nm, seed=args.seed)
    override = movie_io.ZOverride(args.z_csv, args.z_start_nm,
                                  args.z_step_nm if args.frames_per_step else None,
                                  args.frames_per_step)
    t0 = time.perf_counter()
    with movie_io.load_movie(movie_path, override, z_step_nm=args.z_step_nm) as movie:
        print(f'{movie.source}, frames {movie.frame_shape[0]}x{movie.frame_shape[1]} px')
        spots = aberration_retrieval.collect_spots(movie, optics, args.offset, args.e_per_adu, settings)
    result = aberration_retrieval.estimate_aberrations(spots, optics, settings)
    model = result.model
    model.camera = {'offset_adu': args.offset, 'electrons_per_adu': args.e_per_adu}
    model.source = str(movie_path)
    psf_file.save_psf(out, model)
    print(f'\nwrote {out} ({time.perf_counter() - t0:.0f} s)')
    print(summary(model))
    if not args.no_report:
        report = out.with_name(out.stem + '_report.png')
        write_report(result, report)
        print(f'wrote {report}')
    return 0


def milli_lambda(nm, wavelength_nm):
    """nm RMS -> milli-wavelengths RMS (the diffraction limit, Marechal, is ~72 mlambda total)."""
    return 1000.0 * np.asarray(nm, dtype=float) / wavelength_nm


def summary(model: psf_file.PsfModel) -> str:
    lam = model.optics.wavelength_nm
    lines = [f'Zernike coefficients (RMS; 1 mlambda = {lam / 1000:.2f} nm at {lam:.0f} nm):']
    fitted = {tuple(o) for o in model.stats.get('fitted_orders', [])}
    for (n, m), c in zip(model.orders, model.coefs_nm):
        flag = '' if (n, m) in fitted else '  (not fitted)'
        lines.append(f'  Z({n},{m:+d}) {zernike.name(n, m):<22} {c:+7.1f} nm '
                     f'{milli_lambda(c, lam):+7.1f} mlambda{flag}')
    lines.append(f'fitted z vs stage z: slope {model.z_per_stage:+.3f}, focus at stage '
                 f'{model.z_focus_stage_nm:.0f} nm, residual '
                 f'{model.stats.get("z_vs_stage_residual_nm", float("nan")):.0f} nm RMS')
    lines.append(f'spots: {model.stats.get("n_good")} of {model.stats.get("n_spots")} used; '
                 f'median {model.stats.get("median_photons", 0):.0f} photons, '
                 f'{model.stats.get("median_bg", 0):.1f} bg/px; model fit: '
                 f'{model.stats.get("median_deviance_per_px", float("nan")):.2f} deviance/px '
                 '(1 = shot noise)')
    bead = model.stats.get('bead_diameter_nm', 0.0)
    how = 'fitted' if model.stats.get('bead_diameter_fitted') else 'given'
    lines.append(f'emitter (bead) diameter: {bead:.0f} nm ({how}; divided out of the stored PSF)')
    return '\n'.join(lines)


def write_report(result, path) -> None:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import vf

    model = result.model
    fig = plt.figure(figsize=(15, 9), constrained_layout=True)
    grid = fig.add_gridspec(2, 3)

    ax = fig.add_subplot(grid[0, 0])
    w = zernike.pupil_phase_map([tuple(o) for o in model.orders], model.coefs_nm)
    lim = np.nanmax(np.abs(w)) or 1.0
    im = ax.imshow(w, cmap='RdBu_r', vmin=-lim, vmax=lim)
    fig.colorbar(im, ax=ax, label='wavefront (nm)')
    ax.set_title('pupil wavefront (rows = vectorfit x)')
    ax.set_xticks([])
    ax.set_yticks([])

    ax = fig.add_subplot(grid[0, 1])
    labels = [f'{zernike.name(n, m)} ({n},{m:+d})' for n, m in model.orders]
    ax.bar(range(len(labels)), model.coefs_nm, color='tab:blue')
    ax.axhline(0, color='k', lw=0.8)
    ax.set_xticks(range(len(labels)), labels, fontsize=8, rotation=30, ha='right')
    ax.set_ylabel('nm RMS')
    lam = model.optics.wavelength_nm
    ax.secondary_yaxis('right', functions=(lambda v: milli_lambda(v, lam),
                                           lambda v: np.asarray(v) * lam / 1000.0)
                       ).set_ylabel(f'mλ RMS (at {lam:.0f} nm)')
    for i, c in enumerate(model.coefs_nm):
        if c:
            ax.annotate(f'{milli_lambda(c, lam):+.0f} mλ', (i, c),
                        ha='center', va='bottom' if c > 0 else 'top', fontsize=7)
    total = float(np.sqrt(np.sum(np.square(model.coefs_nm))))
    ax.set_title(f'Zernike coefficients (total {total:.1f} nm = '
                 f'{milli_lambda(total, lam):.0f} mλ RMS; '
                 'diffraction limit ~72)')

    ax = fig.add_subplot(grid[0, 2])
    good = result.good
    stage = result.spots.stage_z_nm[good]
    z = result.fit.theta[good, vf.COL_Z]
    ax.plot(stage, z, '.', ms=3, alpha=0.4, color='tab:gray')
    xs = np.linspace(stage.min(), stage.max(), 2)
    ax.plot(xs, model.z_per_stage * (xs - model.z_focus_stage_nm), 'r-',
            label=f'slope {model.z_per_stage:+.3f}')
    ax.set_xlabel('stage z (nm)')
    ax.set_ylabel('fitted z (nm)')
    ax.set_title(f'fitted vs stage z, residual {model.stats["z_vs_stage_residual_nm"]:.0f} nm RMS')
    ax.legend()

    ax = fig.add_subplot(grid[1, 0])
    c = model.curves
    ax.plot(c['z_nm'], c['crlb_z_nm'], 'b-')
    ax.set_xlabel('model z (nm)')
    ax.set_ylabel('CRLB z (nm)', color='b')
    ax.set_ylim(0, min(300, np.nanmax(c['crlb_z_nm']) * 1.1))
    ax2 = ax.twinx()
    ax2.plot(c['z_nm'], c['sign_dll'], 'g-')
    ax2.axhline(6, color='g', ls=':', lw=0.8)
    ax2.set_ylabel('expected dLL above vs below focus', color='g')
    ax.set_title(f'per spot at {c["photons"]:.0f} photons, {c["bg"]:.1f} bg/px')

    ax = fig.add_subplot(grid[1, 1:])
    if result.mean_spots:
        levels = sorted(result.mean_spots)
        top = np.concatenate([result.mean_spots[lv][0] for lv in levels], axis=1)
        bottom = np.concatenate([result.mean_spots[lv][1] for lv in levels], axis=1)
        ax.imshow(np.concatenate([top, bottom], axis=0), cmap='magma')
        r = top.shape[0]
        ax.set_xticks([(i + 0.5) * r for i in range(len(levels))],
                      [f'stage {lv:.0f} nm' for lv in levels], fontsize=8)
        ax.set_yticks([r / 2, 1.5 * r], ['data (mean)', 'model (mean)'])
    ax.set_title('mean spot per stage z: data vs fitted model (incl. bead)')
    bead = model.stats.get('bead_diameter_nm', 0.0)
    fig.suptitle(f'{Path(model.source).name}: FOV-averaged PSF ({model.stats.get("n_good")} spots'
                 + (f', bead {bead:.0f} nm' if bead else '') + ')')
    fig.savefig(path, dpi=110)
    plt.close(fig)


if __name__ == '__main__':
    sys.exit(main())
