"""A second MDA under the same layer name must not show the first one's frames.

A same-shaped store from the previous acquisition used to be reused (still
holding the old frames), and a same-shaped layer was accepted as matching even
while it still displayed the old store and new frames went to a new one.
"""
from __future__ import annotations

import types

import numpy as np

import glados_pycromanager.GUI.napariGlados as napariGlados
from glados_pycromanager.GUI.sharedFunctions import Shared_data
from tests.test_preinit_mda_zarr_reset import _handler_for, _pycromanager_events, _seed_mil


def _start_acquisition(shared_data):
    shared_data._mdaModeParams = _pycromanager_events(time=[0, 1, 2])


def test_preinit_recreates_same_shaped_store_for_a_new_acquisition():
    sd = Shared_data()
    _seed_mil(sd, 8, 8)
    sd.newestLayerName = "MDA"
    handler = _handler_for(sd)

    _start_acquisition(sd)
    assert handler._preinit_mda_zarr(sd) is True
    first = sd.mdaZarrData["MDA"]
    first[0] = 7
    # Same acquisition: the store is kept.
    assert handler._preinit_mda_zarr(sd) is False
    assert sd.mdaZarrData["MDA"] is first

    _start_acquisition(sd)
    assert handler._preinit_mda_zarr(sd) is True
    second = sd.mdaZarrData["MDA"]
    assert second is not first
    assert not np.any(second[0][...])


def test_layer_showing_an_old_store_does_not_match():
    store = np.zeros((3, 8, 8), dtype=np.uint16)
    layer = types.SimpleNamespace(data=np.zeros((3, 8, 8), dtype=np.uint16))
    assert napariGlados._layer_matches_plan(layer, [3], (8, 8), np.uint16)
    assert not napariGlados._layer_matches_plan(layer, [3], (8, 8), np.uint16, store=store)
    layer.data = store
    assert napariGlados._layer_matches_plan(layer, [3], (8, 8), np.uint16, store=store)
