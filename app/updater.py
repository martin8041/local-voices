"""Update packages, Slopscape-style: UPDATE-PACKAGE.json + payload/ folder.

Applying one (run by "Update Local Voices.bat" inside the extracted package):
  1. find the install (remembered by START.bat, or a folder picker), check it really is Local Voices
  2. check every payload file against the manifest (size + SHA-256) and the version range
  3. stop the running app cleanly (data/stop.request), back up every file it will replace
  4. copy, verify, record; on any error, put the old files back
  5. if Python packages changed, the next start finishes setup; then start the app again
Never touched: data/ (settings, Twitch login), runtime/, weights/, bin/. Voice folders are only added or
overwritten when the package carries them, never deleted.

"Restore previous version.bat" in the install folder undoes the most recent update.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from pathlib import Path

PROJECT = "local-voices"
PROTECTED = {"data", "runtime", "weights", "bin", ".updates", "dist"}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def vtuple(v: str) -> tuple[int, ...]:
    import re

    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3]) or (0,)


def safe_rel(rel: str) -> str:
    parts = rel.split("/")
    if not rel or "\\" in rel or any(p in ("", ".", "..") for p in parts) or ":" in rel:
        raise ValueError(f"unsafe path in update: {rel}")
    if parts[0].lower() in PROTECTED:  # NTFS ignores case: "Data/" is data/
        raise ValueError(f"update tries to touch protected data: {rel}")
    return rel


# ----- building (on the developer's PC) -----
def build(root: Path, version: str, out_dir: Path, with_voices: bool = False, minimum: str = "1.0.0", notes: str = "") -> Path:
    stage = out_dir / f"LocalVoices-update-{version}"
    if stage.exists():
        shutil.rmtree(stage)
    payload = stage / "payload"
    files = []
    include = ["app", "setup", "START.bat", "README.txt", "Restore previous version.bat"]
    if with_voices:
        include += ["voices", "sounds"]
    for item in include:
        src = root / item
        paths = [src] if src.is_file() else sorted(p for p in src.rglob("*") if p.is_file())
        for p in paths:
            rel = p.relative_to(root).as_posix()
            if "__pycache__" in rel or rel.endswith(".pyc") or rel == "setup/preset.json" or "/.conds-" in rel \
                    or rel.startswith(("voices/_", "app/web/.")) or rel.endswith(".tmp.wav"):
                continue
            dest = payload / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)
            files.append({"path": rel, "bytes": p.stat().st_size, "sha256": sha256(p)})
    (payload / "app" / "VERSION").write_text(version, encoding="utf-8")
    for f in files:
        if f["path"] == "app/VERSION":
            f.update(bytes=len(version.encode()), sha256=hashlib.sha256(version.encode()).hexdigest())
    manifest = {"format": 1, "project": PROJECT, "version": version, "minimumVersion": minimum, "notes": notes,
                "built": datetime.datetime.now().isoformat(timespec="seconds"), "files": files}
    (stage / "UPDATE-PACKAGE.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    shutil.copy2(root / "app" / "updater.py", stage / "apply_update.py")
    # One self-contained file: a short batch header + the whole package (zip, base64) after a marker line.
    # cmd stops at "exit /b", so it never reads the payload; Python finds the marker and unpacks it.
    import base64
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(stage.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(stage.parent).as_posix())
    payload = base64.b64encode(buf.getvalue()).decode()
    header = BAT_HEADER.replace("{VERSION}", version).replace("{NOTES}", notes.replace("%", "%%").replace("^", "")[:200])
    bat = out_dir / f"Update Local Voices {version}.bat"
    with open(bat, "wb") as fh:
        fh.write(header.replace("\n", "\r\n").encode("utf-8"))
        fh.write(b"\r\n::PAYLOAD::\r\n")
        for i in range(0, len(payload), 120):
            fh.write(payload[i:i + 120].encode() + b"\r\n")
    shutil.rmtree(stage)
    # also a zip holding just that file (some chat apps don't like sending .bat directly); double-clicking it
    # inside the zip works, because the file carries everything it needs
    zpath = out_dir / f"LocalVoices-update-{version}.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(bat, bat.name)
    return zpath


BAT_HEADER = r"""@echo off
setlocal
title Local Voices update {VERSION}
echo Local Voices update {VERSION}
echo {NOTES}
echo.
set "TARGET="
if exist "%LOCALAPPDATA%\LocalVoices\install.txt" set /p TARGET=<"%LOCALAPPDATA%\LocalVoices\install.txt"
if not defined TARGET goto nofind
if not exist "%TARGET%runtime\venv\Scripts\python.exe" goto nofind
"%TARGET%runtime\venv\Scripts\python.exe" -I -c "import base64,io,sys,tempfile,zipfile,runpy,pathlib; d=open(sys.argv[1],'rb').read(); i=d.rindex(b'::PAYLOAD::'); t=pathlib.Path(tempfile.mkdtemp(prefix='lv-update-')); zipfile.ZipFile(io.BytesIO(base64.b64decode(b''.join(d[i+11:].split())))).extractall(t); p=next(t.iterdir()); sys.argv=[str(p/'apply_update.py'),'apply',str(p),sys.argv[2]]; runpy.run_path(str(p/'apply_update.py'),run_name='__main__')" "%~f0" "%TARGET%."
echo.
pause
exit /b
:nofind
echo Couldn't find Local Voices on this PC. Start it once with START.bat, then run this update again.
pause
exit /b 1"""


# ----- applying (on the streamer's PC) -----
def pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes

    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return bool(ok) and code.value == 259  # STILL_ACTIVE


def port_open(port: int = int(os.environ.get("LV_PORT", "7861"))) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def stop_app(target: Path, log) -> bool:
    """Stop the copy running from `target` (not some other copy on this PC) and wait for it to exit."""
    pid_file = target / "data" / "server.pid"
    try:
        pid = int(pid_file.read_text().strip())
    except Exception:
        pid = None
    if pid is not None:
        if not pid_alive(pid):
            return False
        log("Stopping Local Voices...")
        (target / "data" / "stop.request").write_text("update", encoding="utf-8")
        for _ in range(120):
            if not pid_alive(pid):
                time.sleep(1.5)  # let it finish closing files
                return True
            time.sleep(0.5)
        raise RuntimeError("Local Voices didn't stop. Close its window, then run the update again. Nothing was changed.")
    # versions before 1.0.3 have no pid file: fall back to "something is on the port"
    if not port_open():
        return False
    log("Stopping Local Voices...")
    (target / "data").mkdir(exist_ok=True)
    (target / "data" / "stop.request").write_text("update", encoding="utf-8")
    for _ in range(120):
        if not port_open():
            time.sleep(1.5)  # let it finish closing files
            return True
        time.sleep(0.5)
    raise RuntimeError("Local Voices didn't stop. Close its window, then run the update again. Nothing was changed.")


def apply(package: Path, target: Path, log=print) -> None:
    package, target = package.resolve(), target.resolve()
    manifest = json.loads((package / "UPDATE-PACKAGE.json").read_text(encoding="utf-8"))
    if manifest.get("format") != 1 or manifest.get("project") != PROJECT:
        raise RuntimeError("This isn't a Local Voices update.")
    if not ((target / "START.bat").is_file() and (target / "app" / "server.py").is_file()):
        raise RuntimeError(f"{target} isn't a Local Voices folder.")
    current = (target / "app" / "VERSION").read_text().strip() if (target / "app" / "VERSION").exists() else "1.0.0"
    new = manifest["version"]
    if vtuple(current) < vtuple(manifest.get("minimumVersion", "0.0.0")):
        raise RuntimeError(f"This update needs version {manifest['minimumVersion']} or newer first (you have {current}).")
    log(f"Updating Local Voices {current} -> {new}")
    files = manifest["files"]
    # voices in a package only ADD voices; a voice that already exists keeps its own clip and settings
    existing_voices = {d.name.lower() for d in (target / "voices").iterdir()} if (target / "voices").exists() else set()
    files = [f for f in files if not (f["path"].startswith("voices/") and f["path"].split("/")[1].lower() in existing_voices)]
    # same for sounds: new ones are added; existing sounds and the user's sounds.json are never touched
    files = [f for f in files if not (f["path"].startswith("sounds/") and
                                      (f["path"] == "sounds/sounds.json" or (target / f["path"]).exists()))]
    for f in files:  # verify everything before touching anything
        src = package / "payload" / safe_rel(f["path"])
        if not src.is_file() or src.stat().st_size != f["bytes"] or sha256(src) != f["sha256"]:
            raise RuntimeError(f"The update is damaged ({f['path']}). Download it again. Nothing was changed.")
    setup_changed = any(
        f["path"] in ("setup/requirements.txt", "setup/constraints.txt", "setup/setup.ps1") and
        (not (target / f["path"]).exists() or sha256(target / f["path"]) != f["sha256"]) for f in files)
    stop_app(target, log)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = target / ".updates" / "backups" / f"{stamp}-{current}-to-{new}"
    record = {"from": current, "to": new, "at": stamp, "status": "applying", "files": []}
    (backup / "code").mkdir(parents=True, exist_ok=True)
    for f in files:
        dest = target / f["path"]
        existed = dest.exists()
        if existed:
            (backup / "code" / f["path"]).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, backup / "code" / f["path"])
        record["files"].append({"path": f["path"], "existed": existed})
    (backup / "record.json").write_text(json.dumps(record, indent=1), encoding="utf-8")
    try:
        for f in files:
            dest = target / f["path"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".new")
            shutil.copy2(package / "payload" / f["path"], tmp)
            os.replace(tmp, dest)
        bad = [f["path"] for f in files if sha256(target / f["path"]) != f["sha256"]]
        if bad:
            raise RuntimeError(f"files didn't verify after copying: {bad[:3]}")
    except Exception as exc:
        log(f"Update failed ({exc}); putting the previous version back...")
        restore(target, backup, log)
        raise RuntimeError("The update failed and the previous version was restored.") from exc
    record["status"] = "done"
    (backup / "record.json").write_text(json.dumps(record, indent=1), encoding="utf-8")
    for old in sorted((target / ".updates" / "backups").glob("*"))[:-5]:  # keep the last 5 backups
        shutil.rmtree(old, ignore_errors=True)
    if setup_changed:
        (target / "runtime").mkdir(exist_ok=True)
        (target / "runtime" / "needs-setup").write_text(new, encoding="utf-8")
        log("New packages are needed; they install on the next start (a minute or two).")
    log(f"Updated to {new}. A backup of the old files is in {backup.relative_to(target)}.")
    if manifest.get("notes"):
        log("What's new: " + manifest["notes"])
    log("Starting Local Voices...")
    subprocess.Popen(["cmd", "/c", "start", "", str(target / "START.bat")], cwd=str(target))


def restore(target: Path, backup: Path | None = None, log=print) -> None:
    target = target.resolve()
    if backup is None:
        backups = sorted((target / ".updates" / "backups").glob("*"))
        if not backups:
            raise RuntimeError("There's no earlier version to go back to.")
        backup = backups[-1]
    record = json.loads((backup / "record.json").read_text(encoding="utf-8"))
    if record.get("status") == "restored":
        raise RuntimeError("The last update was already undone.")
    stop_app(target, log)
    for f in record["files"]:
        dest = target / safe_rel(f["path"])
        if f["existed"]:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup / "code" / f["path"], dest)
        elif dest.exists():
            dest.unlink()
    record["status"] = "restored"
    (backup / "record.json").write_text(json.dumps(record, indent=1), encoding="utf-8")
    log(f"Restored version {record['from']}.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if cmd == "apply":
            apply(Path(sys.argv[2]), Path(sys.argv[3]))
        elif cmd == "restore":
            restore(Path(sys.argv[2]))
            subprocess.Popen(["cmd", "/c", "start", "", str(Path(sys.argv[2]) / "START.bat")], cwd=sys.argv[2])
        elif cmd == "build":
            root = Path(__file__).resolve().parents[1]
            print(build(root, sys.argv[2], root / "dist", with_voices="--voices" in sys.argv,
                        notes=next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--notes=")), "")))
        else:
            print("usage: updater.py build <version> [--voices] [--notes=...] | apply <package> <target> | restore <target>")
    except Exception as exc:
        print("\n" + str(exc))
        sys.exit(1)
