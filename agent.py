#!/usr/bin/env python3
"""
Video Downloader Agent – läuft auf dem Laptop zu Hause.

Der Agent holt sich seine Aufträge vom Server (Render) und lädt die Videos
über die eigene Wohn-IP herunter. Danach lädt er die fertige Datei wieder
zum Server hoch, damit Besucher sie von der Website herunterladen können.

Wichtig:
  * Es werden ausschließlich eigene Ordner benutzt:
      %APPDATA%\\VideoDownloaderAgent
      %LOCALAPPDATA%\\VideoDownloaderAgent
  * Private Dateien des Laptops werden weder gelesen noch verändert.
  * Kein offener Port, keine Portweiterleitung – alles läuft über
    ausgehende HTTPS-Verbindungen.

Starten: VideoDownloaderAgent.exe doppelklicken. Fertig.
"""

from __future__ import annotations

import ctypes
import http.client
import json
import os
import platform
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

APP_NAME = "VideoDownloaderAgent"
VERSION = "1.0.0"

# Diese beiden Werte sind fest eingebaut, damit auf dem Laptop nichts
# eingerichtet werden muss. Sie können in der config.json überschrieben werden.
API_BASE_DEFAULT = "https://video-downloader-tool-fqmt.onrender.com"
AGENT_TOKEN_DEFAULT = "27e6df947feea41d49279fb41694794a387e024014ca9fc9"

POLL_INTERVAL = 2.0          # Sekunden zwischen zwei Statusabfragen
PROGRESS_INTERVAL = 1.5      # Sekunden zwischen zwei Fortschrittsmeldungen
TOOL_UPDATE_DAYS = 7         # yt-dlp nach so vielen Tagen aktualisieren
MAX_UPLOAD_RETRIES = 3

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

CONVERT_MARKERS = (
    "[ExtractAudio]",
    "[Merger]",
    "[VideoRemuxer]",
    "[VideoConvertor]",
    "[FixupM4a]",
    "[FixupM3u8]",
)

AUDIO_FORMATS = {
    "mp3": ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0"],
    "m4a": ["-f", "bestaudio[ext=m4a]/bestaudio/best", "-x", "--audio-format", "m4a"],
    "wav": ["-f", "bestaudio/best", "-x", "--audio-format", "wav"],
    "flac": ["-f", "bestaudio/best", "-x", "--audio-format", "flac", "--audio-quality", "0"],
}
MP4_HEIGHTS = {"best", "2160", "1440", "1080", "720", "480", "360"}


# --------------------------------------------------------------------------
# Pfade
# --------------------------------------------------------------------------

def _base_dirs() -> tuple[Path, Path, Path, Path, Path]:
    """Liefert (config, data, tools, work, logs)."""
    override = os.environ.get("VDT_HOME", "").strip()
    if override:
        base = Path(override).expanduser()
        config = base / "config"
        data = base / "data"
        tools = base / "tools"
        work = base / "work"
        logs = base / "logs"
    else:
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        config = appdata / APP_NAME
        data = local / APP_NAME
        tools = data / "tools"
        work = data / "work"
        logs = data / "logs"

    override_tools = os.environ.get("VDT_TOOLS_DIR", "").strip()
    if override_tools:
        tools = Path(override_tools).expanduser()
    return config, data, tools, work, logs


CONFIG_DIR, DATA_DIR, TOOLS_DIR, WORK_DIR, LOG_DIR = _base_dirs()
CONFIG_FILE = CONFIG_DIR / "config.json"
LOG_FILE = LOG_DIR / "agent.log"

_LOG_LOCK = threading.Lock()
_LOG_STARTED = False


def log(message: str, level: str = "INFO") -> None:
    """Schreibt in die Konsole und in eine rotierende Logdatei."""
    global _LOG_STARTED
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    with _LOG_LOCK:
        try:
            print(line, flush=True)
        except Exception:
            pass
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            if LOG_FILE.is_file() and LOG_FILE.stat().st_size > 2 * 1024 * 1024:
                backup = LOG_FILE.with_suffix(".old.log")
                try:
                    backup.unlink(missing_ok=True)
                except OSError:
                    pass
                try:
                    LOG_FILE.replace(backup)
                except OSError:
                    pass
            with LOG_FILE.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            _LOG_STARTED = True
        except Exception:
            pass


def log_error(message: str) -> None:
    log(f"FEHLER: {message}")


# --------------------------------------------------------------------------
# Konfiguration
# --------------------------------------------------------------------------

