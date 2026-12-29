"""Offline export of camera-less RAW v2 sessions, including renamed topics."""
import hashlib
import json
from types import SimpleNamespace

import numpy as np
import pytest

from data_collect_dag.nuscenes_export import TABLES, export_dataset, run_export
from data_collect_dag.raw_data import save_raw_cloud


@pytest.fixture
def raw_session(tmp_path):
    root = tmp_path / 'session' / 'raw_recordings'
    root.mkdir(parents=True)
    keys = ['top_lidar', 'rf', 'rb', 'lf', 'lb']
    sensors = {key: {'sensor_name': key, 'topic': '/tanway/scope' if i == 0 else '/'+key}
               for i, key in enumerate(keys)}
    manifest = {'format_version': 2, 'recording': {'cameras': [], 'lidars': keys, 'pose_source': None},
                'sensors': sensors}
    matrices = {}
    for i, key in enumerate(keys):
        matrix = np.array([[0., -1, 0, i], [1, 0, 0, 10], [0, 0, 1, 20], [0, 0, 0, 1]])
        matrices['/rslidar_points' if i == 0 else '/'+key] = matrix.tolist()
    (root/'manifest.json').write_text(json.dumps(manifest))
    (root/'calibration.json').write_text(json.dumps({'images': {}, 'pointclouds': matrices}))
    for n in (1, 2):
        token = '{:032x}'.format(n)
        directory = root/token
        directory.mkdir()
        (directory/'recording_meta.json').write_text(json.dumps(
            {'token': token, 'closed': True, 'error': None, 'meets_target': n == 1}))
        observations = {}
        for key in keys:
            filename = 'lidars/'+key+'.npz'
            path = directory/filename
            path.parent.mkdir(exist_ok=True)
            message = SimpleNamespace(fields=[SimpleNamespace(name=k, datatype=7, count=1, offset=i*4)
                                              for i, k in enumerate(('x', 'y', 'z'))],
                                      height=1, width=2, point_step=12, row_step=24,
                                      is_bigendian=False, is_dense=False,
                                      data=np.array([[1, 2, 3], [np.nan, 0, 0]], dtype='<f4').tobytes())
            save_raw_cloud(path, message)
            observations[key] = {'filename': filename, 'timestamp_ns': str(n*1000000000)}
        group = {'token': '{:032x}'.format(10+n), 'frame_index': 0,
                 'reference_timestamp_ns': str(n*1000000000), 'observations': observations}
        (directory/'frame.json').write_text(json.dumps(group))
        (directory/'index.jsonl').write_text(json.dumps({'filename': 'frame.json'})+'\n')
    return root


def export(root, output, **kwargs):
    kwargs.setdefault('min_scene_sec', 0)  # These fixtures intentionally contain one frame per Recording.
    return export_dataset(root, output, lidar_calibration_map={'top_lidar': '/rslidar_points'}, **kwargs)


def test_static_fusion_tables_coordinates_and_dry_run(raw_session, tmp_path):
    dry = tmp_path/'dry'
    report = export(raw_session, dry, dry_run=True)
    assert not dry.exists() and not dry.with_suffix('.report.json').exists()
    output = tmp_path/'delivery'
    assert export(raw_session.parent, output) == report
    assert report['saved'] == 2 and not report['skipped']
    assert report['pointcloud_processing'] == 'static_fusion'
    assert report['pointcloud_frame'] == 'base_link'
    assert report['camera_profile'] == 'lidar_only'
    assert report['lidar_calibration_source'] == 'session_snapshot'
    assert report['lidar_calibration_path'] == str((raw_session/'calibration.json').resolve())
    assert report['lidar_calibration_sha256'] == hashlib.sha256((raw_session/'calibration.json').read_bytes()).hexdigest()
    tables = {name: json.loads((output/(name+'.json')).read_text()) for name in TABLES}
    assert tables['ego_pose'] == tables['calibrated_sensor'] == []
    assert len(tables['sample']) == len(tables['sample_data']) == 2
    assert all(row['modality'] == 'lidar_fusion' for row in tables['sensor'])
    assert {row['channel'] for row in tables['sensor']} == {'LIDAR_FUSED'}
    samples = {row['token'] for row in tables['sample']}
    sensors = {row['token'] for row in tables['sensor']}
    for row in tables['sample_data']:
        assert row['ego_pose_token'] is row['calibrated_sensor_token'] is row['alignment_status'] is None
        assert row['valid'] is True
        assert row['sample_token'] in samples and row['sensor_token'] in sensors
        assert row['filename'].startswith('samples/LIDAR_FUSED/')
        payload = (output/row['filename']).read_bytes().split(b'DATA binary\n', 1)[1]
        np.testing.assert_allclose(np.frombuffer(payload, dtype='<f4').reshape(-1, 3),
                                   [[i-2, 11, 23] for i in range(5)])
    assert not list(output.rglob('*.jpg'))
    single = export(raw_session/('{:032x}'.format(2)), tmp_path/'single', dry_run=True, mode='raw')
    assert single['saved'] == 1 and single['source_mode'] == 'recording'
    assert export(raw_session, tmp_path/'qualified', dry_run=True, meets_target_only=True)['saved'] == 1


