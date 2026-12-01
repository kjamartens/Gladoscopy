"""Read a calibration movie frame by frame, together with the stage z of every frame.

Supported: TIFF / OME-TIFF (tifffile, one 2-D image per page) and NDTiff directories as
written by Glados/pycromanager (``ndtiff``). Stage z comes from, in order:

1. an explicit override -- a CSV with one z (nm) per frame, or start/step/frames-per-step;
2. per-image Micro-Manager metadata: ``ZPosition_um_Intended``, ``ZPositionUm``,
   ``ZPosition_um`` (um);
3. OME-XML ``Plane PositionZ`` (assumed in IFD order, which is how Micro-Manager writes it);
4. an NDTiff ``z`` axis index times ``z_step_nm`` (only if a step is given).

Anything else leaves z unknown (NaN), which the retrieval refuses -- it needs the sweep.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

MM_Z_KEYS = ('ZPosition_um_Intended', 'ZPositionUm', 'ZPosition_um')

logger = logging.getLogger(__name__)


@dataclass
class ZOverride:
    """Stage z per frame given by hand (nm)."""
    csv_path: str | None = None
    start_nm: float | None = None
    step_nm: float | None = None
    frames_per_step: int | None = None

    def active(self) -> bool:
        return self.csv_path is not None or self.step_nm is not None

    def values(self, n_frames: int) -> np.ndarray:
        if self.csv_path is not None:
            z = _read_z_csv(self.csv_path)
            if len(z) < n_frames:
                raise ValueError(f'{self.csv_path} has {len(z)} z values for {n_frames} frames')
            return z[:n_frames]
        if self.step_nm is None or not self.frames_per_step:
            raise ValueError('a z step needs both --z-step-nm and --frames-per-step')
        start = 0.0 if self.start_nm is None else float(self.start_nm)
        return start + float(self.step_nm) * (np.arange(n_frames) // int(self.frames_per_step))


def _read_z_csv(path) -> np.ndarray:
    values = []
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        cell = line.split(',')[-1].strip()
        try:
            values.append(float(cell))
        except ValueError:
            continue                                     # header / blank lines
    return np.asarray(values, dtype=float)


@dataclass
class Movie:
    n_frames: int
    frame_shape: tuple
    #: Stage z per frame, nm (NaN = unknown).
    z_nm: np.ndarray
    source: str
    _read: Callable[[int], np.ndarray] = field(repr=False, default=None)
    _close: Callable[[], None] = field(repr=False, default=None)

    def frame(self, index: int) -> np.ndarray:
        return self._read(int(index))

    def close(self) -> None:
        if self._close is not None:
            self._close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def load_movie(path, z_override: ZOverride | None = None, z_step_nm: float | None = None) -> Movie:
    path = Path(path)
    if path.is_dir():
        movie = _load_ndtiff(path, z_step_nm)
    elif path.suffix.lower() in ('.tif', '.tiff'):
        movie = _load_tiff(path)
    else:
        raise ValueError(f'{path}: expected a .tif/.ome.tif file or an NDTiff directory')
    if z_override is not None and z_override.active():
        movie.z_nm = z_override.values(movie.n_frames)
    return movie


def _load_tiff(path: Path) -> Movie:
    import tifffile

    tif = tifffile.TiffFile(path)
    pages = tif.pages
    n = len(pages)
    first = pages[0]
    shape = tuple(first.shape[-2:])
    z = np.full(n, np.nan)
    # Per-page Micro-Manager metadata.
    for i in range(n):
        md = _mm_page_metadata(pages[i])
        if md is None:
            if i == 0:
                break                                    # not an MM file: skip the scan
            continue
        z_um = _first_key(md, MM_Z_KEYS)
        if z_um is not None:
            z[i] = 1000.0 * z_um
    if np.all(np.isnan(z)) and tif.ome_metadata:
        z = _ome_plane_z(tif.ome_metadata, n)

    def read(i):
        return pages[i].asarray()

    return Movie(n, shape, z, f'{path.name} (TIFF, {n} frames)', read, tif.close)


def _mm_page_metadata(page):
    tag = page.tags.get('MicroManagerMetadata')
    if tag is None:
        return None
    value = tag.value
    if isinstance(value, (bytes, str)):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def _first_key(md: dict, keys):
    for key in keys:
        if key in md:
            try:
                return float(md[key])
            except (TypeError, ValueError):
                continue
    return None


def _ome_plane_z(xml: str, n: int) -> np.ndarray:
    import xml.etree.ElementTree as ET

    z = np.full(n, np.nan)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return z
    planes = [el for el in root.iter() if el.tag.endswith('}Plane') or el.tag == 'Plane']
    scale = {'nm': 1.0, 'µm': 1000.0, 'um': 1000.0, 'mm': 1e6}
    for i, plane in enumerate(planes[:n]):
        value = plane.get('PositionZ')
        if value is None:
            continue
        unit = plane.get('PositionZUnit', 'µm')
        z[i] = float(value) * scale.get(unit, 1000.0)
    return z


def _load_ndtiff(path: Path, z_step_nm: float | None) -> Movie:
    from ndtiff import Dataset

    ds = Dataset(str(path))
    coords = [c for c in ds.get_image_coordinates_list() if c is not None]
    if not coords:
        raise ValueError(f'{path}: NDTiff dataset holds no images')

    def order(c):
        return tuple(sorted((k, v if isinstance(v, (int, float)) else str(v)) for k, v in c.items()))

    coords.sort(key=lambda c: (c.get('z', 0), c.get('time', 0), order(c)))
    z = np.full(len(coords), np.nan)
    for i, c in enumerate(coords):
        try:
            md = ds.read_metadata(**c)
        except Exception:                                 # noqa: BLE001 - metadata is optional
            md = None
        z_um = _first_key(md, MM_Z_KEYS) if isinstance(md, dict) else None
        if z_um is not None:
            z[i] = 1000.0 * z_um
        elif z_step_nm is not None and 'z' in c:
            z[i] = float(c['z']) * float(z_step_nm)
    first = np.asarray(ds.read_image(**coords[0]))

    def read(i):
        return np.asarray(ds.read_image(**coords[i]))

    return Movie(len(coords), tuple(first.shape[-2:]), z,
                 f'{path.name} (NDTiff, {len(coords)} images)', read, ds.close)
