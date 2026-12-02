"""The subprocess the focus-lock node fits in.

``vectorfit_py``'s ``Fitter.update()`` holds the GIL for the whole fit (measured: other
Python threads ran at 0.6 % of their normal rate), so a fit on the node's in-process
QThread would freeze the GUI for as long as it runs. The node itself has to stay
in-process (``__needsLiveCore__``) to move the stage, so the fitting alone moves here.

One batch is in flight at a time: the node submits the spots of one frame, and only when
the previous batch has come back -- so the worker never builds a backlog and the z it
reports is never older than one fit.

The child exits on a ``None`` message, or by itself once its parent is gone (the app
leaves through ``os._exit``, which skips multiprocessing's own cleanup of daemon children).
"""

from __future__ import annotations

import logging
import os
import queue
import traceback

import numpy as np

from .psf_file import PsfModel, model_from_dict, model_to_dict

logger = logging.getLogger(__name__)

#: How often the idle child checks whether its parent is still alive.
PARENT_POLL_S = 1.0


def pack(result) -> dict:
    """The parts of a ``vf.TwoBranchResult`` the node needs (no model images)."""
    from . import vf
    best = result.best
    return {
        'z_pos': result.z_pos, 'z_neg': result.z_neg,
        'crlb_z_pos': result.crlb_z_pos, 'crlb_z_neg': result.crlb_z_neg,
        'delta_ll': result.delta_ll,
        'row_nm': best.theta[:, vf.COL_ROW] if len(best) else np.empty(0),
        'col_nm': best.theta[:, vf.COL_COL] if len(best) else np.empty(0),
        'photons': best.theta[:, vf.COL_N] if len(best) else np.empty(0),
        'bg': best.theta[:, vf.COL_BG] if len(best) else np.empty(0),
        'converged': best.converged, 'outlier': best.outlier,
    }


class _Fitter:
    """Holds the model; fits one batch. Shared by the child and the inline (test) worker."""

    def __init__(self, model: PsfModel, n_threads: int):
        from . import vf
        self._vf = vf
        self.model = model
        self.coefs = model.coef_vector()
        self.n_threads = n_threads

    def fit(self, rois, centres, frame_shape) -> dict:
        vf = self._vf
        setup = vf.FitSetup(self.model.optics, self.model.roi_size, tuple(frame_shape),
                            tuple(self.model.z_range_nm), n_threads=self.n_threads)
        return pack(vf.fit_two_branch(setup, rois, centres, self.coefs))


def _worker_main(in_q, out_q, model_dict, n_threads):
    try:                                                  # vectorfit's C++ prints progress
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
    except OSError:
        pass
    import multiprocessing as mp

    parent = mp.parent_process()
    try:
        fitter = _Fitter(model_from_dict(model_dict), n_threads)
    except Exception:                                     # noqa: BLE001 - report, then exit
        out_q.put(('__init_error__', None, traceback.format_exc()))
        return
    out_q.put(('__ready__', None, None))
    while True:
        try:
            msg = in_q.get(timeout=PARENT_POLL_S)
        except queue.Empty:
            if parent is not None and not parent.is_alive():
                return
            continue
        if msg is None:
            return
        batch_id, rois, centres, frame_shape = msg
        try:
            out_q.put((batch_id, fitter.fit(rois, centres, frame_shape), None))
        except Exception:                                 # noqa: BLE001
            out_q.put((batch_id, None, traceback.format_exc()))


class FitWorker:
    """One fitting subprocess with at most one batch in flight.

    ``inline=True`` fits synchronously in the calling process (tests); never use it on a
    thread that must stay responsive.
    """

    def __init__(self, model: PsfModel, n_threads: int = 4, inline: bool = False):
        self.model = model
        self.n_threads = int(n_threads)
        self.inline = inline
        self._proc = None
        self._in_q = self._out_q = None
        self._outstanding = 0
        self._inline_results = []
        self._inline_fitter = None
        self.ready = False
        self.error = None

    def start(self) -> None:
        if self.inline:
            self._inline_fitter = _Fitter(self.model, self.n_threads)
            self.ready = True
            return
        import importlib
        import multiprocessing as mp

        # Spawn pickles the target by module + name and checks that the name
        # resolves to this very function. Plugins > Reload (and its tests) purge
        # node-folder modules from sys.modules, after which the lookup re-imports
        # a new fit_worker and pickling fails ("not the same object"). Resolve the
        # target through the module currently registered instead.
        target = importlib.import_module(__name__)._worker_main
        ctx = mp.get_context('spawn')
        self._in_q = ctx.Queue()
        self._out_q = ctx.Queue()
        self._proc = ctx.Process(target=target, name='glados-zlock-fit', daemon=True,
                                 args=(self._in_q, self._out_q, model_to_dict(self.model),
                                       self.n_threads))
        self._proc.start()

    @property
    def busy(self) -> bool:
        return self._outstanding > 0 or not self.ready

    def alive(self) -> bool:
        return self.inline or (self._proc is not None and self._proc.is_alive())

    def submit(self, batch_id, rois, centres, frame_shape) -> bool:
        """Queue one batch; refused (False) while one is outstanding or before ready."""
        if self.busy or self.error:
            return False
        self._outstanding += 1
        if self.inline:
            try:
                self._inline_results.append(
                    (batch_id, self._inline_fitter.fit(rois, centres, frame_shape), None))
            except Exception:                             # noqa: BLE001
                self._inline_results.append((batch_id, None, traceback.format_exc()))
            return True
        self._in_q.put((batch_id, np.ascontiguousarray(rois), np.ascontiguousarray(centres),
                        tuple(frame_shape)))
        return True

    def poll(self) -> list:
        """Finished batches as ``[(batch_id, packed_dict or None, error_text or None)]``."""
        if self.inline:
            out, self._inline_results = self._inline_results, []
            self._outstanding -= len(out)
            return out
        out = []
        while self._out_q is not None:
            try:
                item = self._out_q.get_nowait()
            except queue.Empty:
                break
            if item[0] == '__ready__':
                self.ready = True
                continue
            if item[0] == '__init_error__':
                self.error = item[2]
                continue
            self._outstanding = max(0, self._outstanding - 1)
            out.append(item)
        if self._proc is not None and not self._proc.is_alive() and not self.error:
            self.error = f'fit worker exited (code {self._proc.exitcode})'
        return out

    def stop(self, timeout: float = 2.0) -> None:
        if self._proc is None:
            return
        try:
            self._in_q.put(None)
        except (OSError, ValueError):
            pass
        self._proc.join(timeout)
        if self._proc.is_alive():
            self._proc.terminate()
            self._proc.join(1.0)
        for q in (self._in_q, self._out_q):
            try:
                q.cancel_join_thread()
                q.close()
            except (OSError, ValueError, AttributeError):
                pass
        self._proc = None
