import threading
from types import FunctionType, SimpleNamespace

from test_users import server  # noqa: F401


def wake_worker(server, woken=None, remote=True):
    calls, now = [], [1000]
    lock = threading.Lock()
    def spawn(name, args):
        calls.append((name, args))
    namespace = {**server._wake.__globals__, 'REMOTE': remote,
                 '_woken': {} if woken is None else woken, '_woken_lock': lock,
                 'time': SimpleNamespace(time=lambda: now[0]),
                 '_cloud': lambda name: SimpleNamespace(spawn=lambda *args: spawn(name, args)),
                 'threading': SimpleNamespace(Thread=lambda target, daemon: SimpleNamespace(start=target))}
    return FunctionType(server._wake.__code__, namespace), calls, now


def test_concurrent_requests_wake_one_worker_once(server):
    first_read, second_read, release = threading.Event(), threading.Event(), threading.Event()
    class Woken(dict):
        def get(self, key, default):
            value = super().get(key, default)
            if threading.current_thread() is first:
                first_read.set()
                assert release.wait(5)
            else:
                second_read.set()
            return value
    wake, calls, _ = wake_worker(server, Woken())
    errors = []
    def run():
        try:
            wake('render')
        except BaseException as error:
            errors.append(error)
    first, second = threading.Thread(target=run), threading.Thread(target=run)
    first.start()
    try:
        assert first_read.wait(5)
        second.start()
        second_read.wait(.1)
    finally:
        release.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert not errors
    assert calls == [('render', ('', 0, 0, []))]


def test_throttle_keeps_different_workers_and_allows_later_wakes(server):
    wake, calls, now = wake_worker(server)
    wake('render')
    wake('render', 'analyse', 'split_and_finish')
    assert [name for name, args in calls] == ['render', 'analyse', 'split_and_finish']
    now[0] += 60
    wake('render')
    assert len(calls) == 3
    now[0] += 1
    wake('render')
    assert [name for name, args in calls] == ['render', 'analyse', 'split_and_finish', 'render']


def test_local_mode_does_not_wake_cloud_workers(server):
    wake, calls, _ = wake_worker(server, remote=False)
    wake('render', 'analyse', 'split_and_finish')
    assert calls == []
