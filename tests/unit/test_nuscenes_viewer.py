"""Delivered metadata, observation-time projection and static preview workflows."""
import base64
import gzip
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from urllib.parse import unquote

import numpy as np
from PIL import Image
import pytest

from data_collect_dag.io_utils import save_ascii_pcd
from tools.nuscenes.geometry import (bev_grid, bev_image, camera_transform, crop_points,
                                     overlay_image, projection_colors, project_points, transform)
from tools.nuscenes import preview as preview_module
from tools.nuscenes.preview import generate_preview


ROOT = Path(__file__).resolve().parents[2]
STAMP = 1782380245581950159


def make_delivery(root, camera_count=5, multiple=True):
    root.mkdir()
    tables = {name: [] for name in ('recording', 'scene', 'sensor', 'calibrated_sensor', 'sample', 'sample_data', 'ego_pose')}
    for recording in ('r1', 'r2') if multiple else ('r1',):
        sensor_tokens = [recording+'_c'+str(i) for i in range(camera_count)]+[recording+'_lidar']
        tables['recording'].append(dict(token=recording, sensor_tokens=sensor_tokens))
        tables['scene'].append(dict(token=recording+'_scene', recording_token=recording, start_frame_index=0, end_frame_index=6))
        for index, token in enumerate(sensor_tokens):
            camera = index < camera_count
            tables['sensor'].append(dict(token=token, modality='camera' if camera else 'lidar_fusion',
                                         channel='CUSTOM_CAM_'+str(index) if camera else 'MY_FUSION'))
            if camera:
                tables['calibrated_sensor'].append(dict(token=token+'_calibration', sensor_token=token,
                    translation=[0, 0, 0], rotation=[1, 0, 0, 0],
                    camera_intrinsic=[[10, 0, 10], [0, 10, 10], [0, 0, 1]],
                    camera_model='opencv_pinhole', camera_distortion=[0]*4))
        for frame_index in ([5, 2] if recording == 'r1' and multiple else [2]):
            sample = recording+'_frame_'+str(frame_index)
            tables['sample'].append(dict(token=sample, recording_token=recording, frame_index=frame_index))
            for index, token in enumerate(sensor_tokens):
                camera = index < camera_count
                path = root/'samples'/'with space 中文'/((sample+'_'+token)+('.jpg' if camera else '.pcd'))
                path.parent.mkdir(parents=True, exist_ok=True)
                if camera:
                    Image.new('RGB', (20, 20), (40, 50, 60)).save(path)
                else:
                    save_ascii_pcd(path, np.array([[1., 0, 2], [0, 1, 2], [0, 0, -1], [100, 0, 1]]))
                stamp = STAMP + (20_000_000 if camera else 0)
                pose = sample+'_'+token+'_pose'
                tables['ego_pose'].append(dict(token=pose, recording_token=recording, timestamp_ns=str(stamp),
                    translation=[.2 if camera else 0, 0, 0], rotation=[1, 0, 0, 0], pose_segment=0))
                row = dict(token=sample+'_'+token, sample_token=sample, sensor_token=token, valid=True,
                           filename=path.relative_to(root).as_posix(), ego_pose_token=pose, timestamp_ns=str(stamp))
                if camera:
                    row['calibrated_sensor_token'] = token+'_calibration'
                tables['sample_data'].append(row)
    write_tables(root, tables)
    return tables


def write_tables(root, tables):
    for name, rows in tables.items():
        (root/(name+'.json')).write_text(json.dumps(rows))


def preview_data(path):
    html = path.read_text()
    data = json.loads(re.search(r'<script id="preview-data" type="application/json">(.*?)</script>', html, re.S).group(1))
    return html, data


def generate(root, output=None, **kwargs):
    return generate_preview(root, output, bounds=(-5, 5, -5, 5), resolution=1, **kwargs)


def test_delivery_quaternion_order_and_transform_direction():
    matrix = transform(dict(rotation=[np.sqrt(.5), 0, 0, np.sqrt(.5)], translation=[3, 4, 5]))
    np.testing.assert_allclose(matrix @ [1, 0, 0, 1], [3, 5, 5, 1], atol=1e-12)


