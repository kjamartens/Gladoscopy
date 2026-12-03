"""NDTiff -> ImageJ hyperstack patch (Core/fiji_hyperstack.py).

Datasets are written with the real `ndstorage` writer (what Glados and pycromanager
use); the patched files are read back with tifffile, which follows the IFD chain the
way Fiji's TIFF Virtual Stack does, and with ndstorage to show NDTiff readers are
unaffected.
"""
import hashlib
import itertools
import os
import struct
from types import SimpleNamespace

import numpy as np
import pytest

ndstorage = pytest.importorskip("ndstorage")
tifffile = pytest.importorskip("tifffile")

from glados_pycromanager.Core import fiji_hyperstack as fh  # noqa: E402

SHAPE = (8, 10)


def _image(axes):
    value = 1 + sum(10 ** k * (v if isinstance(v, int) else 7)
                    for k, (_, v) in enumerate(sorted(axes.items())))
    return np.full(SHAPE, value % 60000, np.uint16)


def _write(tmp_path, coords, metadata=None, name="acq"):
    ds = ndstorage.NDTiffDataset(str(tmp_path / name), summary_metadata={"t": 1},
                                 writable=True)
    for axes in coords:
        ds.put_image(dict(axes), _image(axes), dict(metadata or {"PixelSizeUm": 0.1}))
    ds.finish()
    path = ds.path
    ds.close()
    return path


def _nested(**sizes):
    """Coordinates for loops given outermost first, e.g. r1=2, z=3, time=4."""
    keys = list(sizes)
    return [dict(zip(keys, v)) for v in itertools.product(*(range(s) for s in sizes.values()))]


def _tifs(folder):
    return sorted(f for f in os.listdir(folder) if f.endswith(".tif"))


def _digest(folder):
    return {f: hashlib.sha256(open(os.path.join(folder, f), "rb").read()).hexdigest()
            for f in sorted(os.listdir(folder))}


def _pages(fn):
    with tifffile.TiffFile(fn) as tif:
        return [p.asarray() for p in tif.pages], tif.pages[0].description


def _imagej_order(names, dims):
    """Coordinates in ImageJ order (c fastest) for the axis names [c, z, t]."""
    out = []
    for t, z, c in itertools.product(range(dims[2]), range(dims[1]), range(dims[0])):
        out.append({n: v for n, v in zip(names, (c, z, t)) if n})
    return out


def test_plain_r1_z_time_maps_by_nesting(tmp_path):
    folder = _write(tmp_path, _nested(r1=2, z=3, time=4))
    before = _digest(folder)
    info = fh.patch_dataset(folder, z_spacing_um=0.25, writer="Gladoscopy test")
    assert info["status"] == "patched"
    assert info["axes"] == ["time", "z", "r1"]
    assert info["dims"] == [4, 3, 2]
    assert info["order"] == fh.ORDER_FILE

    (tif,) = _tifs(folder)
    pages, desc = _pages(os.path.join(folder, tif))
    lines = desc.splitlines()
    assert lines[:7] == ["ImageJ=1.54p", "channels=4", "slices=3", "frames=2",
                         "hyperstack=true", "mode=grayscale", "loop=false"]
    assert "unit=micron" in lines and "spacing=0.25" in lines
    assert "ndtiff_axes=time,z,r1" in lines
    assert "ndtiff_writer=Gladoscopy test" in lines
    assert not any(line.startswith("images=") for line in lines)
    expected = [_image(a) for a in _imagej_order(info["axes"], info["dims"])]
    assert len(pages) == 24
    for got, want in zip(pages, expected):
        np.testing.assert_array_equal(got, want)
    # The new chain runs forwards through the file, so File > Open works.
    with tifffile.TiffFile(os.path.join(folder, tif)) as t:
        offsets = [p.dataoffsets[0] for p in t.pages]
        page0 = t.pages[0]
        assert page0.tags["XResolution"].value == (10_000_000, 1_000_000)
        assert page0.tags["ResolutionUnit"].value == 1
    assert offsets == sorted(offsets)

    # Pixels, metadata and the index are untouched: NDTiff readers still work.
    assert _digest(folder)["NDTiff.index"] == before["NDTiff.index"]
    ds = ndstorage.Dataset(folder)
    for axes in _nested(r1=2, z=3, time=4):
        np.testing.assert_array_equal(ds.read_image(**axes), _image(axes))
    ds.close()