def load_config() -> dict:
    cfg: dict[str, object] = {
        "api_base": API_BASE_DEFAULT,
        "agent_token": AGENT_TOKEN_DEFAULT,
        "cookies_file": "",
        "proxy": "",
        "autostart": True,
        "poll_interval": POLL_INTERVAL,
    }

    if CONFIG_FILE.is_file():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in cfg:
                    value = data.get(key)
                    if value not in (None, ""):
                        cfg[key] = value
        except Exception as exc:  # noqa: BLE001
            log(f"Konfiguration konnte nicht gelesen werden ({exc}) – nutze Standardwerte.")

    # Umgebungsvariablen haben Vorrang (praktisch für Tests).
    env_map = {
        "VDT_API_BASE": "api_base",
        "VDT_AGENT_TOKEN": "agent_token",
        "VDT_COOKIES": "cookies_file",
        "VDT_PROXY": "proxy",
    }
    for env_name, key in env_map.items():
        value = os.environ.get(env_name, "").strip()
        if value:
            cfg[key] = value
    if os.environ.get("VDT_NO_AUTOSTART", "").strip() in ("1", "true", "yes"):
        cfg["autostart"] = False
    try:
        cfg["poll_interval"] = float(os.environ.get("VDT_POLL_INTERVAL") or cfg["poll_interval"])
    except (TypeError, ValueError):
        cfg["poll_interval"] = POLL_INTERVAL

    cfg["api_base"] = str(cfg["api_base"]).rstrip("/")
    cfg["agent_token"] = str(cfg["agent_token"]).strip()

    # Beim ersten Start eine sichtbare, editierbare Konfiguration anlegen.
    if not CONFIG_FILE.is_file():
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_text(
                json.dumps(
                    {
                        "api_base": cfg["api_base"],
                        "agent_token": cfg["agent_token"],
                        "cookies_file": "",
                        "proxy": "",
                        "autostart": True,
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

    return cfg


# --------------------------------------------------------------------------
# Hilfsfunktionen
# --------------------------------------------------------------------------

def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"


def human_time(seconds: int) -> str:
    seconds = max(0, int(seconds))
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes}:{sec:02d}"


def format_args(fmt: str, quality: str) -> list[str]:
    if fmt != "mp4":
        return list(AUDIO_FORMATS.get(fmt, AUDIO_FORMATS["mp3"]))
    if quality not in MP4_HEIGHTS:
        quality = "best"
    if quality == "best":
        selection = ["-f", "bv*+ba/b", "-S", "ext:mp4:m4a"]
    else:
        height = int(quality)
        selection = [
            "-f",
            f"bv*[height<={height}]+ba/b[height<={height}]/b",
            "-S",
            f"res:{height},ext:mp4:m4a",
        ]
    return selection + ["--merge-output-format", "mp4", "--remux-video", "mp4"]


def pick_output_file(folder: Path) -> Path | None:
    files = [
        p
        for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() not in {".part", ".ytdl", ".temp", ".tmp"}
    ]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_size)


def no_window_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def run_quiet(cmd: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=no_window_flags(),
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return -1, str(exc)


# --------------------------------------------------------------------------
# Fehler-Typen
# --------------------------------------------------------------------------

class AgentError(Exception):
    """Allgemeiner Fehler, der dem Server gemeldet werden kann."""


class JobGone(AgentError):
    """Der Server kennt den Auftrag nicht mehr (z. B. abgebrochen oder neu gestartet)."""


class UploadRejected(AgentError):
    """Der Server hat die Datei abgelehnt (zu groß, abgebrochen, …)."""


# --------------------------------------------------------------------------
# Werkzeuge (yt-dlp, ffmpeg, deno)
# --------------------------------------------------------------------------

YTDLP_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
DENO_URL = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip"
FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"


def _download(url: str, target: Path, label: str, timeout: int = 120) -> None:
    """Lädt eine Datei mit Fortschrittsanzeige und atomarem Ersetzen."""
    part = target.with_name(target.name + ".part")
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
            )
        },
    )
    log(f"  Lade {label} herunter …")
    with urllib.request.urlopen(request, timeout=timeout) as response, part.open("wb") as fh:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        last_bucket = -1
        while True:
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            fh.write(chunk)
            done += len(chunk)
            if total:
                bucket = int(done * 100 / total) // 10
                if bucket != last_bucket:
                    last_bucket = bucket
                    log(f"    {label}: {bucket * 10}% ({human_size(done)} / {human_size(total)})")
    if not part.is_file() or part.stat().st_size == 0:
        part.unlink(missing_ok=True)
        raise AgentError(f"{label}: Download war leer.")
    part.replace(target)
    log(f"  {label}: fertig ({human_size(target.stat().st_size)}).")


def _download_with_retries(url: str, target: Path, label: str, attempts: int = 3) -> bool:
    for attempt in range(1, attempts + 1):
        try:
            _download(url, target, label)
            return True
        except Exception as exc:  # noqa: BLE001
            target.with_name(target.name + ".part").unlink(missing_ok=True)
            log(f"  {label}: Versuch {attempt}/{attempts} fehlgeschlagen ({exc}).")
            if attempt < attempts:
                time.sleep(3 * attempt)
    return False


def _extract_from_zip(zip_path: Path, wanted: set[str], target_dir: Path) -> list[Path]:
    """Holt bestimmte Dateien (nach Dateiname) aus einem ZIP."""
    target_dir.mkdir(parents=True, exist_ok=True)
    found: list[Path] = []
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            name = PurePosixPath(info.filename).name.lower()
            if name in wanted and not info.is_dir():
                destination = target_dir / PurePosixPath(info.filename).name
                with archive.open(info) as src, destination.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                found.append(destination)
    return found


