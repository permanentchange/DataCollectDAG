from contextlib import contextmanager
import csv
import json
import logging
import multiprocessing
import os
from pathlib import Path
from queue import Queue
import signal
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from data_collect_dag.metrics import MetricsRecorder
from data_collect_dag.models import TopicConfig
from data_collect_dag.pose_process import PoseProcessWriter
from data_collect_dag.recording import RecordingRuntime
from data_collect_dag.recording_files import LocalizationWriter
from data_collect_dag.status import StatusManager
from tests.helpers import wait_until


def _session():
    return SimpleNamespace(metrics=MetricsRecorder(), storage_tracker=None, status_manager=StatusManager(),
                           logger=logging.getLogger(__name__), _state_condition=threading.Condition())


def _spec():
    return TopicConfig("pose", "/pose", "nav_msgs/msg/Odometry", "odometry", "pose")


@contextmanager
def _transport(spec, receive, name, domain):
    class Executor:
        stamp = 1_000_000_000

        def spin_once(self, timeout_sec):
            time.sleep(0.005)
            self.stamp += 5_000_000
            vector = SimpleNamespace(x=0.0, y=0.0, z=0.0)
            pose = SimpleNamespace(position=vector, orientation=SimpleNamespace(x=0., y=0., z=0., w=1.))
            receive(SimpleNamespace(
                header=SimpleNamespace(stamp=SimpleNamespace(sec=self.stamp // 10**9,
                                                            nanosec=self.stamp % 10**9), frame_id="map"),
                pose=SimpleNamespace(pose=pose), twist=SimpleNamespace(twist=SimpleNamespace(linear=vector, angular=vector)),
            ))
    yield Executor()


@contextmanager
def _failed_transport(*args):
    raise RuntimeError("cannot create subscription")
    yield


@contextmanager
def _blocked_transport(*args):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    yield SimpleNamespace(spin_once=lambda **kwargs: time.sleep(30))


@contextmanager
def _empty_transport(*args):
    yield SimpleNamespace(spin_once=lambda **kwargs: time.sleep(.01))


@contextmanager
def _crashed_transport(*args):
    yield SimpleNamespace(spin_once=lambda **kwargs: os._exit(17))


def _new_writer(root, transport=_transport, session=None):
    return PoseProcessWriter(session or _session(), root, 32, _spec(), "/car/collector_pose_recording", 18,
                             transport_factory=transport)


def _rows(root):
    with (root / "odom.csv").open() as handle:
        return list(csv.DictReader(handle))


def test_spawned_pose_writer_runs_independently_and_merges_final_statistics(tmp_path):
    session = _session()
    writer = _new_writer(tmp_path, session=session)
    try:
        assert writer.process.pid != os.getpid()
        # Neither media dispatch nor Session state locks participate in child reception.
        with session._state_condition, session.metrics._lock:
            wait_until(lambda: len(_rows(tmp_path)) >= 5, timeout=3)
            before = len(_rows(tmp_path))
            os.kill(writer.process.pid, signal.SIGINT)
            wait_until(lambda: len(_rows(tmp_path)) >= before + 5, timeout=3)
    finally:
        writer.close(time.monotonic() + 3)
    writer.close(time.monotonic())  # Idempotent, without double-counting the final report.
    rows = _rows(tmp_path)
    meta = json.loads((tmp_path / "pose_meta.json").read_text())
    metrics = session.metrics.report()
    assert not writer.process.is_alive()
    assert writer._monitor is not None and not writer._monitor.is_alive()
    assert len(rows) == meta["poses"] == metrics["received_messages"]["pose"]
    assert metrics["performance"]["counts"]["poses_written"] == len(rows)
    assert meta["error"] is None and meta["map_from_odom"] is not None
    assert writer.map_from_odom == meta["map_from_odom"]
    assert set(row["pose_segment"] for row in rows) == {"0"}


def test_pose_worker_ready_does_not_require_input(tmp_path):
    writer = _new_writer(tmp_path, _empty_transport)
    assert writer.map_from_odom is None
    writer.close(time.monotonic() + 2)
    assert writer.map_from_odom is None
    assert _rows(tmp_path) == []
    assert json.loads((tmp_path / "pose_meta.json").read_text())["poses"] == 0


def test_thread_pose_writer_exposes_known_and_unknown_origin(tmp_path):
    session = _session()
    writer = LocalizationWriter(tmp_path, 32, None, session.metrics, session.logger)
    try:
        assert writer.map_from_odom is None
        writer.append(SimpleNamespace(position_xyz=[1., 2., 3.], quaternion_xyzw=[0., 0., 0., 1.],
                                      meta=SimpleNamespace(source_timestamp_ns=10**9, receive_timestamp_ns=10**9)))
        wait_until(lambda: writer.rows == 1)
        assert writer.map_from_odom == [[1., 0., 0., 1.], [0., 1., 0., 2.],
                                        [0., 0., 1., 3.], [0., 0., 0., 1.]]
    finally:
        writer.close(time.monotonic() + 2)
    assert writer.map_from_odom == json.loads((tmp_path / "pose_meta.json").read_text())["map_from_odom"]