def test_snake_z_orders_by_coordinate_and_flags_virtual_stack(tmp_path):
    coords = []
    for r in range(3):
        zs = range(4) if r % 2 == 0 else reversed(range(4))
        coords += [{"r1": r, "z": z} for z in zs]
    folder = _write(tmp_path, coords)
    logs = []
    info = fh.patch_dataset(folder, writer="w", log=logs.append)
    assert info["axes"] == ["z", "r1", ""] and info["dims"] == [4, 3, 1]
    assert info["order"] == fh.ORDER_VIRTUAL
    assert info["files"][0]["status"] == "patched (open as virtual stack)"
    assert any("TIFF Virtual Stack" in line for line in logs)
    pages, _ = _pages(os.path.join(folder, _tifs(folder)[0]))
    assert len(pages) == 12
    for got, want in zip(pages, _imagej_order(info["axes"], info["dims"])):
        np.testing.assert_array_equal(got, _image(want))  # z bottom -> top every repeat


@pytest.mark.parametrize("coords, reason", [
    (_nested(time=5), "only one axis (time)"),
    ([a for a in _nested(z=3, time=4) if a != {"z": 1, "time": 2}], "do not fill"),
])
def test_one_axis_or_dropped_frame_leaves_files_alone(tmp_path, coords, reason):
    folder = _write(tmp_path, coords)
    before = _digest(folder)
    info = fh.patch_dataset(folder, writer="w")
    assert info["status"].startswith("skipped") and reason in info["status"]
    assert _digest(folder) == before


def test_more_than_three_axes_is_skipped(tmp_path):
    folder = _write(tmp_path, _nested(r1=2, position=2, z=2, time=2))
    before = _digest(folder)
    assert "4 varying axes" in fh.patch_dataset(folder, writer="w")["status"]
    assert _digest(folder) == before


def test_undo_is_byte_exact_and_rerun_is_idempotent(tmp_path):
    folder = _write(tmp_path, _nested(z=3, time=4))
    original = _digest(folder)
    fh.patch_dataset(folder, writer="w", pixel_size_um=0.2)
    patched = _digest(folder)
    assert patched != original
    fh.patch_dataset(folder, writer="w", pixel_size_um=0.2)
    assert _digest(folder) == patched
    assert fh.undo_dataset(folder) == {"NDTiffStack.tif": "undone"}
    assert _digest(folder) == original
    assert fh.undo_dataset(folder) == {"NDTiffStack.tif": "not patched"}


def test_header_points_at_new_chain_and_description_keys(tmp_path):
    folder = _write(tmp_path, _nested(z=2, time=3))
    fn = os.path.join(folder, "NDTiffStack.tif")
    data = open(fn, "rb").read()
    ifd0 = struct.unpack_from("<I", data, 4)[0]
    fh.patch_dataset(folder, writer="w")
    desc = fh.first_description(fn)
    assert fh._description_int(desc, "ndtiff_ifd0") == ifd0
    assert fh._description_int(desc, "ndtiff_length") == len(data)
    new_ifd0 = struct.unpack_from("<I", open(fn, "rb").read(8), 4)[0]
    assert new_ifd0 > len(data) and new_ifd0 % 2 == 0


def test_multi_file_split_patches_each_file_for_its_own_stacks(tmp_path, monkeypatch):
    from ndstorage import ndtiff_file

    def has_space(self, pixels, metadata, per_file=6):  # 6 images = whole (c=3, z=2) stacks
        self._n_in_file = getattr(self, "_n_in_file", 1)
        if self._n_in_file >= per_file:
            return False
        self._n_in_file += 1
        return True

    monkeypatch.setattr(ndtiff_file.SingleNDTiffWriter, "has_space_to_write", has_space)
    folder = _write(tmp_path, _nested(r1=3, z=2, time=3))
    assert len(_tifs(folder)) == 3
    info = fh.patch_dataset(folder, writer="w")
    assert info["axes"] == ["time", "z", "r1"] and info["dims"] == [3, 2, 3]
    assert [f["dims"] for f in info["files"]] == [[3, 2, 1]] * 3
    expected = _imagej_order(info["axes"], info["dims"])
    for k, tif in enumerate(_tifs(folder)):
        pages, desc = _pages(os.path.join(folder, tif))
        assert "frames=1" in desc and len(pages) == 6
        for got, want in zip(pages, expected[6 * k:6 * k + 6]):
            np.testing.assert_array_equal(got, _image(want))
    fh.undo_dataset(folder)


