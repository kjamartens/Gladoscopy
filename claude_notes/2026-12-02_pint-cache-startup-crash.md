# 2026-12-02 — Startup crash: stale pint unit cache (`FileNotFoundError ... default_en.txt\constants_en.txt`)

- **Asked:** "Check and fix", with a pasted startup log. Startup died with `Uncaught exception` while napari built the scale
  bar overlay.

![pint cache: shared folder hit by another checkout versus per-install folder](img/2026-12-02_pint-cache-shared-vs-per-install.svg)
*Figure 1: a cache entry written by checkout A (same pint version, so same content hash) was hit by checkout B and pointed at A's moved files; per-install folders prevent the hit.*

- **Cause:** `napariHelperFunctions.use_cached_unit_registry` (L2.4, see CLAUDE.md "napari's own startup costs") pointed
  pint's disk cache at the shared per-user folder `%LOCALAPPDATA%\pint\Cache`. pint names a cache entry after the
  definitions file's **content** but stores the **absolute path** it parsed, and resolves `@import` lines against it. A
  cache written by another checkout (`C:\Programs\tudelft-anaconda\Github\Gladoscopy`, identical pint version, later
  moved/deleted) was reused, so the registry build looked for `...\pint\default_en.txt\constants_en.txt` there and raised
  `FileNotFoundError` (from `flexcache._for_cache_name` via `scale_bar.py`'s `Quantity`).
- **Fix:** new `pint_cache_folder()` in `glados_pycromanager/GUI/napariHelperFunctions.py`: subfolder
  `glados-<sha1 of pint's install dir>[:12]` under pint's cache dir; `use_cached_unit_registry` uses it. Old cache files
  are left untouched and unused.
- **Reproduced:** copied pint's `*.txt` to a temp "other install", built a `UnitRegistry` with `cache_folder=shared`,
  deleted the copy, then ran `use_cached_unit_registry()`: same `FileNotFoundError` as the user's log.

![Reproduction steps and the regression test, old versus new source](img/2026-12-02_pint-cache-repro-and-test.svg)
*Figure 2: the repro (poison the shared cache, delete the other install) fails on the old source with the user's error and passes on the new one.*

- **Tests:** new `tests/test_startup_napari_costs.py::test_unit_registry_cache_ignores_a_cache_left_by_another_install`
  (subprocess probe that poisons the shared cache). All 5 tests in the file pass; the new one was checked against the old
  source and fails with the user's error. The existing cache test was updated to read `pint_cache_folder()`.
- **Also checked:** against the real per-user cache, the registry builds (`Quantity('1 pixel')` works, folder
  `...\pint\Cache\glados-c725ed8710b3`). CLAUDE.md pint bullet extended.
- **Commit:** `0b81c8b` "fix(startup): keep pint's unit cache per pint install" on new branch `fix/pint-cache-per-install`
  (off `main`); merged as PR #26 (`6f8df9c`).

## Details

### Not done
- The full GUI was not relaunched after the fix.
- Stale entries in the shared pint cache folder were not cleaned up (harmless; pint itself would still read them).
