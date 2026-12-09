"""Raw session lifecycle and actual delivery production, without an online ROS graph."""
import csv
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
import yaml
from PIL import Image

from data_collect_dag.app import AppRuntime
from data_collect_dag.models import FrameMeta, ImageFrame, LocalizationFrame, PointCloudFrame, RecentSessionStatus, VehicleStatusFrame
from data_collect_dag.raw_data import load_raw_cloud
from data_collect_dag.raw_writer import RecordingFiles
from tests.helpers import wait_until
from tools.lib.cloud_io import load_point_cloud
from tools.nuscenes.export import _pose_at, export_dataset


EPOCH = 1_782_380_245_000_000_000


def make_app(root, seven=False, queue_size=32, min_speed=0.01,
             speed_max_age_ms=500, overflow_policy="stop", storage_names=True, reference_key="front_ext_camera", max_fps=None,
             input_recovery=None, speed_enabled=True):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    payload["output"] = {"root_dir": str(root / "sessions")}
    payload["runtime"]["debug"] = False
    pipeline = payload["pipelines"]["custom_nuscenes_raw"]
    pipeline.pop("topics")
    pipeline.pop("time_delay_ms")
    raw = pipeline["raw_recording"]
    if not speed_enabled:
        raw["speed_source"] = None
        payload["ros"]["topics"].pop("iccp_status")
    if input_recovery is not None:
        raw["input_recovery"] = input_recovery
    if seven:
        for key in ("camera_six", "camera_seven"):
            payload["ros"]["topics"][key] = {"topic": "/"+key, "msg_type": "sensor_msgs/msg/Image", "role": "image"}
            raw["cameras"].append(key)
            raw["sync"]["rules"][key] = {"reference_key": "front_ext_camera", "min_offset_ms": -20, "max_offset_ms": 20}
    if not storage_names:
        for topic in payload["ros"]["topics"].values():
            topic.pop("sensor_name", None)
    raw["queue_size"] = queue_size
    raw["max_fps"] = max_fps
    if reference_key != pipeline["main_source"]:
        pipeline["main_source"] = reference_key
        raw["sync"]["reference_key"] = reference_key
        raw["sync"]["rules"] = {key: {"reference_key": reference_key, "min_offset_ms": -20, "max_offset_ms": 20}
            for key in raw["cameras"] + raw["lidars"] if key != reference_key}
    raw.update(min_abs_speed_mps=min_speed, speed_max_age_ms=speed_max_age_ms,
               overflow_policy=overflow_policy)
    calibration = {"images": {}, "pointclouds": {}}
    for key in raw["cameras"]:
        transform = np.eye(4)
        transform[0, 3] = -1
        calibration["images"][payload["ros"]["topics"][key]["topic"]] = {
            "resolution": [4, 2], "camera_matrix": [[2, 0, 2], [0, 2, 1], [0, 0, 1]],
            "base2camera": transform.tolist(), "dist_model": "equidistant", "dist_coeffs": [0]*4}
    for key in raw["lidars"]:
        calibration["pointclouds"][payload["ros"]["topics"][key]["topic"]] = {"sensor2base": np.eye(4).tolist()}
    calibration_path = root / "calibration.json"
    calibration_path.write_text(json.dumps(calibration))
    payload["calibration"]["path"] = str(calibration_path)
    path = root / "cfg.yaml"
    path.write_text(yaml.safe_dump(payload))
    return AppRuntime(path, "custom_nuscenes_raw"), path


def meta(key, role, timestamp):
    return FrameMeta(key, "/"+key, key, role, timestamp, timestamp)


def speed(session, timestamp, value):
    session.accept_frame("iccp_status", VehicleStatusFrame(meta("iccp_status", "vehicle_status", timestamp), value))


def poses(session, offset=0):
    for step in range(101):
        delta = offset + step * 5_000_000
        frame = LocalizationFrame(meta("localization", "localization", EPOCH+delta),
            np.array([100+delta/1e9, 50, 0]), np.array([0., 0, 0, 1]), np.array([1., 0, 0]), np.zeros(3))
        session.accept_frame("localization", frame)


def cloud(timestamp):
    times = np.array([timestamp-25_000_000, timestamp+25_000_000], dtype=np.int64)
    dtype = np.dtype([("x", "<f4"), ("y", "<f4"), ("z", "<f4"),
                      ("timestamp", "<f8"), ("intensity", "<f4"), ("ring", "<u2")])
    data = np.zeros(2, dtype=dtype)
    data["x"] = 10-(times-EPOCH)/1e9
    data["timestamp"] = times.astype(np.float64)/1e9
    data["intensity"] = [700.5, -2.5]
    data["ring"] = [1, 2]
    fields = [SimpleNamespace(name=name, offset=dtype.fields[name][1], datatype=kind, count=1)
              for name, kind in [("x", 7), ("y", 7), ("z", 7), ("timestamp", 8), ("intensity", 7), ("ring", 4)]]
    return SimpleNamespace(data=data.tobytes(), fields=fields, width=2, height=1,
                           point_step=dtype.itemsize, row_step=2*dtype.itemsize,
                           is_bigendian=False, is_dense=True)