class Tools:
    """Verwaltet yt-dlp, ffmpeg und deno im eigenen Werkzeugordner."""

    def __init__(self, no_bootstrap: bool = False) -> None:
        self.dir = TOOLS_DIR
        self.no_bootstrap = no_bootstrap
        self.ytdlp = self.dir / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp")
        self.ffmpeg = self.dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        self.deno = self.dir / ("deno.exe" if os.name == "nt" else "deno")
        self.ytdlp_version = ""
        self.deno_version = ""
        self.ffmpeg_version = ""
        self.ready = False

    # -- Prüfungen ---------------------------------------------------------

    def _versions(self) -> None:
        if self.ytdlp.is_file():
            code, out = run_quiet([str(self.ytdlp), "--version"], timeout=30)
            if code == 0 and out.strip():
                self.ytdlp_version = out.strip().splitlines()[0].strip()
        if self.deno.is_file():
            code, out = run_quiet([str(self.deno), "--version"], timeout=30)
            if code == 0 and out.strip():
                self.deno_version = out.strip().splitlines()[0].strip()
        if self.ffmpeg.is_file():
            code, out = run_quiet([str(self.ffmpeg), "-version"], timeout=30)
            if code == 0 and out.strip():
                self.ffmpeg_version = out.strip().splitlines()[0].strip()

    def ensure(self, force_update: bool = False) -> bool:
        """Sorgt dafür, dass alle Werkzeuge vorhanden sind."""
        self.dir.mkdir(parents=True, exist_ok=True)
        self._versions()

        if self.no_bootstrap:
            self.ready = self.ytdlp.is_file()
            self._versions()
            return self.ready

        stamp = self.dir / "yt-dlp.stamp"
        needs_ytdlp = not self.ytdlp.is_file()
        if not needs_ytdlp and force_update:
            needs_ytdlp = True
        if not needs_ytdlp and stamp.is_file():
            try:
                age_days = (time.time() - float(stamp.read_text(encoding="utf-8").strip())) / 86400
                needs_ytdlp = age_days > TOOL_UPDATE_DAYS
            except (ValueError, OSError):
                needs_ytdlp = True
        if needs_ytdlp:
            old = self.ytdlp.with_name(self.ytdlp.name + ".old")
            if self.ytdlp.is_file():
                try:
                    self.ytdlp.replace(old)
                except OSError:
                    old = None
            if _download_with_retries(YTDLP_URL, self.ytdlp, "yt-dlp"):
                stamp.write_text(str(int(time.time())), encoding="utf-8")
                if old:
                    old.unlink(missing_ok=True)
            elif old and old.is_file() and not self.ytdlp.is_file():
                old.replace(self.ytdlp)  # alte Version behalten

        if not self.deno.is_file():
            archive = self.dir / "deno.zip"
            if _download_with_retries(DENO_URL, archive, "deno"):
                try:
                    _extract_from_zip(archive, {"deno.exe", "deno"}, self.dir)
                except Exception as exc:  # noqa: BLE001
                    log(f"  deno: Entpacken fehlgeschlagen ({exc}).")
                archive.unlink(missing_ok=True)

        if not self.ffmpeg.is_file():
            archive = self.dir / "ffmpeg.zip"
            if _download_with_retries(FFMPEG_URL, archive, "ffmpeg", attempts=2):
                try:
                    _extract_from_zip(archive, {"ffmpeg.exe", "ffprobe.exe", "ffmpeg", "ffprobe"}, self.dir)
                except Exception as exc:  # noqa: BLE001
                    log(f"  ffmpeg: Entpacken fehlgeschlagen ({exc}).")
                archive.unlink(missing_ok=True)

        self._versions()
        self.ready = self.ytdlp.is_file()
        return self.ready


# --------------------------------------------------------------------------
# Auftrag (Download + Upload)
# --------------------------------------------------------------------------

