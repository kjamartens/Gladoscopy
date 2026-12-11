"""Drift correction for live SMLM renders.

- :mod:`.aim` -- AIM (Adaptive Intersection Maximization, Ma et al., Sci. Adv. 2024), XY
  only, ported from Picasso and made incremental for a live acquisition.

This folder sits inside ``Real_Time_Analysis/`` but is never imported as a node: node
discovery only scans the folder's top-level ``.py`` files. Import it package-qualified
(``glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_drift``).
"""
