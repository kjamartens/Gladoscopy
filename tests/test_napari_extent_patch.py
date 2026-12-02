"""napari's dims follow a layer whose data changes shape, in async mode too.

With NAPARI_ASYNC=1 (which Glados sets) napari 0.7.0 recomputes the dims from a
stale cached extent when `layer.data` is assigned an array of another shape:
after a 4000-frame MDA followed by a 10400-frame one, the re-pointed MDA layer
held 10400 frames while its time slider still ended at 4000.
`napari_extent_patch` clears the extent in `Layer._update_dims`.
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

import napari.layers.base.base as napari_base
from napari.components import ViewerModel
from napari.layers.base.base import Layer

from glados_pycromanager.GUI import napari_extent_patch


@pytest.fixture
def async_napari(monkeypatch):
    """napari's async refresh and slicing, without touching the user's saved settings.

    Returns a ViewerModel factory. Its slicer is switched to async too: with the
    default (sync) slicer the reload that refresh() emits slices at once, which
    clears the extent before the dims update and hides the bug.
    """
    fake = SimpleNamespace(experimental=SimpleNamespace(async_=True))
    monkeypatch.setattr(napari_base, 'get_settings', lambda: fake)
    viewers = []

    def make():
        viewer = ViewerModel()
        viewer._layer_slicer._force_sync = False
        viewers.append(viewer)
        return viewer

    yield make
    for viewer in viewers:
        viewer._layer_slicer.shutdown()


@pytest.fixture
def unpatched(monkeypatch):
    original = getattr(Layer._update_dims, '__wrapped__', Layer._update_dims)
    monkeypatch.setattr(Layer, '_update_dims', original)


def _grow(viewer):
    layer = viewer.add_image(np.zeros((40, 8, 8), np.uint16), name='MDA')
    assert viewer.dims.nsteps[0] == 40
    layer.data = np.zeros((104, 8, 8), np.uint16)
    return layer


def test_napari_still_has_the_patched_methods():
    # Pinned napari 0.7.0: fail loudly if an upgrade renames these.
    assert hasattr(Layer, '_update_dims') and hasattr(Layer, '_clear_extent')
    assert napari_extent_patch.install_extent_patch()
    assert napari_extent_patch.install_extent_patch()  # idempotent
    assert getattr(Layer._update_dims, '_glados_extent_patch', False)


def test_without_the_patch_async_napari_keeps_the_old_slider(async_napari, unpatched):
    # Pins the napari behaviour the patch exists for: if this starts failing,
    # napari fixed it upstream and the patch can go.
    viewer = async_napari()
    layer = _grow(viewer)
    assert layer.data.shape[0] == 104
    assert viewer.dims.nsteps[0] == 40


@pytest.mark.parametrize('sizes', [(40, 104), (104, 25), (40, 104, 25, 300)])
def test_dims_follow_the_layer_with_the_patch(async_napari, sizes):
    napari_extent_patch.install_extent_patch()
    viewer = async_napari()
    layer = viewer.add_image(np.zeros((sizes[0], 8, 8), np.uint16), name='MDA')
    for n in sizes[1:]:
        layer.data = np.zeros((n, 8, 8), np.uint16)
        assert viewer.dims.nsteps[0] == n
        assert viewer.dims.range[0].stop == n - 1


def test_album_style_growth_by_one_frame(async_napari):
    # Album mode assigns buffer[:count] once per snap.
    napari_extent_patch.install_extent_patch()
    viewer = async_napari()
    buffer = np.zeros((8, 4, 4), np.uint16)
    layer = viewer.add_image(buffer[:1], name='Album')
    for count in range(2, 6):
        layer.data = buffer[:count]
        assert viewer.dims.nsteps[0] == count


def test_points_layer_extent_follows_its_data(async_napari):
    napari_extent_patch.install_extent_patch()
    viewer = async_napari()
    points = viewer.add_points(np.array([[0.0, 0.0], [5.0, 5.0]]))
    points.data = np.array([[0.0, 0.0], [50.0, 50.0]])
    assert points.extent.data[1][0] == 50
