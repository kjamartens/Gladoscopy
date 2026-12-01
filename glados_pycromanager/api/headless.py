"""EXPERIMENTAL: serve the external API from a Glados without a GUI.

    python -m glados_pycromanager.api.headless --backend PyMMCorePlus --config X.cfg [--port 8765]
    python -m glados_pycromanager.api.headless --demo        # pymmcore-plus' demo config

This is the boilerplate the user asked for alongside the GUI-attached API. What
works headless today is everything that only needs the hardware: status, snap,
exposure, stages, config groups, device properties, ROI, images of snaps, signals
and events. Live mode, MDAs, recipes, RT analysis and napari answer HTTP 501,
because in Glados they are built around the napari handlers and the Nodz dock.

TODO(headless), in order of value:
* a GUI-free live/MDA path (the acquisition workers minus the napari display);
* recipe execution without the Nodz widgets (``autonomous/executor.py`` is a mixin
  on the dock today);
* the JAVA and Python backends (see ``GUI_napari.start_headless`` /
  ``connect_headless_core`` for how the GUI starts them).
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys


def _build_core(args):
    if args.backend != "PyMMCorePlus":
        raise NotImplementedError(
            f"headless backend {args.backend!r} is not implemented yet; see "
            "GUI_napari.start_headless / connect_headless_core for how the GUI starts it")
    from pymmcore_plus import CMMCorePlus
    core = CMMCorePlus()
    if args.demo:
        core.loadSystemConfiguration()  # pymmcore-plus' bundled demo config
    else:
        core.loadSystemConfiguration(args.config)
    return core


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--backend", default="PyMMCorePlus",
                        choices=["PyMMCorePlus", "Python", "JAVA"])
    parser.add_argument("--config", help="Micro-Manager .cfg file")
    parser.add_argument("--demo", action="store_true", help="Use pymmcore-plus' demo config")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", default=None)
    args = parser.parse_args(argv)
    if not (args.config or args.demo):
        parser.error("give --config or --demo")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    import pymmcore  # noqa: F401 -- before Qt (see win_runtime.py)
    from PyQt5.QtCore import QCoreApplication, Qt, QTimer

    # Shared_data's module tree imports QtWebEngine, which must precede any app.
    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    from glados_pycromanager.api.runtime import start_api, stop_api
    from glados_pycromanager.Core.microscopeInterfaceLayer import MicroscopeInterfaceLayer
    from glados_pycromanager.GUI.sharedFunctions import Shared_data

    app = QCoreApplication.instance() or QCoreApplication(sys.argv)

    shared_data = Shared_data()
    mil = MicroscopeInterfaceLayer()
    shared_data.MILcore = mil
    mil.set_core(_build_core(args))
    shared_data.refresh_hardware_mirror()
    shared_data.start_microscope_service()
    server = start_api(shared_data, has_gui=False, port=args.port, host=args.host)
    print(f"Glados headless API on {server.url}  (Ctrl+C to stop)", flush=True)

    def _quit(*_):
        app.quit()

    signal.signal(signal.SIGINT, _quit)
    # Let Python see Ctrl+C while Qt's loop runs.
    tick = QTimer()
    tick.timeout.connect(lambda: None)
    tick.start(200)
    try:
        app.exec_()
    finally:
        stop_api(shared_data)
        shared_data.stop_microscope_service()
    return 0


if __name__ == "__main__":
    sys.exit(main())