def observations(session, timestamp, missing_camera=False, offsets=None):
    offsets = offsets or {}
    raw = session.pipeline.raw_recording
    for i, key in enumerate(raw["cameras"]):
        if missing_camera and i == 1:
            continue
        stamp = timestamp + offsets.get(key, 0 if key == session.pipeline.main_source else 5_000_000)
        encoding, pixel = [("bgra8", [10, 40, 200, 255]), ("rgba8", [200, 40, 10, 255]),
                           ("bgr8", [10, 40, 200]), ("rgb8", [200, 40, 10]),
                           ("mono8", [50])][i % 5]
        row = bytes(pixel)*4 + b"pad!"
        message = SimpleNamespace(data=row*2, step=len(row))
        session.accept_frame(key, ImageFrame(meta(key, "image", stamp), None, encoding, 4, 2, message))
    for key in raw["lidars"]:
        stamp = timestamp + offsets.get(key, 0)
        session.accept_frame(key, PointCloudFrame(meta(key, "pointcloud", stamp), None, raw_msg_ref=cloud(stamp)))


def groups(session):
    return sorted((session.session_root / 'raw_recordings').glob('*/frames/*/frame.json'))


def record_one(app):
    session = app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(session, EPOCH, 0)
        poses(session)
        observations(session, EPOCH+100_000_000)
    finally:
        app.session_manager.stop()
    return session


@pytest.fixture
def named_recording(tmp_path):
    app, config = make_app(tmp_path, min_speed=0)
    return record_one(app), config


@pytest.mark.parametrize('seven', [False, True])
@pytest.mark.parametrize('reference_key', ['front_ext_camera', 'top_lidar'])
def test_complete_group_to_delivery(tmp_path, seven, reference_key):
    app, config = make_app(tmp_path, seven=seven, min_speed=0, reference_key=reference_key)
    session = record_one(app)
    raw = session.pipeline.raw_recording
    path, = groups(session)
    document = json.loads(path.read_text())
    assert document['reference_key'] == reference_key
    assert document['reference_timestamp_ns'] == str(EPOCH+100_000_000)
    assert len(list((path.parent/'images').glob('*.jpg'))) == len(raw['cameras'])
    assert len(list((path.parent/'lidars').glob('*.npz'))) == 5
    assert set(document['observations']) == set(raw['cameras']+raw['lidars'])
    for key, row in document['observations'].items():
        assert (path.parent/row['filename']).is_file()
        assert Path(row['filename']).stem == app.app_config.topics[key].sensor_name
        if key in raw['sync']['rules']:
            rule = raw['sync']['rules'][key]
            assert row['reference_key'] == rule['reference_key']
            assert rule['min_offset_ms'] <= row['offset_ms'] <= rule['max_offset_ms']
        if key in raw['lidars']:
            assert load_raw_cloud(path.parent/row['filename']).data == cloud(int(row['timestamp_ns'])).data
    meta_path = path.parents[2]/'recording_meta.json'
    assert json.loads(meta_path.read_text())['closed'] is True
    assert not list((path.parents[2]/'.pending').iterdir())
    index, = map(json.loads, (path.parents[2]/'index.jsonl').read_text().splitlines())
    assert index['token'] == document['token'] and index['frame_index'] == 0
    output = tmp_path/'delivery'
    dry = export_dataset(session.session_root, config, output, dry_run=True)
    assert not list(tmp_path.glob('delivery*'))
    assert export_dataset(session.session_root, config, output) == dry
    assert dry['candidates'] == dry['saved'] == session.metrics.metrics.samples_saved == 1
    tables = {p.stem: json.loads(p.read_text()) for p in output.glob('*.json')}
    assert set(tables) == {'recording','scene','sensor','calibrated_sensor','sample','sample_data','ego_pose'}
    tokens = [r['token'] for rows in tables.values() for r in rows]
    assert len(tokens) == len(set(tokens))
    assert tables['sample'][0]['token'] == document['token']
    assert len(tables['sample_data']) == len(raw['cameras'])+1
    poses_by_id = {row['token']:row for row in tables['ego_pose']}
    for row in tables['sample_data']:
        assert row['timestamp_ns'] == poses_by_id[row['ego_pose_token']]['timestamp_ns']
        delivered = output/row['filename']
        if delivered.suffix == '.jpg':
            source = next(value for value in document['observations'].values() if value['token'] == delivered.stem)
            assert os.path.samefile(delivered, path.parent/source['filename'])
            assert Image.open(delivered).size == (4,2)
        else:
            np.testing.assert_allclose(load_point_cloud(delivered).points[:,0], 9.9, atol=2e-6)
    with (path.parents[2]/'odom.csv').open() as handle:
        trajectory = list(csv.DictReader(handle))
    assert len(trajectory) == 101
    np.testing.assert_allclose([float(trajectory[0][k]) for k in ('x','y','z')], 0)


