from datetime import date
from pathlib import Path
from types import SimpleNamespace
import threading
import time

import pytest

from data_collect_dag.app import build_parser
from data_collect_dag.config import ConfigError, load_app_config, load_output_config, parse_output_config
from data_collect_dag.io_utils import write_json
from data_collect_dag.storage import StorageError, StorageTracker, check_disk_free, clean_sessions, scan_files


@pytest.mark.parametrize("key", ["disk_storage_limit_GB", "disk_storage_need_GB"])
@pytest.mark.parametrize("value", [True, False, "100", -1, float("inf"), float("nan"), 10 ** 1000])
def test_invalid_storage_config(key, value):
    with pytest.raises(ConfigError, match=key):
        parse_output_config({key: value})


@pytest.mark.parametrize("value", [None, 0, 0.0])
def test_disabled_storage_config(value):
    _, limit, need = parse_output_config({"disk_storage_limit_GB": value, "disk_storage_need_GB": value})
    assert limit is None and need is None


def test_demo_storage_config():
    config = load_app_config(Path("demo/cfg.yaml"))
    assert config.disk_storage_limit_gb == 100
    assert config.disk_storage_need_gb == 100


def test_output_only_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(f"output:\n  root_dir: {tmp_path}\n  disk_storage_limit_GB: 1.5\n")
    assert load_output_config(path) == (tmp_path, 1.5, None)


@pytest.mark.parametrize("days,remaining", [(0, set()), (1, {"20260101", "20260102"}), (2, {"20251231", "20260101", "20260102"})])
def test_clean_calendar_dates(tmp_path, days, remaining):
    dates = {"20251230", "20251231", "20260101", "20260102"}
    for value in dates:
        (tmp_path / f"{value}_120000_abcdef12").mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (other / "preserved").write_text("keep")
    invalid = tmp_path / "20250230_120000_abcdef12"
    invalid.mkdir()
    invalid_time = tmp_path / "20250101_250000_abcdef12"
    invalid_time.mkdir()
    (tmp_path / "20250101_120000_12345678").symlink_to(other, target_is_directory=True)
    (tmp_path / "20250101_120000_abcdef12").write_text("ordinary file")
    assert clean_sessions(tmp_path, days, today=date(2026, 1, 1)) == len(dates - remaining)
    for value in dates:
        assert (tmp_path / f"{value}_120000_abcdef12").exists() == (value in remaining)
    assert (other / "preserved").read_text() == "keep"
    assert invalid.is_dir() and invalid_time.is_dir()
    assert (tmp_path / "20250101_120000_12345678").is_symlink()
    assert (tmp_path / "20250101_120000_abcdef12").is_file()


def test_clean_missing_root_and_huge_retention(tmp_path):
    assert clean_sessions(tmp_path / "missing", 0) == 0
    folder = tmp_path / "20250101_120000_abcdef12"
    folder.mkdir()
    assert clean_sessions(tmp_path, 10 ** 10) == 0


def test_clean_reports_deletion_failure(tmp_path, monkeypatch):
    folder = tmp_path / "20250101_120000_abcdef12"
    folder.mkdir()
    def fail(path):
        raise PermissionError("denied")
    monkeypatch.setattr("data_collect_dag.storage.shutil.rmtree", fail)
    with pytest.raises(OSError, match=str(folder)):
        clean_sessions(tmp_path, 0)


@pytest.mark.parametrize("value", ["-1", "1.5", "invalid"])
def test_clean_rejects_invalid_argument(value):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["clean", "--config", "unused.yaml", "--keep-days", value])
    assert exc.value.code == 2


def test_scan_ignores_symlinks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    file = root / "file"
    file.write_bytes(b"abc")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data").write_bytes(b"outside")
    (root / "linked_dir").symlink_to(outside, target_is_directory=True)
    (root / "linked_file").symlink_to(outside / "data")
    assert scan_files(root) == {file: 3}


def test_tracker_incremental_overwrites_and_failed_writes(tmp_path, monkeypatch):
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    tracker.reconcile()
    path = tmp_path / "file"
    with tracker.writing(path):
        path.write_bytes(b"123456")
    assert tracker.size_bytes == 6
    with tracker.writing(path):
        path.write_bytes(b"12")
    assert tracker.size_bytes == 2
    with pytest.raises(OSError):
        with tracker.writing(path):
            path.write_bytes(b"partial")
            raise OSError("write failed")
    assert tracker.size_bytes == 7
    def no_scan(_root):
        raise AssertionError("per-frame operations must not scan")
    monkeypatch.setattr("data_collect_dag.storage.scan_files", no_scan)
    write_json(tmp_path / "metadata.json", {"value": 1}, storage_tracker=tracker)
    tracker.check()
    assert tracker.size_bytes == 7 + (tmp_path / "metadata.json").stat().st_size