def test_recording_drains_media_before_stopping_pose_process(tmp_path):
    session = _session()
    pose = _new_writer(tmp_path, session=session)
    media_done, closed = threading.Event(), threading.Event()
    record = RecordingRuntime.__new__(RecordingRuntime)
    record.session, record.condition = session, session._state_condition
    record.localization, record.error = pose, None
    record.boundary, record._media_pool = Mock(), Mock()
    record._jobs = Queue()
    record._writer = threading.Thread(target=lambda: media_done.wait(3))
    record._writer.start()
    failures = []

    def close():
        try:
            record.close("test", time.monotonic() + 3)
        except Exception as exc:
            failures.append(exc)
        finally:
            closed.set()

    closer = threading.Thread(target=close)
    closer.start()
    try:
        wait_until(lambda: len(_rows(tmp_path)) >= 5)
        assert pose.process.is_alive() and not closed.is_set()
    finally:
        media_done.set()
        closer.join(4)
        record._writer.join(1)
        if pose.process.is_alive():
            pose.close(time.monotonic() + 1)
    assert not closer.is_alive() and not failures
    assert not pose.process.is_alive()


def test_pose_startup_failure_reaps_child(tmp_path):
    before = {p.pid for p in multiprocessing.active_children()}
    with pytest.raises(RuntimeError, match="cannot create subscription"):
        _new_writer(tmp_path, _failed_transport)
    assert {p.pid for p in multiprocessing.active_children()} == before
    assert json.loads((tmp_path / "pose_meta.json").read_text())["poses"] == 0


def test_pose_crash_reports_error_without_stopping_media(tmp_path):
    session = _session()
    writer = _new_writer(tmp_path, _crashed_transport, session)
    try:
        wait_until(lambda: bool(session.status_manager.snapshot().last_error), timeout=3)
        assert writer.error is not None
    finally:
        with pytest.raises(RuntimeError):
            writer.close(time.monotonic() + 2)
    assert not writer.process.is_alive()
    assert session.metrics.report()["performance"]["counts"]["pose_process_errors"] == 1
    assert json.loads((tmp_path / "pose_meta.json").read_text())["error"]


def test_pose_stop_timeout_kills_and_reaps_unresponsive_child(tmp_path):
    writer = _new_writer(tmp_path, _blocked_transport)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="did not drain"):
        writer.close(started + .05)
    assert time.monotonic() - started < 2
    assert not writer.process.is_alive()


def _abrupt_parent(root, connection):
    writer = _new_writer(root)
    connection.send(writer.process.pid)
    connection.recv()
    os._exit(0)


def test_pose_worker_finishes_when_parent_control_channel_closes(tmp_path):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_abrupt_parent, args=(tmp_path, child))
    process.start()
    child.close()
    worker_pid = None
    try:
        assert parent.poll(5)
        worker_pid = parent.recv()
        wait_until(lambda: len(_rows(tmp_path)) >= 2, timeout=3)
        parent.send("exit")
        process.join(3)
        assert not process.is_alive()
        wait_until(lambda: (tmp_path / "pose_meta.json").exists(), timeout=3)
        def exited():
            status = Path(f"/proc/{worker_pid}/stat")
            return not status.exists() or status.read_text().split()[2] == "Z"
        wait_until(exited, timeout=3)
    finally:
        parent.close()
        if process.is_alive():
            process.kill()
            process.join(1)
        if worker_pid is not None:
            try:
                os.kill(worker_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_cumulative_worker_metrics_are_merged_as_deltas():
    parent, worker = MetricsRecorder(), MetricsRecorder()
    worker.received_message("pose", 1.)
    worker.count("poses_written")
    worker.duration("ros_callback/pose", .02)
    first = worker.report()
    parent.merge_external_report(first, {})
    worker.received_message("pose", 2.)
    worker.count("poses_written")
    worker.duration("ros_callback/pose", .01)
    final = worker.report()
    parent.merge_external_report(final, first)
    report = parent.report()
    assert report["received_messages"]["pose"] == 2
    assert report["performance"]["counts"]["poses_written"] == 2
    assert report["performance"]["rates_hz"]["pose"] == 1.
    assert report["performance"]["timings"]["ros_callback/pose"] == {
        "count": 2, "total_sec": .03, "max_sec": .02,
    }
