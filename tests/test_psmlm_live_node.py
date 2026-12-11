"""The pSMLM_live demo node: multi-layer, analysed-frame display, side-by-side SR."""

import numpy as np
import pytest

pytest.importorskip('scipy')

import glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis  # noqa: F401,E402
from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.pSMLM_live import (  # noqa: E402
    SR_REFRESH_INTERVAL_S,
    SR_UPSAMPLING,
    pSMLM_live,
)
from glados_pycromanager.GUI.layer_group import normalise_layer_specs  # noqa: E402


class FakeLayer:
    def __init__(self):
        self.data = None
        #Real napari layers always have refresh(); the node uses it for the
        #in-place update paths, which are the whole point of several tests here.
        self.refreshes = 0
        self.data_assignments = 0

    def refresh(self, *args, **kwargs):
        object.__setattr__(self, 'refreshes', self.refreshes + 1)

    def __setattr__(self, name, value):
        if name == 'data' and getattr(self, 'data', None) is not None:
            object.__setattr__(self, 'data_assignments',
                               getattr(self, 'data_assignments', 0) + 1)
        object.__setattr__(self, name, value)


class FakeGroup(dict):
    """Addressed by name, like NapariLayerGroup."""

    def __getitem__(self, name):
        if name not in self:
            dict.__setitem__(self, name, FakeLayer())
        return dict.__getitem__(self, name)


@pytest.fixture
def node():
    return pSMLM_live(None)


@pytest.fixture
def frame():
    rng = np.random.default_rng(0)
    image = rng.normal(100, 5, (64, 64))
    image[20, 30] += 500
    image[40, 50] += 500
    return image


def _run(node, frame, t=0):
    """run(), then what AnalysisClass does with every analysed frame's snapshot in the
    main process (_notifySnapshotReceived), which is what feeds the SR render."""
    metadata = {'Axes': {'time': t}}
    result = node.run(frame, metadata, None, None, ROIradius=3, stdmult=2)
    node.snapshot_received({'SMLMlocs': node.SMLMlocs, 'SMLMframe': node.SMLMframe}, metadata)
    return result


# --------------------------------------------------------------------------
# Declaration
# --------------------------------------------------------------------------

def test_declares_three_layers_that_normalise(node):
    specs, is_legacy = normalise_layer_specs(node.visualise_init())
    assert is_legacy is False
    assert [s.name for s in specs] == [
        'pSMLM: analysed frame', 'pSMLM: localizations', 'pSMLM: SR render']


def test_the_sr_layer_is_the_only_one_placed_beside(node):
    specs, _ = normalise_layer_specs(node.visualise_init())
    placements = {s.name: s.placement for s in specs}
    assert placements['pSMLM: SR render'] == 'right'
    assert placements['pSMLM: analysed frame'] == 'overlay'
    assert placements['pSMLM: localizations'] == 'overlay'


def test_the_sr_layer_is_scaled_by_the_upsampling_factor(node):
    specs, _ = normalise_layer_specs(node.visualise_init())
    by_name = {s.name: s for s in specs}
    raw = by_name['pSMLM: analysed frame'].scale[-1]
    sr = by_name['pSMLM: SR render'].scale[-1]
    #Same world extent, 10x the pixels -- which is what makes both take the same
    #placement offset.
    assert sr == pytest.approx(raw / SR_UPSAMPLING)


def test_metadata_snapshot_contract_excludes_the_sr_canvas():
    """Snapshotting the canvas would ship 100-400 MB per frame across the
    subprocess boundary; only the localization list travels."""
    from glados_pycromanager.autonomous.registry import get_metadata
    entry = get_metadata('pSMLM_live')['pSMLM_live']
    assert entry['__snapshot_attrs__'] == ['SMLMlocs', 'SMLMframe', 'SMLMdebug',
                                           'precision_status', 'precision_progress']
    assert entry['__replayable__'] is True
    assert entry['__runInSubprocess__'] is True


def test_declared_snapshot_attrs_are_what_run_writes(node, frame):
    from glados_pycromanager.GUI.AnalysisClass import _build_state_snapshot
    from glados_pycromanager.autonomous.registry import get_metadata
    _run(node, frame)
    snapshot = _build_state_snapshot(
        node, get_metadata('pSMLM_live')['pSMLM_live']['__snapshot_attrs__'])
    assert list(snapshot) == ['SMLMlocs', 'SMLMframe', 'SMLMdebug', 'precision_status',
                              'precision_progress']
    assert snapshot['SMLMlocs'].shape[1] == 2
    assert isinstance(snapshot['SMLMframe'], int)


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------

def test_run_finds_the_planted_spots(node, frame):
    result = _run(node, frame)
    assert 'localizations' in result
    assert len(node.SMLMlocs) == 2


