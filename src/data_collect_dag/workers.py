"""Worker pool for session-owned work with bounded shutdown."""
from concurrent.futures import Executor, Future
from queue import Empty, Queue
from threading import Lock, Thread


class WorkerPool(Executor):
    """Callers bound submitted work through the sample and save queues."""

    def __init__(self, workers: int, name: str) -> None:
        self._jobs = Queue()
        self._lock = Lock()
        self._closed = False
        self._threads = []
        try:
            for index in range(workers):
                thread = Thread(target=self._run, name=f"{name}-{index}", daemon=True)
                thread.start()
                self._threads.append(thread)
        except BaseException:
            self.shutdown(wait=False)
            raise

    def submit(self, fn, /, *args, **kwargs):
        with self._lock:
            if self._closed:
                raise RuntimeError("worker pool is closed")
            future = Future()
            self._jobs.put((future, fn, args, kwargs))
            return future

    def _run(self) -> None:
        while (job := self._jobs.get()) is not None:
            future, fn, args, kwargs = job
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(fn(*args, **kwargs))
                except BaseException as exc:
                    future.set_exception(exc)
            del job, future, fn, args, kwargs

    def shutdown(self, wait=True, *, cancel_futures=False) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                if cancel_futures:
                    while True:
                        try:
                            job = self._jobs.get_nowait()
                        except Empty:
                            break
                        job[0].cancel()
                        job[0].set_running_or_notify_cancel()
                for _ in self._threads:
                    self._jobs.put(None)
        if wait:
            for thread in self._threads:
                thread.join()