class JobRunner(threading.Thread):
    def __init__(self, agent: "Agent", job: dict) -> None:
        super().__init__(daemon=True, name=f"job-{job.get('id', '')[:8]}")
        self.agent = agent
        self.job = job
        self.canceled = threading.Event()
        self.proc: subprocess.Popen | None = None
        self.phase = "download"
        self.progress = 0.0
        self.filename: str | None = None
        self.final_path: Path | None = None
        self.last_sent = 0.0
        self.last_value: tuple[str, float, str | None] | None = None

    # -- Steuerung ---------------------------------------------------------

    def cancel(self) -> None:
        self.canceled.set()
        self.kill_process()

    def kill_process(self) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=15,
                    creationflags=no_window_flags(),
                )
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    # -- Kommando ----------------------------------------------------------

    def build_command(self, out_dir: Path) -> list[str]:
        job = self.job
        tools = self.agent.tools
        cmd = [
            str(tools.ytdlp),
            "--no-playlist",
            "--newline",
            "--no-mtime",
            "--socket-timeout",
            "20",
            "--retries",
            "5",
            "--fragment-retries",
            "5",
            "--max-filesize",
            str(job.get("max_file_size") or "300M"),
            "--progress-template",
            "download:%(progress._percent_str)s",
            "--print",
            "after_move:filepath:%(filepath)s",
            "--paths",
            str(out_dir),
            "--output",
            "%(title).120B [%(id)s].%(ext)s",
            "--no-simulate",
        ]
        if tools.ffmpeg.is_file():
            cmd += ["--ffmpeg-location", str(tools.dir)]
        if tools.deno.is_file():
            cmd += ["--js-runtimes", "deno"]
        cookies = str(self.agent.cfg.get("cookies_file") or "").strip()
        if cookies and Path(cookies).is_file():
            cmd += ["--cookies", cookies]
        proxy = str(self.agent.cfg.get("proxy") or "").strip()
        if proxy:
            cmd += ["--proxy", proxy]
        cmd += format_args(str(job.get("format") or "mp4"), str(job.get("quality") or "best"))
        cmd += ["--", str(job.get("url") or "")]
        return cmd

    # -- Ausführung --------------------------------------------------------

    def run(self) -> None:
        job_id = str(self.job.get("id") or "")
        try:
            self._run(job_id)
        except JobGone:
            log(f"Auftrag {job_id[:8]}: vom Server entfernt – breche ab.")
        except UploadRejected as exc:
            log(f"Auftrag {job_id[:8]}: {exc}")
            self.agent.post_fail(job_id, str(exc))
        except Exception as exc:  # noqa: BLE001
            log_error(f"Auftrag {job_id[:8]} fehlgeschlagen: {exc}")
            self.agent.post_fail(job_id, f"{type(exc).__name__}: {exc}")
        finally:
            self.kill_process()
            self.agent.runner = None
            self.agent.cleanup_job_dir(job_id)

    def _run(self, job_id: str) -> None:
        job = self.job
        out_dir = WORK_DIR / job_id
        shutil.rmtree(out_dir, ignore_errors=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        log(
            f"Auftrag {job_id[:8]}: starte {job.get('format')} "
            f"({job.get('quality')}) – {str(job.get('url'))[:100]}"
        )
        cmd = self.build_command(out_dir)

        env = os.environ.copy()
        env["PATH"] = str(self.agent.tools.dir) + os.pathsep + env.get("PATH", "")
        env["PYTHONIOENCODING"] = "utf-8"

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=str(out_dir),
            env=env,
            creationflags=no_window_flags(),
        )
        self.proc = proc

        lines: queue.Queue[str | None] = queue.Queue()

        def reader() -> None:
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    lines.put(raw)
            finally:
                lines.put(None)

        threading.Thread(target=reader, daemon=True).start()

        last_lines: list[str] = []
        while True:
            if self.canceled.is_set():
                self.kill_process()
                break
            try:
                raw = lines.get(timeout=0.5)
            except queue.Empty:
                self.send_progress(force=False)
                continue
            if raw is None:
                break
            line = ANSI_RE.sub("", raw).strip()
            if not line:
                continue
            self.handle_line(line)
            last_lines.append(line)
            if len(last_lines) > 40:
                last_lines.pop(0)
            self.send_progress(force=False)

        returncode = proc.wait()
        self.proc = None

        if self.canceled.is_set():
            log(f"Auftrag {job_id[:8]}: abgebrochen.")
            self.agent.post_fail(job_id, "Der Download wurde abgebrochen.", canceled=True)
            return

        if returncode != 0:
            errors = [ln for ln in last_lines if "ERROR:" in ln]
            message = errors[-1] if errors else (last_lines[-1] if last_lines else "")
            message = message.replace("ERROR:", "", 1).strip() or f"yt-dlp endete mit Code {returncode}."
            log(f"Auftrag {job_id[:8]}: Fehler – {message[:200]}")
            self.agent.post_fail(job_id, message)
            return

        path = self.final_path if self.final_path and self.final_path.is_file() else pick_output_file(out_dir)
        if path is None:
            self.agent.post_fail(job_id, "Es wurde keine Datei erzeugt.")
            return

        size = path.stat().st_size
        max_bytes = int(job.get("max_bytes") or 0)
        if max_bytes and size > max_bytes:
            raise UploadRejected(
                f"Die Datei ist {human_size(size)} groß, erlaubt sind "
                f"{human_size(max_bytes)}. Bitte eine kleinere Qualität wählen."
            )

        self.phase = "upload"
        self.progress = 100.0
        self.filename = path.name
        self.send_progress(force=True)
        log(f"Auftrag {job_id[:8]}: lade {path.name} ({human_size(size)}) zum Server hoch …")
        self.agent.upload_file(job_id, path)
        log(f"Auftrag {job_id[:8]}: fertig.")

    def handle_line(self, line: str) -> None:
        if line.startswith("download:"):
            match = re.search(r"([\d.]+)\s*%", line)
            if match:
                try:
                    self.progress = max(0.0, min(100.0, float(match.group(1))))
                except ValueError:
                    pass
            self.phase = "download"
            return
        if line.startswith("[download] Destination:"):
            self.filename = line.split("Destination:", 1)[1].strip().rsplit(os.sep, 1)[-1]
            self.filename = Path(self.filename).name
            return
        if line.startswith("after_move:filepath:"):
            raw = line[len("after_move:filepath:"):].strip()
            self.final_path = Path(raw)
            self.filename = self.final_path.name
            return
        if any(marker in line for marker in CONVERT_MARKERS):
            self.phase = "convert"
            self.progress = 100.0
            return
        if "ERROR:" in line:
            log(f"  yt-dlp: {line[:200]}")

    def send_progress(self, force: bool) -> None:
        now = time.monotonic()
        value = (self.phase, round(self.progress, 1), self.filename)
        if not force:
            if value == self.last_value and now - self.last_sent < 5.0:
                return
            if now - self.last_sent < PROGRESS_INTERVAL:
                return
        self.last_sent = now
        self.last_value = value
        try:
            response = self.agent.post_progress(
                str(self.job.get("id") or ""),
                {"phase": self.phase, "progress": self.progress, "filename": self.filename},
            )
        except JobGone:
            self.canceled.set()
            self.kill_process()
            raise
        except AgentError as exc:
            log(f"  Fortschritt konnte nicht gemeldet werden: {exc}")
            return
        if response.get("canceled"):
            log("  Auftrag wurde auf der Website abgebrochen.")
            self.canceled.set()
            self.kill_process()