def test_refresh_does_not_hold_tracker_lock_during_lstat(tmp_path, monkeypatch):
    path = tmp_path / "file"
    path.write_bytes(b"old")
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    tracker.reconcile()
    entered = threading.Event()
    release = threading.Event()
    original = Path.lstat

    def slow_lstat(candidate):
        if candidate == path:
            entered.set()
            assert release.wait(2)
        return original(candidate)

    monkeypatch.setattr(Path, "lstat", slow_lstat)
    worker = threading.Thread(target=tracker.refresh, args=(path,))
    worker.start()
    try:
        assert entered.wait(2)
        started = time.monotonic()
        assert tracker.size_bytes == 3
        assert time.monotonic() - started < 0.1
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()


def test_newer_refresh_wins_when_lstat_completes_out_of_order(tmp_path, monkeypatch):
    path = tmp_path / "file"
    path.write_bytes(b"old")
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    tracker.reconcile()
    first_entered = threading.Event()
    release_first = threading.Event()
    original = Path.lstat
    calls = 0
    calls_lock = threading.Lock()

    def delayed_lstat(candidate):
        nonlocal calls
        if candidate == path:
            with calls_lock:
                calls += 1
                call = calls
            if call == 1:
                old_stat = original(candidate)
                first_entered.set()
                assert release_first.wait(2)
                return old_stat
        return original(candidate)

    monkeypatch.setattr(Path, "lstat", delayed_lstat)
    first = threading.Thread(target=tracker.refresh, args=(path,))
    first.start()
    try:
        assert first_entered.wait(2)
        path.write_bytes(b"new-value")
        tracker.refresh(path)
    finally:
        release_first.set()
        first.join(2)
    assert not first.is_alive()
    assert tracker.size_bytes == len(b"new-value")


def test_rename_tree_does_not_hold_tracker_lock_during_rename(tmp_path, monkeypatch):
    source = tmp_path / "pending"
    target = tmp_path / "frames"
    source.mkdir()
    file = source / "cloud.npz"
    file.write_bytes(b"cloud")
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    tracker.refresh(file)
    entered = threading.Event()
    release = threading.Event()
    original = Path.rename

    def slow_rename(candidate, destination):
        if candidate == source:
            entered.set()
            assert release.wait(2)
        return original(candidate, destination)

    monkeypatch.setattr(Path, "rename", slow_rename)
    worker = threading.Thread(target=tracker.rename_tree, args=(source, target))
    worker.start()
    try:
        assert entered.wait(2)
        started = time.monotonic()
        assert tracker.size_bytes == 5
        assert time.monotonic() - started < 0.1
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert tracker.size_bytes == 5
    assert (target / "cloud.npz").read_bytes() == b"cloud"


def test_reconcile_during_directory_rename_keeps_size_and_new_path(tmp_path, monkeypatch):
    source = tmp_path / "pending"
    target = tmp_path / "frames"
    source.mkdir()
    file = source / "cloud.npz"
    file.write_bytes(b"cloud")
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    tracker.refresh(file)
    renamed = threading.Event()
    release = threading.Event()
    original = Path.rename

    def rename_then_wait(candidate, destination):
        result = original(candidate, destination)
        if candidate == source:
            renamed.set()
            assert release.wait(2)
        return result

    monkeypatch.setattr(Path, "rename", rename_then_wait)
    worker = threading.Thread(target=tracker.rename_tree, args=(source, target))
    worker.start()
    try:
        assert renamed.wait(2)
        # The filesystem rename has happened, but tracker path bookkeeping is
        # deliberately paused. Reconciliation must preserve the in-flight move.
        assert tracker.reconcile()
        assert tracker.size_bytes == 5
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert tracker.size_bytes == 5
    assert target / "cloud.npz" in tracker._sizes
    assert source / "cloud.npz" not in tracker._sizes


def test_reconcile_cancellation_is_not_a_storage_error(tmp_path):
    path = tmp_path / "file"
    path.write_bytes(b"data")
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    tracker.reconcile()
    before = tracker.size_bytes
    cancelled = threading.Event()
    cancelled.set()

    assert tracker.reconcile(cancel_event=cancelled) is False
    assert tracker.size_bytes == before
    tracker.check()


