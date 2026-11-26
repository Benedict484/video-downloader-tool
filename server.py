#!/usr/bin/env python3
"""
Video Downloader Tool - lokaler Webserver + Download-API.

Nutzt yt-dlp + ffmpeg aus dem Ordner "YT DLP" (Windows) oder aus dem PATH
(Linux/Docker). Liefert das Frontend aus ./web und eine kleine JSON-API.

Start:  python server.py
Dann:   http://localhost:8000
"""

from __future__ import annotations

import base64
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

# --------------------------------------------------------------------------
# Konfiguration
# --------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
TOOLS_DIR = ROOT / "YT DLP"
DOWNLOAD_DIR = ROOT / "downloads"

PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "0.0.0.0")
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
MAX_CONCURRENT = max(1, int(os.environ.get("MAX_CONCURRENT", "2")))
MAX_FILE_SIZE = os.environ.get("MAX_FILE_SIZE", "2500M")
JOB_TTL = int(os.environ.get("JOB_TTL", str(6 * 60 * 60)))  # Sekunden
RATE_LIMIT = int(os.environ.get("RATE_LIMIT", "20"))  # Jobs pro IP/Stunde

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# --------------------------------------------------------------------------
# yt-dlp / ffmpeg finden
# --------------------------------------------------------------------------


def find_ytdlp() -> list[str] | None:
    candidates = [TOOLS_DIR / "yt-dlp.exe", TOOLS_DIR / "yt-dlp", ROOT / "yt-dlp.exe"]
    for candidate in candidates:
        if candidate.is_file():
            return [str(candidate)]
    found = shutil.which("yt-dlp")
    if found:
        return [found]
    try:
        result = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--version"],
            capture_output=True,
            text=True,
            timeout=90,
        )
        if result.returncode == 0:
            return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    return None


def find_ffmpeg_dir() -> Path | None:
    for candidate in (TOOLS_DIR / "ffmpeg.exe", TOOLS_DIR / "ffmpeg"):
        if candidate.is_file():
            return candidate.parent
    found = shutil.which("ffmpeg")
    return Path(found).parent if found else None


YTDLP = find_ytdlp()
FFMPEG_DIR = find_ffmpeg_dir()
DENO_BIN = shutil.which("deno")


def get_version(cmd: list[str] | None) -> str | None:
    if not cmd:
        return None
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        output = (result.stdout or result.stderr or "").strip()
        return output.splitlines()[0][:120] if output else None
    except Exception:
        return None


YTDLP_VERSION = get_version([*YTDLP, "--version"]) if YTDLP else None
DENO_VERSION = get_version([DENO_BIN, "--version"]) if DENO_BIN else None

# Optional: Cookies für YouTube/Instagram usw. (z. B. auf einem Server nötig).
COOKIES_FILE: Path | None = None
COOKIE_INFO: dict[str, object] = {"set": False, "youtube": 0}


def looks_like_cookies(raw: bytes) -> bool:
    return b"# Netscape HTTP Cookie File" in raw or b"\t" in raw


def write_cookies(raw: bytes) -> Path | None:
    if not raw or not looks_like_cookies(raw):
        return None
    target = ROOT / ".cookies.txt"
    try:
        target.write_bytes(raw)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] Cookies konnten nicht geschrieben werden: {exc}")
        return None
    return target


def analyze_cookies(path: Path) -> dict[str, object]:
    """Zählt YouTube-Cookies und prüft, ob eine eingeloggte Session dabei ist."""
    info: dict[str, object] = {"set": True, "youtube": 0, "login": False}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return info
    # LOGIN_INFO wird von Google nur bei angemeldeten Konten gesetzt.
    login_names = {"LOGIN_INFO", "SAPISID", "__Secure-3PSID", "__Secure-1PSID"}
    names: set[str] = set()
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain = parts[0].lower()
        names.add(parts[5])
        if "youtube" in domain or domain.endswith("google.com"):
            info["youtube"] = int(info["youtube"]) + 1
    info["login"] = bool(login_names & names)
    return info