# --------------------------------------------------------------------------
# Agent
# --------------------------------------------------------------------------

class Agent:
    def __init__(self, cfg: dict, tools: Tools) -> None:
        self.cfg = cfg
        self.tools = tools
        self.api = str(cfg["api_base"]).rstrip("/")
        self.token = str(cfg["agent_token"])
        self.poll_interval = max(1.0, float(cfg.get("poll_interval") or POLL_INTERVAL))
        self.state = "running"
        self.message = ""
        self.schedule: dict | None = None
        self.pending_done: str | None = None
        self.pending_done_at = 0.0
        self.runner: JobRunner | None = None
        self.quit = threading.Event()
        self.started = time.time()
        self.last_poll_ok = 0.0
        self.last_error_log = 0.0
        self.last_heartbeat = 0.0
        self.report_lock = threading.Lock()

    # -- HTTP --------------------------------------------------------------

    def _post_json(self, path: str, payload: dict, timeout: float = 30) -> tuple[int, dict]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.api + path,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "X-Agent-Token": self.token,
                "User-Agent": f"{APP_NAME}/{VERSION}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                return response.status, json.loads(raw.decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {"error": raw[:300]}
            return exc.code, data

    def status_payload(self) -> dict:
        payload = {
            "hostname": socket.gethostname(),
            "version": VERSION,
            "state": self.state,
            "ytdlp_version": self.tools.ytdlp_version or None,
            "platform": f"{platform.system()} {platform.release()}",
            "message": self.message[:160],
        }
        if self.pending_done:
            if time.monotonic() - self.pending_done_at > 60:
                # Der Server hat die Bestätigung nie erhalten (z. B. Neustart von Render).
                self.pending_done = None
            else:
                payload["schedule_done"] = self.pending_done
        return payload
    def poll(self) -> dict:
        status, data = self._post_json("/api/agent/poll", self.status_payload(), timeout=75)
        if status == 401:
            raise AgentError("Agent-Token ist ungültig. Bitte config.json prüfen.")
        if status == 503:
            raise AgentError(str(data.get("error") or "Der Server ist nicht für den Agent eingerichtet."))
        if status != 200:
            raise AgentError(f"Server antwortet mit HTTP {status}: {data.get('error') or ''}")
        return data

    def report_state(self) -> None:
        with self.report_lock:
            try:
                status, data = self._post_json("/api/agent/state", self.status_payload(), timeout=25)
                if status == 200:
                    self._after_report(data.get("status") or {})
            except Exception as exc:  # noqa: BLE001
                log(f"Statusmeldung fehlgeschlagen: {exc}")

    def post_progress(self, job_id: str, payload: dict) -> dict:
        status, data = self._post_json(f"/api/agent/job/{job_id}/progress", payload, timeout=20)
        if status == 404:
            raise JobGone("Auftrag nicht mehr vorhanden.")
        if status == 401:
            raise AgentError("Agent-Token ist ungültig.")
        if status != 200:
            raise AgentError(f"HTTP {status}: {data.get('error') or ''}")
        return data

    def post_fail(self, job_id: str, message: str, canceled: bool = False) -> None:
        try:
            self._post_json(
                f"/api/agent/job/{job_id}/fail",
                {"error": (message or "Unbekannter Fehler.")[:1500], "canceled": bool(canceled)},
                timeout=25,
            )
        except Exception as exc:  # noqa: BLE001
            log(f"Fehlermeldung konnte nicht gesendet werden: {exc}")

    def upload_file(self, job_id: str, path: Path) -> None:
        """Lädt die fertige Datei gestreamt zum Server (ohne sie in den RAM zu laden)."""
        size = path.stat().st_size
        name = urllib.parse.quote(path.name, safe="")
        parsed = urllib.parse.urlparse(self.api)
        connection_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        host = parsed.hostname or ""
        port = parsed.port

        for attempt in range(1, MAX_UPLOAD_RETRIES + 1):
            connection = connection_cls(host, port, timeout=180)
            try:
                connection.putrequest("POST", f"/api/agent/job/{job_id}/upload", skip_accept_encoding=True)
                connection.putheader("X-Agent-Token", self.token)
                connection.putheader("X-Filename", name)
                connection.putheader("Content-Type", "application/octet-stream")
                connection.putheader("Content-Length", str(size))
                connection.putheader("User-Agent", f"{APP_NAME}/{VERSION}")
                connection.endheaders()

                sent = 0
                last_bucket = -1
                with path.open("rb") as fh:
                    while True:
                        if self.quit.is_set():
                            raise UploadRejected("Agent wird beendet.")
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        connection.send(chunk)
                        sent += len(chunk)
                        bucket = int(sent * 100 / size) // 10 if size else 0
                        if bucket != last_bucket:
                            last_bucket = bucket
                            log(f"    Upload: {bucket * 10}% ({human_size(sent)} / {human_size(size)})")

                response = connection.getresponse()
                raw = response.read().decode("utf-8", "replace")
                if response.status == 200:
                    return
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    data = {"error": raw[:200]}
                message = str(data.get("error") or f"HTTP {response.status}")
                if response.status in (400, 404, 409, 413):
                    raise UploadRejected(message)
                raise AgentError(message)
            except UploadRejected:
                raise
            except (OSError, http.client.HTTPException) as exc:
                if attempt >= MAX_UPLOAD_RETRIES:
                    raise AgentError(f"Upload fehlgeschlagen: {exc}") from exc
                log(f"  Upload: Versuch {attempt}/{MAX_UPLOAD_RETRIES} fehlgeschlagen ({exc}) – neuer Versuch …")
                time.sleep(2 * attempt)
            finally:
                try:
                    connection.close()
                except Exception:
                    pass

    # -- Zeitplan ----------------------------------------------------------

    def _after_report(self, status: dict) -> None:
        """Wird nach jeder Statusmeldung aufgerufen (Bestätigung des Zeitplans)."""
        if self.pending_done and not status.get("schedule"):
            self.pending_done = None
            self.schedule = None

    def apply_schedule(self, schedule: dict | None) -> None:
        if not schedule or not schedule.get("id"):
            if self.pending_done:
                # Server hat den Abschluss bestätigt.
                self.pending_done = None
            elif self.schedule and not self.schedule.get("done"):
                log("Geplante Aktion wurde abgebrochen.")
            self.schedule = None
            return

        if self.pending_done == schedule.get("id"):
            # Noch nicht bestätigt – weiter melden, aber nicht erneut ausführen.
            return

        # Ein neuer Plan ersetzt den alten (der alte gilt damit als erledigt).
        self.pending_done = None
        current = self.schedule
        if current and current.get("id") == schedule.get("id"):
            # Gleicher Plan: Restzeit aktuell halten.
            if not current.get("done"):
                current["deadline"] = time.monotonic() + max(0, int(schedule.get("seconds_left") or 0))
            return

        seconds = max(0, int(schedule.get("seconds_left") or 0))
        self.schedule = {
            "id": str(schedule["id"]),
            "action": str(schedule.get("action") or ""),
            "message": str(schedule.get("message") or ""),
            "deadline": time.monotonic() + seconds,
            "done": False,
        }
        action = self.schedule["action"]
        label = {
            "shutdown": "Ausschalten",
            "restart": "Neustart",
            "start": "Starten",
            "poweroff": "Herunterfahren",
            "reboot": "Neu starten (PC)",
        }.get(action, action)
        note = f' – Nachricht: "{self.schedule["message"]}"' if self.schedule["message"] else ""
        log(f"Geplant: {label} in {human_time(seconds)}{note}")

    def execute_due_schedule(self) -> None:
        schedule = self.schedule
        if not schedule or schedule.get("done"):
            return
        if time.monotonic() < float(schedule["deadline"]):
            return
        schedule["done"] = True
        action = schedule["action"]
        message = schedule["message"]
        self.pending_done = schedule["id"]
        self.pending_done_at = time.monotonic()
        log(f"Führe aus: {action}" + (f' – "{message}"' if message else ""))

        if self.runner is not None:
            self.runner.cancel()
            self.runner.join(timeout=20)

        if action == "start":
            self.state = "running"
            self.message = f"Server gestartet. {message}".strip()
            self.report_state()
            return

        if action == "shutdown":
            self.state = "stopped"
            self.message = message or "Server ausgeschaltet."
            self.report_state()
            return

        if action == "restart":
            self.state = "restarting"
            self.message = message or "Server wird neu gestartet."
            self.report_state()
            threading.Thread(target=self._restart_later, daemon=True).start()
            return

        if action == "poweroff":
            self.state = "powering_off"
            self.message = message or "Laptop wird heruntergefahren."
            self.report_state()
            threading.Thread(target=self._os_power, args=("poweroff", message), daemon=True).start()
            return

        if action == "reboot":
            self.state = "restarting"
            self.message = message or "Laptop wird neu gestartet."
            self.report_state()
            threading.Thread(target=self._os_power, args=("reboot", message), daemon=True).start()
            return

        log(f"Unbekannte Aktion: {action}")
        self.pending_done = None
        self.schedule = None

    def _restart_later(self) -> None:
        time.sleep(3)
        if self.state == "restarting":
            self.state = "running"
            self.message = "Server läuft wieder."
            log("Neustart abgeschlossen – Server läuft wieder.")
            self.report_state()

    def _os_power(self, action: str, message: str) -> None:
        """Fährt den Laptop wirklich herunter oder startet ihn neu."""
        # Genug Zeit, damit die Website die Meldung noch erhält.
        time.sleep(6)
        if os.name != "nt":
            log("Herunterfahren wird nur unter Windows unterstützt.")
            self.state = "running"
            self.report_state()
            return
        seconds = 20
        comment = (message or ("Herunterfahren" if action == "poweroff" else "Neustart"))[:200]
        flag = "/s" if action == "poweroff" else "/r"
        cmd = ["shutdown", flag, "/t", str(seconds), "/c", comment]
        code, out = run_quiet(cmd, timeout=30)
        if code == 0:
            log(
                f"Windows wird in {seconds} Sekunden "
                f"{'heruntergefahren' if action == 'poweroff' else 'neu gestartet'}. "
                "Der Agent beendet sich damit."
            )
            if action == "reboot":
                log("Nach dem Neustart startet der Agent automatisch wieder (Autostart).")
            else:
                log("Hinweis: Nach dem Herunterfahren kann der Laptop nicht aus der Ferne gestartet werden.")
            self.quit.set()
        else:
            log_error(f"Herunterfahren/Neustart konnte nicht ausgelöst werden: {out.strip()[:200]}")
            self.state = "running"
            self.message = "Herunterfahren ist fehlgeschlagen."
            self.report_state()

    # -- Aufträge ----------------------------------------------------------

    def start_job(self, job: dict) -> None:
        if self.runner is not None:
            return
        runner = JobRunner(self, job)
        self.runner = runner
        runner.start()

    def cleanup_job_dir(self, job_id: str) -> None:
        if not job_id:
            return
        folder = WORK_DIR / job_id
        try:
            if folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)
        except Exception:
            pass

    # -- Hauptschleife -----------------------------------------------------

    def run(self) -> None:
        log(f"Agent {VERSION} startet.")
        log(f"  Server:  {self.api}")
        log(f"  Ordner:  {DATA_DIR}")
        log(f"  Werkzeuge: {self.tools.dir}")

        if not self.tools.ensure():
            log_error(
                "yt-dlp fehlt und konnte nicht heruntergeladen werden. "
                "Bitte Internetverbindung prüfen – der Agent versucht es weiter."
            )

        self.state = "running"
        self.message = "Agent gestartet."
        delay = self.poll_interval
        last_tool_check = time.monotonic()

        while not self.quit.is_set():
            # Werkzeuge regelmäßig prüfen/aktualisieren.
            if time.monotonic() - last_tool_check > 300:
                last_tool_check = time.monotonic()
                if not self.tools.ytdlp.is_file():
                    self.tools.ensure()

            try:
                data = self.poll()
            except Exception as exc:  # noqa: BLE001
                now = time.monotonic()
                if now - self.last_error_log > 30:
                    self.last_error_log = now
                    log(f"Server nicht erreichbar: {exc}")
                self.quit.wait(min(delay, 30))
                delay = min(delay * 1.5, 30)
                continue

            delay = self.poll_interval
            self.last_poll_ok = time.time()

            self.apply_schedule(data.get("schedule"))
            self.execute_due_schedule()

            job = data.get("job")
            if job and self.state == "running" and self.runner is None and not self.schedule:
                self.start_job(job)

            now = time.monotonic()
            if now - self.last_heartbeat > 60:
                self.last_heartbeat = now
                self.print_status(short=True)

            self.quit.wait(self.poll_interval)

        if self.runner is not None:
            self.runner.cancel()
        log("Agent beendet.")

    # -- Anzeige -----------------------------------------------------------

    def print_status(self, short: bool = False) -> None:
        online = "online" if self.last_poll_ok and (time.time() - self.last_poll_ok) < 15 else "offline"
        state = {
            "running": "läuft",
            "stopped": "ausgeschaltet",
            "restarting": "Neustart",
            "powering_off": "fährt herunter",
        }.get(self.state, self.state)
        line = f"Status: {state} · Server {online}"
        if self.schedule and not self.schedule.get("done"):
            left = int(float(self.schedule["deadline"]) - time.monotonic())
            line += f" · {self.schedule['action']} in {human_time(left)}"
        if self.runner is not None:
            line += f" · Download {self.runner.progress:.0f}%"
        line += f" · yt-dlp {self.tools.ytdlp_version or '?'}"
        if short:
            log(line)
        else:
            print(line, flush=True)