def _gradient_frame_with_spots(seed=0):
    """Vignetted background (20 -> 400 photons/px across the field) plus Poisson noise,
    with spots on both the dark and the bright side."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:128, 0:128]
    bg = 20 + 380 * np.exp(-(((xx - 120) / 60.0) ** 2 + ((yy - 64) / 80.0) ** 2))
    spots = [(30, 15), (90, 20), (64, 40), (30, 100), (64, 110), (100, 95)]
    img = bg.copy()
    for y, x in spots:
        img += 1000 / (2 * np.pi * 1.3 ** 2) * np.exp(
            -((yy - y) ** 2 + (xx - x) ** 2) / (2 * 1.3 ** 2))
    return rng.poisson(img).astype(float) + 100, spots


def test_detection_ignores_a_varying_background(node):
    """A global threshold on the raw frame missed every dark-side spot and flooded
    the bright side; the B-spline wavelet detection finds every spot on either side,
    with at most the odd noise peak (1.25 std lets a few through by design)."""
    from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.pSMLM import (
        getLocalPeaks_rawIm)
    for seed in range(3):
        image, spots = _gradient_frame_with_spots(seed)
        node.run(image, {'Axes': {'time': seed}}, None, None, ROIradius=3, stdmult=1.25)
        found = node.SMLMlocs[:, ::-1]  # (x, y) -> (row, col)
        assert len(found) <= len(spots) + 2
        for spot in spots:
            assert np.min(np.hypot(*(found - spot).T)) < 1.0
        # The detector it replaced, on the same frame: nothing on the dark side.
        old = getLocalPeaks_rawIm(image, 3, stdmult=2)
        assert not np.any(old[:, 1] < 50)


def test_stdmult_is_a_float_defaulting_to_1_25():
    from glados_pycromanager.autonomous.registry import get_metadata
    for name in ('pSMLM_live',):
        entry = get_metadata(name)[name]
        (stdmult,) = [k for k in entry['optional_kwargs'] if k['name'] == 'stdmult']
        assert stdmult['type'] is float
        assert stdmult['default'] == 1.25


def test_the_nena_frc_node_detects_with_the_bspline_too():
    """With NeNA/FRC on, run() still detects with the B-spline."""
    node = pSMLM_live(None, nenaFrc=True)
    image, spots = _gradient_frame_with_spots(0)
    node.run(image, {'Axes': {'time': 0}}, None, None, ROIradius=3, stdmult=1.25)
    found = node.SMLMlocs[:, ::-1]
    assert len(spots) <= len(found) <= len(spots) + 2
    for spot in spots:
        assert np.min(np.hypot(*(found - spot).T)) < 1.0
    node.end(None)


def test_a_fractional_stdmult_is_not_truncated(node, frame, monkeypatch):
    """int(1.9) would be 1: a much lower threshold, so more detections on noise."""
    seen = []
    real = pSMLM_live._detect.__globals__["getLocalPeaks_bspline"]

    def spy(im, radius, stdmult):
        seen.append(stdmult)
        return real(im, radius, stdmult=stdmult)

    # Patch the globals the class actually uses: a plugin reload earlier in the
    # session can leave the class bound to a module no longer in sys.modules.
    monkeypatch.setitem(pSMLM_live._detect.__globals__, 'getLocalPeaks_bspline', spy)
    node.run(frame, {'Axes': {'time': 0}}, None, None, ROIradius=3, stdmult=1.9)
    assert seen == [1.9]


def test_run_survives_a_frame_with_nothing_in_it(node):
    node.run(np.zeros((32, 32)), {'Axes': {'time': 0}}, None, None,
             ROIradius=3, stdmult=2)
    assert node.SMLMlocs.shape == (0, 2)


def test_run_does_not_build_the_sr_canvas(node, frame):
    """It is built in visualise(), in the main process -- that is the whole point."""
    _run(node, frame)
    assert node.sr_canvas.shape == (1, 1)


# --------------------------------------------------------------------------
# Visualisation
# --------------------------------------------------------------------------

def test_visualise_shows_the_analysed_frame_not_the_newest(node, frame):
    """The answer to 'my localizations are always one frame behind': the node draws
    the frame its own run() analysed."""
    _run(node, frame)
    group = FakeGroup()
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    assert np.array_equal(group['pSMLM: analysed frame'].data, frame)


def _visible(layer):
    """The points actually rendered: the buffer masked by `shown`."""
    return np.asarray(layer.data)[np.asarray(layer.shown)]


def test_visualise_writes_points_as_row_col(node, frame):
    _run(node, frame)
    group = FakeGroup()
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    coords = _visible(group['pSMLM: localizations'])
    assert coords.shape == (2, 2)
    #pSMLM reports (x, y); napari points are (row, col), so the columns swap.
    assert np.allclose(np.sort(coords[:, 0]), np.sort(node.SMLMlocs[:, 1]))


def test_visualise_builds_the_sr_canvas_at_the_upsampled_size(node, frame):
    _run(node, frame)
    group = FakeGroup()
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    assert node.sr_canvas.shape == (64 * SR_UPSAMPLING, 64 * SR_UPSAMPLING)
    assert group['pSMLM: SR render'].data is node.sr_canvas


def test_replaying_a_frame_does_not_double_count_it(node, frame):
    """Scrubbing back and forth must not keep adding the same localizations."""
    _run(node, frame)
    group = FakeGroup()
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    first = float(node.sr_canvas.sum())
    for _ in range(5):
        node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    assert float(node.sr_canvas.sum()) == pytest.approx(first)


def test_a_new_frame_does_accumulate(node, frame):
    group = FakeGroup()
    _run(node, frame, t=0)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    first = float(node.sr_canvas.sum())
    _run(node, frame, t=1)
    node.visualise(frame, {'Axes': {'time': 1}}, None, group, srSigma=1.0)
    assert float(node.sr_canvas.sum()) > first


def test_an_empty_frame_leaves_the_points_layer_empty(node):
    blank = np.zeros((32, 32))
    node.run(blank, {'Axes': {'time': 0}}, None, None, ROIradius=3, stdmult=2)
    group = FakeGroup()
    node.visualise(blank, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    assert _visible(group['pSMLM: localizations']).shape == (0, 2)


def test_a_frame_size_change_reallocates_the_canvas(node, frame):
    group = FakeGroup()
    _run(node, frame)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    bigger = np.zeros((96, 96))
    node.run(bigger, {'Axes': {'time': 1}}, None, None, ROIradius=3, stdmult=2)
    node.visualise(bigger, {'Axes': {'time': 1}}, None, group, srSigma=1.0)
    assert node.sr_canvas.shape == (96 * SR_UPSAMPLING, 96 * SR_UPSAMPLING)


def test_a_node_built_without_a_core_still_scales_its_layers():
    """A subprocess-isolated node is constructed with core=None."""
    specs, _ = normalise_layer_specs(pSMLM_live(None).visualise_init())
    assert all(s.scale is not None for s in specs)


# --------------------------------------------------------------------------
# Regression: the napari async-slicing IndexError
# --------------------------------------------------------------------------

class RecordingPointsLayer:
    """Records the order and count of attribute assignments."""

    #Both forms: `current_*` governs points added later (which is what the node
    #relies on), the bare names style points already present.
    _NAMES = ('symbol', 'size', 'face_color',
              'border_color', 'edge_color', 'border_width', 'edge_width')
    STYLE = set(_NAMES) | {f'current_{n}' for n in _NAMES}

    def __init__(self):
        object.__setattr__(self, 'assignments', [])
        object.__setattr__(self, 'selected_data', set())
        object.__setattr__(self, 'data', np.empty((0, 2)))

    def __setattr__(self, name, value):
        self.assignments.append(name)
        object.__setattr__(self, name, value)

    @property
    def style_count(self):
        return sum(1 for a in self.assignments if a in self.STYLE)

    @property
    def data_count(self):
        return self.assignments.count('data')


class RecordingGroup(dict):
    def __getitem__(self, name):
        if name not in self:
            layer = RecordingPointsLayer() if 'localizations' in name else FakeLayer()
            dict.__setitem__(self, name, layer)
        return dict.__getitem__(self, name)


def test_point_style_is_applied_once_not_per_frame(node, frame):
    """Every style assignment emits a napari event whose handler re-reads the
    layer's view data through the previous slice's indices. Doing that per frame,
    right after the point count changed, races napari 0.7's async slicing and
    raises IndexError out of Points._view_data."""
    group = RecordingGroup()
    for t in range(5):
        _run(node, frame, t=t)
        node.visualise(frame, {'Axes': {'time': t}}, None, group, srSigma=1.0)
    points = group['pSMLM: localizations']
    assert points.data_count == 5
    #Styled on the first visualise only.
    assert 0 < points.style_count <= len(RecordingPointsLayer.STYLE)
    assert points.assignments.count('current_symbol') == 1


def test_point_data_is_assigned_after_the_style(node, frame):
    """So the style events fire while the data and napari's slice indices still
    agree with each other."""
    group = RecordingGroup()
    _run(node, frame)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    assignments = group['pSMLM: localizations'].assignments
    assert assignments.index('current_symbol') < assignments.index('data')


def test_a_stale_selection_is_cleared_before_the_data_shrinks(node, frame):
    """A selection referring to points that no longer exist is the same stale-index
    bug by another route."""
    group = RecordingGroup()
    _run(node, frame)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    points = group['pSMLM: localizations']
    points.selected_data = {0, 1}
    points.assignments.clear()
    _run(node, frame, t=1)
    node.visualise(frame, {'Axes': {'time': 1}}, None, group, srSigma=1.0)
    assert points.assignments.index('selected_data') < points.assignments.index('data')
    assert points.selected_data == set()


def test_an_empty_selection_is_not_reassigned_every_frame(node, frame):
    group = RecordingGroup()
    _run(node, frame)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    points = group['pSMLM: localizations']
    points.assignments.clear()
    _run(node, frame, t=1)
    node.visualise(frame, {'Axes': {'time': 1}}, None, group, srSigma=1.0)
    assert 'selected_data' not in points.assignments


def test_points_are_open_red_rings_on_a_real_napari_layer(node, frame):
    """Regression: they came up as filled white discs.

    napari stores face/border colour **per point**, so styling a still-empty layer
    styles nothing and the points added next take napari's defaults. Only the
    `current_*` properties govern points added later. Asserted against a real
    napari Points layer, because a fake would happily accept either API.
    """
    points_module = pytest.importorskip('napari.layers')
    points = points_module.Points(name='locs')

    class RealGroup(dict):
        def __getitem__(self, name):
            if name == 'pSMLM: localizations':
                return points
            if name not in self:
                dict.__setitem__(self, name, FakeLayer())
            return dict.__getitem__(self, name)

    _run(node, frame)
    node.visualise(frame, {'Axes': {'time': 0}}, None, RealGroup(), srSigma=1.0)

    assert len(_visible(points)) == 2, 'exactly the two localizations are shown'
    assert np.allclose(points.face_color, 0.0), 'fill must be transparent, not white'
    assert np.allclose(points.border_color, [1, 0, 0, 1]), 'border must be red'
    assert set(np.asarray(points.size).ravel().tolist()) == {8}


def test_the_sr_canvas_is_not_re_pushed_when_unchanged(node, frame):
    """Regression: scrubbing was very slow.

    The SR canvas is the frame upsampled 10x per axis (up to 400 MB). Re-assigning
    it makes napari re-slice, rescan contrast and re-upload to the GPU, and a scrub
    revisits frames that are already stamped -- so every slider step was paying that
    to push a byte-identical array.
    """
    group = RecordingGroup()
    _run(node, frame)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    sr = group['pSMLM: SR render']
    pushes_after_first = 0

    class Counting(FakeLayer):
        pass

    #Re-visualise the same (already stamped) frame several times.
    before = node._sr_pushed_version
    for _ in range(5):
        node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    assert node._sr_pushed_version == before, 'unchanged canvas must not be re-pushed'
    assert pushes_after_first == 0


def test_a_changed_sr_canvas_is_refreshed_but_only_on_the_interval(node, frame):
    """The SR panel refreshes on a timer, not once per analysed frame.

    The canvas is the frame upsampled 10x per axis (26 MB at a 256x256 camera,
    400 MB at 1024x1024) and handing it to napari re-slices it and re-uploads it
    to the GPU. `_sr_version` is bumped on every frame that has any localization,
    so the version guard alone effectively never held during an acquisition and
    the full array went to napari at the overlay's rate on the GUI thread. Being
    cumulative, the panel loses nothing by lagging up to SR_REFRESH_INTERVAL_S.
    """
    group = RecordingGroup()
    _run(node, frame, t=0)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    pushed = node._sr_pushed_version

    #A new frame within the interval changes the canvas but must not refresh it.
    _run(node, frame, t=1)
    node.visualise(frame, {'Axes': {'time': 1}}, None, group, srSigma=1.0)
    assert node._sr_pushed_version == pushed, 'SR panel refreshed inside the interval'

    #Once the interval has elapsed, the accumulated change is shown.
    node._sr_last_push -= (SR_REFRESH_INTERVAL_S + 0.01)
    _run(node, frame, t=2)
    node.visualise(frame, {'Axes': {'time': 2}}, None, group, srSigma=1.0)
    assert node._sr_pushed_version != pushed, 'SR panel never caught up'


def test_the_sr_canvas_is_refreshed_in_place_not_reassigned(node, frame):
    """napari already holds this exact array, so refresh() is enough.

    Re-assigning `.data` would run napari's setter -- _update_dims, the data
    event, a contrast rescan -- for an array it already has.
    """
    group = RecordingGroup()
    _run(node, frame, t=0)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    sr = group['pSMLM: SR render']
    assert sr.data is node.sr_canvas
    assignments_after_first = sr.data_assignments

    node._sr_last_push -= (SR_REFRESH_INTERVAL_S + 0.01)
    _run(node, frame, t=1)
    node.visualise(frame, {'Axes': {'time': 1}}, None, group, srSigma=1.0)
    assert sr.data_assignments == assignments_after_first, 'SR canvas was re-assigned'
    assert sr.refreshes > 0


def test_the_analysed_frame_layer_is_updated_in_place(node, frame):
    """Same reasoning as the live display path: avoid napari's data setter."""
    group = RecordingGroup()
    _run(node, frame, t=0)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    layer = group['pSMLM: analysed frame']
    assignments = layer.data_assignments

    _run(node, frame, t=1)
    node.visualise(frame, {'Axes': {'time': 1}}, None, group, srSigma=1.0)
    assert layer.data_assignments == assignments, 'analysed frame was re-assigned'
    np.testing.assert_array_equal(layer.data, frame)