def test_sync_timeout_splits_without_publishing_partial_groups(tmp_path):
    app, config = make_app(tmp_path, min_speed=0)
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(s,EPOCH,0); poses(s)
        observations(s,EPOCH+100_000_000)
        wait_until(lambda:s.metrics.metrics.samples_saved == 1)
        speed(s, EPOCH + 200_000_000, 0)
        observations(s,EPOCH+200_000_000,missing_camera=True)
        wait_until(lambda:s.metrics.metrics.skip_reasons.get('raw_sync_timeout',0) == 1)
        speed(s, EPOCH + 300_000_000, 0)
        observations(s,EPOCH+300_000_000)
        wait_until(lambda:s.metrics.metrics.samples_saved == 2)
    finally:
        app.session_manager.stop()
    metas = [json.loads(p.read_text()) for p in (s.session_root/'raw_recordings').glob('*/recording_meta.json')]
    assert len(metas) == 2 and all(m['closed'] for m in metas)
    assert {m['end_reason'] for m in metas} == {'sync_timeout','stop'}
    assert len(groups(s)) == 2
    assert export_dataset(s.session_root,config,tmp_path/'delivery')['saved'] == 2


def test_no_empty_recording_for_missing_media_or_speed(tmp_path):
    app,_ = make_app(tmp_path,min_speed=0)
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        observations(s,EPOCH+50_000_000)
        wait_until(lambda:s.metrics.metrics.skip_reasons.get('raw_speed_stale',0) == 1)
        speed(s,EPOCH+100_000_000,0)
        observations(s,EPOCH+150_000_000,missing_camera=True)
    finally:
        app.session_manager.stop()
    assert not list((s.session_root/'raw_recordings').glob('*/recording_meta.json'))
    assert s.metrics.metrics.samples_saved == 0


@pytest.mark.parametrize('boundary',['pause','gap','reset','speed'])
def test_boundaries_separate_groups(tmp_path,boundary):
    app,_ = make_app(tmp_path,min_speed=0.01)
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(s,EPOCH,1); poses(s); observations(s,EPOCH+100_000_000)
        wait_until(lambda:s.metrics.metrics.samples_saved == 1)
        if boundary == 'pause':
            app.session_manager.pause(); app.session_manager.resume()
        elif boundary == 'speed':
            speed(s,EPOCH+200_000_000,0)
            observations(s,EPOCH+200_000_000)
            wait_until(lambda:s.metrics.metrics.skip_reasons.get('raw_speed_filtered',0) == 1)
        offset = -1_000_000_000 if boundary == 'reset' else 2_000_000_000
        speed(s,EPOCH+offset,1)
        poses(s,offset)
        observations(s,EPOCH+offset+100_000_000)
        wait_until(lambda:s.metrics.metrics.samples_saved == 2)
    finally:
        app.session_manager.stop()
    assert len(groups(s)) == 2
    metas = [json.loads(p.read_text()) for p in (s.session_root/'raw_recordings').glob('*/recording_meta.json')]
    assert len(metas) == 2 and all(m['closed'] for m in metas)
    expected = {'pause':'manual_pause','gap':'main_timestamp_gap','reset':'timestamp_reset','speed':'speed_filtered'}[boundary]
    assert expected in {m['end_reason'] for m in metas}


def test_downsampling_keeps_full_pose_stream(tmp_path):
    app,_ = make_app(tmp_path,min_speed=0,max_fps=1)
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        for step in range(301):
            stamp = EPOCH+step*5_000_000
            s.accept_frame('localization',LocalizationFrame(meta('localization','localization',stamp),
                np.array([100.,50.,0]),np.array([0.,0.,0.,1.]),np.zeros(3),np.zeros(3)))
        for step in range(1,15):
            stamp = EPOCH+step*100_000_000
            speed(s,stamp,0); observations(s,stamp)
            wait_until(lambda:not s._raw_recorder._pending)
    finally:
        app.session_manager.stop()
    assert len(groups(s)) == 2
    recording, = (s.session_root/'raw_recordings').glob('*/recording_meta.json')
    with (recording.parent/'odom.csv').open() as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 301
    assert all(int(b['timestamp_ns'])-int(a['timestamp_ns']) == 5_000_000 for a,b in zip(rows,rows[1:]))
    assert s.metrics.metrics.skip_reasons['raw_fps_limited'] == 12


@pytest.mark.parametrize('control',['auto','pause','stop'])
def test_group_backpressure_waits_for_complete_commit_and_respects_controls(tmp_path,monkeypatch,control):
    app,config = make_app(tmp_path,min_speed=0,queue_size=1,overflow_policy='pause_until_empty')
    entered,release = threading.Event(),threading.Event()
    original = RecordingFiles.write_group
    def blocked(self,group):
        entered.set()
        if not release.wait(4):
            raise RuntimeError('test group release timed out')
        original(self,group)
    monkeypatch.setattr(RecordingFiles,'write_group',blocked)
    s = app.session_manager.start('custom_nuscenes_raw')
    recorder = s._raw_recorder
    errors=[]; stop_thread=None
    try:
        speed(s,EPOCH,0); poses(s); observations(s,EPOCH+100_000_000)
        assert entered.wait(2)
        observations(s,EPOCH+200_000_000)
        wait_until(lambda:recorder.draining)
        assert recorder._inflight == 1 and not groups(s)
        assert s.metrics.metrics.samples_saved == 0
        if control == 'pause':
            app.session_manager.pause()
        elif control == 'stop':
            def stop():
                try: app.session_manager.stop()
                except Exception as exc: errors.append(exc)
            stop_thread=threading.Thread(target=stop)
            stop_thread.start()
            wait_until(lambda:recorder._stop.is_set())
        release.set()
        if stop_thread:
            stop_thread.join(5)
            assert not stop_thread.is_alive() and not errors
        else:
            wait_until(lambda:not recorder.draining)
            assert s.metrics.metrics.samples_saved == 1
            assert app.status_manager.snapshot().tool_state.value == ('PAUSED' if control == 'pause' else 'RUNNING')
            if control == 'pause': app.session_manager.resume()
            speed(s,EPOCH+2_000_000_000,0)
            poses(s,2_000_000_000)
            observations(s,EPOCH+2_100_000_000)
            wait_until(lambda:s.metrics.metrics.samples_saved == 2)
    finally:
        release.set()
        if stop_thread: stop_thread.join(5)
        app.session_manager.stop()
    assert len(groups(s)) == (1 if control == 'stop' else 2)
    assert export_dataset(s.session_root,config,tmp_path/'delivery')['saved'] == len(groups(s))