@pytest.mark.parametrize('mapping,match', [(None, 'calibration missing'),
    ({'unknown': '/rslidar_points'}, 'unknown captured lidar'),
    ({'top_lidar': '/absent'}, 'calibration missing')])
def test_bad_mapping_fails_before_output(raw_session, tmp_path, mapping, match):
    output = tmp_path/'bad'
    with pytest.raises(ValueError, match=match):
        export_dataset(raw_session, output, lidar_calibration_map=mapping)
    assert not output.exists() and not output.with_suffix('.partial').exists()


def test_duplicate_mapping_rejected(raw_session, tmp_path):
    with pytest.raises(ValueError, match='duplicate --lidar-calibration-map'):
        run_export(raw_session, tmp_path/'bad', lidar_calibration_map_items=
                   ['top_lidar=/rslidar_points', 'top_lidar=/rf'])


@pytest.mark.parametrize('problem', ['missing', 'corrupt', 'zip', 'empty', 'pose'])
def test_bad_group_or_missing_declared_pose_is_reported(raw_session, tmp_path, problem):
    directory = raw_session/('{:032x}'.format(1))
    path = directory/'lidars'/'rf.npz'
    if problem == 'missing':
        path.unlink()
    elif problem == 'corrupt':
        path.write_bytes(b'invalid archive')
    elif problem == 'zip':
        path.write_bytes(b'PK\x03\x04truncated')
    elif problem == 'empty':
        from data_collect_dag.raw_data import load_raw_cloud
        cloud = load_raw_cloud(path)
        cloud.data = np.full((2, 3), np.nan, dtype='<f4').tobytes()
        save_raw_cloud(path, cloud)
    else:
        path = raw_session/'manifest.json'
        manifest = json.loads(path.read_text())
        manifest['recording']['pose_source'] = 'localization'
        path.write_text(json.dumps(manifest))
    if problem == 'pose':
        with pytest.raises(ValueError, match='no qualifying continuous scenes') as caught:
            export(raw_session, tmp_path/'out', dry_run=True)
        report = json.loads(str(caught.value).partition(': ')[2])
    else:
        report = export(raw_session, tmp_path/'out', dry_run=True)
    assert report['saved'] == (0 if problem == 'pose' else 1)
    assert len(report['skipped']) == (2 if problem == 'pose' else 1)
    assert len(report['scenes']) == report['saved']
    assert len(report['excluded_recordings']) == len(report['skipped'])
    assert all(row['reason'] == 'no_valid_samples' for row in report['excluded_recordings'])


@pytest.mark.parametrize('lidar_name', [None, 'LIDAR'])
def test_shared_entry_mapping_and_no_image_filesystem_check(raw_session, tmp_path, monkeypatch, lidar_name):
    from data_collect_dag import nuscenes_export

    def unexpected_filesystem_check(*args):
        raise AssertionError('no image hard links to constrain filesystem')

    monkeypatch.setattr(nuscenes_export, 'nearest_existing_path', unexpected_filesystem_check)
    output = tmp_path/'out'
    options = {} if lidar_name is None else {'lidar_name': lidar_name}
    report = run_export(raw_session, output, min_scene_sec=0,
                        lidar_calibration_map_items=['top_lidar=/rslidar_points'], **options)
    assert report['saved'] == 2
    expected_name = 'LIDAR_FUSED' if lidar_name is None else lidar_name
    assert {row['channel'] for row in json.loads((output/'sensor.json').read_text())} == {expected_name}
    assert len(list((output/'samples'/expected_name).glob('*.pcd'))) == 2
    with pytest.raises(ValueError, match='already exists'):
        export(raw_session, output)


@pytest.mark.parametrize('matrix', [[[1]], [[float('nan')]*4]*4])
def test_invalid_extrinsic_fails_before_output(raw_session, tmp_path, matrix):
    path = raw_session/'calibration.json'
    calibration = json.loads(path.read_text())
    calibration['pointclouds']['/rslidar_points'] = matrix
    path.write_text(json.dumps(calibration))
    with pytest.raises(ValueError, match='invalid lidar extrinsic'):
        export(raw_session, tmp_path/'out')
    assert not (tmp_path/'out.partial').exists()


def write_override(raw_session, path, nested=True, topic='/tanway/scope'):
    old = json.loads((raw_session/'calibration.json').read_text())['pointclouds']
    clouds = {}
    for key, matrix in old.items():
        key = topic if key == '/rslidar_points' else key
        matrix[0][3] += 100
        clouds[key] = {'sensor2base': matrix} if nested else matrix
    path.write_text(json.dumps({'images': {'ignored': None}, 'pointclouds': clouds}))
    return path