_cookies_env = os.environ.get("YTDLP_COOKIES_B64", "").strip()
if _cookies_env:
    decoded = b""
    try:
        decoded = base64.b64decode(re.sub(r"\s+", "", _cookies_env), validate=True)
    except Exception:  # noqa: BLE001
        decoded = b""
    # Base64 bevorzugen; rohen Netscape-Text als Komfort akzeptieren.
    for candidate in (decoded, _cookies_env.encode("utf-8")):
        COOKIES_FILE = write_cookies(candidate)
        if COOKIES_FILE:
            break
    if COOKIES_FILE is None:
        print("[warn] YTDLP_COOKIES_B64 ist weder gueltiges Base64 noch eine Netscape-Cookies-Datei.")
elif os.environ.get("YTDLP_COOKIES"):
    candidate = Path(os.environ["YTDLP_COOKIES"]).expanduser()
    if candidate.is_file():
        COOKIES_FILE = candidate

if COOKIES_FILE:
    COOKIE_INFO = analyze_cookies(COOKIES_FILE)
    if not COOKIE_INFO["youtube"]:
        print("[warn] Cookie-Datei enthaelt keine youtube.com-Cookies (falsche Datei exportiert?)")
    if not COOKIE_INFO["login"]:
        print("[warn] Cookie-Datei enthaelt kein LOGIN_INFO - Export war wahrscheinlich nicht eingeloggt.")

YTDLP_PROXY = os.environ.get("YTDLP_PROXY", "").strip()
YTDLP_EXTRACTOR_ARGS = os.environ.get("YTDLP_EXTRACTOR_ARGS", "").strip()
YTDLP_SLEEP_REQUESTS = os.environ.get("YTDLP_SLEEP_REQUESTS", "1").strip()

# --------------------------------------------------------------------------
# Formate
# --------------------------------------------------------------------------

AUDIO_FORMATS = {
    "mp3": ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0"],
    "m4a": ["-f", "bestaudio[ext=m4a]/bestaudio/best", "-x", "--audio-format", "m4a"],
    "wav": ["-f", "bestaudio/best", "-x", "--audio-format", "wav"],
    "flac": ["-f", "bestaudio/best", "-x", "--audio-format", "flac", "--audio-quality", "0"],
}
MP4_HEIGHTS = {"best", "2160", "1440", "1080", "720", "480", "360"}
ALL_FORMATS = {*AUDIO_FORMATS.keys(), "mp4"}


def format_args(fmt: str, quality: str) -> list[str]:
    if fmt != "mp4":
        return list(AUDIO_FORMATS[fmt])
    if quality not in MP4_HEIGHTS:
        quality = "best"
    if quality == "best":
        selection = ["-f", "bv*+ba/b", "-S", "ext:mp4:m4a"]
    else:
        h = int(quality)
        selection = [
            "-f",
            f"bv*[height<={h}]+ba/b[height<={h}]/b",
            "-S",
            f"res:{h},ext:mp4:m4a",
        ]
    return selection + ["--merge-output-format", "mp4", "--remux-video", "mp4"]


# --------------------------------------------------------------------------
# Job-Verwaltung
# --------------------------------------------------------------------------

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
SEMAPHORE = threading.Semaphore(MAX_CONCURRENT)
RATE_LOCK = threading.Lock()
RATE: dict[str, list[float]] = {}

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def rate_limit_ok(ip: str) -> bool:
    now = time.time()
    with RATE_LOCK:
        stamps = [t for t in RATE.get(ip, []) if now - t < 3600]
        if len(stamps) >= RATE_LIMIT:
            return False
        stamps.append(now)
        RATE[ip] = stamps
    return True


def active_jobs() -> int:
    return sum(1 for j in JOBS.values() if j["status"] in ("queued", "running"))


DIAG_DEFAULT_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
DIAG_TIMEOUT = 100