# --------------------------------------------------------------------------
# Windows-Integration
# --------------------------------------------------------------------------

def set_console_title(title: str) -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(title)
        # UTF-8 in der Konsole, damit Umlaute korrekt erscheinen.
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass


def acquire_single_instance() -> object | None:
    """Verhindert, dass der Agent mehrfach läuft."""
    if os.name != "nt":
        return object()
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\VideoDownloaderAgent")
        if not handle:
            return object()
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return handle
    except Exception:
        return object()


def autostart_set(enabled: bool) -> bool:
    if os.name != "nt":
        return False
    if not getattr(sys, "frozen", False):
        # Beim Start aus dem Quellcode nichts in die Registry schreiben.
        return False
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, f'"{sys.executable}"')
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"Autostart konnte nicht gesetzt werden: {exc}")
        return False


def autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(value)
    except Exception:
        return False


# --------------------------------------------------------------------------
# Lokale Tastaturbefehle (optional)
# --------------------------------------------------------------------------

LOCAL_HELP = """
Lokale Befehle (die Fernsteuerung läuft über ServerConsole.exe):
  /status            Zeigt den aktuellen Zustand
  /start             Schaltet den Download-Server lokal ein
  /stop              Schaltet den Download-Server lokal aus
  /restart           Startet den Download-Server lokal neu
  /update            Aktualisiert yt-dlp
  /autostart on|off  Autostart mit Windows ein-/ausschalten
  /quit              Beendet den Agent (Fenster schließen geht auch)
""".strip()


