"""Remote dashboard access: a Cloudflare quick tunnel to the dashboard port, with a health watchdog.

Quick tunnels get a new random address on every start and sometimes die quietly, so a watchdog
checks the address through the internet every minute and restarts the tunnel after 3 failed
checks. Each new address is handed to `on_url` (which updates the permanent mod link).
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import threading
import time

import httpx

from engine import ROOT

EXE = ROOT / "bin" / "cloudflared.exe"
EMPTY_CFG = ROOT / "data" / "quick-tunnel.yml"
URL_RE = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com")
PID_FILE = ROOT / "data" / "cloudflared.pid"


def _kill_on_exit_job():
    """A Windows job object that kills cloudflared when this app dies, even if the window is just closed."""
    if os.name != "nt":
        return None
    k32 = ctypes.windll.kernel32
    job = k32.CreateJobObjectW(None, None)

    class LIMIT(ctypes.Structure):
        _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("flags", ctypes.c_uint32), ("c", ctypes.c_size_t),
                    ("d", ctypes.c_size_t), ("e", ctypes.c_uint32), ("f", ctypes.c_size_t), ("g", ctypes.c_uint32),
                    ("h", ctypes.c_uint32)]

    class EXT(ctypes.Structure):
        _fields_ = [("basic", LIMIT), ("io", ctypes.c_uint64 * 6), ("p", ctypes.c_size_t), ("j", ctypes.c_size_t),
                    ("pp", ctypes.c_size_t), ("jp", ctypes.c_size_t)]

    info = EXT()
    info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    return job


def kill_stale() -> None:
    """A cloudflared left over from a previous run (e.g. after a crash) holds nothing useful: stop it."""
    try:
        pid = int(PID_FILE.read_text())
    except Exception:
        return
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        if "cloudflared.exe" in out.lower():
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass
    PID_FILE.unlink(missing_ok=True)


class Tunnel:
    def __init__(self, port: int, on_url):
        self.port, self.on_url = port, on_url
        self.url: str | None = None
        self.state = "off"
        self.proc: subprocess.Popen | None = None
        self.stopped = True
        self.restarts = 0
        self.job = None

    def start(self) -> None:
        if not EXE.exists():
            self.state = "cloudflared.exe missing (run setup again)"
            return
        if not self.stopped:
            return
        self.stopped = False
        kill_stale()
        try:
            self.job = _kill_on_exit_job()
        except Exception:
            self.job = None
        EMPTY_CFG.write_text("# empty on purpose: never pick up ~/.cloudflared/config.yml\n", encoding="utf-8")
        threading.Thread(target=self._run, name="tunnel", daemon=True).start()
        threading.Thread(target=self._watchdog, name="tunnel-watchdog", daemon=True).start()

    def _run(self) -> None:
        backoff = 5
        while not self.stopped:
            self.state, self.url = "starting", None
            try:
                self.proc = subprocess.Popen(
                    [str(EXE), "tunnel", "--no-autoupdate", "--config", str(EMPTY_CFG), "--url", f"http://127.0.0.1:{self.port}"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                PID_FILE.write_text(str(self.proc.pid))
                if self.job:
                    handle = ctypes.windll.kernel32.OpenProcess(0x1F0FFF, False, self.proc.pid)
                    ctypes.windll.kernel32.AssignProcessToJobObject(self.job, handle)
                    ctypes.windll.kernel32.CloseHandle(handle)
                for line in self.proc.stdout:
                    m = URL_RE.search(line)
                    if m and not self.url:
                        self.url, self.state = m.group(0), "connecting"
                        backoff = 5
                self.proc.wait()
            except Exception as exc:
                print("tunnel error:", exc, flush=True)
            if self.stopped:
                break
            self.state, self.url = f"restarting in {backoff} s", None
            time.sleep(backoff)
            backoff = min(300, backoff * 2)

    def _watchdog(self) -> None:
        http = httpx.Client(timeout=10, headers={"User-Agent": "local-voices-health"})
        fails, announced = 0, None
        while not self.stopped:
            time.sleep(15 if self.state == "connecting" else 60)
            url = self.url
            if not url:
                continue
            try:
                ok = http.get(url + "/__local/ping").text.strip() == "ok"
            except Exception:
                ok = False
            if ok:
                fails = 0
                if self.state == "connecting":
                    self.state = "up"
                if url != announced:
                    announced = url
                    try:
                        self.on_url(url)
                    except Exception as exc:
                        print("tunnel callback failed:", exc, flush=True)
                continue
            fails += 1
            # a fresh quick tunnel can take ~30 s to resolve; an established one failing 3x is dead
            if fails >= (8 if self.state == "connecting" else 3):
                print("Remote link stopped answering; restarting the tunnel", flush=True)
                fails = 0
                self.restarts += 1
                self._kill()

    def _kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def stop(self) -> None:
        self.stopped = True
        self.state, self.url = "off", None
        self._kill()
