"""Stage z per frame (smlm_psf/movie_io.py), the PSF file, and node discovery of smlm_psf."""

import json

import numpy as np
import pytest

from glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis.smlm_psf import movie_io, psf_file


def test_z_from_a_step_spec_and_from_a_csv(tmp_path):
    spec = movie_io.ZOverride(start_nm=-200, step_nm=100, frames_per_step=2)
    np.testing.assert_array_equal(spec.values(6), [-200, -200, -100, -100, 0, 0])
    csv = tmp_path / 'z.csv'
    csv.write_text('frame,z_nm\n0,10\n1,20\n2,30\n')
    np.testing.assert_array_equal(movie_io.ZOverride(csv_path=str(csv)).values(3), [10, 20, 30])
    with pytest.raises(ValueError):
        movie_io.ZOverride(csv_path=str(csv)).values(4)


def test_z_from_micro_manager_page_metadata(tmp_path):
    tifffile = pytest.importorskip('tifffile')
    path = tmp_path / 'mm.tif'
    with tifffile.TiffWriter(path) as tif:
        for i, z_um in enumerate([1.0, 1.1, 1.2]):
            md = json.dumps({'ZPositionUm': z_um, 'ImageNumber': i})
            tif.write(np.full((8, 8), i, np.uint16), contiguous=False,
                      extratags=[(51123, 's', 0, md, True)])
    with movie_io.load_movie(path) as movie:
        assert movie.n_frames == 3 and movie.frame_shape == (8, 8)
        np.testing.assert_allclose(movie.z_nm, [1000, 1100, 1200])
        assert movie.frame(2)[0, 0] == 2


def test_z_from_ome_planes():
    xml = ('<OME xmlns="http://www.openmicroscopy.org/Schemas/OME/2016-06"><Image><Pixels>'
           '<Plane TheZ="0" PositionZ="0.5" PositionZUnit="µm"/>'
           '<Plane TheZ="1" PositionZ="600" PositionZUnit="nm"/>'
           '</Pixels></Image></OME>')
    np.testing.assert_allclose(movie_io._ome_plane_z(xml, 3), [500, 600, np.nan])


def test_a_plain_tiff_has_unknown_z_until_overridden(tmp_path):
    tifffile = pytest.importorskip('tifffile')
    path = tmp_path / 'plain.tif'
    tifffile.imwrite(path, np.zeros((6, 8, 8), np.uint16))   # not 3 or 4: read as samples
    with movie_io.load_movie(path) as movie:
        assert np.all(np.isnan(movie.z_nm))
    spec = movie_io.ZOverride(start_nm=0, step_nm=50, frames_per_step=2)
    with movie_io.load_movie(path, spec) as movie:
        np.testing.assert_array_equal(movie.z_nm, [0, 0, 50, 50, 100, 100])


def test_psf_file_round_trip_and_validation(tmp_path):
    model = psf_file.PsfModel(coefs_nm=[1, 0, 2, 3, 4, 5], z_per_stage=-0.98, z_focus_stage_nm=1234.0)
    path = psf_file.save_psf(tmp_path / 'p.json', model)
    back = psf_file.load_psf(path)
    assert back.coef_vector() == [1, 0, 2, 3, 4, 5]
    assert back.z_per_stage == -0.98 and back.z_focus_stage_nm == 1234.0
    data = json.loads(path.read_text())
    data['format'] = 'something-else'
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='not a'):
        psf_file.load_psf(path)


def test_smlm_psf_is_not_discovered_as_a_node():
    import glados_pycromanager.AutonomousMicroscopy.Real_Time_Analysis as rta
    from glados_pycromanager.autonomous import registry

    assert 'SMLM_ZFocusLock' in rta.__all__
    assert not any(name.startswith(('smlm_psf', 'vf', 'controller', 'detection'))
                   for name in rta.__all__)
    assert 'smlm_zfocus_lock' in registry.get_metadata('SMLM_ZFocusLock')
