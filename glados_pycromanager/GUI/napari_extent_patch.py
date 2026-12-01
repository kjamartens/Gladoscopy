"""Keep napari's dims sliders in step with a layer whose data changes shape.

Glados runs napari with ``NAPARI_ASYNC=1``. In that mode napari 0.7.0's
``Layer.refresh()`` only emits ``events.reload`` for the async slicer; the layer's
cached ``extent`` is cleared later, in ``_refresh_sync``, once that slice
completes. An assignment such as ``layer.data = bigger_array`` runs

    _update_dims()  ->  refresh()  (async: extent cache NOT cleared)
    events.data     ->  ViewerModel._on_layers_change()  ->  dims.range

so the viewer recomputes its dims from the *old* cached extent, and nothing
recomputes them once the cache is finally cleared (``_on_layers_change`` listens
to ``events.data``/``scale``/``translate``..., not to the extent events).

The visible symptom: the MDA layer is re-pointed at a new store when the plan's
size changes (``napariGlados._build_mda_layer``, to avoid a ~2 s layer rebuild).
After a 4000-frame MDA followed by a 10400-frame one, the layer held 10400 frames
but the time slider still ended at 4000. Album mode grows its layer by
assignment as well, as do RT nodes and the external API.

``install_extent_patch()`` wraps ``Layer._update_dims`` (called by every layer
type's ``data`` setter before ``events.data``) so it also calls
``Layer._clear_extent()``. That drops the layer's cached extent and emits
``events._extent_augmented``, which is what makes the ``LayerList`` drop its own
cached ranges, so the dims recomputation that follows sees the new shape. Both are
private napari methods; ``tests/test_napari_extent_patch.py`` pins them against
the installed napari and reproduces the stale slider without the patch.
"""
from __future__ import annotations

import functools
import logging

_installed = False


def install_extent_patch() -> bool:
    """Make every napari layer data change clear the layer's extent cache. Idempotent."""
    global _installed
    if _installed:
        return True
    try:
        from napari.layers.base.base import Layer
    except ImportError:
        logging.warning('napari Layer not found; dims may lag behind resized layers')
        return False
    for name in ('_update_dims', '_clear_extent'):
        if not hasattr(Layer, name):
            logging.warning('napari Layer has no %s; dims may lag behind resized layers', name)
            return False

    original = Layer._update_dims

    @functools.wraps(original)
    def _update_dims(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        # Async refresh() leaves the cached extent stale; see the module docstring.
        self._clear_extent()
        return result

    _update_dims._glados_extent_patch = True  # type:ignore[attr-defined]
    Layer._update_dims = _update_dims
    _installed = True
    return True
