"""Find, launch and watch the Olive application."""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
import sys
from pathlib import Path

import psutil

from .util import OliveError

NAMES = {"olive-editor", "olive-editor.exe", "olive"}


def find_olive() -> str | None:
    if p := os.environ.get("OLIVE_PATH"):
        return p if Path(p).is_file() else None
    if p := shutil.which("olive-editor"):
        return p
    if sys.platform == "win32":
        spots = [Path(os.environ[v]) / d / "olive-editor.exe" for v, d in (
            ("ProgramFiles", "Olive"), ("ProgramFiles(x86)", "Olive"),
            ("LOCALAPPDATA", "Programs/Olive"), ("LOCALAPPDATA", "Olive")) if os.environ.get(v)]
    elif sys.platform == "darwin":
        spots = [Path("/Applications/Olive.app/Contents/MacOS/Olive")]
    else:
        spots = []
    return next((str(s) for s in spots if s.is_file()), None)


@functools.lru_cache
def _can_export(exe: str, mtime: float) -> bool:
    try:
        r = subprocess.run([exe, "--help"], capture_output=True, timeout=20, stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return False
    return b"--range-out" in r.stdout


def exporter() -> str | None:
    """Olive's path if it is a build with command line export (olive-patch/headless-export.patch)."""
    exe = find_olive()
    return exe if exe and _can_export(exe, os.path.getmtime(exe)) else None


def running() -> list[tuple[psutil.Process, list[str]]]:
    out = []
    for p in psutil.process_iter(["name"]):
        if (p.info["name"] or "").lower() in NAMES:
            try:
                out.append((p, p.cmdline()))
            except psutil.Error:
                out.append((p, []))
    return out


def showing(path: Path) -> list[psutil.Process]:
    """Olive processes started with this project (one opened by hand is not detectable)."""
    def same(arg: str) -> bool:
        try:
            return Path(arg).suffix.lower() == path.suffix.lower() and Path(arg).resolve() == path
        except OSError:
            return False

    return [p for p, cmd in running() if any(same(a) for a in cmd[1:])]


def _start_outside(args: list[str], cwd: str) -> int | None:
    """Have Windows itself start a program. MCP clients may put the server in a job object that kills
    everything it started when the session ends, and with Olive any unsaved work would go too."""
    script = ("$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
              "@{CommandLine=$env:OLIVE_MCP_CMD; CurrentDirectory=$env:OLIVE_MCP_CWD}; "
              "if ($r.ReturnValue -eq 0) { $r.ProcessId }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW,
                           env={**os.environ, "OLIVE_MCP_CMD": subprocess.list2cmdline(args),
                                "OLIVE_MCP_CWD": cwd})
        return int(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def launch(path: Path) -> int:
    exe = find_olive()
    if not exe:
        raise OliveError("Olive was not found. Install the 0.2 nightly from "
                         "https://github.com/olive-editor/olive/releases/tag/0.2.0-nightly or set "
                         "OLIVE_PATH to olive-editor.exe")
    flags = {}
    if sys.platform == "win32":
        if pid := _start_outside([exe, str(path)], str(Path(exe).parent)):
            return pid
        flags["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        flags["start_new_session"] = True
    return subprocess.Popen([exe, str(path)], cwd=str(Path(exe).parent), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags).pid