def test_a_frame_shape_change_still_reassigns_the_analysed_frame_layer(node, frame):
    """In-place only works while shape and dtype match."""
    group = RecordingGroup()
    _run(node, frame, t=0)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    layer = group['pSMLM: analysed frame']
    assignments = layer.data_assignments

    smaller = frame[:32, :32].copy()
    _run(node, smaller, t=1)
    node.visualise(smaller, {'Axes': {'time': 1}}, None, group, srSigma=1.0)
    assert layer.data_assignments > assignments
    assert layer.data.shape == smaller.shape


def test_the_sr_render_gets_frames_that_were_never_visualised(node, frame):
    """visualise() sees only a fraction of the analysed frames (the visualisation
    drops payloads); the SR render is fed by snapshot_received(), which sees all."""
    group = FakeGroup()
    _run(node, frame, t=0)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    one = float(node.sr_canvas.sum())
    for t in (1, 2, 3):
        _run(node, frame, t=t)
    node.visualise(frame, {'Axes': {'time': 3}}, None, group, srSigma=1.0)
    assert float(node.sr_canvas.sum()) == pytest.approx(4 * one, rel=1e-5)


def test_run_publishes_an_increasing_frame_number(node, frame):
    for t in (5, 6, 0, 1):        # a live restart resets the camera's counter
        _run(node, frame, t=t)
        assert node.SMLMframe is not None
    # renumbered after the reset, one frame apart, so it keeps increasing
    assert node.SMLMframe == 9


