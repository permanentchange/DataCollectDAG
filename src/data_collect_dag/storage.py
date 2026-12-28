from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time
from typing import Callable, Dict, Iterable, Iterator, Optional


GB = 1_000_000_000
SESSION_NAME = re.compile(r"\\d{8}_\\d{6}_[0-9a-f]{8}\\Z")


class StorageError(RuntimeError):
    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(f"{reason}: {message}")


class StorageScanCancelled(Exception):
    """Raised when a cooperative storage reconciliation scan is cancelled."""


def clean_sessions(root: Path, days: int, today: Optional[date] = None) -> int:
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ValueError("--keep-days must be a non-negative integer")
    if not root.exists():
        return 0
    current_date = today or date.today()
    deleted = 0
    errors = []
    for path in sorted(root.iterdir()):
        if path.is_symlink() or not path.is_dir() or not SESSION_NAME.fullmatch(path.name):
            continue
        try:
            session_date = datetime.strptime(path.name[:15], "%Y%m%d_%H%M%S").date()
        except ValueError:
            continue
        if days and (current_date - session_date).days < days:
            continue
        try:
            shutil.rmtree(path)
            deleted += 1
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    if errors:
        raise OSError(f"deleted {deleted} session directories; cleanup failed: {'; '.join(errors)}")
    return deleted


def nearest_existing_path(path: Path) -> Path:
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def scan_files(root: Path, cancel_event: Optional[threading.Event] = None) -> Dict[Path, int]:
    """Scan regular files without following symlinks; cancellation is checked between entries."""
    sizes: Dict[Path, int] = {}

    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise StorageScanCancelled()

    check_cancelled()
    if not root.exists():
        return sizes
    if not root.is_dir():
        raise OSError(f"output root is not a directory: {root}")
    pending = [root]
    while pending:
        check_cancelled()
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    check_cancelled()
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            info = entry.stat(follow_symlinks=False)
                            if stat.S_ISREG(info.st_mode):
                                sizes[Path(entry.path)] = info.st_size
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            continue
    check_cancelled()
    return sizes