def console_loop(agent: Agent) -> None:
    try:
        for raw in sys.stdin:
            command = raw.strip()
            if not command:
                continue
            low = command.lower()
            if low in ("/quit", "/exit", "quit", "exit"):
                agent.quit.set()
                return
            if low in ("/help", "help", "?"):
                print(LOCAL_HELP, flush=True)
            elif low == "/status":
                agent.print_status()
            elif low == "/start":
                agent.state = "running"
                agent.message = "Lokal gestartet."
                agent.report_state()
            elif low == "/stop":
                agent.state = "stopped"
                agent.message = "Lokal ausgeschaltet."
                agent.report_state()
            elif low == "/restart":
                agent.state = "restarting"
                agent.message = "Lokaler Neustart."
                agent.report_state()
                agent._restart_later()
            elif low == "/update":
                if agent.tools.ensure(force_update=True):
                    log("Werkzeuge aktualisiert.")
                else:
                    log_error("Aktualisierung fehlgeschlagen.")
            elif low.startswith("/autostart"):
                parts = low.split()
                if len(parts) == 2 and parts[1] in ("on", "off"):
                    ok = autostart_set(parts[1] == "on")
                    print("Autostart " + ("eingeschaltet." if ok else "konnte nicht geändert werden."), flush=True)
                else:
                    print("Benutzung: /autostart on|off", flush=True)
            else:
                print("Unbekannter Befehl. /help zeigt alle Befehle.", flush=True)
    except Exception:
        # Kein Terminal (z. B. Autostart) – das ist in Ordnung.
        return