def test_reference_overflow_without_recording_recovers(tmp_path):
    app,_=make_app(tmp_path,min_speed=0,overflow_policy='pause_until_empty')
    app.app_config.runtime.main_frame_queue_size=1
    s=app.session_manager.start('custom_nuscenes_raw')
    recorder=s._raw_recorder
    try:
        with recorder.condition:
            observations(s,EPOCH+100_000_000)
            observations(s,EPOCH+200_000_000)
            assert recorder.draining
        wait_until(lambda:not recorder.draining)
        speed(s,EPOCH+1_000_000_000,0); poses(s,1_000_000_000)
        observations(s,EPOCH+1_100_000_000)
        wait_until(lambda:s.metrics.metrics.samples_saved == 1)
    finally:
        app.session_manager.stop()
    assert len(groups(s)) == 1


@pytest.mark.parametrize('policy',['stop','pause_until_empty'])
def test_failed_group_is_not_committed(tmp_path,monkeypatch,policy):
    app,_=make_app(tmp_path,min_speed=0,overflow_policy=policy)
    def fail(*args): raise OSError('disk write failed')
    monkeypatch.setattr('data_collect_dag.raw_writer.save_raw_cloud',fail)
    s=app.session_manager.start('custom_nuscenes_raw')
    speed(s,EPOCH,0); poses(s); observations(s,EPOCH+100_000_000)
    wait_until(lambda:s._completion_requested)
    with pytest.raises(RuntimeError,match='disk write failed'):
        app.session_manager.stop()
    assert not groups(s) and s.metrics.metrics.samples_saved == 0
    meta_path,=(s.session_root/'raw_recordings').glob('*/recording_meta.json')
    assert json.loads(meta_path.read_text())['closed'] is False
    assert not list((meta_path.parent/'.pending').iterdir())
    assert app.status_manager.snapshot().recent_session_status == RecentSessionStatus.FAILED


def test_pose_queue_pressure_drains_without_corrupting_groups(tmp_path,monkeypatch):
    app,_=make_app(tmp_path,min_speed=0,overflow_policy='pause_until_empty')
    app.app_config.cache_policies['localization'].max_frames=2
    entered,release=threading.Event(),threading.Event()
    original=RecordingFiles._write_pose
    def blocked(self,frame):
        entered.set()
        if not release.wait(4): raise RuntimeError('test pose release timed out')
        original(self,frame)
    monkeypatch.setattr(RecordingFiles,'_write_pose',blocked)
    s=app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(s,EPOCH,0); poses(s); observations(s,EPOCH+100_000_000)
        assert entered.wait(2)
        for step in range(1,5):
            stamp=EPOCH+500_000_000+step*5_000_000
            s.accept_frame('localization',LocalizationFrame(meta('localization','localization',stamp),
                np.zeros(3),np.array([0.,0.,0.,1.]),np.zeros(3),np.zeros(3)))
        assert s._raw_recorder.draining
        release.set()
        wait_until(lambda:not s._raw_recorder.draining)
    finally:
        release.set(); app.session_manager.stop()
    assert len(groups(s)) == 1
    meta_path,=(s.session_root/'raw_recordings').glob('*/recording_meta.json')
    assert json.loads(meta_path.read_text())['end_reason']=='pose_queue_full'


def test_missing_pose_is_deferred_to_export(tmp_path):
    app,config=make_app(tmp_path,min_speed=0)
    s=app.session_manager.start('custom_nuscenes_raw')
    speed(s,EPOCH,0); observations(s,EPOCH+100_000_000)
    app.session_manager.stop()
    assert len(groups(s))==1
    report=export_dataset(s.session_root,config,tmp_path/'delivery')
    assert report['saved']==0 and len(report['skipped'])==1
    assert 'poses' in report['skipped'][0]['reason']


