"""The PSF calibration file: optics + FOV-averaged Zernikes + the stage/z relation.

Written by ``scripts/estimate_psf_aberrations.py``, read by the ``SMLM_ZFocusLock`` node.
A small versioned JSON so it can be inspected and hand-edited.

The z convention is vectorfit's own (``ZType = stage``): a fitted ``z_nm`` is the emitter's
position relative to the focal plane as vectorfit defines it. The calibration measured how
that z responds to the stage: ``z_nm ~= z_per_stage * (stage_nm - z_focus_stage_nm)``. The
sign of ``z_per_stage`` depends on the microscope (and, without astigmatism, is tied to the
sign convention of the even Zernikes); the node only ever uses it to turn a z error into a
stage move, so either way the correction comes out right.
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .zernike import VF_ORDERS

FORMAT = 'glados-vectorial-psf'
VERSION = 1


@dataclass
class Optics:
    """Optical parameters, in vectorfit's terms."""
    na: float = 1.45
    wavelength_nm: float = 670.0
    n_med: float = 1.33
    n_cov: float = 1.52
    n_imm: float = 1.515
    #: Refractive index the objective is designed for; None = n_imm.
    n_imm_nominal: float | None = None
    pixel_size_nm: float = 100.0
    working_distance_nm: float = 150e3

    def nominal_immersion(self) -> float:
        return self.n_imm if self.n_imm_nominal is None else self.n_imm_nominal


@dataclass
class PsfModel:
    optics: Optics = field(default_factory=Optics)
    roi_size: int = 13
    #: Aberration orders and their RMS coefficients (nm), in vectorfit_py's fixed order.
    orders: list = field(default_factory=lambda: [list(o) for o in VF_ORDERS])
    coefs_nm: list = field(default_factory=lambda: [0.0] * len(VF_ORDERS))
    #: Allowed fitted z range (vectorfit ZSpread), nm.
    z_range_nm: list = field(default_factory=lambda: [-1000.0, 1000.0])
    #: d(fitted z)/d(stage z). 1.0 / -1.0 for a perfect, index-matched calibration.
    z_per_stage: float = 1.0
    #: Stage position (nm, as recorded in the calibration movie) where fitted z = 0.
    z_focus_stage_nm: float | None = None
    camera: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    curves: dict = field(default_factory=dict)
    source: str = ''
    created: str = ''

    def coef_vector(self):
        """Coefficients as a length-6 list in :data:`VF_ORDERS` order."""
        by_order = {tuple(o): float(c) for o, c in zip(self.orders, self.coefs_nm)}
        return [by_order.get(o, 0.0) for o in VF_ORDERS]


def model_to_dict(model: PsfModel) -> dict:
    data = asdict(model)
    data['created'] = model.created or _dt.datetime.now().isoformat(timespec='seconds')
    return {'format': FORMAT, 'version': VERSION, **data}


def model_from_dict(data: dict, origin: str = 'PSF data') -> PsfModel:
    if data.get('format') != FORMAT:
        raise ValueError(f'{origin} is not a {FORMAT} file (format={data.get("format")!r})')
    if int(data.get('version', 0)) > VERSION:
        raise ValueError(f'{origin} has version {data["version"]}; this Glados reads up to {VERSION}')
    optics = Optics(**data.get('optics', {}))
    model = PsfModel(
        optics=optics,
        roi_size=int(data.get('roi_size', 13)),
        orders=[list(o) for o in data.get('orders', [list(o) for o in VF_ORDERS])],
        coefs_nm=[float(c) for c in data.get('coefs_nm', [0.0] * len(VF_ORDERS))],
        z_range_nm=[float(v) for v in data.get('z_range_nm', [-1000.0, 1000.0])],
        z_per_stage=float(data.get('z_per_stage', 1.0)),
        z_focus_stage_nm=(None if data.get('z_focus_stage_nm') is None
                          else float(data['z_focus_stage_nm'])),
        camera=dict(data.get('camera', {})),
        stats=dict(data.get('stats', {})),
        curves=dict(data.get('curves', {})),
        source=str(data.get('source', '')),
        created=str(data.get('created', '')),
    )
    if len(model.orders) != len(model.coefs_nm):
        raise ValueError(f'{origin}: {len(model.orders)} orders but {len(model.coefs_nm)} coefficients')
    for o in model.orders:
        if tuple(o) not in VF_ORDERS:
            raise ValueError(f'{origin}: order {o} is not one of the vectorfit_py orders {VF_ORDERS}')
    if not model.z_per_stage:
        raise ValueError(f'{origin}: z_per_stage is 0')
    return model


def save_psf(path, model: PsfModel) -> Path:
    path = Path(path)
    path.write_text(json.dumps(model_to_dict(model), indent=2, default=_jsonable), encoding='utf-8')
    return path


def load_psf(path) -> PsfModel:
    path = Path(path)
    return model_from_dict(json.loads(path.read_text(encoding='utf-8')), origin=str(path))


def _jsonable(value):
    """json.dumps fallback for numpy scalars/arrays."""
    try:
        import numpy as np
        if isinstance(value, np.ndarray):
            return value.tolist()
        if isinstance(value, np.generic):
            return value.item()
    except ImportError:  # pragma: no cover
        pass
    raise TypeError(f'not JSON serialisable: {type(value)}')