def test_multi_file_split_mid_plane_skips_that_file(tmp_path, monkeypatch):
    from ndstorage import ndtiff_file

    def has_space(self, pixels, metadata):
        self._n_in_file = getattr(self, "_n_in_file", 1)
        if self._n_in_file >= 5:
            return False
        self._n_in_file += 1
        return True

    monkeypatch.setattr(ndtiff_file.SingleNDTiffWriter, "has_space_to_write", has_space)
    folder = _write(tmp_path, _nested(z=2, time=3))
    info = fh.patch_dataset(folder, writer="w")
    statuses = [f["status"] for f in info["files"]]
    assert statuses[0] == "skipped: this file does not hold whole planes"


def test_apply_after_mda_respects_setting_and_records_in_summary(tmp_path):
    from glados_pycromanager.Core.mda_plan import build_plan
    import useq
    folder = _write(tmp_path, _nested(z=3, time=2))
    plan = build_plan(useq.MDASequence(z_plan={"range": 1.0, "step": 0.5},
                                       time_plan={"interval": 0, "loops": 2}),
                      "tz", {})
    recorder = SimpleNamespace(summary={})
    sd = SimpleNamespace(config=SimpleNamespace(mda_config=SimpleNamespace(fiji_hyperstack=False)),
                         _mdaModeParams_useq=plan, hw_pixel_size_um=0.1)
    before = _digest(folder)
    assert fh.apply_after_mda(sd, folder, recorder) is None
    assert _digest(folder) == before

    sd.config.mda_config.fiji_hyperstack = True
    result = fh.apply_after_mda(sd, folder, recorder)
    assert result["status"] == "patched" and sd.mdaFijiHyperstack is result
    assert recorder.summary["fiji_hyperstack"]["dims"] == [2, 3, 1]
    assert "spacing=0.5" in fh.first_description(os.path.join(folder, "NDTiffStack.tif"))
    # Not an NDTiff folder: nothing, and never an exception.
    assert fh.apply_after_mda(sd, str(tmp_path / "nope"), None) is None


def test_capability_is_listed():
    from glados_pycromanager.api.ops.system import CAPABILITIES
    assert "mda.fiji_hyperstack" in CAPABILITIES["acquisition"]


def test_glados_snake_plan_end_to_end(tmp_path):
    """A real `alternate=("z",)` plan (PR #30), written in event order with the
    coordinates Glados' own NDTiff writer uses, comes out z bottom -> top per repeat."""
    import useq
    from glados_pycromanager.Core.mda_plan import build_plan
    from glados_pycromanager.GUI.napariGlados import ndtiff_coordinates

    seq = useq.MDASequence(z_plan={"absolute": [0.0, 0.3, 0.6]},
                           time_plan={"interval": 0, "loops": 2}, axis_order="zt")
    plan = build_plan(seq, ["r1", "z", "t"], {"r1": 3}, ["z"])
    coords = [ndtiff_coordinates(e) for e in plan.events()]
    folder = _write(tmp_path, coords)
    sd = SimpleNamespace(config=SimpleNamespace(mda_config=SimpleNamespace(fiji_hyperstack=True)),
                         _mdaModeParams_useq=plan, hw_pixel_size_um=0.1)
    info = fh.apply_after_mda(sd, folder)
    assert info["axes"] == ["time", "z", "r1"] and info["dims"] == [2, 3, 3]
    assert info["order"] == fh.ORDER_VIRTUAL
    pages, desc = _pages(os.path.join(folder, "NDTiffStack.tif"))
    assert "spacing=0.3" in desc and len(pages) == 18
    for got, want in zip(pages, _imagej_order(info["axes"], info["dims"])):
        np.testing.assert_array_equal(got, _image(want))