# --------------------------------------------------------------------------
# Regression: IndexError from napari's async slicing on a point-count change
# --------------------------------------------------------------------------

def test_the_points_array_length_does_not_follow_the_localization_count(node):
    """The invariant the whole fixed-capacity buffer exists for.

    Reported repeatedly while scrolling an MDA:

        self.__indices_view = value[self.layer.shown[value]]
        IndexError: index 21 is out of bounds for axis 0 with size 21

    Always index N into an array of size N -- a slice response computed for a
    longer point list arriving after a shorter one was assigned. Keeping the
    array length constant makes a stale index always in range, however late the
    response is.
    """
    rng = np.random.default_rng(1)
    group = FakeGroup()
    lengths = set()
    visible = []
    for t in range(8):
        image = rng.normal(100, 5, (64, 64))
        for _ in range(int(rng.integers(2, 30))):
            y, x = rng.integers(8, 56, 2)
            image[y, x] += 600
        node.run(image, {'Axes': {'time': t}}, None, None, ROIradius=3, stdmult=2)
        node.visualise(image, {'Axes': {'time': t}}, None, group, srSigma=1.0)
        layer = group['pSMLM: localizations']
        lengths.add(len(layer.data))
        visible.append(int(np.asarray(layer.shown).sum()))

    assert len(lengths) == 1, f'array length changed across frames: {lengths}'
    #...while the number actually displayed did track the localizations.
    assert len(set(visible)) > 1