def test_projection_combines_sensor_extrinsics_and_both_observation_poses():
    poses = {key: dict(rotation=[1, 0, 0, 0], translation=[x, 0, 0], recording_token='r',
                       timestamp_ns=str(STAMP+i), pose_segment=0)
             for i, (key, x) in enumerate([('lidar', 3), ('camera', 4)])}
    lidar = dict(ego_pose_token='lidar', timestamp_ns=str(STAMP))
    camera = dict(ego_pose_token='camera', timestamp_ns=str(STAMP+1))
    calibration = dict(rotation=[1, 0, 0, 0], translation=[2, 0, 0], camera_model='opencv_pinhole',
                       camera_intrinsic=[[10, 0, 10], [0, 10, 10], [0, 0, 1]], camera_distortion=[0]*4)
    matrix = camera_transform(calibration, lidar, camera, poses, 'r')
    pixels, indices, _ = project_points(np.array([[4., 0, 5]]), calibration, matrix, 20, 20)
    np.testing.assert_array_equal(pixels, [[12, 10]])
    np.testing.assert_array_equal(indices, [0])


def test_projection_composes_rotations_and_translations_in_order():
    quarter_turn = [np.sqrt(.5), 0, 0, np.sqrt(.5)]
    poses = {
        'L': dict(rotation=quarter_turn, translation=[1, 2, 0], recording_token='r', timestamp_ns='1', pose_segment=0),
        'C': dict(rotation=[1, 0, 0, 0], translation=[2, 2, 0], recording_token='r', timestamp_ns='2', pose_segment=0),
    }
    calibration = dict(rotation=quarter_turn, translation=[1, 0, 0], camera_model='opencv_pinhole',
                       camera_intrinsic=[[10, 0, 10], [0, 10, 10], [0, 0, 1]], camera_distortion=[0]*4)
    matrix = camera_transform(calibration, dict(ego_pose_token='L', timestamp_ns='1'),
                              dict(ego_pose_token='C', timestamp_ns='2'), poses, 'r')
    pixels, _, _ = project_points(np.array([[1., 0, 5]]), calibration, matrix, 20, 20)
    np.testing.assert_array_equal(pixels, [[12, 14]])


@pytest.mark.parametrize('model,coefficients,expected_u', [
    ('opencv_pinhole', [1, 0, 0, 0], 18),
    ('opencv_rational', [0, 0, 0, 0, 0, 1, 0, 0], 14),
    ('opencv_fisheye', [1, 0, 0, 0], 17),
    ('pinhole', [1, 0, 0, 0], 18),
    ('rational', [0, 0, 0, 0, 0, 1, 0, 0], 14),
    ('fisheye', [1, 0, 0, 0], 17),
])
def test_projection_distortion_models_and_rejected_points(model, coefficients, expected_u):
    calibration = dict(camera_intrinsic=[[10, 0, 10], [0, 10, 10], [0, 0, 1]],
                       camera_model=model, camera_distortion=coefficients)
    points = np.array([[.6, 0, 1], [0, 0, -1], [np.nan, 0, 1]])
    pixels, selected, stats = project_points(points, calibration, np.eye(4), 20, 20)
    np.testing.assert_array_equal(selected, [0])
    np.testing.assert_array_equal(pixels, [[expected_u, 10]])
    assert stats == {'input_points': 3, 'points_in_front': 1, 'points_in_image': 1}


@pytest.mark.parametrize('model,n', [('opencv_pinhole', 4), ('opencv_rational', 8), ('opencv_fisheye', 4),
                                     ('pinhole', 4), ('rational', 8), ('fisheye', 4)])
def test_projection_excludes_pixels_outside_the_image(model, n):
    calibration = dict(camera_intrinsic=[[10, 0, 10], [0, 10, 10], [0, 0, 1]],
                       camera_model=model, camera_distortion=[0]*n)
    pixels, selected, stats = project_points(np.array([[20., 0, 1]]), calibration, np.eye(4), 20, 20)
    assert len(pixels) == len(selected) == stats['points_in_image'] == 0


def test_bev_faces_forward_and_left_and_keeps_maximum_height():
    points = np.array([[1., 0, 1], [0, 1, 2], [0, 1, 3], [3, 0, 1], [0, 0, 9]])
    grid, count = bev_grid(points, (-2, 2, -2, 2), 1, (-3, 5))
    assert grid.shape == (4, 4) and count == 3
    assert grid[1, 2] == 1  # +x is up from the origin.
    assert grid[2, 1] == 3  # +y is left; highest point survives.