def test_export_v2_uses_recorded_group_and_snapshot(tmp_path):
    app,config=make_app(tmp_path,min_speed=0)
    rule=app.app_config.pipelines['custom_nuscenes_raw'].raw_recording['sync']['rules']['front_camera']
    rule.update(min_offset_ms=20,max_offset_ms=40)
    s=app.session_manager.start('custom_nuscenes_raw')
    speed(s,EPOCH,0); poses(s); observations(s,EPOCH+100_000_000,offsets={'front_camera':30_000_000})
    app.session_manager.stop()
    path,=groups(s)
    document=json.loads(path.read_text())
    assert document['observations']['front_camera']['offset_ms']==30
    payload=yaml.safe_load(config.read_text())
    for key,topic in payload['ros']['topics'].items():
        topic.update(topic='/changed/'+key,sensor_name='CHANGED_'+key)
    for rule in payload['pipelines']['custom_nuscenes_raw']['raw_recording']['sync']['rules'].values():
        rule.update(min_offset_ms=0,max_offset_ms=0)
    config.write_text(yaml.safe_dump(payload))
    output=tmp_path/'delivery'
    assert export_dataset(s.session_root,config,output)['saved']==1
    channels={r['channel'] for r in json.loads((output/'sensor.json').read_text())}
    assert channels=={app.app_config.topics[k].sensor_name for k in s.pipeline.raw_recording['cameras']}|{'LIDAR'}