def run_diagnostics(url: str, clients: str = "") -> dict[str, object]:
    """Führt yt-dlp nur zur Analyse aus (kein Download) und gibt die relevanten Logzeilen zurück."""
    if not YTDLP:
        return {"ok": False, "error": "yt-dlp nicht gefunden."}
    cmd = [
        *YTDLP,
        "-v",
        "--simulate",
        "--no-playlist",
        "--socket-timeout",
        "20",
        "--print",
        "VIDEO:%(id)s|%(title).80s|%(height)s|%(ext)s",
    ]
    if FFMPEG_DIR:
        cmd += ["--ffmpeg-location", str(FFMPEG_DIR)]
    if COOKIES_FILE:
        cmd += ["--cookies", str(COOKIES_FILE)]
    if YTDLP_PROXY:
        cmd += ["--proxy", YTDLP_PROXY]
    if YTDLP_EXTRACTOR_ARGS:
        cmd += ["--extractor-args", YTDLP_EXTRACTOR_ARGS]
    if clients:
        cmd += ["--extractor-args", f"youtube:player_client={clients}"]
    if DENO_BIN:
        cmd += ["--js-runtimes", "deno"]
    cmd += ["--", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=DIAG_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Zeitüberschreitung bei der Diagnose (100 s)."}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    output = ANSI_RE.sub("", f"{result.stdout or ''}\n{result.stderr or ''}")
    keywords = (
        "[debug]",
        "[youtube]",
        "[pot",
        "[jsc",
        "ERROR",
        "WARNING",
        "VIDEO:",
        "cookie",
        "Cookie",
        "Sign in",
    )
    lines = [ln.strip() for ln in output.splitlines() if ln.strip() and any(k in ln for k in keywords)]
    return {
        "ok": result.returncode == 0,
        "exit": result.returncode,
        "cookies": COOKIE_INFO,
        "lines": lines[-60:],
    }


def validate_url(raw: str) -> tuple[str | None, str | None]:
    if not isinstance(raw, str):
        return None, "Ungültiger Link."
    value = raw.strip()
    if not value:
        return None, "Bitte einen Link eingeben."
    if len(value) > 2048:
        return None, "Der Link ist zu lang."
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None, "Bitte einen vollständigen Link mit http:// oder https:// eingeben."
    host = parsed.hostname.lower().strip("[]")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return None, "Dieser Link ist nicht erlaubt."
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return None, "Dieser Link ist nicht erlaubt."
    except ValueError:
        pass
    return value, None


def is_block_error(text: str) -> bool:
    low = (text or "").lower()
    return (
        "sign in to confirm" in low
        or ("confirm you" in low and "bot" in low)
        or "failed to extract any player response" in low
        or ("unable to extract" in low and "player" in low)
        or "no video formats found" in low
        or "po token" in low
        or "not a bot" in low
        or "login required" in low
    )


def friendly_error(text: str) -> str:
    cleaned = ANSI_RE.sub("", text or "").strip()
    low = cleaned.lower()
    if is_block_error(cleaned):
        if COOKIES_FILE:
            return (
                "Der Anbieter blockiert diesen Server weiterhin. Die hinterlegten Cookies sind "
                "vermutlich abgelaufen – bitte neu exportieren und YTDLP_COOKIES_B64 aktualisieren."
            )
        return (
            "Der Anbieter blockiert diesen Server (Bot-Schutz, keine Cookies hinterlegt). "
            "Bitte YouTube-Cookies als YTDLP_COOKIES_B64 in Render hinterlegen – "
            "Anleitung: ANLEITUNG.md, Abschnitt 5.2."
        )
    if "private video" in low:
        return "Das Video ist privat."
    if "video unavailable" in low or "this video is unavailable" in low:
        return "Das Video ist nicht verfügbar."
    if "unsupported url" in low:
        return "Dieser Link wird nicht unterstützt."
    if "http error 403" in low or "403 forbidden" in low:
        return "Der Anbieter hat den Zugriff verweigert (403)."
    if "http error 429" in low or "too many requests" in low:
        return "Zu viele Anfragen beim Anbieter. Bitte später erneut versuchen."
    if "is not a valid url" in low:
        return "Der Link ist ungültig."
    if cleaned.upper().startswith("ERROR:"):
        cleaned = cleaned[6:].strip()
    if not cleaned:
        cleaned = "Unbekannter Fehler beim Herunterladen."
    return cleaned[:300]


def cleanup_finished_jobs() -> None:
    now = time.time()
    with JOBS_LOCK:
        stale = [
            jid
            for jid, job in JOBS.items()
            if job["status"] in ("done", "error", "canceled")
            and now - job["created"] > JOB_TTL
        ]
        for jid in stale:
            job = JOBS.pop(jid, None)
            if job:
                shutil.rmtree(job["dir"], ignore_errors=True)
        # Nicht zu viele Jobs im Speicher halten
        if len(JOBS) > 100:
            finished = sorted(
                (j for j in JOBS.values() if j["status"] in ("done", "error", "canceled")),
                key=lambda j: j["created"],
            )
            for job in finished[: len(JOBS) - 100]:
                JOBS.pop(job["id"], None)
                shutil.rmtree(job["dir"], ignore_errors=True)


def cleanup_worker() -> None:
    while True:
        time.sleep(600)
        cleanup_finished_jobs()


def pick_output_file(job_dir: Path) -> Path | None:
    files = [
        p
        for p in job_dir.rglob("*")
        if p.is_file() and p.suffix.lower() not in {".part", ".ytdl", ".temp", ".tmp"}
    ]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_size)