def test_projection_crop_colors_and_point_diameter():
    points = np.array([[0., 0, 1], [0, 0, 4], [31, 0, 1], [np.nan, 0, 1]])
    cropped = crop_points(points, (-20,30,-20,20,.2,2))
    np.testing.assert_array_equal(cropped, [[0,0,1]])
    colors = projection_colors(np.array([[0.,0,0], [40,0,0], [80,0,0]]), 'd', (0,40))
    np.testing.assert_array_equal(colors, [[20,60,255], [240,50,40], [240,50,40]])
    for diameter in (1, 3):
        image = overlay_image(cropped, np.array([[5,5]]), np.array([0]), 10,10,(0,40),'d',diameter)
        assert np.count_nonzero(np.asarray(image)[:,:,3]) == diameter**2


def test_bev_occupied_cells_are_visible_grayscale():
    image, count = bev_image(np.array([[1.05,1.05,-1.9]]), (-2,2,-2,2), .1, (-2,3))
    rgb = np.asarray(image)
    assert count == 1
    # Interior cell, away from grid/axis labels and the origin marker.
    pixel = rgb[48+9,48+9]
    assert pixel[0] == pixel[1] == pixel[2] and 80 <= pixel[0] <= 255


@pytest.mark.parametrize('camera_count', [5, 7])
def test_offline_preview_references_originals_and_indexes_actual_frames(tmp_path, camera_count):
    root = tmp_path/'delivery'
    make_delivery(root, camera_count)
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}
    index = generate(root)
    html, data = preview_data(index)
    assert index == tmp_path/'delivery_viewer/index.html'
    assert 'fetch(' not in html and '<script src=' not in html and '__PREVIEW_DATA__' not in html
    assert [row['frame_index'] for row in data['frames']] == [2, 5, 2]
    assert len({row['token'] for row in data['frames']}) == 3
    assert data['frames'][0]['timestamp_ns'] == data['frames'][2]['timestamp_ns'] == str(STAMP)
    for frame in data['frames']:
        assert not frame['error'] and frame['input_points'] == 4
        assert len(frame['cameras']) == camera_count
        assert (index.parent/unquote(frame['bev'])).is_file()
        for camera in frame['cameras']:
            assert camera['offset_ms'] == 20 and camera['points_in_image'] == 2
            assert not camera['error']
            assert '%20' in camera['image']
            assert (index.parent/unquote(camera['image'])).is_file()
            assert camera['overlay'] is True
        payload_text=(index.parent/unquote(frame['projection_data'])).read_text()
        encoded=json.loads(payload_text[len('window.receiveProjection('):-2].split(',',1)[1])
        payload=json.loads(gzip.decompress(base64.b64decode(encoded)))
        xyz=np.frombuffer(base64.b64decode(payload['xyz']),dtype='<f4').reshape(-1,3)
        assert len(xyz)==4  # Includes points outside the initial ROI.
        for camera in frame['cameras']:
            arrays=payload['cameras'][camera['sensor_token']]
            pixels=np.frombuffer(base64.b64decode(arrays['pixels']),dtype='<u4').reshape(-1,2)
            assert [14,10] in pixels.tolist()
    assert all(hashlib.sha256(p.read_bytes()).hexdigest() == digest for p, digest in before.items())
    assert {p.suffix for p in index.parent.rglob('*') if p.is_file()} == {'.html', '.png', '.js'}
    with pytest.raises(ValueError, match='already exists'):
        generate(root)


