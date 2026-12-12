"""One LabSync per data folder, and a way for a second launch to reach the first.

The lock is an OS file lock, so it is released the moment the holding process ends: a crash or a
killed process never leaves a lock that blocks the next start. What *can* happen is a copy that is
alive but invisible (started minimised into the tray, hidden in Windows' tray overflow, running
headless, or stuck while shutting down). To deal with that, the holder writes ``labsync.instance``
next to the lock: its pid, its mode and a loopback port it listens on. A second launch connects
to that port and asks the running copy to show its window; if nothing answers, it can offer to
end the stuck process. The installer uses the same port to ask a running copy to quit before it
replaces the program files (``labsync-cli quit``).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("labsync")

LOCK_NAME = "labsync.lock"
INFO_NAME = "labsync.instance"


class SingleInstance:
    """Advisory lock so two copies never fight over the same ports and database."""

    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.fh is None:
            self.fh = open(self.path, "a+")  # noqa: SIM115 - held for the process lifetime
        try:
            if os.name == "nt":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def acquire_retrying(self, seconds: float, step: float = 0.25) -> bool:
        """Windows may take a moment to release a lock after its owner dies; wait that out."""
        deadline = time.monotonic() + seconds
        while True:
            if self.acquire():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(step)

    def release(self) -> None:
        if self.fh is None:
            return
        with contextlib.suppress(OSError):
            if os.name == "nt":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            self.fh.close()
        self.fh = None


# ---------------------------------------------------------------------- the running copy


class InstanceServer:
    """Listens on 127.0.0.1 for a second launch asking this copy to show itself."""

    def __init__(self, home: Path, mode: str, on_show: Callable[[], bool] | None = None,
                 on_quit: Callable[[], bool] | None = None):
        self.info_path = home / INFO_NAME
        self.mode = mode
        self.on_show = on_show
        self.on_quit = on_quit
        self.token = secrets.token_hex(16)
        self.sock: socket.socket | None = None

    def start(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(4)
            self.sock = sock
            port = sock.getsockname()[1]
        except OSError as exc:  # loopback blocked: second launches fall back to the message
            log.info("instance listener unavailable: %s", exc)
            port = 0
        info = {"pid": os.getpid(), "mode": self.mode, "port": port, "token": self.token,
                "exe": sys.executable, "started": time.strftime("%Y-%m-%d %H:%M:%S")}
        try:
            tmp = self.info_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(info), encoding="utf-8")
            os.replace(tmp, self.info_path)
        except OSError as exc:
            log.warning("could not write %s: %s", self.info_path, exc)
        if self.sock is not None:
            threading.Thread(target=self._serve, name="instance", daemon=True).start()

    def _serve(self) -> None:
        while self.sock is not None:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(2)
                    req = json.loads(_readline(conn))
                    if req.get("token") != self.token:
                        continue
                    if req.get("cmd") == "show" and self.on_show is not None:
                        # on_show reports whether the window really came up, so a copy whose
                        # window is frozen is treated as not responding.
                        shown = bool(self.on_show())
                        conn.sendall(json.dumps({"ok": True, "shown": shown, "mode": self.mode}).encode() + b"\n")
                    elif req.get("cmd") == "quit":
                        # on_quit only schedules the shutdown; the caller waits for the process to end.
                        quitting = bool(self.on_quit()) if self.on_quit is not None else False
                        conn.sendall(json.dumps({"ok": True, "quitting": quitting, "mode": self.mode}).encode() + b"\n")
                    else:
                        conn.sendall(json.dumps({"ok": True, "shown": False, "mode": self.mode}).encode() + b"\n")
                except Exception:  # a bad request must never take the listener down
                    log.debug("instance request failed", exc_info=True)

    def stop(self) -> None:
        sock, self.sock = self.sock, None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        with contextlib.suppress(OSError):
            if read_info(self.info_path.parent).get("pid") == os.getpid():
                self.info_path.unlink()


def _readline(conn: socket.socket, limit: int = 4096) -> str:
    buf = b""
    while b"\n" not in buf and len(buf) < limit:
        chunk = conn.recv(1024)
        if not chunk:
            break
        buf += chunk
    return buf.split(b"\n", 1)[0].decode("utf-8", "replace")


# ---------------------------------------------------------------------- a second launch


def read_info(home: Path) -> dict:
    try:
        data = json.loads((home / INFO_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def ask_to_show(info: dict, timeout: float = 3.0) -> bool:
    """Ask the running copy to bring its window to the front. True if it did."""
    port, token = info.get("port"), info.get("token")
    if not port or not token:
        return False
    pid = info.get("pid")
    if sys.platform == "win32" and isinstance(pid, int):
        # Windows only lets the foreground process hand focus on; we are it right now.
        with contextlib.suppress(Exception):
            import ctypes

            ctypes.windll.user32.AllowSetForegroundWindow(pid)
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as conn:
            conn.settimeout(timeout)
            conn.sendall(json.dumps({"token": token, "cmd": "show"}).encode() + b"\n")
            reply = json.loads(_readline(conn) or "{}")
            return bool(reply.get("shown"))
    except (OSError, ValueError):
        return False


def ask_to_quit(info: dict, timeout: float = 3.0) -> bool:
    """Ask the running copy to shut down cleanly. True if it accepted; it may take a while to exit."""
    port, token = info.get("port"), info.get("token")
    if not port or not token:
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as conn:
            conn.settimeout(timeout)
            conn.sendall(json.dumps({"token": token, "cmd": "quit"}).encode() + b"\n")
            reply = json.loads(_readline(conn) or "{}")
            return bool(reply.get("quitting"))
    except (OSError, ValueError):
        return False


def stop_running(home: Path, wait: float = 30.0, force: bool = False) -> str:
    """Make sure no LabSync holds this data folder. Used by the installer before an upgrade.

    Returns "not-running", "stopped" (it quit, or was ended with ``force``) or "running".
    """
    lock = SingleInstance(home / LOCK_NAME)
    if lock.acquire():
        lock.release()
        return "not-running"
    info = read_info(home)
    pid = info.get("pid") if isinstance(info.get("pid"), int) else None
    if ask_to_quit(info):
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if lock.acquire():
                lock.release()
                return "stopped"
            time.sleep(0.25)
    if force and pid is not None and end_process(pid) and lock.acquire_retrying(10):
        lock.release()
        return "stopped"
    lock.release()
    return "running"


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:  # our own exited child (a copy we just ended) lingers as a zombie until reaped
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # Linux: someone else's exited child that its parent hasn't reaped
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def end_process(pid: int) -> bool:
    """Terminate a stuck copy (TerminateProcess on Windows). True once it is gone."""
    if pid == os.getpid() or not pid_alive(pid):
        return not pid_alive(pid)
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.2)
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
    return not pid_alive(pid)
