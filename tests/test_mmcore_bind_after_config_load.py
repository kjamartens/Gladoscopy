"""PyMMCorePlus: the core is bound to MIL only after its configuration is loaded.

`MIL.set_core` fires the hardware-mirror callback, which reads exposure, pixel size
and ROI through MIL -- and MIL caches them. Before `loadSystemConfiguration` there
is no camera, so those reads gave 0.0 and the zeros stayed cached: the external API
reported pixel size 0, napari logged "Pixel size in MM set to 1" and scaled layers
by 1 um.
"""
import os
import re

import pytest

from glados_pycromanager.Core import microscopeInterfaceLayer as MIL

pymmcore_plus = pytest.importorskip("pymmcore_plus")

GUI_NAPARI = os.path.join(os.path.dirname(__file__), "..", "glados_pycromanager", "GUI", "GUI_napari.py")


def test_both_launch_paths_load_the_config_before_binding_the_core():
    with open(GUI_NAPARI, encoding="utf-8") as f:
        source = f.read()
    sites = [m.start() for m in re.finditer(r"CMMCorePlus\(mm_path=", source)]
    assert len(sites) == 2, "expected the CLI-override and the start-dialog construction sites"
    for start in sites:
        block = source[start:start + 1500]
        assert "loadSystemConfiguration" in block and "set_core(" in block
        assert block.index("loadSystemConfiguration") < block.index("set_core("), block[:400]
        assert "set_core(CMMCorePlus" not in block


def _demo_core():
    mm = pymmcore_plus.find_micromanager()
    if not mm:
        pytest.skip("no Micro-Manager install for pymmcore-plus")
    cfg = os.path.join(mm, "MMConfig_demo.cfg")
    if not os.path.exists(cfg):
        pytest.skip("MMConfig_demo.cfg not found")
    return pymmcore_plus.CMMCorePlus(mm_path=mm), cfg


def _mirrored(core, cfg, load_first):  # noqa: D103
    mil = MIL.MicroscopeInterfaceLayer()
    seen = {}
    mil.set_hardware_mirror(lambda reason: seen.update(
        exposure=mil.get_exposure(), pixel_size=mil.get_pixel_size_um()) if reason == "core" else None)
    if load_first:
        core.loadSystemConfiguration(cfg)
        mil.set_core(core)
    else:
        mil.set_core(core)
        core.loadSystemConfiguration(cfg)
    return seen, mil


def test_binding_before_the_config_load_caches_zeros_and_after_does_not():
    core, cfg = _demo_core()
    seen, mil = _mirrored(core, cfg, load_first=False)
    assert seen["exposure"] == 0.0  # the bug this order caused
    assert mil.get_exposure() == 0.0  # ...and it stays cached

    core2 = pymmcore_plus.CMMCorePlus(mm_path=pymmcore_plus.find_micromanager())
    seen, mil = _mirrored(core2, cfg, load_first=True)
    assert seen["exposure"] == core2.getExposure() > 0
    assert seen["pixel_size"] == core2.getPixelSizeUm()