@pytest.mark.parametrize('nested', [True, False])
def test_override_recomputes_static_cloud_and_keeps_raw_bytes(raw_session, tmp_path, nested):
    before = {path: hashlib.sha256(path.read_bytes()).hexdigest()
              for path in raw_session.rglob('*') if path.is_file()}
    override = write_override(raw_session, tmp_path/'cali.json', nested=nested)
    output = tmp_path/'corrected'
    dry = run_export(raw_session, output, dry_run=True, lidar_calibration=override, min_scene_sec=0)
    assert not output.exists() and not output.with_suffix('.partial').exists()
    report = run_export(raw_session, output, lidar_calibration=override, min_scene_sec=0)
    assert report == dry
    assert report['saved'] == 2 and not report['skipped']
    assert report['lidar_calibration_source'] == 'override'
    assert report['lidar_calibration_path'] == str(override.resolve())
    assert report['lidar_calibration_sha256'] == hashlib.sha256(override.read_bytes()).hexdigest()
    assert report['lidar_calibration_map']['top_lidar'] == '/tanway/scope'
    assert json.loads(output.with_suffix('.report.json').read_text()) == report
    for pcd in output.rglob('*.pcd'):
        payload = pcd.read_bytes().split(b'DATA binary\n', 1)[1]
        np.testing.assert_allclose(np.frombuffer(payload, dtype='<f4').reshape(-1, 3),
                                   [[100+i-2, 11, 23] for i in range(5)])
    assert len(list(output.rglob('*.pcd'))) == 2
    assert before == {path: hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in raw_session.rglob('*') if path.is_file()}


def test_override_combines_with_explicit_topic_mapping_for_single_recording(raw_session, tmp_path):
    override = write_override(raw_session, tmp_path/'cali.json', topic='/new_top')
    report = run_export(raw_session/('{:032x}'.format(1)), tmp_path/'one', dry_run=True, min_scene_sec=0,
                        lidar_calibration=override,
                        lidar_calibration_map_items=['top_lidar=/new_top'])
    assert report['saved'] == 1 and report['source_mode'] == 'recording'
    assert report['lidar_calibration_map']['top_lidar'] == '/new_top'


@pytest.mark.parametrize('problem,match', [
    ('missing_file', 'calibration file not found'),
    ('invalid_json', 'Expecting value'),
    ('not_object', 'JSON object'),
    ('missing_clouds', 'pointclouds mapping'),
    ('missing_topic', 'calibration missing'),
    ('missing_matrix', 'invalid lidar extrinsic'),
    ('invalid_shape', 'invalid lidar extrinsic'),
    ('nan', 'invalid lidar extrinsic'),
    ('last_row', 'invalid lidar extrinsic'),
    ('nonnumeric', 'invalid lidar extrinsic'),
])
def test_override_errors_do_not_fall_back_or_create_output(raw_session, tmp_path, problem, match):
    # Use an otherwise valid old mapping so any fallback would incorrectly succeed.
    override = write_override(raw_session, tmp_path/'override.json', topic='/rslidar_points')
    data = json.loads(override.read_text())
    clouds = data['pointclouds']
    if problem == 'missing_file':
        override.unlink()
    elif problem == 'invalid_json':
        override.write_text('invalid')
    elif problem == 'not_object':
        override.write_text('[]')
    else:
        if problem == 'missing_clouds':
            del data['pointclouds']
        elif problem == 'missing_topic':
            del clouds['/rslidar_points']
        elif problem == 'missing_matrix':
            clouds['/rslidar_points'] = {}
        elif problem == 'invalid_shape':
            clouds['/rslidar_points']['sensor2base'] = [[1]]
        elif problem == 'nan':
            clouds['/rslidar_points']['sensor2base'][0][0] = float('nan')
        elif problem == 'last_row':
            clouds['/rslidar_points']['sensor2base'][3][3] = 0
        else:
            clouds['/rslidar_points']['sensor2base'][0][0] = 'bad'
        override.write_text(json.dumps(data))
    output = tmp_path/'bad'
    with pytest.raises(ValueError, match=match):
        export(raw_session, output, lidar_calibration=override)
    assert not output.exists()
    assert not output.with_suffix('.partial').exists()
    assert not output.with_suffix('.report.json').exists()


def test_scope_logical_key_is_distinct_from_storage_name(raw_session, tmp_path):
    path = raw_session / "manifest.json"
    manifest = json.loads(path.read_text())
    keys = manifest["recording"]["lidars"]
    keys[keys.index("top_lidar")] = "top_lidar_scope"
    manifest["sensors"]["top_lidar_scope"] = manifest["sensors"].pop("top_lidar")
    path.write_text(json.dumps(manifest))
    for group_path in raw_session.glob("*/frame.json"):
        group = json.loads(group_path.read_text())
        observations = group["observations"]
        observations["top_lidar_scope"] = observations.pop("top_lidar")
        assert observations["top_lidar_scope"]["filename"] == "lidars/top_lidar.npz"
        group_path.write_text(json.dumps(group))
    with pytest.raises(ValueError, match="unknown captured lidar"):
        export_dataset(raw_session, tmp_path / "wrong", dry_run=True,
                       lidar_calibration_map={"top_lidar": "/rslidar_points"})
    report = export_dataset(raw_session, tmp_path / "right", dry_run=True, min_scene_sec=0,
                            lidar_calibration_map={"top_lidar_scope": "/rslidar_points"})
    assert report["saved"] == 2 and not report["skipped"]
    assert report["lidar_calibration_map"]["top_lidar_scope"] == "/rslidar_points"
