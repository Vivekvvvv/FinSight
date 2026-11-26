"""画像目录的跨进程、可重入文件锁。"""

from contextlib import contextmanager
import errno
import os
import threading
import time


_held = threading.local()


def _apply_lock(handle, *, unlock=False):
    handle.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def profile_storage_lock(directory):
    if directory is None:
        yield
        return
    key = os.path.normcase(os.path.realpath(os.fspath(directory)))
    if getattr(_held, "pid", None) != os.getpid():
        _held.pid = os.getpid()
        _held.paths = set()
    if key in _held.paths:
        yield
        return
    os.makedirs(key, exist_ok=True)
    with open(os.path.join(key, ".profiles.lock"), "a+b") as handle:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + 30.0
        while True:
            try:
                _apply_lock(handle)
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("Profile storage lock acquisition timed out") from exc
                time.sleep(0.01)
        _held.paths.add(key)
        try:
            yield
        finally:
            _held.paths.remove(key)
            _apply_lock(handle, unlock=True)
