"""Runs the generated applications on the master PC, for "Open the app" in the UI.

Owner: Baran - Sprint 3; one live application per project from Sprint 4 (team
decision, Hamza: previously every preview took PREVIEW_PORT and stopped the
application before it, so every browser tab of an older project ended up showing
the last application opened).

    start(project_id) -> int     the port of this project's application
    stop()                       stops every preview (also at master exit)
    running() -> str | None      the most recently started project
    port_of(project_id) -> int   the port a project's application answers on

Each application of workspace/<project_id>/ runs as `uvicorn backend.main:app` on
its own port, starting at PREVIEW_PORT (all addresses, so every PC on the tailnet
can open it) and counting upward past the ports in use - also past the orphaned
servers of an earlier master run, which the restart of the master cannot see.
Opening a project that is already open answers at once with the port it runs on.
Each application keeps its own app.db in its folder (.gitignore of the generated
application), so what users add in the browser stays there.
"""

import atexit
import logging
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
import threading
import time

import httpx

from dap.master.config import get_settings
from dap.master.core import integrator

logger = logging.getLogger(__name__)

START_TIMEOUT_SEC = 20
MAX_LIVE_PREVIEWS = 5  # the oldest live application is stopped beyond this (LRU)


class PreviewError(Exception):
    """The application could not start; the message says why."""


_lock = threading.Lock()
# port -> (process, project_id, log file): every live preview of this master run.
_previews: dict[int, tuple[subprocess.Popen, str, object]] = {}
_started: str | None = None  # the most recently started project ("running")


def running() -> str | None:
    with _lock:
        if _started is None:
            return None
        for process, project, _ in _previews.values():
            if project == _started and process.poll() is None:
                return _started
        return None


def port_of(project_id: str | None) -> int | None:
    """The port this project's live application answers on, or None."""
    with _lock:
        for port, (process, project, _) in _previews.items():
            if project == project_id and process.poll() is None:
                return port
        return None


def _port_taken(port: int) -> bool:
    """True when something already answers on the port (a live preview, or an orphan
    uvicorn of an earlier master run that this master knows nothing about)."""
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _stop_port_locked(port: int) -> None:
    """Stop the preview on one port (its own process, its own log)."""
    global _started
    entry = _previews.pop(port, None)
    if entry is None:
        return
    process, _, log = entry
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
    if log is not None:
        log.close()
    if _started == entry[1]:
        _started = None


def stop() -> None:
    with _lock:
        for port in list(_previews):
            _stop_port_locked(port)


def _stop_that(process: subprocess.Popen) -> None:
    """Remove one entry, only while it is still that process (a retry may own it now)."""
    with _lock:
        for port, (entry, _, _) in list(_previews.items()):
            if entry is process:
                _stop_port_locked(port)
                return


atexit.register(stop)


def _evict_oldest() -> None:
    """Stop the oldest live preview while more than MAX_LIVE_PREVIEWS run.

    Every project keeps its application until replaced - but twenty projects must
    not mean twenty uvicorn processes on the master: the least recently STARTED
    ones are stopped first (an opened tab of that project just reloads it).
    """
    with _lock:
        while len(_previews) >= MAX_LIVE_PREVIEWS:
            _stop_port_locked(next(iter(_previews)))  # dicts keep insertion order


def cleanup_orphans(workspace_root=None) -> int:
    """Kill the preview servers of an earlier master run (at master startup).

    A master that was killed instead of stopped leaves its `uvicorn` children
    alive: they keep serving old applications and consume RAM, and each one made
    the restart of "Open the app" start a second copy of the same application
    beside it. A process is an orphan when its command line is our uvicorn call,
    its working directory is inside the workspace, and it is not our child
    (this master starts with an empty _previews map, so anything it finds in the
    workspace yesterday is not its own). Where /proc does not exist (Windows)
    the function reports and does nothing.

    Returns the number of processes it stopped.
    """
    root = Path((workspace_root or integrator.WORKSPACE_ROOT)).resolve()
    if not Path("/proc").is_dir():  # not Linux (macOS keeps /proc absent too)
        logger.warning("Cannot look for preview processes of an earlier master run "
                       "(no /proc, likely Windows): if previews stayed alive, close them "
                       "by hand or start the master after a reboot")
        return 0
    stopped = 0
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode(
                "utf-8", "ignore")
            folder = Path(os.readlink(entry / "cwd")).resolve()
        except (OSError, PermissionError):
            continue  # the process may just have ended, or is not ours to read
        if "uvicorn" in command and "backend.main:app" in command and folder.is_relative_to(root):
            try:
                os.kill(int(entry.name), signal.SIGTERM)
                stopped += 1
                logger.info("Stopped preview server %s of workspace %s (an earlier master run)",
                            entry.name, folder.name)
            except OSError:
                pass
    return stopped


def _last_lines(path, count: int = 6) -> str:
    try:
        lines = [line for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
                 if line.strip()]
    except OSError:
        return ""
    return "\n".join(lines[-count:])


def _spawn(project_id: str, folder, log_path, port: int) -> tuple[subprocess.Popen, object]:
    """Start one uvicorn for the project on the port; the caller owns the bookkeeping."""
    log = open(log_path, "w", encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0",
         "--port", str(port)],
        cwd=folder, stdout=log, stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    return process, log


def start(project_id: str, port: int | None = None) -> int:
    """Start this project's application and wait until it answers; return the port.

    Already open: answer at once with the port it runs on - the browser tab of
    that project keeps showing its application while other projects are opened.
    Without an explicit port the first free port from PREVIEW_PORT upward is used.
    A port where something already answers (a live preview or an orphan of an
    earlier master run) is skipped, and if a port is taken between the probe and
    the start the next one is tried. When an explicit port is requested and something
    else answers on it, the next port is used instead of failing the request.
    """
    global _started
    folder = integrator.project_dir(project_id)
    if not (folder / "backend" / "main.py").is_file():
        raise FileNotFoundError("the project has no backend/main.py yet")
    existing = port_of(project_id)
    if existing is not None:
        return existing

    found: tuple[int, subprocess.Popen, object] | None = None
    tried = 0
    candidate = port if port is not None else None
    _evict_oldest()  # keep at most MAX_LIVE_PREVIEWS applications running (LRU)
    while found is None and tried < 10:  # a handful of ports, then give up with the last error
        tried += 1
        with _lock:  # pick a port no live preview of this run holds
            used = set(_previews)
        if candidate is None:
            candidate = get_settings().preview_port
            while candidate in used or _port_taken(candidate):
                candidate += 1
        elif candidate in used or _port_taken(candidate):
            candidate += 1
            continue
        log_path = folder.parent / f".preview-{project_id}.log"  # outside the project's git folder
        try:
            process, log = _spawn(project_id, folder, log_path, candidate)
        except OSError:
            candidate += 1  # taken between the probe and the start: the next port
            continue
        found = (candidate, process, log)
        candidate += 1
    if found is None:
        raise PreviewError("no free port was found for the application")
    port, process, log = found
    with _lock:
        _previews[port] = (process, project_id, log)
        _started = project_id
    end = time.monotonic() + START_TIMEOUT_SEC
    while time.monotonic() < end:
        if process.poll() is not None:
            _stop_that(process)
            raise PreviewError("the application stopped at start:\n" + _last_lines(log_path))
        try:
            if httpx.get(f"http://127.0.0.1:{port}/", timeout=2).status_code < 500:
                return port
        except httpx.HTTPError:
            pass
        time.sleep(0.3)
    _stop_that(process)
    raise PreviewError(f"the application did not answer within {START_TIMEOUT_SEC} s:\n"
                       + _last_lines(log_path))