def build_command(job: dict, use_cookies: bool = True) -> list[str]:
    assert YTDLP is not None
    cmd = [
        *YTDLP,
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
        MAX_FILE_SIZE,
        "--progress-template",
        "download:%(progress._percent_str)s",
        "--print",
        "after_move:filepath:%(filepath)s",
        "--paths",
        job["dir"],
        "--output",
        "%(title).120B [%(id)s].%(ext)s",
        "--no-simulate",
    ]
    if FFMPEG_DIR:
        cmd += ["--ffmpeg-location", str(FFMPEG_DIR)]
    if COOKIES_FILE and use_cookies:
        cmd += ["--cookies", str(COOKIES_FILE)]
    if YTDLP_PROXY:
        cmd += ["--proxy", YTDLP_PROXY]
    if YTDLP_EXTRACTOR_ARGS:
        cmd += ["--extractor-args", YTDLP_EXTRACTOR_ARGS]
    if YTDLP_SLEEP_REQUESTS and YTDLP_SLEEP_REQUESTS != "0":
        cmd += ["--sleep-requests", YTDLP_SLEEP_REQUESTS]
    if DENO_BIN:
        cmd += ["--js-runtimes", "deno"]
    cmd += format_args(job["format"], job["quality"])
    cmd.append(job["url"])
    return cmd


def stop_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15,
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


