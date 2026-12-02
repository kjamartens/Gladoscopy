"""Vectorial-PSF tools for SMLM: z estimation and FOV-averaged Zernike retrieval.

Used by the ``SMLM_ZFocusLock`` RT node and by ``scripts/estimate_psf_aberrations.py``.
All PSF modelling and fitting is done by ``vectorfit_py`` (TU Delft vectorfit, Droste et al.,
*Optica* 12(8):1220, 2025); this package only adds what its Python bindings do not expose:

- :mod:`.vf` -- the adapter over ``vectorfit_py`` (the only module that imports it);
- :mod:`.detection` -- ADU -> photons, spot detection, ROI cutting;
- :mod:`.movie_io` -- frames + stage z per frame from TIFF/OME-TIFF/NDTiff;
- :mod:`.aberration_retrieval` -- shared, FOV-constant Zernikes from a z-sweep movie
  (local vectorfit fits alternating with a global Poisson LM in Python);
- :mod:`.psf_file` -- the versioned JSON the script writes and the node reads;
- :mod:`.fit_worker` -- the subprocess the RT node fits in (``vectorfit_py`` holds the GIL);
- :mod:`.zernike` -- names and pupil maps, for reports.

This folder sits inside ``Real_Time_Analysis/`` but is never imported as a node: node
discovery only scans the folder's top-level ``.py`` files. Import it package-qualified
(``glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf``) -- node files are
also loaded under their bare stem, where a relative import would fail.

Module scope stays numpy-only; ``vectorfit_py``, scipy, tifffile and ndtiff are imported
lazily (``tests/test_node_packages_import_light.py``).
"""
