from queue import Empty, Queue
import errno
import subprocess
import sys
import threading

import pytest

from backend.services.memory import MemoryService


_WORKER = """
import sys
from backend.services.memory import MemoryService
from backend.graph.store import persist_memory_snapshot
service = MemoryService(storage_path=sys.argv[1])
original = service.get_user_profile
def paused_read(user):
    profile = original(user)
    print('READ', flush=True)
    sys.stdin.readline()
    return profile
service.get_user_profile = paused_read
print('STARTED', flush=True)
if sys.argv[2] == 'snapshot':
    assert persist_memory_snapshot(thread_id='private:audit_user:default',
        state={'query':'research', 'subject':{'tickers':['AAPL']}}, memory_service=service)
else:
    assert service.add_to_watchlist('audit_user', sys.argv[2])
"""


@pytest.mark.parametrize("first_operation", ["AAPL", "snapshot"])
def test_workers_share_the_entire_profile_read_modify_write_lock(tmp_path, first_operation):
    service = MemoryService(storage_path=str(tmp_path))
    assert service.update_user_profile(service.get_user_profile("audit_user"))
    processes = []
    reader = None
    try:
        first = subprocess.Popen(
            [sys.executable, "-B", "-c", _WORKER, str(tmp_path), first_operation],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        processes.append(first)
        assert first.stdout.readline().strip() == "STARTED"
        assert first.stdout.readline().strip() == "READ"
        second = subprocess.Popen(
            [sys.executable, "-B", "-c", _WORKER, str(tmp_path), "MSFT"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        processes.append(second)
        assert second.stdout.readline().strip() == "STARTED"
        read_events = Queue()
        reader = threading.Thread(target=lambda: read_events.put(second.stdout.readline().strip()), daemon=True)
        reader.start()
        try:
            read_events.get(timeout=0.25)
            blocked = False
        except Empty:
            blocked = True
        first.communicate(input="resume\n", timeout=15)
        second.stdin.write("resume\n")
        second.stdin.flush()
        reader.join(timeout=15)
        assert not reader.is_alive()
        _, error = second.communicate(timeout=15)
        assert first.returncode == second.returncode == 0, error
        assert blocked, "second worker read a stale profile while the first transaction was open"
        profile = service.get_user_profile("audit_user")
        if first_operation == "snapshot":
            assert profile.watchlist == ["MSFT"]
            assert profile.preferences["last_focus"]["ticker"] == "AAPL"
        else:
            assert sorted(profile.watchlist) == ["AAPL", "MSFT"]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
        if reader is not None:
            reader.join(timeout=5)


@pytest.mark.parametrize("error_number", [errno.EIO, errno.EACCES])
def test_lock_failure_preserves_profile_and_allows_later_recovery(tmp_path, monkeypatch, error_number):
    from backend.services import profile_lock
    service = MemoryService(storage_path=str(tmp_path))
    assert service.add_to_watchlist("audit_user", "AAPL")
    before = (tmp_path / "audit_user.json").read_bytes()

    def fail_lock(_handle, **_kwargs):
        raise OSError(error_number, "injected lock failure")

    with monkeypatch.context() as scope:
        scope.setattr(profile_lock, "_apply_lock", fail_lock)
        if error_number == errno.EACCES:
            moments = iter([0.0, 31.0])
            scope.setattr(profile_lock.time, "monotonic", lambda: next(moments, 31.0))
        with pytest.raises(TimeoutError if error_number == errno.EACCES else OSError):
            service.add_to_watchlist("audit_user", "MSFT")
    assert (tmp_path / "audit_user.json").read_bytes() == before
    assert service.add_to_watchlist("audit_user", "MSFT")
    assert service.get_user_profile("audit_user").watchlist == ["AAPL", "MSFT"]
