"""Single-instance guard: a second launch reaches the running copy instead of a dead end."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from labsync import app
from labsync.instance import (
    INFO_NAME,
    LOCK_NAME,
    InstanceServer,
    SingleInstance,
    ask_to_quit,
    ask_to_show,
    end_process,
    pid_alive,
    read_info,
    stop_running,
)

HOLDER = """
import json, os, sys, time
sys.path.insert(0, sys.argv[2])
from labsync.instance import SingleInstance, LOCK_NAME, INFO_NAME
from pathlib import Path
home = Path(sys.argv[1])
lock = SingleInstance(home / LOCK_NAME)
assert lock.acquire()
if sys.argv[3] == "info":
    (home / INFO_NAME).write_text(json.dumps({"pid": os.getpid(), "mode": "gui", "port": 1, "token": "x"}))
print("ready", flush=True)
time.sleep(60)
"""


def _holder(tmp_path, with_info: bool) -> subprocess.Popen:
    """A separate process holding the data folder's lock, like a hung LabSync."""
    src = str(__import__("pathlib").Path(app.__file__).parents[1])
    proc = subprocess.Popen([sys.executable, "-c", HOLDER, str(tmp_path), src, "info" if with_info else "-"],
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ready"
    return proc


def test_lock_is_exclusive_and_released_when_the_owner_dies(tmp_path):
    proc = _holder(tmp_path, with_info=False)
    try:
        assert not SingleInstance(tmp_path / LOCK_NAME).acquire()
    finally:
        proc.kill()
        proc.wait()
    # No stale lock: the OS dropped it with the process, whatever is left on disk.
    assert (tmp_path / LOCK_NAME).exists()
    assert SingleInstance(tmp_path / LOCK_NAME).acquire_retrying(5)


def test_second_launch_asks_the_running_copy_to_show_itself(tmp_path):
    shown = []
    server = InstanceServer(tmp_path, "gui", on_show=lambda: shown.append(1) or True)
    server.start()
    try:
        info = read_info(tmp_path)
        assert info["mode"] == "gui" and info["port"] > 0
        assert ask_to_show(info) is True
        assert shown == [1]
        # Anything else on the machine without the token gets nothing.
        assert ask_to_show({**info, "token": "wrong"}) is False
        assert shown == [1]
    finally:
        server.stop()
    assert not (tmp_path / INFO_NAME).exists()


def test_a_frozen_window_counts_as_not_responding(tmp_path):
    server = InstanceServer(tmp_path, "gui", on_show=lambda: False)
    server.start()
    try:
        assert ask_to_show(read_info(tmp_path)) is False
    finally:
        server.stop()


def test_nothing_listening_is_not_responding():
    assert ask_to_show({"port": 1, "token": "x"}, timeout=0.5) is False
    assert ask_to_show({}) is False


def test_end_process(tmp_path):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert pid_alive(proc.pid)
        assert end_process(proc.pid)
        proc.wait(5)
    finally:
        proc.kill()
    assert not pid_alive(proc.pid)


def _args(**kw):
    return SimpleNamespace(headless=False, **kw)


def test_already_running_offers_to_end_a_stuck_copy(tmp_path, monkeypatch):
    proc = _holder(tmp_path, with_info=True)
    asked = []
    monkeypatch.setattr(app, "_ask", lambda msg: asked.append(msg) or True)
    monkeypatch.setattr(app, "_tell", lambda msg: pytest.fail(msg))
    lock = SingleInstance(tmp_path / LOCK_NAME)
    try:
        assert not lock.acquire()
        assert app._already_running(lock, tmp_path, _args()) is None  # we now hold the lock
        assert f"process {proc.pid}" in asked[0] and "not responding" in asked[0]
        proc.wait(5)
    finally:
        proc.kill()
        lock.release()


def test_already_running_leaves_it_alone_when_the_user_says_no(tmp_path, monkeypatch):
    proc = _holder(tmp_path, with_info=True)
    monkeypatch.setattr(app, "_ask", lambda msg: False)
    lock = SingleInstance(tmp_path / LOCK_NAME)
    try:
        assert app._already_running(lock, tmp_path, _args()) == 3
        assert pid_alive(proc.pid)
    finally:
        proc.kill()
        proc.wait()
        lock.release()


def test_already_running_brings_a_hidden_window_forward(tmp_path, monkeypatch):
    holder = SingleInstance(tmp_path / LOCK_NAME)
    assert holder.acquire()
    server = InstanceServer(tmp_path, "gui", on_show=lambda: True)
    server.start()
    monkeypatch.setattr(app, "_ask", lambda msg: pytest.fail(msg))
    monkeypatch.setattr(app, "_tell", lambda msg: pytest.fail(msg))
    try:
        # fcntl locks are per open file, so a second handle in this process stands in for a second launch
        lock = SingleInstance(tmp_path / LOCK_NAME)
        if lock.acquire():
            pytest.skip("this platform's lock is per process")
        assert app._already_running(lock, tmp_path, _args()) == 0
    finally:
        server.stop()
        holder.release()


def test_headless_second_launch_reports_and_exits(tmp_path, capsys):
    proc = _holder(tmp_path, with_info=True)
    try:
        lock = SingleInstance(tmp_path / LOCK_NAME)
        t0 = time.monotonic()
        assert app._already_running(lock, tmp_path, SimpleNamespace(headless=True)) == 3
        assert time.monotonic() - t0 < 5
        assert f"process {proc.pid}" in capsys.readouterr().err
    finally:
        proc.kill()
        proc.wait()


def test_info_file_is_json(tmp_path):
    server = InstanceServer(tmp_path, "headless")
    server.start()
    try:
        data = json.loads((tmp_path / INFO_NAME).read_text())
        assert data["mode"] == "headless" and data["token"]
        # headless copies have no window to show
        assert ask_to_show(data) is False
    finally:
        server.stop()


# ---------------------------------------------------------------------- the installer's quit


def test_quit_asks_the_running_copy_to_exit(tmp_path):
    lock = SingleInstance(tmp_path / LOCK_NAME)
    assert lock.acquire()
    asked = []

    def on_quit():  # like the app: schedule the shutdown, which releases the lock
        asked.append(1)
        threading.Timer(0.3, lock.release).start()
        return True

    server = InstanceServer(tmp_path, "gui", on_show=lambda: True, on_quit=on_quit)
    server.start()
    try:
        assert stop_running(tmp_path, wait=5) == "stopped"
        assert asked == [1]
    finally:
        server.stop()
        lock.release()


def test_quit_when_nothing_is_running(tmp_path):
    assert stop_running(tmp_path, wait=1) == "not-running"


def test_quit_cli_reports_not_running(tmp_path, capsys):
    assert app.main(["--home", str(tmp_path), "quit", "--wait", "1"]) == 0
    assert "not running" in capsys.readouterr().out


def test_quit_leaves_an_unresponsive_copy_unless_forced(tmp_path):
    proc = _holder(tmp_path, with_info=True)  # holds the lock, answers nothing
    try:
        assert stop_running(tmp_path, wait=0.5) == "running"
        assert proc.poll() is None
        assert stop_running(tmp_path, wait=0.5, force=True) == "stopped"
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_old_copy_without_quit_support_is_not_counted_as_quitting(tmp_path):
    server = InstanceServer(tmp_path, "gui", on_show=lambda: True)  # no on_quit, like 3.0.0.x
    server.start()
    try:
        assert ask_to_quit(read_info(tmp_path)) is False
    finally:
        server.stop()