def test_tracker_external_changes_and_deletions(tmp_path):
    path = tmp_path / "file"
    path.write_bytes(b"a")
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    tracker.reconcile()
    path.write_bytes(b"abc")
    new = tmp_path / "new"
    new.write_bytes(b"de")
    tracker.reconcile()
    assert tracker.size_bytes == 5
    path.unlink()
    tracker.reconcile()
    assert tracker.size_bytes == 2


def test_reconcile_preserves_concurrent_write(tmp_path, monkeypatch):
    path = tmp_path / "file"
    path.write_bytes(b"old")
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    tracker.reconcile()
    entered = threading.Event()
    release = threading.Event()
    def stale_scan(root):
        entered.set()
        assert release.wait(2)
        return {path: 3}
    monkeypatch.setattr("data_collect_dag.storage.scan_files", stale_scan)
    scanner = threading.Thread(target=tracker.reconcile)
    scanner.start()
    try:
        assert entered.wait(2)
        with tracker.writing(path):
            path.write_bytes(b"new data")
        release.set()
        scanner.join(2)
        assert not scanner.is_alive()
        assert tracker.size_bytes == 8
    finally:
        release.set()
        scanner.join(2)


def test_reconcile_ignores_incomplete_write(tmp_path):
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    tracker.reconcile()
    path = tmp_path / "file"
    with tracker.writing(path):
        path.write_bytes(b"partial")
        tracker.reconcile()
        assert tracker.size_bytes == 0
        path.write_bytes(b"completed")
    assert tracker.size_bytes == 9


def test_tracker_reports_lock_and_filesystem_phase_timings(tmp_path):
    timings = {}
    tracker = StorageTracker(
        tmp_path, 1, lambda: None,
        on_timing=lambda name, elapsed: timings.setdefault(name, []).append(elapsed),
    )
    tracker.reconcile()
    source = tmp_path / "pending"
    source.mkdir()
    path = source / "frame.bin"
    with tracker.writing(path):
        path.write_bytes(b"frame")
    tracker.rename_tree(source, tmp_path / "frames")
    tracker.reconcile()

    assert {
        "storage_lock_wait", "storage_lock_hold", "storage_stat",
        "storage_rename", "storage_scan", "storage_reconcile_apply",
    } <= set(timings)
    assert all(value >= 0 for values in timings.values() for value in values)


def test_storage_limit_exact_boundary_and_scan_failure(tmp_path, monkeypatch):
    path = tmp_path / "data"
    path.write_bytes(b"123")
    tracker = StorageTracker(tmp_path, 3 / 1_000_000_000, lambda: None)
    tracker.reconcile()
    with pytest.raises(StorageError, match="storage_limit_reached"):
        tracker.check()
    def fail(root):
        raise PermissionError("denied")
    monkeypatch.setattr("data_collect_dag.storage.scan_files", fail)
    tracker.reconcile()
    assert tracker.size_bytes is None
    with pytest.raises(StorageError, match="storage_check_failed"):
        tracker.check()


def test_disk_free_boundary_and_nearest_existing_parent(tmp_path, monkeypatch):
    paths = []
    def usage(path):
        paths.append(path)
        return SimpleNamespace(free=1_000_000_000)
    monkeypatch.setattr("data_collect_dag.storage.shutil.disk_usage", usage)
    root = tmp_path / "missing" / "output"
    check_disk_free(root, 1)
    with pytest.raises(StorageError, match="insufficient_disk_space"):
        check_disk_free(root, 1.000000001)
    check_disk_free(root, None)
    assert paths == [tmp_path, tmp_path]


def test_tracker_preserves_sizes_when_publishing_staged_directory(tmp_path):
    tracker = StorageTracker(tmp_path, 1, lambda: None)
    source, target = tmp_path / "pending", tmp_path / "frames"
    source.mkdir()
    (source / "cloud.npz").write_bytes(b"cloud")
    tracker.refresh(source / "cloud.npz")
    tracker.rename_tree(source, target)
    assert tracker.size_bytes == 5
    tracker.reconcile()
    assert tracker.size_bytes == 5
    (target / "cloud.npz").write_bytes(b"updated")
    tracker.refresh(target / "cloud.npz")
    assert tracker.size_bytes == 7


def test_disk_free_query_failure(tmp_path, monkeypatch):
    def fail(path):
        raise OSError("unavailable")
    monkeypatch.setattr("data_collect_dag.storage.shutil.disk_usage", fail)
    with pytest.raises(StorageError, match="storage_check_failed"):
        check_disk_free(tmp_path, 1)