# --------------------------------------------------------------------------
# Start
# --------------------------------------------------------------------------

def print_banner() -> None:
    print("=" * 66, flush=True)
    print("  Video Downloader – Laptop-Server", flush=True)
    print(f"  Version {VERSION}", flush=True)
    print("=" * 66, flush=True)
    print(
        "  Dieses Fenster muss geöffnet bleiben, solange Downloads laufen\n"
        "  sollen. Du kannst es minimieren. Private Dateien werden nicht\n"
        "  angefasst – der Agent arbeitet nur in seinen eigenen Ordnern.\n",
        flush=True,
    )


def main(argv: list[str]) -> int:
    args = [a.lower() for a in argv[1:]]

    if "--version" in args:
        print(f"{APP_NAME} {VERSION}")
        return 0

    if "--uninstall" in args:
        if autostart_set(False):
            print("Autostart entfernt. Der Agent startet nicht mehr automatisch.")
        else:
            print("Autostart war nicht gesetzt (oder konnte nicht entfernt werden).")
        return 0

    if "--help" in args or "-h" in args:
        print(
            f"{APP_NAME} {VERSION}\n\n"
            "Einfach starten – alles andere passiert automatisch.\n\n"
            "Optionen:\n"
            "  --no-autostart   Autostart mit Windows nicht einrichten\n"
            "  --uninstall      Autostart entfernen und beenden\n"
            "  --update         yt-dlp/ffmpeg/deno jetzt aktualisieren\n"
            "  --version        Version anzeigen\n"
            "  --help           Diese Hilfe\n"
        )
        return 0

    set_console_title("Video Downloader – Laptop-Server")
    print_banner()
    guard = acquire_single_instance()
    if guard is None:
        print("Der Agent läuft bereits. Es wird kein zweites Fenster benötigt.", flush=True)
        time.sleep(4)
        return 0

    cfg = load_config()
    if not cfg.get("agent_token"):
        print("FEHLER: Kein Agent-Token vorhanden. Bitte config.json prüfen.", flush=True)
        return 1

    if bool(cfg.get("autostart", True)) and "--no-autostart" not in args:
        if autostart_set(True):
            log("Autostart mit Windows eingerichtet.")
    elif "--no-autostart" in args:
        log("Autostart nicht eingerichtet (--no-autostart).")

    tools = Tools(no_bootstrap=("--no-bootstrap" in args or os.environ.get("VDT_NO_BOOTSTRAP") == "1"))
    if "--update" in args:
        tools.ensure(force_update=True)
    agent = Agent(cfg, tools)

    if sys.stdin is not None and sys.stdin.isatty():
        print(LOCAL_HELP + "\n", flush=True)
        threading.Thread(target=console_loop, args=(agent,), daemon=True).start()

    try:
        agent.run()
    except KeyboardInterrupt:
        agent.quit.set()
        print("\nBeendet.", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    raise SystemExit(main(sys.argv))