def test_parallel_preview_preserves_order_and_uses_multiple_workers(tmp_path, monkeypatch):
    root = tmp_path/'delivery'
    make_delivery(root)
    original = preview_module._frame_preview
    lock = threading.Lock()
    active = 0
    maximum_active = 0

    def delayed(*args, **kwargs):
        nonlocal active, maximum_active
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        try:
            time.sleep(.04)
            return original(*args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(preview_module, "_frame_preview", delayed)
    index = generate(root, workers=3)
    _, data = preview_data(index)

    assert [row["frame_index"] for row in data["frames"]] == [2, 5, 2]
    assert [row["recording_token"] for row in data["frames"]] == ["r1", "r1", "r2"]
    assert maximum_active >= 2
    assert all(not frame["error"] for frame in data["frames"])


def test_viewer_workers_one_keeps_serial_processing(tmp_path, monkeypatch):
    root = tmp_path/'delivery'
    make_delivery(root)
    original = preview_module._frame_preview
    lock = threading.Lock()
    active = 0
    maximum_active = 0

    def tracked(*args, **kwargs):
        nonlocal active, maximum_active
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        try:
            time.sleep(.01)
            return original(*args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(preview_module, "_frame_preview", tracked)
    index = generate(root, workers=1)
    _, data = preview_data(index)

    assert len(data["frames"]) == 3
    assert maximum_active == 1


def test_parallel_preview_isolates_unexpected_frame_failure(tmp_path, monkeypatch):
    root = tmp_path/'delivery'
    make_delivery(root)
    original = preview_module._frame_preview

    def fail_one(root, output, sample, *args):
        if sample["frame_index"] == 5:
            raise RuntimeError("simulated frame worker failure")
        return original(root, output, sample, *args)

    monkeypatch.setattr(preview_module, "_frame_preview", fail_one)
    index = generate(root, workers=3)
    _, data = preview_data(index)

    assert [row["frame_index"] for row in data["frames"]] == [2, 5, 2]
    assert data["frames"][0]["bev"]
    assert "simulated frame worker failure" in data["frames"][1]["error"]
    assert all(camera["image"] is None for camera in data["frames"][1]["cameras"])
    assert data["frames"][2]["bev"]
    assert not (index.parent/"assets"/"r1_frame_5").exists()


@pytest.mark.parametrize('problem,message', [
    ('missing_image', 'media file missing'), ('invalid', 'marked invalid'),
    ('alignment', 'camera alignment marked invalid'),
    ('calibration', 'calibration missing'), ('pose', 'pose missing'),
    ('segment', 'pose segment boundary'), ('recording', 'another recording'),
    ('timestamp', 'timestamps differ'), ('model', 'unsupported camera model'),
])
def test_bad_observation_is_visible_without_disabling_other_views(tmp_path, problem, message):
    root = tmp_path/'delivery'
    tables = make_delivery(root, multiple=False)
    row = tables['sample_data'][0]
    if problem == 'missing_image': (root/row['filename']).unlink()
    elif problem == 'invalid': row['valid'] = False
    elif problem == 'alignment': row['alignment_status'] = 'invalid'
    elif problem == 'calibration': row.pop('calibrated_sensor_token')
    elif problem == 'pose': row.pop('ego_pose_token')
    elif problem == 'segment': tables['ego_pose'][0]['pose_segment'] = 1
    elif problem == 'recording': tables['ego_pose'][0]['recording_token'] = 'other'
    elif problem == 'timestamp': tables['ego_pose'][0]['timestamp_ns'] = str(STAMP)
    elif problem == 'model': tables['calibrated_sensor'][0]['camera_model'] = 'unknown'
    write_tables(root, tables)
    _, data = preview_data(generate(root))
    frame, = data['frames']
    assert frame['bev'] and not frame['error']
    assert message in frame['cameras'][0]['error']
    assert not frame['cameras'][0]['overlay']
    assert all(camera['overlay'] and not camera['error'] for camera in frame['cameras'][1:])


@pytest.mark.parametrize("invalid", [False, True])
def test_missing_cloud_keeps_camera_images(tmp_path, invalid):
    root = tmp_path/'delivery'
    tables = make_delivery(root, multiple=False)
    if invalid:
        tables['sample_data'][-1].update(valid=False, filename=None, calibrated_sensor_token=None,
                                         alignment_status=None)
        write_tables(root, tables)
    else:
        (root/tables['sample_data'][-1]['filename']).unlink()
    _, data = preview_data(generate(root))
    frame, = data['frames']
    assert not frame['bev'] and ('marked invalid' if invalid else 'media file missing') in frame['error']
    assert all(camera['image'] and not camera['overlay'] for camera in frame['cameras'])


def test_empty_cloud_produces_bev_and_zero_point_overlays(tmp_path):
    root = tmp_path/'delivery'
    tables = make_delivery(root, multiple=False)
    (root/tables['sample_data'][-1]['filename']).write_text('FIELDS x y z\nSIZE 4 4 4\nTYPE F F F\nPOINTS 0\nDATA binary\n')
    _, data = preview_data(generate(root))
    frame, = data['frames']
    assert frame['bev'] and frame['input_points'] == frame['bev_points'] == 0
    assert all(camera['points_in_image'] == 0 and camera['overlay'] for camera in frame['cameras'])


def test_bev_crop_does_not_crop_camera_projection(tmp_path):
    root = tmp_path/'delivery'
    make_delivery(root, multiple=False)
    index = generate_preview(root, bounds=(100, 110, 100, 110), resolution=1)
    _, data = preview_data(index)
    frame, = data['frames']
    assert frame['bev_points'] == 0
    assert all(camera['points_in_image'] == 2 for camera in frame['cameras'])


def test_initial_html_filter_keeps_points_for_later_expansion(tmp_path):
    root = tmp_path/'delivery'
    make_delivery(root, multiple=False)
    index = generate(root, pcd_range=(0,.1,0,.1,.2,1), point_size=1.5)
    _, data = preview_data(index)
    assert data['projection']['point_size'] == 1.5
    assert data['projection']['pcd_range'] == [0,.1,0,.1,.2,1]
    assert all(camera['points_in_image'] == 2 for camera in data['frames'][0]['cameras'])


def test_output_write_failure_does_not_publish_page(tmp_path, monkeypatch):
    root = tmp_path/'delivery'
    make_delivery(root, multiple=False)
    def fail(*args, **kwargs):
        raise OSError('test output disk full')
    monkeypatch.setattr(Image.Image, 'save', fail)
    with pytest.raises(OSError, match='disk full'):
        generate(root)
    assert not (tmp_path/'delivery_viewer/index.html').exists()


def test_missing_opencv_fails_before_output_creation(tmp_path, monkeypatch):
    root = tmp_path/'delivery'
    make_delivery(root, multiple=False)
    def fail():
        raise RuntimeError('OpenCV unavailable')
    monkeypatch.setattr('tools.nuscenes.preview.load_cv2', fail)
    with pytest.raises(RuntimeError, match='OpenCV'):
        generate(root)
    assert not (tmp_path/'delivery_viewer').exists()


@pytest.mark.parametrize('options', [{'bounds': (1, -1, 0, 1)}, {'z_range': (3, 2)}, {'resolution': 0},
                                     {'resolution': float('nan')}, {'resolution': .0001}, {'workers': 0},
                                     {'point_size': 0}, {'point_size': 9}, {'point_size': float('nan')}, {'color_range': (2,1)}, {'pcd_range': (0,1,0,1,2,1)}])
def test_invalid_ranges_fail_before_creating_output(tmp_path, options):
    root = tmp_path/'delivery'
    make_delivery(root, multiple=False)
    output = tmp_path/'preview'
    with pytest.raises(ValueError):
        generate_preview(root, output, **options)
    assert not output.exists()


def test_new_commands_help_is_lightweight_and_old_entry_is_removed():
    code = '''
import importlib.abc, runpy, sys
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'rclpy','rosbag2_py','cv2','plotly','open3d','torch','ultralytics'}:
            raise AssertionError(fullname)
sys.meta_path.insert(0, Block())
sys.argv=[sys.argv[1], '--help']
try: runpy.run_path(sys.argv[0], run_name='__main__')
except SystemExit as exc: assert exc.code == 0
'''
    for name in ('export.py', 'viewer.py'):
        result = subprocess.run([sys.executable, '-c', code, str(ROOT/'tools/nuscenes'/name)],
                                cwd='/tmp', capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        if name == 'viewer.py':
            assert '--workers' in result.stdout
    result = subprocess.run([sys.executable, str(ROOT/'tools/toolkit.py'), 'nuscenes', 'export', '--help'],
                            cwd='/tmp', capture_output=True, text=True, timeout=10)
    assert result.returncode == 2 and 'invalid choice' in result.stderr


def test_viewer_cli_runs_outside_checkout_and_refuses_existing_output(tmp_path):
    root = tmp_path/'delivery'
    make_delivery(root, multiple=False)
    command = [sys.executable, str(ROOT/'tools/nuscenes/viewer.py'), str(root),
               '--bev-range', '-5', '5', '-5', '5', '--resolution', '1', '--workers', '2']
    result = subprocess.run(command, cwd='/tmp', capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert (root.with_name('delivery_viewer')/'index.html').is_file()
    result = subprocess.run(command, cwd='/tmp', capture_output=True, text=True, timeout=15)
    assert result.returncode == 1 and 'already exists' in result.stderr


@pytest.mark.parametrize('workers', [1, 4])
def test_lidar_only_preview_without_cv2_or_poses(tmp_path, monkeypatch, workers):
    root = tmp_path/'delivery'
    tables = make_delivery(root, camera_count=0)
    tables['ego_pose'] = []
    for row in tables['sample_data']:
        row.pop('ego_pose_token')
    write_tables(root, tables)

    def unexpected_cv2():
        raise AssertionError('pure lidar preview must not load OpenCV')

    monkeypatch.setattr(preview_module, 'load_cv2', unexpected_cv2)
    html, data = preview_data(generate(root, workers=workers))
    assert len(data['frames']) == 3
    assert all(frame['bev'] and not frame['error'] and frame['cameras'] == [] for frame in data['frames'])
    assert [frame['frame_index'] for frame in data['frames']] == [2, 5, 2]
    assert 'const hasCameras = frame.cameras.length > 0' in html