class StorageTracker:
    """Cached logical file sizes, reconciled without overwriting concurrent writes."""

    def __init__(
        self,
        root: Path,
        limit_gb: float,
        on_change: Callable[[], None],
        on_timing: Optional[Callable[[str, float], None]] = None,
    ) -> None:
        self.root = root
        self.limit_bytes = limit_gb * GB
        self.on_change = on_change
        self.on_timing = on_timing
        self._lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._sizes: Dict[Path, int] = {}
        self._versions: Dict[Path, int] = {}
        self._writing: Dict[Path, int] = {}
        self._refreshing: Dict[Path, int] = {}
        self._moving: Dict[Path, int] = {}
        self._revision = 0
        self._size = 0
        self._error: Optional[str] = None

    def _record_timing(self, key: str, started: float) -> None:
        if self.on_timing is not None:
            try:
                self.on_timing(key, max(0.0, time.monotonic() - started))
            except Exception:
                # Diagnostics must never turn a successful storage operation into a failure.
                pass

    @contextmanager
    def _locked(self) -> Iterator[None]:
        waiting = time.monotonic()
        self._lock.acquire()
        acquired = time.monotonic()
        try:
            yield
        finally:
            held = time.monotonic() - acquired
            self._lock.release()
            if self.on_timing is not None:
                try:
                    self.on_timing("storage_lock_wait", max(0.0, acquired - waiting))
                    self.on_timing("storage_lock_hold", max(0.0, held))
                except Exception:
                    pass

    @staticmethod
    def _increment(paths: Dict[Path, int], path: Path) -> None:
        paths[path] = paths.get(path, 0) + 1

    @staticmethod
    def _decrement(paths: Dict[Path, int], path: Path) -> None:
        count = paths.get(path, 0)
        if count <= 1:
            paths.pop(path, None)
        else:
            paths[path] = count - 1

    @property
    def size_bytes(self) -> Optional[int]:
        with self._locked():
            return self._size if self._error is None else None

    def check(self) -> None:
        with self._locked():
            if self._error is not None:
                raise StorageError("storage_check_failed", f"{self.root}: {self._error}")
            if self._size >= self.limit_bytes:
                raise StorageError(
                    "storage_limit_reached",
                    f"{self.root}: size={self._size / GB:.9f} GB, limit={self.limit_bytes / GB:.9f} GB",
                )

    def reconcile(self, cancel_event: Optional[threading.Event] = None) -> bool:
        """Reconcile outside the state lock and merge only paths changed during the scan.

        Returns False for a failed or cancelled scan. A cancelled background scan is
        not a storage error and does not poison the cached capacity state.
        """
        with self._scan_lock:
            with self._locked():
                revision = self._revision
                pending_at_start = (
                    set(self._writing) | set(self._refreshing) | set(self._moving)
                )

            scan_started = time.monotonic()
            try:
                if cancel_event is None:
                    scanned = scan_files(self.root)
                else:
                    scanned = scan_files(self.root, cancel_event=cancel_event)
            except StorageScanCancelled:
                self._record_timing("storage_scan", scan_started)
                return False
            except OSError as exc:
                self._record_timing("storage_scan", scan_started)
                self.fail(exc)
                return False
            self._record_timing("storage_scan", scan_started)
            if self.on_timing is not None:
                try:
                    self.on_timing("storage_scan_files", float(len(scanned)))
                except Exception:
                    pass

            # Build the replacement map and total without holding the shared lock.
            merged = dict(scanned)
            total = sum(scanned.values())
            apply_started = time.monotonic()
            with self._locked():
                pending_now = set(self._writing) | set(self._refreshing) | set(self._moving)
                protected = pending_at_start | pending_now
                protected.update(path for path, version in self._versions.items() if version > revision)

                # Preserve the live tracker value for paths written, refreshed or moved
                # after the scan snapshot. All filesystem traversal and summation above
                # happened outside the lock.
                for path in protected:
                    scanned_size = merged.get(path, 0)
                    current_size = self._sizes.get(path)
                    if current_size is None:
                        merged.pop(path, None)
                        total -= scanned_size
                    else:
                        merged[path] = current_size
                        total += current_size - scanned_size

                self._sizes = merged
                self._size = total
                self._versions = {
                    path: version
                    for path, version in self._versions.items()
                    if version > revision or path in pending_now
                }
            self._record_timing("storage_reconcile_apply", apply_started)
        self.on_change()
        return True

    def fail(self, exc: OSError) -> None:
        with self._locked():
            self._error = str(exc)
        self.on_change()

    def refresh(self, path: Path) -> None:
        # Reserve a per-path request version before the filesystem query. A later
        # refresh wins even if an earlier lstat call returns after it.
        with self._locked():
            self._revision += 1
            request_version = self._revision
            self._versions[path] = request_version
            self._increment(self._refreshing, path)

        stat_started = time.monotonic()
        size = 0
        error = None
        try:
            try:
                info = path.lstat()
                size = info.st_size if stat.S_ISREG(info.st_mode) else 0
            except FileNotFoundError:
                size = 0
            except OSError as exc:
                error = exc
        finally:
            self._record_timing("storage_stat", stat_started)

        notify = False
        with self._locked():
            if self._versions.get(path) == request_version:
                self._revision += 1
                self._versions[path] = self._revision
                if error is not None:
                    self._error = str(error)
                else:
                    self._size += size - self._sizes.get(path, 0)
                    self._sizes[path] = size
                notify = True
            self._decrement(self._refreshing, path)
        if notify:
            self.on_change()

    def rename_tree(self, source: Path, target: Path, paths: Optional[Iterable[Path]] = None) -> None:
        """Publish a staged directory without holding the tracker lock across rename."""
        relatives = list(paths) if paths is not None else [
            p.relative_to(source) for p in source.rglob("*") if p.is_file()
        ]
        moving = [(source / relative, target / relative) for relative in relatives]
        with self._locked():
            self._revision += 1
            for old, new in moving:
                self._increment(self._moving, old)
                self._increment(self._moving, new)

        rename_started = time.monotonic()
        try:
            source.rename(target)
        except Exception:
            with self._locked():
                for old, new in moving:
                    self._decrement(self._moving, old)
                    self._decrement(self._moving, new)
            raise
        finally:
            self._record_timing("storage_rename", rename_started)

        with self._locked():
            self._revision += 1
            completed_version = self._revision
            for old, new in moving:
                old_size = self._sizes.pop(old, None)
                replaced_size = self._sizes.pop(new, None)
                if replaced_size is not None:
                    self._size -= replaced_size
                if old_size is not None:
                    self._sizes[new] = old_size
                    self._size += old_size
                self._versions[old] = completed_version
                self._versions[new] = completed_version
                self._decrement(self._moving, old)
                self._decrement(self._moving, new)
        self.on_change()

    @contextmanager
    def writing(self, path: Path) -> Iterator[None]:
        with self._locked():
            self._increment(self._writing, path)
        try:
            yield
        finally:
            try:
                # Keep the pending marker until the final size is accounted for.
                self.refresh(path)
            finally:
                with self._locked():
                    self._decrement(self._writing, path)


@contextmanager
def tracked_write(path: Path, tracker: Optional[StorageTracker]) -> Iterator[None]:
    if tracker is None:
        yield
    else:
        with tracker.writing(path):
            yield


def check_disk_free(root: Path, need_gb: Optional[float]) -> None:
    if need_gb is None:
        return
    try:
        free = shutil.disk_usage(nearest_existing_path(root)).free
    except OSError as exc:
        raise StorageError("storage_check_failed", f"{root}: {exc}") from exc
    if free < need_gb * GB:
        raise StorageError("insufficient_disk_space", f"{root}: free={free / GB:.9f} GB, need={need_gb:.9f} GB")
