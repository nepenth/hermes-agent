"""Idle computer_use backends are released so a session that just ends does not keep its cua-driver.

Each backend records its owning profile's ``computer_use.idle_release_seconds`` window and profile
home at install time, because the background sweep runs outside any profile scope.
"""
from contextlib import contextmanager
import threading

import pytest

from hermes_constants import get_hermes_home_override, reset_hermes_home_override, set_hermes_home_override
from tests.computer_use_fakes import reset_backend
from tools.computer_use import tool


class _FakeBackend:
    def __init__(self):
        self.stopped = 0
        self.stopped_in = None

    def stop(self):
        self.stopped += 1
        self.stopped_in = get_hermes_home_override()


@contextmanager
def _profile(home):
    token = set_hermes_home_override(str(home))
    try:
        yield
    finally:
        reset_hermes_home_override(token)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(tool, "_ensure_idle_reaper", lambda: None)  # no background thread in tests
    reset_backend()
    yield
    reset_backend()


def _install(sid, last_used):
    backend = _FakeBackend()
    with tool._backend_lock:
        tool._install_backend(sid, backend, tool._cua_permission_mode(sid))
        tool._backend_last_used[sid] = last_used
    return backend


def test_idle_backend_is_released_and_fresh_one_kept():
    old, fresh = _install("old", 0.0), _install("fresh", 950.0)
    assert tool.release_idle_computer_use_backends(900, now=1000.0) == 1
    assert old.stopped == 1 and fresh.stopped == 0
    assert "old" not in tool._backends and "old" not in tool._backend_last_used
    assert "old" not in tool._backend_idle_limits and "old" not in tool._backend_homes
    assert tool._backends["fresh"] is fresh


def test_busy_backend_is_never_released():
    backend = _install("busy", 0.0)
    lock = tool._backend_call_locks["busy"]
    held, done = threading.Event(), threading.Event()

    def hold():
        with lock:
            held.set()
            done.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    try:
        assert tool.release_idle_computer_use_backends(900, now=10_000.0) == 0
        assert backend.stopped == 0 and tool._backends["busy"] is backend
    finally:
        done.set()
        t.join(5)


@pytest.mark.parametrize("limit", [0, -1])
def test_zero_or_negative_disables(limit):
    backend = _install("s", 0.0)
    assert tool.release_idle_computer_use_backends(limit, now=10_000.0) == 0
    assert backend.stopped == 0


def test_config_default_is_used_when_no_limit_given(monkeypatch):
    monkeypatch.setattr(tool, "_idle_release_seconds", lambda: 60.0)
    backend = _install("s", 0.0)
    assert tool.release_idle_computer_use_backends(now=61.0) == 1 and backend.stopped == 1


def test_each_profile_keeps_its_own_window_when_swept_outside_profile(monkeypatch):
    """The sweep runs outside any profile; each backend must use the window stored at install."""
    window = [60.0]
    monkeypatch.setattr(tool, "_idle_release_seconds", lambda: window[0])
    short = _install("short", 0.0)
    window[0] = 600.0
    long = _install("long", 0.0)
    window[0] = 0.0
    disabled = _install("disabled", 0.0)
    # Even if a later profile has 0 or a different value, the sweep never re-reads config.
    window[0] = 9999.0

    assert tool.release_idle_computer_use_backends(now=120.0) == 1
    assert short.stopped == 1 and long.stopped == 0 and disabled.stopped == 0
    assert tool.release_idle_computer_use_backends(now=700.0) == 1
    assert long.stopped == 1 and disabled.stopped == 0


def test_teardown_runs_in_owning_profile_home(tmp_path, monkeypatch):
    """Teardown runs under the profile home that installed the backend, even when swept unbound."""
    other = tmp_path / "profile-a"
    other.mkdir()
    monkeypatch.setattr(tool, "_idle_release_seconds", lambda: 60.0)
    with _profile(other):
        backend = _install("s@profile-a", 0.0)
    assert get_hermes_home_override() is None
    assert tool.release_idle_computer_use_backends(now=61.0) == 1
    assert backend.stopped == 1
    assert backend.stopped_in == str(other)


def test_teardown_still_stops_backend_if_profile_scope_fails(tmp_path, monkeypatch):
    """A failing profile bind must not leak an already-detached backend."""
    other = tmp_path / "broken-profile"
    other.mkdir()
    monkeypatch.setattr(tool, "_idle_release_seconds", lambda: 60.0)
    with _profile(other):
        backend = _install("s@broken", 0.0)

    def _boom(_home, **_kw):
        raise RuntimeError("broken profile scope")

    monkeypatch.setattr(tool._runtime_scope, "bind_profile_scope", _boom)
    assert tool.release_idle_computer_use_backends(now=61.0) == 1
    assert backend.stopped == 1
    assert backend.stopped_in is None


def test_a_call_restamps_last_used(monkeypatch):
    backend = _install("s", 0.0)
    monkeypatch.setattr(tool, "_get_backend", lambda session_id="": backend)
    with tool._backend_for_call("s") as got:
        assert got is backend
    assert tool._backend_last_used["s"] > 0.0
    # Fresh after the call: a sweep right now keeps it.
    assert tool.release_idle_computer_use_backends(900) == 0 and backend.stopped == 0


def test_release_resets_screenshot_dedup(monkeypatch):
    seen = []
    monkeypatch.setattr(tool, "_reset_screenshot_dedup", lambda sid=None: seen.append(sid))
    _install("s", 0.0)
    tool.release_idle_computer_use_backends(900, now=1000.0)
    assert "s" in seen


def test_idle_release_seconds_reads_config(monkeypatch):
    import hermes_cli.config as cfg
    monkeypatch.setattr(cfg, "load_config_readonly", lambda: {"computer_use": {"idle_release_seconds": 120}})
    assert tool._idle_release_seconds() == 120.0
    monkeypatch.setattr(cfg, "load_config_readonly", dict)
    assert tool._idle_release_seconds() == 900.0
