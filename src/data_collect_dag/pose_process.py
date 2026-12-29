"""Session-owned ROS2 pose reception and storage in a spawned interpreter."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import multiprocessing
from pathlib import Path
from queue import Empty, Full
import signal
import threading
import time
from typing import Any, Iterator, List, Optional

from data_collect_dag.io_utils import write_json
from data_collect_dag.metrics import MetricsRecorder
from data_collect_dag.recording_files import LocalizationWriter


@contextmanager
def _ros_transport(spec: Any, receive: Any, name: str, domain: int) -> Iterator[Any]:
    from data_collect_dag.ros_env import create_context, import_ros_module, qos_profile
    from data_collect_dag.ros_messages import resolve_message_class
    from rclpy.executors import SingleThreadedExecutor

    context = create_context(domain)
    node = executor = None
    try:
        namespace, base = name.rsplit("/", 1)
        node = import_ros_module("rclpy").create_node(
            base, namespace=namespace or "/", context=context, use_global_arguments=False,
        )
        qos = spec.qos
        node.create_subscription(resolve_message_class(spec.msg_type), spec.topic, receive,
                                 qos_profile(qos.depth, qos.reliability, qos.durability))
        executor = SingleThreadedExecutor(context=context)
        executor.add_node(node)
        yield executor
    finally:
        try:
            if executor is not None:
                executor.shutdown(timeout_sec=1.0)
        finally:
            try:
                if node is not None:
                    node.destroy_node()
            finally:
                context.try_shutdown()


def _pose_worker(control: Any, reports: Any, spec: Any, root: Path, capacity: int,
                 name: str, domain: int, transport_factory: Any = None) -> None:
    # The foreground process coordinates SIGINT after media has drained.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    from data_collect_dag.ros_messages import frame_from_ros_message

    logger = logging.getLogger("data_collect_dag.pose_process")
    metrics = MetricsRecorder()
    writer = None
    error = None
    sequence = 0
    deadline = None
    last_stamp = None

    def snapshot() -> dict:
        nonlocal sequence
        sequence += 1
        return {"sequence": sequence, "metrics": metrics.report(),
                "error": error or (writer.error if writer is not None else None),
                "poses": writer.rows if writer is not None else 0,
                "map_from_odom": writer.map_from_odom if writer is not None else None}

    def receive(message: Any) -> None:
        nonlocal last_stamp
        started = time.monotonic()
        metrics.count(f"pose_messages_received/{spec.topic_key}")
        try:
            frame = frame_from_ros_message(spec.topic_key, spec.topic, spec.role, spec.sensor_name, message)
            metrics.received_message(spec.topic_key, started)
            stamp = frame.meta.source_timestamp_ns
            if last_stamp is not None:
                delta = stamp - last_stamp
                if delta > 0:
                    metrics.duration(f"pose_source_interval/{spec.topic_key}", delta / 1e9)
                if delta > 150_000_000:
                    metrics.count(f"pose_source_gap_gt_150ms/{spec.topic_key}")
            last_stamp = stamp
            writer.append(frame)
        except Exception:
            metrics.error()
            metrics.count(f"invalid_input/{spec.topic_key}")
        finally:
            metrics.duration(f"ros_callback/{spec.topic_key}", time.monotonic() - started)

    try:
        writer = LocalizationWriter(root, capacity, None, metrics, logger)
        with (transport_factory or _ros_transport)(spec, receive, name, domain) as executor:
            control.send(("ready", None))
            next_report = time.monotonic() + 1.0
            while True:
                if control.poll():
                    command, timeout = control.recv()
                    if command != "stop":
                        raise ValueError(f"unknown pose worker command: {command}")
                    deadline = time.monotonic() + max(0.0, timeout)
                    break
                executor.spin_once(timeout_sec=0.1)
                if time.monotonic() >= next_report:
                    report = snapshot()
                    try:
                        reports.put_nowait(report)
                    except Full:
                        # A slow parent must never stall pose reception.
                        try:
                            reports.get_nowait()
                        except Empty:
                            pass
                        try:
                            reports.put_nowait(report)
                        except Full:
                            pass
                    next_report = time.monotonic() + 1.0
    except (EOFError, BrokenPipeError):
        pass
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if writer is not None:
            try:
                writer.close(deadline if deadline is not None else time.monotonic() + 2.0)
            except Exception as exc:
                error = error or str(exc)
        final = snapshot()
        if error and writer is not None and not writer.thread.is_alive():
            try:
                write_json(root / "pose_meta.json", {key: final[key] for key in ("poses", "error", "map_from_odom")})
            except Exception as exc:
                final["error"] = f"{error}; metadata: {exc}"
        try:
            control.send(("final", final))
        except (BrokenPipeError, EOFError, OSError):
            pass
        control.close()
        # Statistics are disposable; never wait for an absent parent to consume them.
        reports.cancel_join_thread()
        reports.close()


class PoseProcessWriter:
    external = True

    def __init__(self, session: Any, root: Path, capacity: int, spec: Any, name: str, domain: int,
                 *, transport_factory: Any = None, startup_timeout: float = 5.0) -> None:
        self.session, self.root = session, root
        self.error = None
        self._previous = {}
        self._sequence = 0
        self._last_snapshot = {}
        self._failure_lock = threading.Lock()
        self._final = threading.Event()
        self._got_final = False
        self._monitor_stop = threading.Event()
        self._closed = False
        self._monitor = None
        context = multiprocessing.get_context("spawn")
        self._control, child = context.Pipe()
        self._reports = context.Queue(maxsize=1)
        self.process = context.Process(
            target=_pose_worker, args=(child, self._reports, spec, root, capacity, name, domain, transport_factory),
            name="dcd-pose-recorder", daemon=True,
        )
        try:
            self.process.start()
            child.close()
            if not self._control.poll(startup_timeout):
                raise TimeoutError("pose process startup timed out")
            kind, payload = self._control.recv()
            if kind != "ready":
                if kind == "final":
                    self._merge(payload)
                raise RuntimeError(self.error or "pose process exited before ready")
            self._monitor = threading.Thread(target=self._watch, name="pose-process-monitor", daemon=True)
            self._monitor.start()
            session.logger.info("localization process ready pid=%s topic_key=%s ros_topic=%s",
                                self.process.pid, spec.topic_key, spec.topic)
        except BaseException:
            child.close()
            if self.process.pid is not None and self.process.is_alive():
                try:
                    self._control.send(("stop", 1.0))
                except (BrokenPipeError, EOFError, OSError):
                    pass
            self._dispose(time.monotonic() + 1.0)
            raise

    def append(self, frame: Any) -> None:
        # Live ROS poses are written by the child. Extra DAG consumers can still
        # receive their own copy in the parent without duplicating this file.
        return

    @property
    def map_from_odom(self) -> Optional[List[List[float]]]:
        return self._last_snapshot.get("map_from_odom")

    def _failure(self, message: str) -> None:
        message = message or "pose process control channel closed without a final report"
        with self._failure_lock:
            if self.error is not None:
                return
            self.error = message
        self.session.metrics.error()
        self.session.metrics.count("pose_process_errors")
        self.session.logger.error("localization process failed: %s", message)
        self.session.status_manager.set_last_error(message)

    def _merge(self, snapshot: dict) -> None:
        if snapshot["sequence"] <= self._sequence:
            return
        report = snapshot["metrics"]
        self.session.metrics.merge_external_report(report, self._previous)
        self._previous, self._sequence = report, snapshot["sequence"]
        self._last_snapshot = snapshot
        if snapshot.get("error"):
            self._failure(snapshot["error"])
        self.session.status_manager.update_metrics(self.session.metrics.metrics)

    def _watch(self) -> None:
        try:
            while not self._monitor_stop.is_set():
                if self._control.poll(0.1):
                    kind, payload = self._control.recv()
                    if kind != "final":
                        raise RuntimeError(f"unexpected pose process reply: {kind}")
                    self._got_final = True
                    self._merge(payload)
                    self._final.set()
                    return
                try:
                    self._merge(self._reports.get_nowait())
                except Empty:
                    pass
                if not self.process.is_alive() and not self._control.poll():
                    raise RuntimeError(f"pose process exited without final report (code={self.process.exitcode})")
        except Exception as exc:
            self._failure(f"{type(exc).__name__}: {exc}")
            self._final.set()

    def _dispose(self, deadline: float) -> None:
        if self.process.pid is not None:
            self.process.join(max(0.0, deadline - time.monotonic()))
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(0.5)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(0.5)
            if self.process.is_alive():
                self._failure("pose process could not be reaped")
        self._monitor_stop.set()
        if self._monitor is not None and self._monitor.ident is not None:
            self._monitor.join(0.5)
        self._control.close()
        self._reports.cancel_join_thread()
        self._reports.close()

    def close(self, deadline: float) -> None:
        if not self._closed:
            self._closed = True
            if self.process.is_alive() and not self._got_final:
                try:
                    self._control.send(("stop", max(0.0, deadline - time.monotonic())))
                except (BrokenPipeError, EOFError, OSError) as exc:
                    self._failure(str(exc))
            if not self._final.wait(max(0.0, deadline - time.monotonic())):
                self._failure("pose process did not drain within stop_timeout_sec")
            self._dispose(deadline)
            if self.error:
                # An abruptly terminated child may not have written metadata.
                write_json(self.root / "pose_meta.json", {
                    "poses": self._last_snapshot.get("poses", 0), "error": self.error,
                    "map_from_odom": self._last_snapshot.get("map_from_odom"),
                }, self.session.storage_tracker)
            if self.session.storage_tracker is not None:
                for name in ("odom.csv", "pose_meta.json"):
                    self.session.storage_tracker.refresh(self.root / name)
            if self.error is None:
                self.session.logger.info("localization process stopped pid=%s poses_written=%s",
                                         self.process.pid, self._last_snapshot.get("poses", 0))
        if self.error:
            raise RuntimeError(self.error)