def run_ytdlp(job: dict, use_cookies: bool) -> tuple[int, list[str]]:
    """Startet yt-dlp einmal und liefert Exit-Code und die letzten Logzeilen."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        build_command(job, use_cookies=use_cookies),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
        cwd=str(ROOT),
    )
    job["process"] = proc

    last_lines: list[str] = []
    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = ANSI_RE.sub("", raw_line).strip()
        if not line:
            continue
        if line.startswith("download:"):
            match = re.search(r"([\d.]+)\s*%", line)
            if match:
                try:
                    job["progress"] = max(0.0, min(100.0, float(match.group(1))))
                except ValueError:
                    pass
                job["phase"] = "download"
            continue
        if line.startswith("filepath:"):
            job["filepath"] = line[len("filepath:"):].strip()
            continue
        if any(
            marker in line
            for marker in ("[ExtractAudio]", "[Merger]", "[VideoRemuxer]", "[VideoConvertor]", "[FixupM4a]", "[FixupM3u8]")
        ):
            job["phase"] = "convert"
            job["progress"] = 100.0
        if "ERROR:" in line or line.startswith("WARNING:"):
            print(f"[job {job['id'][:8]}] {line}", flush=True)
        last_lines.append(line)
        if len(last_lines) > 40:
            last_lines.pop(0)

    returncode = proc.wait()
    job["process"] = None
    return returncode, last_lines


def run_job(job: dict) -> None:
    SEMAPHORE.acquire()
    try:
        if job["canceled"]:
            job["status"] = "canceled"
            job["phase"] = "canceled"
            return

        job["status"] = "running"
        job["phase"] = "download"
        job["progress"] = 0.0

        attempts = [True, False] if COOKIES_FILE else [True]
        last_lines: list[str] = []
        message = ""
        for use_cookies in attempts:
            returncode, last_lines = run_ytdlp(job, use_cookies)

            if job["canceled"]:
                job["status"] = "canceled"
                job["phase"] = "canceled"
                return

            if returncode == 0:
                break

            errors = [ln for ln in last_lines if "ERROR:" in ln]
            message = errors[-1] if errors else (last_lines[-1] if last_lines else "")
            # Ungültige Cookies können die Extraktion sogar verschlechtern:
            # dann einmal ohne Cookies neu versuchen.
            if use_cookies and len(attempts) > 1 and is_block_error(message):
                print(f"[job {job['id'][:8]}] Mit Cookies blockiert, neuer Versuch ohne Cookies.", flush=True)
                job["phase"] = "retry"
                job["progress"] = 0.0
                continue

            job["status"] = "error"
            job["phase"] = "error"
            job["error"] = friendly_error(message)
            return
        else:
            job["status"] = "error"
            job["phase"] = "error"
            job["error"] = friendly_error(message)
            return

        output = Path(job["filepath"]) if job.get("filepath") else None
        if not output or not output.is_file():
            output = pick_output_file(Path(job["dir"]))
        if not output or not output.is_file():
            job["status"] = "error"
            job["phase"] = "error"
            job["error"] = "Es wurde keine Datei erzeugt."
            return

        job["filename"] = output.name
        job["progress"] = 100.0
        job["phase"] = "done"
        job["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        if job["canceled"]:
            job["status"] = "canceled"
            job["phase"] = "canceled"
        else:
            job["status"] = "error"
            job["phase"] = "error"
            job["error"] = friendly_error(f"{type(exc).__name__}: {exc}")
    finally:
        if job["status"] in ("done", "error", "canceled"):
            # Reste (z. B. .part) entfernen, fertige Datei behalten
            for leftover in Path(job["dir"]).rglob("*"):
                if leftover.is_file() and leftover.suffix.lower() in {".part", ".ytdl", ".temp", ".tmp"}:
                    try:
                        leftover.unlink()
                    except OSError:
                        pass
        job["process"] = None
        SEMAPHORE.release()


def create_job(url: str, fmt: str, quality: str) -> dict:
    cleanup_finished_jobs()
    jid = uuid.uuid4().hex
    job_dir = DOWNLOAD_DIR / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    job = {
        "id": jid,
        "url": url,
        "format": fmt,
        "quality": quality,
        "status": "queued",
        "phase": "queued",
        "progress": 0.0,
        "filename": None,
        "error": None,
        "created": time.time(),
        "dir": str(job_dir),
        "filepath": None,
        "process": None,
        "canceled": False,
    }
    with JOBS_LOCK:
        JOBS[jid] = job
    thread = threading.Thread(target=run_job, args=(job,), daemon=True)
    thread.start()
    return job


def public_job(job: dict) -> dict:
    return {
        "id": job["id"],
        "status": job["status"],
        "phase": job["phase"],
        "progress": round(float(job["progress"]), 1),
        "filename": job["filename"],
        "error": job["error"],
    }


# --------------------------------------------------------------------------
# HTTP-Server
# --------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "VideoDownloaderTool/1.0"
    protocol_version = "HTTP/1.0"

    # ----- Hilfsfunktionen -------------------------------------------------

    def cors_headers(self) -> None:
        origin = self.headers.get("Origin", "")
        if "*" in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", "*")
        elif origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.cors_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_error_json(self, status: int, message: str) -> None:
        self.send_json(status, {"error": message})

    def read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            raise ValueError("Leere Anfrage.")
        if length > 64 * 1024:
            raise ValueError("Anfrage ist zu groß.")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Ungültige Anfrage.")
        return data

    def client_ip(self) -> str:
        forwarded = self.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return self.client_address[0]

    # ----- Methoden --------------------------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path

        if path == "/api/health":
            self.send_json(
                200,
                {
                    "ok": YTDLP is not None,
                    "ytdlp": YTDLP[0] if YTDLP else None,
                    "ytdlp_version": YTDLP_VERSION,
                    "deno": DENO_VERSION,
                    "cookies": COOKIE_INFO,
                    "ffmpeg": str(FFMPEG_DIR) if FFMPEG_DIR else None,
                    "active_jobs": active_jobs(),
                    "max_concurrent": MAX_CONCURRENT,
                    "max_file_size": MAX_FILE_SIZE,
                    "job_ttl": JOB_TTL,
                    "rate_limit": RATE_LIMIT,
                },
            )
            return

        if path == "/api/diagnostics":
            query = parse_qs(urlparse(self.path).query)
            target = (query.get("url") or [DIAG_DEFAULT_URL])[0]
            target, error = validate_url(target)
            if error:
                self.send_error_json(400, error)
                return
            clients = (query.get("clients") or [""])[0].strip()
            if not re.fullmatch(r"[A-Za-z0-9_,.:\-]{0,120}", clients):
                self.send_error_json(400, "Ungültiger clients-Parameter.")
                return
            if active_jobs() >= MAX_CONCURRENT:
                self.send_error_json(429, "Gerade läuft ein Download. Bitte gleich erneut versuchen.")
                return
            self.send_json(200, run_diagnostics(target, clients))
            return

        if path.startswith("/api/jobs/"):
            jid = path[len("/api/jobs/"):].strip("/")
            job = JOBS.get(jid)
            if not job:
                self.send_error_json(404, "Auftrag nicht gefunden.")
                return
            self.send_json(200, public_job(job))
            return

        if path.startswith("/api/files/"):
            self.serve_file(path)
            return

        if path.startswith("/api/"):
            self.send_error_json(404, "Nicht gefunden.")
            return

        self.serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path

        if path != "/api/jobs":
            self.send_error_json(404, "Nicht gefunden.")
            return

        if YTDLP is None:
            self.send_error_json(500, "yt-dlp wurde nicht gefunden.")
            return

        ip = self.client_ip()
        if not rate_limit_ok(ip):
            self.send_error_json(429, "Zu viele Anfragen. Bitte später erneut versuchen.")
            return

        if active_jobs() >= MAX_CONCURRENT + 4:
            self.send_error_json(429, "Der Server ist gerade ausgelastet. Bitte kurz warten.")
            return

        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_error_json(400, f"Ungültige Anfrage: {exc}")
            return

        url, error = validate_url(data.get("url", ""))
        if error or not url:
            self.send_error_json(400, error or "Ungültiger Link.")
            return

        fmt = str(data.get("format", "mp3")).lower()
        if fmt not in ALL_FORMATS:
            self.send_error_json(400, "Unbekanntes Format.")
            return

        quality = str(data.get("quality", "best")).lower()
        if fmt != "mp4":
            quality = "best"
        elif quality not in MP4_HEIGHTS:
            quality = "best"

        job = create_job(url, fmt, quality)
        self.send_json(
            202,
            {
                "id": job["id"],
                "status": job["status"],
                "poll": f"/api/jobs/{job['id']}",
            },
        )

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if not path.startswith("/api/jobs/"):
            self.send_error_json(404, "Nicht gefunden.")
            return
        jid = path[len("/api/jobs/"):].strip("/")
        job = JOBS.get(jid)
        if not job:
            self.send_error_json(404, "Auftrag nicht gefunden.")
            return
        job["canceled"] = True
        proc = job.get("process")
        if proc:
            stop_process(proc)
        if job["status"] == "queued":
            job["status"] = "canceled"
            job["phase"] = "canceled"
        self.send_json(200, {"ok": True})
        # Aufräumen, sobald der Worker fertig ist
        threading.Thread(target=self._delayed_cleanup, args=(jid,), daemon=True).start()

    def _delayed_cleanup(self, jid: str) -> None:
        for _ in range(30):
            job = JOBS.get(jid)
            if not job or job["status"] in ("done", "error", "canceled"):
                break
            time.sleep(0.5)
        time.sleep(1)
        job = JOBS.pop(jid, None)
        if job:
            shutil.rmtree(job["dir"], ignore_errors=True)

    # ----- Dateien ---------------------------------------------------------

    def serve_file(self, path: str) -> None:
        rest = path[len("/api/files/"):]
        parts = rest.split("/", 1)
        if len(parts) != 2:
            self.send_error_json(404, "Datei nicht gefunden.")
            return
        jid = unquote(parts[0])
        name = unquote(parts[1])
        job = JOBS.get(jid)
        if not job or job["status"] != "done" or not job.get("filename"):
            self.send_error_json(404, "Datei nicht gefunden.")
            return
        if name != job["filename"]:
            self.send_error_json(404, "Datei nicht gefunden.")
            return
        file_path = Path(job["dir"]) / name
        try:
            file_path = file_path.resolve()
            file_path.relative_to(Path(job["dir"]).resolve())
        except (OSError, ValueError):
            self.send_error_json(404, "Datei nicht gefunden.")
            return
        if not file_path.is_file():
            self.send_error_json(404, "Datei nicht gefunden.")
            return

        size = file_path.stat().st_size
        mime = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        ascii_name = (
            unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").strip()
            or "download"
        )
        ascii_name = ascii_name.replace('"', "_").replace("\\", "_")

        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header(
            "Content-Disposition",
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
        )
        self.send_header("Cache-Control", "no-store")
        self.cors_headers()
        self.end_headers()
        try:
            with file_path.open("rb") as fh:
                shutil.copyfileobj(fh, self.wfile, 256 * 1024)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve_static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        relative = unquote(path.lstrip("/"))
        target = (WEB_DIR / relative).resolve()
        try:
            target.relative_to(WEB_DIR.resolve())
        except ValueError:
            self.send_error_json(404, "Nicht gefunden.")
            return
        if not target.is_file():
            self.send_error_json(404, "Nicht gefunden.")
            return

        data = target.read_bytes()
        mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix == ".js":
            mime = "text/javascript; charset=utf-8"
        elif target.suffix == ".css":
            mime = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            mime = "text/html; charset=utf-8"
        elif target.suffix == ".svg":
            mime = "image/svg+xml"

        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt: str, *args) -> None:  # leiser loggen
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {self.client_ip()} {fmt % args}\n")


def main() -> None:
    if YTDLP is None:
        print("FEHLER: yt-dlp wurde nicht gefunden.")
        print("Lege yt-dlp.exe in 'YT DLP' ab oder installiere es (pip install yt-dlp).")
        sys.exit(1)

    print("Video Downloader Tool")
    print(f"  yt-dlp:  {' '.join(YTDLP)} ({YTDLP_VERSION or 'unbekannt'})")
    print(f"  deno:    {DENO_VERSION or 'nicht gefunden'}")
    print(f"  ffmpeg:  {FFMPEG_DIR or 'nicht gefunden'}")
    if COOKIES_FILE:
        cookie_label = "gesetzt ({} YouTube-Cookies)".format(COOKIE_INFO["youtube"])
    else:
        cookie_label = "keine"
    print(f"  Cookies: {cookie_label}")
    print(f"  Lokal:   http://localhost:{PORT}")

    # Alte Downloads beim Start entfernen
    for entry in DOWNLOAD_DIR.iterdir():
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            try:
                entry.unlink()
            except OSError:
                pass

    threading.Thread(target=cleanup_worker, daemon=True).start()

    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBeende Server ...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