def test_the_buffer_grows_but_never_shrinks(node):
    """Shrinking would reintroduce exactly the length change this avoids."""
    group = FakeGroup()
    rng = np.random.default_rng(2)
    dense = rng.normal(100, 5, (64, 64))
    for _ in range(40):
        y, x = rng.integers(8, 56, 2)
        dense[y, x] += 600
    node.run(dense, {'Axes': {'time': 0}}, None, None, ROIradius=3, stdmult=2)
    node.visualise(dense, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    grown = node._points_capacity

    sparse = np.zeros((64, 64))
    node.run(sparse, {'Axes': {'time': 1}}, None, None, ROIradius=3, stdmult=2)
    node.visualise(sparse, {'Axes': {'time': 1}}, None, group, srSigma=1.0)
    assert node._points_capacity == grown


def test_the_buffer_grows_when_localizations_exceed_it(node):
    from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.pSMLM_live import (
        MIN_POINTS_CAPACITY,
    )
    group = FakeGroup()
    rng = np.random.default_rng(3)
    crowded = rng.normal(100, 5, (256, 256))
    for _ in range(MIN_POINTS_CAPACITY * 3):
        y, x = rng.integers(8, 248, 2)
        crowded[y, x] += 600
    node.run(crowded, {'Axes': {'time': 0}}, None, None, ROIradius=3, stdmult=2)
    node.visualise(crowded, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    assert node._points_capacity >= len(node.SMLMlocs)
    assert len(group['pSMLM: localizations'].data) == node._points_capacity


def test_surplus_rows_are_parked_on_a_real_localization(node, frame):
    """A slice response that briefly renders them unmasked must show nothing
    stray, rather than a cluster at the origin."""
    group = FakeGroup()
    _run(node, frame)
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    buffer = np.asarray(group['pSMLM: localizations'].data)
    shown = np.asarray(group['pSMLM: localizations'].shown)
    assert np.allclose(buffer[~shown], buffer[shown][0])


# --------------------------------------------------------------------------
# Toggles (showLocalizations / srRender / nenaFrc) and the detection dropdown
# --------------------------------------------------------------------------

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.pSMLM_live import (  # noqa: E402
    DETECTION_RAW,
    FRAME_LAYER,
    POINTS_LAYER,
    PRECISION_LAYER,
    SR_LAYER,
)


@pytest.mark.parametrize('kwargs, expected', [
    ({}, [FRAME_LAYER, POINTS_LAYER, SR_LAYER]),
    ({'showLocalizations': 'False'}, [FRAME_LAYER, SR_LAYER]),
    ({'srRender': False}, [FRAME_LAYER, POINTS_LAYER]),
    ({'srRender': False, 'showLocalizations': False}, [FRAME_LAYER]),
    ({'nenaFrc': True}, [FRAME_LAYER, POINTS_LAYER, SR_LAYER, PRECISION_LAYER]),
])
def test_toggles_decide_the_layers(kwargs, expected):
    specs, is_legacy = normalise_layer_specs(pSMLM_live(None, **kwargs).visualise_init())
    assert not is_legacy
    assert [s.name for s in specs] == expected


def test_disabled_layers_are_never_touched(frame):
    node = pSMLM_live(None, showLocalizations=False, srRender=False)
    _run(node, frame)
    group = FakeGroup()
    node.visualise(frame, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    assert set(group) == {FRAME_LAYER}
    assert node.sr_canvas.shape == (1, 1)  # never allocated


def test_raw_detection_uses_its_own_threshold(frame, monkeypatch):
    seen = []
    real = pSMLM_live._detect.__globals__["getLocalPeaks_rawIm"]
    g = pSMLM_live._detect.__globals__
    monkeypatch.setitem(g, 'getLocalPeaks_rawIm',
                        lambda im, r, stdmult: seen.append(stdmult) or real(im, r, stdmult=stdmult))
    monkeypatch.setitem(g, 'getLocalPeaks_bspline',
                        lambda *a, **k: pytest.fail('B-spline used with raw detection'))
    node = pSMLM_live(None)
    node.run(frame, {'Axes': {'time': 0}}, None, None, ROIradius=3,
             detection=DETECTION_RAW, stdmult=1.25, stdmultRaw=3.5)
    assert seen == [3.5]
    assert len(node.SMLMlocs) == 2


def test_nena_off_queues_nothing(node, frame, monkeypatch):
    monkeypatch.setattr(node, '_feed_precision', lambda *a: pytest.fail('NeNA fed while off'))
    node.run(frame, {'Axes': {'time': 0}, 'PixelSize_um': 0.1}, None, None, ROIradius=3)
    assert node.precision_status == {'state': 'off'}
    assert node.end(None) is None


def test_nena_on_queues_localizations_in_nm(frame):
    node = pSMLM_live(None, nenaFrc=True)
    node.run(frame, {'Axes': {'time': 0}, 'PixelSize_um': 0.1}, None, None,
             ROIradius=3, updateEveryNFrames=1000)
    assert node.precision_progress['pending_frames'] == 1
    (frames, x_nm, _y_nm), = node._pending
    assert len(frames) == len(node.SMLMlocs) == 2
    assert np.allclose(x_nm, node.SMLMlocs[:, 0] * 100.0)


def test_metadata_wires_the_conditional_parameters():
    from glados_pycromanager.autonomous import kwarg_conditions as kc
    from glados_pycromanager.autonomous.registry import get_metadata
    entry = get_metadata('pSMLM_live')['pSMLM_live']
    defaults = kc.visibility_map(entry, {})
    assert defaults['stdmult'] and not defaults['stdmultRaw']
    assert defaults['srSigma'] and not defaults['MFactor'] and not defaults['frcSmoothSigma']
    on = kc.visibility_map(entry, {'nenaFrc': 'True', 'detection': DETECTION_RAW})
    assert on['MFactor'] and on['frcSmoothSigma'] and on['stdmultRaw'] and not on['stdmult']
    assert not kc.visibility_map(entry, {'nenaFrc': 'True', 'frcSmoothing': 'None'})['frcSmoothSigma']
    assert all(kc.restarts_on_change(entry, k) for k in ('showLocalizations', 'srRender', 'nenaFrc'))


# --------------------------------------------------------------------------
# AIM drift correction of the SR render
# --------------------------------------------------------------------------

DRIFT_PX_PER_FRAME = (0.002, -0.001)    # 120 / -60 nm over 600 frames at 100 nm/px


def _drifting_locs(n_frames=600, seed=0):
    """Blinking binding sites under a linear drift: [(frame, locs_xy_px)]."""
    rng = np.random.default_rng(seed)
    sites = rng.uniform(8, 56, (300, 2))
    out = []
    for f in range(n_frames):
        on = rng.random(len(sites)) < 0.05
        p = sites[on] + rng.normal(0, 0.08, (int(on.sum()), 2)) + np.multiply(DRIFT_PX_PER_FRAME, f)
        out.append((f, p))
    return out


def _aim_node(**kw):
    return pSMLM_live(None, aimDrift=True, aimSegmentation=100, pixelSizeNm=100.0, **kw)


def _feed(node, frames, visualise_every=None):
    group = TextGroup()
    blank = np.zeros((64, 64))
    for i, (f, locs) in enumerate(frames):
        node.snapshot_received({'SMLMlocs': locs, 'SMLMframe': f}, {})
        if visualise_every and i % visualise_every == 0:
            assert node.aim_wait_idle()          # AIM runs on its own thread
            node.visualise(blank, {'Axes': {'time': f}}, None, group, srSigma=1.0)
    assert node.aim_wait_idle()
    node.visualise(blank, {'Axes': {'time': 0}}, None, group, srSigma=1.0)
    return group


def test_aim_is_only_on_with_the_sr_render():
    assert _aim_node().aim_drift
    assert not pSMLM_live(None, srRender=False, aimDrift=True).aim_drift
    assert not pSMLM_live(None).aim_drift


def test_aim_recovers_the_drift_it_corrects():
    node = _aim_node()
    _feed(node, _drifting_locs())
    t, dx_nm, dy_nm = node.aim_drift_nm()
    assert len(t) == 5           # 6 segments, the last one still being filled
    # Drift relative to the first segment (the reference), in nm.
    ref = np.mean(np.arange(100))
    np.testing.assert_allclose(dx_nm, (t - ref) * DRIFT_PX_PER_FRAME[0] * 100, atol=3)
    np.testing.assert_allclose(dy_nm, (t - ref) * DRIFT_PX_PER_FRAME[1] * 100, atol=3)


def test_aim_sharpens_the_sr_render():
    frames = _drifting_locs()
    plain, corrected = pSMLM_live(None), _aim_node()
    _feed(plain, frames)
    _feed(corrected, frames)
    assert corrected.sr_canvas.max() > 1.5 * plain.sr_canvas.max()


def test_provisional_stamps_are_redone_not_added():
    """Stamps whose drift is still extrapolated are subtracted and stamped again when
    the estimate changes: visualising often must give the same canvas, and the same
    total mass, as visualising once at the end."""
    frames = _drifting_locs()
    often, once = _aim_node(), _aim_node()
    _feed(often, frames, visualise_every=7)
    _feed(once, frames)
    assert often._provisional is not None          # the last ~1.5 segments
    n_locs = sum(len(p) for _, p in frames)
    mass = n_locs * float(often._kernel.sum())
    assert float(often.sr_canvas.sum()) == pytest.approx(mass, rel=1e-4)
    np.testing.assert_allclose(often.sr_canvas, once.sr_canvas, atol=1e-3)


def test_a_frame_number_going_back_restarts_aim_and_loses_nothing():
    node = _aim_node()
    first, second = _drifting_locs(250, seed=1), _drifting_locs(250, seed=2)
    _feed(node, first, visualise_every=20)
    _feed(node, second, visualise_every=20)
    assert node._aim_generation == 1 and node._aim_retired is not None
    n_locs = sum(len(p) for _, p in first + second)
    assert float(node.sr_canvas.sum()) == pytest.approx(n_locs * float(node._kernel.sum()), rel=1e-4)


def test_metadata_wires_the_aim_parameters():
    from glados_pycromanager.autonomous import kwarg_conditions as kc
    from glados_pycromanager.autonomous.registry import get_metadata
    entry = get_metadata('pSMLM_live')['pSMLM_live']
    aim = ('aimSegmentation', 'aimIntersectNm', 'aimSearchRadiusNm')
    defaults = kc.visibility_map(entry, {})
    assert defaults['aimDrift'] and not any(defaults[k] for k in aim)
    assert not defaults['pixelSizeNm']
    on = kc.visibility_map(entry, {'aimDrift': 'True'})
    assert all(on[k] for k in aim) and on['pixelSizeNm']
    no_sr = kc.visibility_map(entry, {'aimDrift': 'True', 'srRender': 'False'})
    assert not no_sr['aimDrift'] and not any(no_sr[k] for k in aim) and not no_sr['pixelSizeNm']
    assert kc.visibility_map(entry, {'nenaFrc': 'True'})['pixelSizeNm']
    assert all(kc.restarts_on_change(entry, k) for k in ('aimDrift',) + aim)


# --------------------------------------------------------------------------
# debugInfo readout
# --------------------------------------------------------------------------

class TextLayer(FakeLayer):
    def refresh_text(self):
        pass


class TextGroup(FakeGroup):
    def __getitem__(self, name):
        if name not in self:
            dict.__setitem__(self, name, TextLayer())
        return dict.__getitem__(self, name)


def test_the_debug_layer_exists_only_with_debug_info():
    names = [s.name for s in normalise_layer_specs(pSMLM_live(None).visualise_init())[0]]
    assert 'pSMLM: debug' not in names
    specs, _ = normalise_layer_specs(pSMLM_live(None, debugInfo=True).visualise_init())
    debug = {s.name: s for s in specs}['pSMLM: debug']
    assert debug.placement == 'right'                       # over the SR render


def test_the_debug_readout_follows_the_feed_and_aim(caplog):
    import logging
    node = _aim_node(debugInfo=True)
    with caplog.at_level(logging.INFO):
        group = _feed(node, _drifting_locs(350))
        node.visualise(np.zeros((64, 64)), {}, None, group, srSigma=1.0)
    text = node.debug_lines()
    assert text[0].startswith('SR feed: 350 frames')
    assert any(line.startswith('AIM: 3 segments: 2 matched, 0 no clear match, 0 empty, '
                               '1 building the reference') for line in text)
    assert any('AIM segment 2: matched' in line and 'sigma' in line for line in text)
    assert not any('no clear match:' in line or 'mostly no clear match' in line
                   for line in text)
    # One log line per segment, and the periodic summary.
    assert sum('AIM segment' in r.getMessage() and 'pSMLM_live: AIM' in r.getMessage()
               for r in caplog.records) >= 3
    assert any(r.getMessage().startswith('pSMLM_live debug: SR feed') for r in caplog.records)


def test_the_readout_flags_data_aim_cannot_match():
    """Emitters at new random positions every frame: nothing for AIM to lock on to."""
    rng = np.random.default_rng(0)
    node = _aim_node(debugInfo=True, aimMinSigma=5.0)
    frames = [(f, rng.uniform(8, 56, (15, 2))) for f in range(300)]
    _feed(node, frames)
    text = node.debug_lines()
    assert any('mostly no clear match' in line for line in text)
    assert any('1 no clear match' in line for line in text)
    assert node.aim_drift_nm()[1].tolist() == [0.0, 0.0]          # drift never moved


def test_a_render_that_is_never_fed_warns_once(caplog):
    import logging
    node = pSMLM_live(None)
    group = FakeGroup()
    with caplog.at_level(logging.WARNING):
        for t in range(30):
            node.visualise(np.zeros((64, 64)), {'Axes': {'time': t}}, None, group, srSigma=1.0)
    assert sum('received no analysed frames' in r.getMessage() for r in caplog.records) == 1
    assert 'nothing received' in node.debug_lines()[1]


def test_run_reports_its_frame_numbering(node, frame):
    _run(node, frame, t=7)
    assert node.SMLMdebug == {'source': 'time', 'raw': 7, 'offset': 0, 'analysed': 1,
                              'shape': frame.shape}


def test_the_debug_text_hangs_below_the_sr_render_and_wraps():
    from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.pSMLM_live import (
        DEBUG_WRAP_CHARS)
    node = _aim_node(debugInfo=True)
    group = _feed(node, _drifting_locs(250))
    node.visualise(np.zeros((64, 64)), {}, None, group, srSigma=1.0)
    layer = group['pSMLM: debug']
    # One point on the SR canvas' bottom edge, text growing downward from it
    # (anchored above the image it went off-screen and over the NeNA/FRC text).
    assert np.array_equal(layer.data, [[node.sr_canvas.shape[0], 0]])
    assert layer.text['anchor'] == 'lower_left' and layer.text['color'] == 'cyan'
    shown = layer.features['label'][0]
    assert 'SR feed: 250 frames' in shown
    assert max(len(line) for line in shown.split('\n')) <= DEBUG_WRAP_CHARS + 10


def test_aim_scoring_never_holds_up_the_frame_hand_off_or_the_gui(monkeypatch):
    """Scoring a segment took ~0.5 s on the analysis hand-off thread, which dropped every
    frame meanwhile (empty segments), and the GUI waited for it in _update_sr."""
    import threading
    import time as _time

    from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_drift import aim as aim_mod
    release = threading.Event()
    real_close = aim_mod.LiveAIM._close_segment

    def slow_close(self):
        release.wait(5.0)
        real_close(self)

    monkeypatch.setattr(aim_mod.LiveAIM, '_close_segment', slow_close)
    node = _aim_node()
    frames = _drifting_locs(250)
    start = _time.perf_counter()
    for f, locs in frames:
        node.snapshot_received({'SMLMlocs': locs, 'SMLMframe': f}, {})
    group = TextGroup()
    node.visualise(np.zeros((64, 64)), {}, None, group, srSigma=1.0)
    elapsed = _time.perf_counter() - start
    assert elapsed < 2.0, elapsed                       # nobody waited for the closes
    assert node._aim_busy or node._aim_queue            # AIM is still stuck in a close
    release.set()
    assert node.aim_wait_idle()
    assert node._aim.n_segments == 2


def test_the_readout_reports_jumps_between_analysed_frames():
    node = _aim_node(debugInfo=True)
    frames = _drifting_locs(600)
    kept = frames[:100] + frames[400:]                  # nothing analysed for 300 frames
    _feed(node, kept)
    line = next(l for l in node.debug_lines() if l.startswith('analysed frames'))
    assert 'typically every 1th' in line and 'largest jump 301 (99 -> 400' in line
    assert '1 jumps longer than a segment' in line
    assert any(l.startswith('AIM thread: ') for l in node.debug_lines())


def test_the_aim_thread_exits_when_idle_and_comes_back(monkeypatch):
    import time as _time

    from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis import pSMLM_live as live_mod
    monkeypatch.setitem(pSMLM_live._aim_worker.__globals__, 'AIM_THREAD_IDLE_EXIT_S', 0.05)
    node = _aim_node()
    _feed(node, _drifting_locs(150))
    deadline = _time.monotonic() + 5
    while node._aim_thread is not None and _time.monotonic() < deadline:
        _time.sleep(0.05)
    assert node._aim_thread is None
    _feed(node, [(f + 150, p) for f, p in _drifting_locs(100, seed=3)])
    assert node._aim.n_segments == 2
    assert live_mod is not None


def test_aim_min_sigma_defaults_to_off_and_reaches_the_tracker():
    from glados_pycromanager.autonomous.registry import get_metadata
    kwargs = {k['name']: k for k in
              get_metadata('pSMLM_live')['pSMLM_live']['optional_kwargs']}
    assert kwargs['aimMinSigma']['default'] == 0.0
    assert kwargs['aimMinSigma']['visible_if'] == {'aimDrift': True}
    assert kwargs['aimMinSigma']['restart_on_change']
    for sigma in (0.0, 3.0):
        node = _aim_node(aimMinSigma=sigma)
        _feed(node, _drifting_locs(150))
        assert next(iter(node._aim_trackers.values())).min_significance == sigma


# --------------------------------------------------------------------------
# NeNA/FRC on drift-corrected localizations (AIM on)
# --------------------------------------------------------------------------

FAST_DRIFT = (0.01, -0.006)              # px/frame: 600 / -360 nm over 600 frames at 100 nm/px


def _fast_drifting_locs(n_frames=600, seed=0):
    rng = np.random.default_rng(seed)
    sites = rng.uniform(8, 56, (300, 2))
    out = []
    for f in range(n_frames):
        on = rng.random(len(sites)) < 0.05
        p = sites[on] + rng.normal(0, 0.08, (int(on.sum()), 2)) + np.multiply(FAST_DRIFT, f)
        out.append((f, p))
    return sites, out


def _aim_frc_node(**kw):
    return pSMLM_live(None, aimDrift=True, nenaFrc=True, aimSegmentation=100,
                      pixelSizeNm=100.0, updateEveryNFrames=100000, frcSplits=1, **kw)


def _feed_shaped(node, frames):
    for f, locs in frames:
        node.snapshot_received({'SMLMlocs': locs, 'SMLMframe': f,
                                'SMLMdebug': {'shape': (64, 64)}}, {})
    assert node.aim_wait_idle()


def test_with_aim_the_analysis_side_does_not_feed_nena(frame):
    node = pSMLM_live(None, nenaFrc=True, aimDrift=True)
    node.run(frame, {'Axes': {'time': 0}, 'PixelSize_um': 0.1}, None, None, ROIradius=3)
    assert node._pending == [] and node.SMLMdebug['shape'] == frame.shape
    assert node.precision_status == {'state': 'waiting'}


def _queued(node):
    f = np.concatenate([b[0] for b in node._pending])
    x = np.concatenate([b[1] for b in node._pending]) / 100.0
    y = np.concatenate([b[2] for b in node._pending]) / 100.0
    return f, np.column_stack([x, y])


def test_with_aim_nena_gets_every_frame_at_once_raw_until_aim_has_a_drift():
    # AIM must never hold NeNA/FRC back: each frame is queued as soon as AIM has seen it,
    # raw while AIM has matched nothing yet, corrected by its current estimate after that.
    sites, frames = _fast_drifting_locs()
    node = _aim_frc_node()
    _feed_shaped(node, frames)
    assert node._frc_hold == []
    assert node.aim_precision_progress['pending_frames'] == node._frc_count == len(frames)
    f, xy = _queued(node)
    assert set(f.tolist()) == {fr for fr, p in frames if len(p)}
    raw = node._frc_raw
    assert 0 < raw < len(frames)
    early = np.concatenate([p for fr, p in frames if fr < raw])
    assert np.allclose(xy[f < raw], early)                     # untouched
    from scipy.spatial import cKDTree
    late = f >= raw + 100
    # Corrected back onto the sites, up to the drift of segment 0 (AIM's zero).
    d, _ = cKDTree(sites).query(xy[late] - np.multiply(FAST_DRIFT, 49.5))
    d_raw, _ = cKDTree(sites).query(xy[late])
    assert np.median(d) < 0.15 and np.median(d_raw) > 3 * np.median(d), (np.median(d), np.median(d_raw))


def test_with_aim_frames_wait_for_the_frame_size_instead_of_being_dropped():
    _sites, frames = _fast_drifting_locs(n_frames=250)
    node = _aim_frc_node()
    for fr, p in frames[:220]:
        node.snapshot_received({'SMLMlocs': p, 'SMLMframe': fr}, {})
    assert node.aim_wait_idle()
    assert len(node._frc_hold) == 220 and node._pending == []
    assert node.aim_precision_status == {'state': 'no frame size'}
    assert 'frame size' in node._status_text()
    _feed_shaped(node, frames[220:])
    assert node._frc_hold == [] and node._frc_count == 250
    assert node.aim_precision_status['state'] == 'waiting'


def test_frc_of_the_corrected_localizations_beats_the_raw_ones():
    pytest.importorskip('scipy')
    _sites, frames = _fast_drifting_locs()
    corrected = _aim_frc_node()
    _feed_shaped(corrected, frames)
    corrected.end(None)
    s = corrected.aim_precision_status
    assert s['state'] == 'ok' and s['drift_corrected']
    assert s['n_locs'] == sum(len(p) for _, p in frames)      # end() released the held frames

    raw = pSMLM_live(None, nenaFrc=True, pixelSizeNm=100.0, updateEveryNFrames=100000,
                     frcSplits=1)
    raw._geometry = (100.0, 6.4, 6.4)
    for f, p in frames:
        raw._queue_precision(np.full(len(p), f), p[:, 0] * 100.0, p[:, 1] * 100.0, 1,
                             {'updateEveryNFrames': 100000})
    raw._dispatch({'frcSplits': 1}, final=True)
    raw._worker.join(60)
    r = raw.precision_status
    assert r['state'] == 'ok' and not r['drift_corrected']
    assert s['frc_nm'] < 0.5 * r['frc_nm'], (s['frc_nm'], r['frc_nm'])
    assert 'drift-corrected' in corrected._status_text()
