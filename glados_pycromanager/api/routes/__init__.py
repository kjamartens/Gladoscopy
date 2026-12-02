"""FastAPI routers, one per capability group, mounted under ``/api/v1``.

Handlers are plain ``def`` (FastAPI runs them on its worker threadpool), except the
event and stream endpoints, which are ``async`` so a waiting client does not hold a
worker thread.
"""


def build_routers(ctx, settings):
    from glados_pycromanager.api.routes import (
        acquisition,
        hardware,
        images,
        napari,
        recipes,
        rt,
        signals,
        system,
    )
    return [module.router(ctx, settings) for module in
            (system, hardware, acquisition, images, recipes, rt, napari, signals)]
