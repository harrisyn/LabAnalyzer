"""Command-line entry point.

    labsync                      start the desktop app
    labsync --headless           run the engine without a GUI (service / server use)
    labsync profiles             list supported instrument profiles
    labsync parse FILE --profile sysmex_xn_l   parse a captured byte stream and print JSON
    labsync check-config         validate the configuration file
    labsync quit                 ask a running LabSync to exit (the installer runs this before upgrading)
    labsync simulation status|on|off   protected simulation mode (separate data; see labsync.simulation)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__, credits, paths, simulation
from .config import ConfigManager, validate
from .instance import (
    LOCK_NAME,
    InstanceServer,
    SingleInstance,
    ask_to_show,
    end_process,
    pid_alive,
    read_info,
    stop_running,
)
from .logging_setup import configure_logging

log = logging.getLogger("labsync")


def _load(args) -> tuple[ConfigManager, dict]:
    mgr = ConfigManager(Path(args.config) if args.config else paths.config_file())
    cfg = mgr.load()
    return mgr, cfg


def cmd_profiles(args) -> int:
    from .devices.catalog import PROFILES
    from .protocols import PROTOCOL_LABELS

    if getattr(args, "markdown", False):
        print("| Category | Vendor | Models | Protocol | Default link | Status | Profile id |")
        print("|---|---|---|---|---|---|---|")
        for p in PROFILES:
            link = "RS-232" if p.transport == "serial" else "TCP/IP"
            print(f"| {p.category} | {p.vendor} | {p.model} | {PROTOCOL_LABELS.get(p.protocol, p.protocol)} | {link}"
                  f" | {p.maturity} | `{p.id}` |")
        return 0
    for p in PROFILES:
        print(f"{p.id:28} {p.protocol:11} {p.maturity:12} {p.vendor} {p.model}")
    return 0


def cmd_parse(args) -> int:
    from .devices.catalog import get_profile, merged_options
    from .models import report_to_dict
    from .protocols import parse_capture

    profile = get_profile(args.profile)
    options = merged_options(profile, json.loads(args.options) if args.options else None)
    protocol = options.pop("protocol", None) or profile.protocol
    data = Path(args.file).read_bytes()
    messages, replies = parse_capture(protocol, data, options)
    out = [{
        "type": m.message_type, "sender": m.sender, "warnings": m.warnings,
        "reports": [report_to_dict(r) for r in m.reports],
        "queries": [{"specimen_ids": q.specimen_ids} for q in m.queries],
    } for m in messages]
    print(json.dumps({"protocol": protocol, "messages": out, "reply_bytes": replies.hex()}, indent=2, default=str))
    return 0


def cmd_check(args) -> int:
    _, cfg = _load(args)
    problems = validate(cfg)
    for p in problems:
        print(f"- {p}")
    print("configuration OK" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


def cmd_quit(args) -> int:
    state = stop_running(paths.app_home(), wait=args.wait, force=args.force)
    print({"not-running": "LabSync is not running", "stopped": "LabSync has exited",
           "running": "LabSync is still running"}[state])
    return 1 if state == "running" else 0


def cmd_simulation(args) -> int:
    home = paths.app_home()
    on = simulation.requested(home)
    if args.action == "status":
        since = simulation.started_at_text(home)
        print(f"simulation mode is {'ON' if on else 'off'}" + (f" (since {since})" if on and since else ""))
        if on:
            print(f"simulation data: {paths.simulation_home()}")
        return 0
    want = args.action == "on"
    if want == on:
        print(f"simulation mode is already {'on' if on else 'off'}")
        return 0
    if not args.yes:
        if want:
            print("Simulation mode keeps its own settings and data. While it is on, analyzers and imaging devices\n"
                  "are NOT received, and only simulated results are sent (marked as simulated).")
            answer = input(f"Type {simulation.CONFIRM_WORD} to turn it on: ")
            if answer.strip() != simulation.CONFIRM_WORD:
                print("not changed")
                return 1
        else:
            if input("Turn simulation mode off and go back to real data? [y/N] ").strip().lower() not in ("y", "yes"):
                print("not changed")
                return 1
    simulation.set_mode(want, home)
    log.warning("simulation mode turned %s from the command line", "on" if want else "off")
    print(f"simulation mode turned {'on' if want else 'off'}; it takes effect the next time LabSync starts")
    if read_info(home).get("pid"):
        print("LabSync is running now: restart it (labsync-cli quit, then start LabSync) to switch")
    return 0


def open_database():
    from .storage.db import LIVE, SIMULATION, Database

    return Database(paths.database_file(), data_space=SIMULATION if paths.simulation_active() else LIVE)


def run_headless(args, server: InstanceServer | None = None) -> int:
    from .engine import Engine

    mgr, cfg = _load(args)
    configure_logging(paths.log_dir(), cfg.get("log_level", "INFO"))
    if paths.simulation_active():
        log.warning("SIMULATION MODE: separate data in %s; no analyzer or DICOM port is opened",
                    paths.simulation_home())
    problems = validate(cfg)
    for p in problems:
        log.warning("configuration: %s", p)
    db = open_database()
    engine = Engine(cfg, db)

    async def main() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        if server is not None:  # the installer asks a running copy to quit before upgrading

            def request_quit() -> bool:
                loop.call_soon_threadsafe(stop.set)
                return True

            server.on_quit = request_quit
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):  # Windows
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        await engine.start()
        await stop.wait()
        await engine.stop()

    log.info("LabSync %s starting headless (config %s, process %s)", __version__, mgr.path, os.getpid())
    if server is not None:
        server.start()
    try:
        asyncio.run(main())
    finally:
        if server is not None:
            server.stop()
        db.close()
    return 0


def run_gui(args, server: InstanceServer | None = None) -> int:
    try:
        from .gui.main_window import run
    except ImportError as exc:  # tkinter missing (some Linux Pythons)
        print(f"GUI unavailable ({exc}); use --headless", file=sys.stderr)
        return 2
    mgr, cfg = _load(args)
    configure_logging(paths.log_dir(), cfg.get("log_level", "INFO"), console=not getattr(sys, "frozen", False))
    return run(mgr, minimized=args.minimized, instance=server)


def main(argv: list[str] | None = None) -> int:
    # A windowed (no-console) build has no stdout/stderr; keep print() and argparse from crashing.
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115
    parser = argparse.ArgumentParser(prog="labsync", description="LabSync laboratory instrument integration")
    parser.add_argument("--version", action="version", version=f"LabSync {__version__}. {credits.COPYRIGHT}. Author: {credits.AUTHOR}. "
                        f"{credits.LICENSE}; commercial use needs consent ({credits.CONTACT}).")
    parser.add_argument("--home", help="data folder (overrides LABSYNC_HOME)")
    parser.add_argument("--config", help="path to config.json")
    parser.add_argument("--headless", action="store_true", help="run without the GUI")
    parser.add_argument("--minimized", action="store_true", help="start hidden in the tray")
    parser.add_argument("--after-pid", type=int, help=argparse.SUPPRESS)  # relaunch: wait for this process to end
    sub = parser.add_subparsers(dest="command")
    pp = sub.add_parser("profiles", help="list instrument profiles")
    pp.add_argument("--markdown", action="store_true", help="print a Markdown table")
    p = sub.add_parser("parse", help="parse a captured byte stream")
    p.add_argument("file")
    p.add_argument("--profile", default="generic_astm")
    p.add_argument("--options", help="JSON object of option overrides")
    sub.add_parser("check-config", help="validate the configuration")
    sm = sub.add_parser("simulation", help="show or switch protected simulation mode")
    sm.add_argument("action", choices=["status", "on", "off"], nargs="?", default="status")
    sm.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    q = sub.add_parser("quit", help="ask a running LabSync to exit (used by the installer)")
    q.add_argument("--wait", type=float, default=30, help="seconds to wait for it to exit")
    q.add_argument("--force", action="store_true", help="end it if it does not exit in time")
    args = parser.parse_args(argv)

    if args.home:
        os.environ["LABSYNC_HOME"] = args.home
    # Decided once, before anything is opened: this process uses either the real or the simulation data
    paths.set_simulation(simulation.requested())
    if args.command == "simulation":
        return cmd_simulation(args)
    if args.command == "profiles":
        return cmd_profiles(args)
    if args.command == "parse":
        return cmd_parse(args)
    if args.command == "check-config":
        return cmd_check(args)
    if args.command == "quit":
        return cmd_quit(args)

    home = paths.app_home()
    if args.after_pid:
        _wait_for_exit(args.after_pid)
    lock = SingleInstance(home / LOCK_NAME)
    if not lock.acquire():
        rc = _already_running(lock, home, args)
        if rc is not None:
            return rc
    server = InstanceServer(home, "headless" if args.headless else "gui")
    from .storage.db import DataSpaceError

    try:
        rc = run_headless(args, server) if args.headless else run_gui(args, server)
    except DataSpaceError as exc:
        log.error("%s", exc)
        _tell(f"LabSync did not start: {exc}.\n\nSimulated and real results are kept apart on purpose. "
              "Check the data folder, or switch simulation mode with: labsync-cli simulation status")
        rc = 4
    finally:
        lock.release()
    if argv is None:
        _exit_watchdog(rc)
    return rc


def _already_running(lock: SingleInstance, home: Path, args) -> int | None:
    """Another process holds this data folder. Return an exit code, or None once we hold the lock.

    The OS drops the lock when its owner dies, so the holder is a live process. Usually it is a
    copy hidden in the tray (it starts minimised at sign-in), which we ask to show itself.
    """
    info: dict = {}
    for _ in range(12):  # the holder may still be starting up, or just finishing a quit
        info = read_info(home)
        pid = info.get("pid")
        if isinstance(pid, int) and pid_alive(pid):
            break
        if lock.acquire_retrying(0.25):
            return None
    pid = info.get("pid") if isinstance(info.get("pid"), int) and pid_alive(info["pid"]) else None
    mode = info.get("mode")

    if not args.headless and mode == "gui" and ask_to_show(info):
        return 0  # the running copy is now in front; nothing else to do

    since = f", started {info['started']}" if info.get("started") else ""
    if args.headless:
        where = f" (process {pid}{since})" if pid else ""
        print(f"LabSync is already running for this data folder{where}: {home}", file=sys.stderr)
        return 3
    if pid is None:
        _tell("LabSync is already running for this data folder, but it could not be brought to the front.\n\n"
              "Look for the LabSync icon behind the ^ arrow next to the clock, or end LabSync.exe "
              "in Task Manager (Ctrl+Shift+Esc) and start LabSync again.")
        return 3
    if mode == "headless":
        question = (f"LabSync is running in the background without a window (process {pid}{since}).\n\n"
                    "Stop it and open the desktop app instead?")
    else:
        question = (f"LabSync is already running for this data folder (process {pid}{since}), "
                    "but it is not responding.\n\nEnd it and start LabSync again? "
                    "Results that were waiting to be sent are kept.")
    if not _ask(question):
        return 3
    log.warning("ending unresponsive LabSync process %s at the user's request", pid)
    if end_process(pid) and lock.acquire_retrying(10):
        return None
    _tell(f"LabSync could not end process {pid}. End LabSync.exe in Task Manager (Ctrl+Shift+Esc) "
          "and start LabSync again.")
    return 3


def _wait_for_exit(pid: int, timeout: float = 45.0) -> None:
    """A relaunch (after switching simulation mode) starts before the old copy has finished quitting."""
    deadline = time.monotonic() + timeout
    while pid != os.getpid() and pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.2)


def _tell(message: str) -> None:
    try:
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()
        messagebox.showinfo("LabSync", message, parent=root)
        root.destroy()
    except Exception:
        print(message, file=sys.stderr)


def _ask(message: str) -> bool:
    try:
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()
        answer = messagebox.askyesno("LabSync", message, icon="warning", parent=root)
        root.destroy()
        return bool(answer)
    except Exception:
        print(message, file=sys.stderr)
        return False


def _exit_watchdog(rc: int, grace: float = 20.0) -> None:
    """Make sure a quit really ends the process.

    The window and tray are gone by now. If a worker thread is stuck in a blocking call (a serial
    read, a network send), the interpreter would wait for it forever: an invisible LabSync that
    still holds the data folder, so the next start says "already running". Give a clean exit a
    little time, then leave regardless; everything worth keeping is already on disk.
    """

    def force() -> None:
        log.warning("LabSync did not exit cleanly within %.0fs; forcing exit", grace)
        logging.shutdown()
        os._exit(rc)

    timer = threading.Timer(grace, force)
    timer.daemon = True
    timer.start()

if __name__ == "__main__":
    raise SystemExit(main())