def test_export_cli_partial_renames_keep_tokens_and_geometry(named_recording,tmp_path):
    s,config=named_recording
    original,renamed=tmp_path/'original',tmp_path/'renamed'
    report=export_dataset(s.session_root,config,original)
    cameras=s.pipeline.raw_recording['cameras']
    names=[s.app_config.topics[key].sensor_name for key in cameras]
    mapping={names[0]:'FRONT',names[1]:'SIDE','LIDAR':'FUSED'}
    command=[sys.executable,'tools/nuscenes/export.py',str(s.session_root),'--config',str(config),
        '-o',str(renamed),'--camera-map',names[0]+'=FRONT','--camera-map',names[1]+'=SIDE','--lidar-name','FUSED']
    dry=subprocess.run(command+['--dry-run'],capture_output=True,text=True,timeout=20)
    assert dry.returncode==0,dry.stderr
    assert not list(tmp_path.glob('renamed*'))
    result=subprocess.run(command,capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stderr
    assert json.loads(renamed.with_name('renamed.report.json').read_text())==report
    for path in original.glob('*.json'):
        before=json.loads(path.read_text()); after=json.loads((renamed/path.name).read_text())
        if path.stem=='sensor':
            for row in before: row['channel']=mapping.get(row['channel'],row['channel'])
        elif path.stem=='sample_data':
            for row in before:
                source=original/row['filename']
                parts=Path(row['filename']).parts
                row['filename']=(Path(parts[0])/mapping.get(parts[1],parts[1])/parts[2]).as_posix()
                target=renamed/row['filename']
                assert source.read_bytes()==target.read_bytes()
                if source.suffix=='.jpg': assert os.path.samefile(source,target)
        assert before==after


def test_v1_archive_without_snapshot_still_exports(named_recording,tmp_path):
    s,config=named_recording
    source=s.session_root/'raw_recordings'
    legacy=tmp_path/'legacy'; legacy.mkdir()
    manifest=json.loads((source/'manifest.json').read_text())
    manifest.update(format_version=1); manifest.pop('sensors')
    (legacy/'manifest.json').write_text(json.dumps(manifest))
    shutil.copyfile(source/'calibration.json',legacy/'calibration.json')
    for meta_path in source.glob('*/recording_meta.json'):
        destination=legacy/meta_path.parent.name; destination.mkdir()
        shutil.copyfile(meta_path,destination/'recording_meta.json')
        shutil.copyfile(meta_path.parent/'odom.csv',destination/'odom.csv')
        rows=[]
        for frame_path in meta_path.parent.glob('frames/*/frame.json'):
            frame=json.loads(frame_path.read_text())
            for key,row in frame['observations'].items():
                group='images' if key in manifest['recording']['cameras'] else 'lidars'
                target=Path(group)/key/(row['token']+('.jpg' if group=='images' else '.npz'))
                (destination/target).parent.mkdir(parents=True,exist_ok=True)
                os.link(frame_path.parent/row['filename'],destination/target)
                row['filename']=target.as_posix()
                if key==manifest['main_source']: row['frame_index']=frame['frame_index']
                rows.append(row)
        (destination/'index.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in rows))
    output=tmp_path/'delivery'
    report=export_dataset(legacy,config,output,camera_map={'front_camera':'RENAMED'})
    assert report['saved']==1
    assert {p.name for p in (output/'samples').iterdir()}=={'front_ext_camera','RENAMED','rear_camera','left_camera','right_camera','LIDAR'}


@pytest.mark.parametrize('options,message',[
    ({'camera_map':{'MISSING':'CAMERA'}},'unknown captured camera'),
    ({'lidar_name':'../lidar'},'single directory'),
    ({'lidar_name':'CAM_FRONT_WIDE'},'must be unique'),
])
def test_export_name_preflight_is_nonmutating(named_recording,tmp_path,options,message):
    s,config=named_recording
    with pytest.raises(ValueError,match=message): export_dataset(s.session_root,config,tmp_path/'rejected',**options)
    assert not list(tmp_path.glob('rejected*'))


def test_pose_interpolation_does_not_cross_segment_boundary():
    trajectory=(np.array([100,200,300]),np.zeros((3,3)),np.tile([0.,0,0,1],(3,1)),np.array([0,1,1]))
    with pytest.raises(ValueError,match='segment boundary'): _pose_at(trajectory,[150])
    assert _pose_at(trajectory,[200])[2]==1


def test_delayed_reference_can_use_historical_speed_from_fresh_stream(tmp_path):
    app,_=make_app(tmp_path,min_speed=0)
    s=app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(s,EPOCH,0)
        recorder=s._raw_recorder
        with recorder.condition:
            old,arrival=recorder._speeds.pop()
            recorder._speeds.append((old,arrival-2))
        # Freshly arriving status is later in source time than this delayed camera.
        speed(s,EPOCH+300_000_000,0)
        poses(s); observations(s,EPOCH+100_000_000)
    finally:
        app.session_manager.stop()
    assert len(groups(s))==1


def test_stop_policy_reports_full_group_queue(tmp_path,monkeypatch):
    app,_=make_app(tmp_path,min_speed=0,queue_size=1,overflow_policy='stop')
    entered,release=threading.Event(),threading.Event()
    original=RecordingFiles.write_group
    def blocked(self,group):
        entered.set()
        if not release.wait(4): raise RuntimeError('test group release timed out')
        original(self,group)
    monkeypatch.setattr(RecordingFiles,'write_group',blocked)
    s=app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(s,EPOCH,0); poses(s); observations(s,EPOCH+100_000_000)
        assert entered.wait(2)
        observations(s,EPOCH+200_000_000)
        wait_until(lambda:s._completion_requested)
        assert 'group_queue_full' in s._last_error
    finally:
        release.set()
        with pytest.raises(RuntimeError,match='group_queue_full'): app.session_manager.stop()
    assert not groups(s)
    assert app.status_manager.snapshot().recent_session_status == RecentSessionStatus.FAILED


def test_stop_timeout_leaves_recording_unclosed(tmp_path,monkeypatch):
    app,_=make_app(tmp_path,min_speed=0)
    app.app_config.runtime.stop_timeout_sec=0.1
    entered,release=threading.Event(),threading.Event()
    original=RecordingFiles.write_group
    def blocked(self,group):
        entered.set()
        if not release.wait(4): raise RuntimeError('test group release timed out')
        original(self,group)
    monkeypatch.setattr(RecordingFiles,'write_group',blocked)
    s=app.session_manager.start('custom_nuscenes_raw')
    recorder=s._raw_recorder
    try:
        speed(s,EPOCH,0); poses(s); observations(s,EPOCH+100_000_000)
        assert entered.wait(2)
        with pytest.raises(RuntimeError,match='stop_timeout_sec'): app.session_manager.stop()
    finally:
        release.set()
        recorder._thread.join(3); recorder._writer.join(3)
    assert not recorder._thread.is_alive() and not recorder._writer.is_alive()
    meta_path,=(s.session_root/'raw_recordings').glob('*/recording_meta.json')
    assert json.loads(meta_path.read_text())['closed'] is False
    assert s.metrics.metrics.samples_saved==0


def test_shared_wait_budget_for_all_missing_sensors(tmp_path):
    import time
    app,_=make_app(tmp_path,min_speed=0)
    app.app_config.pipelines['custom_nuscenes_raw'].raw_recording['sync']['wait_timeout_ms']=80
    s=app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(s,EPOCH,0)
        key=s.pipeline.main_source
        started=time.monotonic()
        s.accept_frame(key,ImageFrame(meta(key,'image',EPOCH+100_000_000),np.zeros((2,4,3),dtype=np.uint8),'bgr8',4,2))
        wait_until(lambda:s.metrics.metrics.skip_reasons.get('raw_sync_timeout',0)==1)
        assert time.monotonic()-started<0.6
    finally:
        app.session_manager.stop()
    assert not groups(s)


def test_pose_write_error_is_a_session_failure(tmp_path,monkeypatch):
    app,_=make_app(tmp_path,min_speed=0)
    def fail(*args): raise OSError('pose CSV write failed')
    monkeypatch.setattr(RecordingFiles,'_write_pose',fail)
    s=app.session_manager.start('custom_nuscenes_raw')
    speed(s,EPOCH,0); poses(s); observations(s,EPOCH+100_000_000)
    wait_until(lambda:s._completion_requested)
    with pytest.raises(RuntimeError,match='pose CSV write failed'): app.session_manager.stop()
    meta_path,=(s.session_root/'raw_recordings').glob('*/recording_meta.json')
    assert json.loads(meta_path.read_text())['closed'] is False


def test_candidate_queue_delay_consumes_shared_sync_budget(tmp_path,monkeypatch):
    import time
    from data_collect_dag.raw_recording import RawRecorder
    app,_=make_app(tmp_path,min_speed=0)
    entered,release=threading.Event(),threading.Event()
    original=RawRecorder._assemble_one
    def blocked(self,reference,*args):
        if reference.meta.source_timestamp_ns==EPOCH+100_000_000:
            entered.set()
            if not release.wait(3): raise RuntimeError('test assembler release timed out')
        return original(self,reference,*args)
    monkeypatch.setattr(RawRecorder,'_assemble_one',blocked)
    s=app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(s,EPOCH,0); poses(s)
        observations(s,EPOCH+100_000_000,missing_camera=True)
        assert entered.wait(2)
        time.sleep(0.45)
        observations(s,EPOCH+200_000_000)
        started=time.monotonic()
        release.set()
        wait_until(lambda:s.metrics.metrics.samples_saved==1)
        assert time.monotonic()-started<0.3
        assert s.metrics.metrics.skip_reasons['raw_input_expired']==1
    finally:
        release.set(); app.session_manager.stop()
    assert len(groups(s))==1


@pytest.mark.parametrize('failed_thread', ['raw-assembler', 'raw-input-monitor'])
def test_thread_start_failure_releases_started_threads(tmp_path, monkeypatch, failed_thread):
    app,_=make_app(tmp_path,min_speed=0)
    original=threading.Thread.start
    started=[]
    def start(thread):
        if thread.name==failed_thread: raise RuntimeError('raw thread start failed')
        if thread.name in ('raw-writer', 'raw-assembler'): started.append(thread)
        return original(thread)
    monkeypatch.setattr(threading.Thread,'start',start)
    with pytest.raises(RuntimeError,match='raw thread start failed'):
        app.session_manager.start('custom_nuscenes_raw')
    assert started and all(not thread.is_alive() for thread in started)
    summary_path,=(tmp_path/'sessions').glob('*/session_summary.json')
    summary=json.loads(summary_path.read_text())
    assert summary['end_status']=='FAILED' and summary['end_reason']=='setup_failed'


RECOVERY = {"enabled": True, "confirm_ms": 20, "retry_interval_ms": 50}


def lagging_reference(session):
    speed(session, EPOCH+4_000_000_000, 0)
    poses(session, 4_000_000_000)
    keys = session.pipeline.raw_recording['cameras'] + session.pipeline.raw_recording['lidars']
    observations(session, EPOCH+100_000_000,
                 offsets={key: 4_000_000_000 for key in keys if key != session.pipeline.main_source})


def rebuild_inputs(session, request_id, keys):
    session._raw_recorder.inputs_reconnecting(request_id, keys)
    session._raw_recorder.inputs_recovered(request_id)
    return True


@pytest.mark.parametrize('unrelated_error', [False, True])
def test_confirmed_lag_recovers_complete_groups_and_clears_only_its_alarm(tmp_path, monkeypatch, unrelated_error):
    app, _ = make_app(tmp_path, min_speed=0, input_recovery=RECOVERY)
    monkeypatch.setattr(app.ros_adapter, 'request_input_recovery', rebuild_inputs)
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        lagging_reference(s)
        command = app.command_queue.get(timeout=2)
        assert command.kind == 'recover_inputs'
        assert command.params['topic_keys'] == ['front_ext_camera']
        assert app.status_manager.snapshot().last_error.startswith('input_recovery:')
        assert not groups(s) and s._raw_recorder._inflight == 0
        app._dispatch_command(command)
        if unrelated_error:
            app.status_manager.set_last_error('unrelated control error')
        speed(s, EPOCH+4_200_000_000, 0)
        observations(s, EPOCH+4_200_000_000)
        wait_until(lambda: s.metrics.metrics.samples_saved == 1)
        assert app.status_manager.snapshot().last_error == ('unrelated control error' if unrelated_error else None)
        assert not s._warnings and s._raw_recorder.error is None
    finally:
        app.session_manager.stop()
    assert len(groups(s)) == 1


def test_failed_recovery_retries_continuously_with_bounded_diagnostics(tmp_path, monkeypatch):
    app, _ = make_app(tmp_path, min_speed=0, input_recovery=RECOVERY)
    monkeypatch.setattr(app.ros_adapter, 'request_input_recovery', lambda *args: False)
    s = app.session_manager.start('custom_nuscenes_raw')
    attempts = []
    try:
        lagging_reference(s)
        for _ in range(3):
            command = app.command_queue.get(timeout=2)
            attempts.append(time.monotonic())
            assert command.kind == 'recover_inputs'
            app._dispatch_command(command)
        assert all(b-a >= .045 for a, b in zip(attempts, attempts[1:]))
        assert s.metrics.metrics.warnings == 3 and len(s._warnings) == 1
        assert app.status_manager.snapshot().warnings == 3
        assert 'attempt=3' in app.status_manager.snapshot().last_error
        assert app.status_manager.snapshot().tool_state.value == 'RUNNING'
        assert not s._completion_requested and s._raw_recorder.error is None
    finally:
        app.session_manager.stop()


@pytest.mark.parametrize('control', ['pause', 'replacement', 'shutdown'])
def test_queued_recovery_cannot_override_manual_control(tmp_path, monkeypatch, control):
    app, _ = make_app(tmp_path, min_speed=0, input_recovery=RECOVERY)
    calls = []
    monkeypatch.setattr(app.ros_adapter, 'request_input_recovery', lambda *args: calls.append(args))
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        lagging_reference(s)
        command = app.command_queue.get(timeout=2)
        if control == 'pause':
            app.session_manager.pause()
        elif control == 'replacement':
            app.session_manager.stop()
            app.session_manager.start('custom_nuscenes_raw')
        else:
            app._shutdown_requested = True
        app._dispatch_command(command)
        assert calls == []
        if control == 'pause':
            assert app.status_manager.snapshot().tool_state.value == 'PAUSED'
            assert s._raw_recorder._input_recovery is None
    finally:
        app._shutdown_requested = False
        app.session_manager.stop()


@pytest.mark.parametrize('enabled,minimum_speed', [(False, 0), (True, 1)])
def test_disabled_recovery_and_stationary_filter_do_not_reconnect(tmp_path, enabled, minimum_speed):
    app, _ = make_app(tmp_path, min_speed=minimum_speed, input_recovery=dict(RECOVERY, enabled=enabled))
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        lagging_reference(s)
        time.sleep(.15)
        assert app.command_queue.empty() and s.metrics.metrics.warnings == 0
    finally:
        app.session_manager.stop()


def test_recovery_waits_for_already_admitted_group_and_pose_writes(tmp_path, monkeypatch):
    app, _ = make_app(tmp_path, min_speed=0, input_recovery=RECOVERY)
    entered, release = threading.Event(), threading.Event()
    original = RecordingFiles.write_group

    def blocked(self, group):
        entered.set()
        if not release.wait(3):
            raise RuntimeError('test writer release timed out')
        original(self, group)

    monkeypatch.setattr(RecordingFiles, 'write_group', blocked)
    monkeypatch.setattr(app.ros_adapter, 'request_input_recovery', rebuild_inputs)
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(s, EPOCH, 0); poses(s); observations(s, EPOCH+100_000_000)
        assert entered.wait(1)
        # Only the reference remains behind as the other live inputs advance.
        speed(s, EPOCH+4_000_000_000, 0)
        poses(s, 4_000_000_000)
        keys = s.pipeline.raw_recording['cameras'] + s.pipeline.raw_recording['lidars']
        observations(s, EPOCH+200_000_000,
                     offsets={key: 4_000_000_000 for key in keys if key != s.pipeline.main_source})
        wait_until(lambda: s._raw_recorder._input_recovery is not None)
        assert app.command_queue.empty() and s._raw_recorder._inflight == 1
        release.set()
        command = app.command_queue.get(timeout=2)
        assert s.metrics.metrics.samples_saved == 1
        assert s._raw_recorder._records_pending == 0
        app._dispatch_command(command)
        speed(s, EPOCH+4_200_000_000, 0); observations(s, EPOCH+4_200_000_000)
        wait_until(lambda: s.metrics.metrics.samples_saved == 2)
    finally:
        release.set()
        app.session_manager.stop()
    assert len(groups(s)) == 2
    assert all(len(list(p.parent.glob('images/*.jpg'))) == 5 and
               len(list(p.parent.glob('lidars/*.npz'))) == 5 for p in groups(s))


def test_asynchronous_topic_rollbacks_preserve_new_epoch_speed_and_poses(tmp_path):
    app, _ = make_app(tmp_path, min_speed=0)
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        speed(s, EPOCH, 0); poses(s); observations(s, EPOCH+100_000_000)
        wait_until(lambda: s.metrics.metrics.samples_saved == 1)
        recorder = s._raw_recorder
        generation = recorder._generation
        speed(s, EPOCH-1_000_000_000, 0)
        assert recorder._generation == generation+1
        key = 'front_camera'
        s.accept_frame(key, ImageFrame(meta(key, 'image', EPOCH+200_000_000),
                                      np.zeros((2, 4, 3), dtype=np.uint8), 'rgb8', 4, 2))
        assert s.metrics.metrics.drop_reasons['raw_old_epoch'] == 1
        poses(s, -1_000_000_000)
        observations(s, EPOCH-900_000_000)
        wait_until(lambda: s.metrics.metrics.samples_saved == 2)
        assert recorder._generation == generation+1 and recorder._clocks.epoch == 1
        assert recorder._speeds[-1][0].meta.source_timestamp_ns == EPOCH-1_000_000_000
    finally:
        app.session_manager.stop()
    assert len(groups(s)) == 2


def test_no_speed_source_collects_complete_groups_across_replay_and_exports(tmp_path):
    app, config = make_app(tmp_path, min_speed=0, speed_enabled=False)
    s = app.session_manager.start('custom_nuscenes_raw')
    try:
        assert 'iccp_status' not in app.app_config.topics
        poses(s)
        observations(s, EPOCH+100_000_000)
        wait_until(lambda: s.metrics.metrics.samples_saved == 1)
        observations(s, EPOCH+200_000_000, missing_camera=True)
        wait_until(lambda: s.metrics.metrics.skip_reasons.get('raw_sync_timeout', 0) == 1)
        observations(s, EPOCH+300_000_000)
        wait_until(lambda: s.metrics.metrics.samples_saved == 2)
        # Simulate the next loop without publishing any vehicle status.
        poses(s)
        observations(s, EPOCH+100_000_000)
        wait_until(lambda: s.metrics.metrics.samples_saved == 3)
    finally:
        app.session_manager.stop()
    assert len(groups(s)) == 3
    assert not any('speed' in key for key in s.metrics.metrics.skip_reasons)
    assert s.metrics.metrics.samples_failed == 0
    result = export_dataset(s.session_root, config, tmp_path/'delivery')
    assert result['saved'] == 3
