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
import hmac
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
# Download-Agent auf dem eigenen Rechner (Wohn-IP)
# --------------------------------------------------------------------------

AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "").strip()
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "").strip()
AGENT_TIMEOUT = int(os.environ.get("AGENT_TIMEOUT", "30"))  # Sekunden ohne Poll = offline
AGENT_JOB_TIMEOUT = int(os.environ.get("AGENT_JOB_TIMEOUT", "180"))

DATA_DIR = ROOT / "data"
STATE_FILE = DATA_DIR / "state.json"

STATE_LOCK = threading.Lock()
AGENT_STATE: dict[str, object] = {
    "last_seen": 0.0,
    "hostname": None,
    "version": None,
    "state": "unknown",  # running | stopped | restarting | powering_off
    "ytdlp_version": None,
    "platform": None,
    "message": "",
    "tools_ready": False,
}
SCHEDULE: dict[str, object] = {
    "id": None,
    "action": None,  # shutdown | restart | start | poweroff | reboot
    "at": None,
    "message": "",
    "created": None,
}
LAST_EVENT: dict[str, object] = {"text": "", "at": None, "action": None}

SCHEDULE_ACTIONS = {"shutdown", "restart", "start", "poweroff", "reboot"}


def save_state() -> None:
    """Speichert Zeitplan/Status, damit ein Neustart von Render nichts vergisst."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = {"schedule": SCHEDULE, "last_event": LAST_EVENT, "agent": AGENT_STATE}
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] Status konnte nicht gespeichert werden: {exc}")


def load_state() -> None:
    try:
        if not STATE_FILE.is_file():
            return
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        schedule = data.get("schedule") or {}
        if isinstance(schedule, dict) and schedule.get("action") in SCHEDULE_ACTIONS:
            SCHEDULE.update(schedule)
        event = data.get("last_event") or {}
        if isinstance(event, dict):
            LAST_EVENT.update(event)
        agent = data.get("agent") or {}
        if isinstance(agent, dict):
            for key in ("hostname", "version", "state", "ytdlp_version", "platform", "message", "tools_ready"):
                if agent.get(key) is not None:
                    AGENT_STATE[key] = agent[key]
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] Status konnte nicht geladen werden: {exc}")


def agent_online() -> bool:
    return bool(AGENT_STATE["last_seen"]) and (time.time() - float(AGENT_STATE["last_seen"])) < AGENT_TIMEOUT


def schedule_active() -> bool:
    return SCHEDULE["action"] in SCHEDULE_ACTIONS and SCHEDULE["at"] is not None


def clear_schedule() -> None:
    SCHEDULE.update({"id": None, "action": None, "at": None, "message": "", "created": None})


def parse_size(value: str) -> int | None:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMG]?)B?\s*", value or "", re.IGNORECASE)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2).upper()
    factor = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}[unit]
    return int(number * factor)


MAX_FILE_BYTES = parse_size(MAX_FILE_SIZE) or (300 * 1024**2)


def is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"youtu.be", "youtube.com", "m.youtube.com", "music.youtube.com"} or host.endswith(
        (".youtube.com", ".youtu.be")
    )


def status_payload() -> dict:
    now = time.time()
    online = agent_online()
    agent_state = str(AGENT_STATE["state"] or "unknown")
    schedule = None
    if schedule_active():
        at = float(SCHEDULE["at"])
        schedule = {
            "id": SCHEDULE["id"],
            "action": SCHEDULE["action"],
            "at": at,
            "seconds_left": max(0, int(round(at - now))),
            "message": SCHEDULE["message"] or "",
        }
    return {
        "online": online,
        "state": agent_state if online else "offline",
        "hostname": AGENT_STATE["hostname"],
        "ytdlp_version": AGENT_STATE["ytdlp_version"],
        "tools_ready": bool(AGENT_STATE.get("tools_ready")) if online else None,
        "last_seen": AGENT_STATE["last_seen"] or None,
        "schedule": schedule,
        "last_event": LAST_EVENT if LAST_EVENT.get("text") else None,
        "server_time": now,
        "agent_configured": bool(AGENT_TOKEN),
    }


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


def friendly_error(text: str, where: str = "cloud") -> str:
    cleaned = ANSI_RE.sub("", text or "").strip()
    low = cleaned.lower()
    if is_block_error(cleaned):
        if where == "agent":
            return (
                "YouTube verlangt für dieses Video eine Anmeldung (Bot-Schutz). "
                "Bitte auf dem Laptop eine Cookies-Datei hinterlegen – Anleitung: "
                "ANLEITUNG.md, Abschnitt 6.3."
            )
        return (
            "YouTube blockiert diesen Server (Bot-Schutz durch die Rechenzentrums-IP). "
            "Der Link selbst ist in Ordnung. Auf einem Cloud-Hoster hilft nur eine Wohn-IP "
            "(YTDLP_PROXY) – Cookies werden dabei von YouTube entwertet. "
            "Details: ANLEITUNG.md, Abschnitt 5.3."
        )
    if "winerror 2" in low or "das system kann die angegebene datei nicht finden" in low:
        return (
            "Auf dem Laptop fehlt noch ein Werkzeug (yt-dlp oder ffmpeg). "
            "Der Agent lädt es gerade herunter – bitte in ein paar Minuten erneut versuchen."
        )
    if "certificate verify failed" in low or "certificate_verify_failed" in low:
        return (
            "Der Laptop konnte die Werkzeuge nicht sicher herunterladen "
            "(Zertifikatsprüfung). Bitte Datum und Uhrzeit des Laptops prüfen; "
            "der Agent versucht es automatisch erneut."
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
        time.sleep(30)
        cleanup_finished_jobs()
        reap_stale_agent_jobs()


def reap_stale_agent_jobs() -> None:
    """Jobs, die ein Agent übernommen hat, aber nicht mehr meldet, sauber beenden."""
    now = time.time()
    with JOBS_LOCK:
        for job in JOBS.values():
            if job.get("runner") != "agent" or job["status"] not in ("queued", "running"):
                continue
            last = max(float(job.get("updated") or 0), float(job.get("assigned") or 0))
            if last and now - last > AGENT_JOB_TIMEOUT:
                job["status"] = "error"
                job["phase"] = "error"
                job["error"] = "Der Download-Server hat die Verbindung verloren. Bitte erneut versuchen."
                job["updated"] = now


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


def create_job(url: str, fmt: str, quality: str, runner: str = "local") -> dict:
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
        "runner": runner,
        "assigned": 0.0,
        "updated": time.time(),
    }
    with JOBS_LOCK:
        JOBS[jid] = job
    if runner == "local":
        thread = threading.Thread(target=run_job, args=(job,), daemon=True)
        thread.start()
    return job


def next_agent_job() -> dict | None:
    """Ältesten wartenden Auftrag an den Agent geben (immer nur einen)."""
    now = time.time()
    with JOBS_LOCK:
        candidates = sorted(
            (
                job
                for job in JOBS.values()
                if job.get("runner") == "agent"
                and job["status"] == "queued"
                and not job["canceled"]
                and not job.get("assigned")
            ),
            key=lambda j: j["created"],
        )
        if not candidates:
            return None
        job = candidates[0]
        job["assigned"] = now
        job["updated"] = now
        return {
            "id": job["id"],
            "url": job["url"],
            "format": job["format"],
            "quality": job["quality"],
            "max_file_size": MAX_FILE_SIZE,
            "max_bytes": MAX_FILE_BYTES,
        }



def public_job(job: dict) -> dict:
    return {
        "id": job["id"],
        "status": job["status"],
        "phase": job["phase"],
        "progress": round(float(job["progress"]), 1),
        "filename": job["filename"],
        "error": job["error"],
    }


def safe_filename(raw: str) -> str:
    name = Path(unquote(raw or "")).name
    name = re.sub(r"[\x00-\x1f<>:\"/\\|?*]", "_", name).strip(" .")
    if not name:
        return "download"
    if len(name) > 180:
        stem = Path(name).stem[:150]
        name = f"{stem}{Path(name).suffix[:20]}"
    return name


def event_text(action: str, message: str) -> str:
    base = {
        "shutdown": "Server wurde ausgeschaltet.",
        "restart": "Server wurde neu gestartet.",
        "start": "Server wurde gestartet.",
        "poweroff": "Laptop wurde heruntergefahren.",
        "reboot": "Laptop wurde neu gestartet.",
    }.get(action, "Aktion ausgeführt.")
    message = (message or "").strip()
    return f"{base} {message}".strip()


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

    # ----- Agent / Admin ---------------------------------------------------

    def token_ok(self, header: str, expected: str) -> bool:
        if not expected:
            return False
        return hmac.compare_digest(self.headers.get(header, ""), expected)

    def require_agent(self) -> bool:
        if not AGENT_TOKEN:
            self.send_error_json(503, "Agent ist auf dem Server nicht eingerichtet (AGENT_TOKEN fehlt).")
            return False
        if not self.token_ok("X-Agent-Token", AGENT_TOKEN):
            self.send_error_json(401, "Agent-Token ungültig.")
            return False
        return True

    def require_admin(self) -> bool:
        if not ADMIN_TOKEN:
            self.send_error_json(503, "Admin ist auf dem Server nicht eingerichtet (ADMIN_TOKEN fehlt).")
            return False
        if not self.token_ok("X-Admin-Token", ADMIN_TOKEN):
            self.send_error_json(401, "Admin-Token ungültig.")
            return False
        return True

    def handle_agent_poll(self) -> None:
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError):
            data = {}
        now = time.time()
        with STATE_LOCK:
            AGENT_STATE["last_seen"] = now
            for key in ("hostname", "version", "ytdlp_version", "platform", "message"):
                if data.get(key) is not None:
                    AGENT_STATE[key] = str(data[key])[:160]
            if data.get("tools_ready") is not None:
                AGENT_STATE["tools_ready"] = bool(data["tools_ready"])
            state = str(data.get("state") or "").lower()
            if state in ("running", "stopped", "restarting", "powering_off"):
                AGENT_STATE["state"] = state
            done_id = str(data.get("schedule_done") or "")
            if done_id and SCHEDULE.get("id") == done_id:
                action = str(SCHEDULE.get("action") or "")
                message = str(SCHEDULE.get("message") or "")
                clear_schedule()
                LAST_EVENT.update({"text": event_text(action, message), "at": now, "action": action})
                save_state()
            current_state = str(AGENT_STATE["state"])
            schedule = status_payload()["schedule"]
        job = None
        if current_state == "running" and not schedule:
            job = next_agent_job()
        self.send_json(
            200,
            {
                "ok": True,
                "server_time": now,
                "state": current_state,
                "schedule": schedule,
                "job": job,
            },
        )

    def handle_agent_state(self) -> None:
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_error_json(400, f"Ungültige Anfrage: {exc}")
            return
        now = time.time()
        with STATE_LOCK:
            AGENT_STATE["last_seen"] = now
            state = str(data.get("state") or "").lower()
            if state in ("running", "stopped", "restarting", "powering_off"):
                AGENT_STATE["state"] = state
            if data.get("message") is not None:
                AGENT_STATE["message"] = str(data["message"])[:160]
            if data.get("tools_ready") is not None:
                AGENT_STATE["tools_ready"] = bool(data["tools_ready"])
            done_id = str(data.get("schedule_done") or "")
            if done_id and SCHEDULE.get("id") == done_id:
                action = str(SCHEDULE.get("action") or "")
                message = str(SCHEDULE.get("message") or "")
                clear_schedule()
                LAST_EVENT.update({"text": event_text(action, message), "at": now, "action": action})
                save_state()
        self.send_json(200, {"ok": True, "status": status_payload()})

    def handle_agent_progress(self, jid: str) -> None:
        job = JOBS.get(jid)
        if not job or job.get("runner") != "agent":
            self.send_error_json(404, "Auftrag nicht gefunden.")
            return
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_error_json(400, f"Ungültige Anfrage: {exc}")
            return
        phase = str(data.get("phase") or "download").lower()
        if phase in ("queued", "download", "convert", "upload"):
            job["phase"] = phase
        try:
            job["progress"] = max(0.0, min(100.0, float(data.get("progress") or 0)))
        except (TypeError, ValueError):
            pass
        if data.get("filename"):
            job["filename"] = safe_filename(str(data["filename"]))
        if job["status"] == "queued":
            job["status"] = "running"
        job["updated"] = time.time()
        self.send_json(200, {"ok": True, "canceled": bool(job["canceled"])})

    def handle_agent_fail(self, jid: str) -> None:
        job = JOBS.get(jid)
        if not job or job.get("runner") != "agent":
            self.send_error_json(404, "Auftrag nicht gefunden.")
            return
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError):
            data = {}
        message = str(data.get("error") or "Unbekannter Fehler beim Herunterladen.")
        if job["canceled"] or data.get("canceled"):
            # Der Nutzer (oder das Ausschalten) hat den Auftrag abgebrochen.
            job["status"] = "canceled"
            job["phase"] = "canceled"
        else:
            job["status"] = "error"
            job["phase"] = "error"
            job["error"] = friendly_error(message, where="agent")
        job["updated"] = time.time()
        self.send_json(200, {"ok": True})

    def handle_agent_upload(self, jid: str) -> None:
        job = JOBS.get(jid)
        if not job or job.get("runner") != "agent":
            self.send_error_json(404, "Auftrag nicht gefunden.")
            return
        if job["status"] in ("done", "canceled"):
            self.send_error_json(409, "Auftrag ist bereits abgeschlossen.")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            self.send_error_json(400, "Leere Datei.")
            return
        if length > MAX_FILE_BYTES + 8 * 1024 * 1024:
            self.send_error_json(413, "Die Datei ist zu groß.")
            return
        name = safe_filename(self.headers.get("X-Filename", "download"))
        job_dir = Path(job["dir"])
        job_dir.mkdir(parents=True, exist_ok=True)
        target = job_dir / name
        remaining = length
        last_touch = time.time()
        try:
            with target.open("wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
                    if time.time() - last_touch > 5:
                        # Lebenszeichen, damit der Reaper einen langen Upload
                        # auf langsamen Leitungen nicht als Fehler wertet.
                        job["updated"] = time.time()
                        last_touch = time.time()
        except OSError as exc:  # noqa: BLE001
            self.send_error_json(500, f"Datei konnte nicht gespeichert werden: {exc}")
            return
        if remaining > 0 or not target.is_file() or target.stat().st_size == 0:
            try:
                target.unlink()
            except OSError:
                pass
            self.send_error_json(400, "Übertragung unvollständig.")
            return
        job["filename"] = target.name
        job["filepath"] = str(target)
        job["progress"] = 100.0
        job["phase"] = "done"
        job["status"] = "done"
        job["updated"] = time.time()
        self.send_json(200, {"ok": True, "filename": target.name})

    def handle_admin_command(self) -> None:
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_error_json(400, f"Ungültige Anfrage: {exc}")
            return
        command = str(data.get("command") or "").strip().lower()
        message = str(data.get("message") or "").strip()[:200]
        try:
            minutes = float(data.get("minutes") or 0)
        except (TypeError, ValueError):
            minutes = 0.0
        minutes = max(0.0, min(minutes, 24 * 60))
        now = time.time()

        if command == "cancel":
            with STATE_LOCK:
                clear_schedule()
                LAST_EVENT.update({"text": "Geplante Aktion wurde abgebrochen.", "at": now, "action": "cancel"})
                save_state()
            self.send_json(200, {"ok": True, "status": status_payload()})
            return

        if command not in SCHEDULE_ACTIONS:
            self.send_error_json(400, "Unbekannter Befehl.")
            return

        if not agent_online():
            self.send_error_json(
                409,
                "Der Download-Server (Laptop) ist nicht erreichbar. Bitte den Agent auf dem Laptop starten.",
            )
            return

        if command == "start" and str(AGENT_STATE["state"]) not in ("stopped", "running"):
            self.send_error_json(409, "Der Server ist gerade nicht in einem startbaren Zustand.")
            return

        with STATE_LOCK:
            SCHEDULE.update(
                {
                    "id": uuid.uuid4().hex,
                    "action": command,
                    "at": now + (0 if command == "start" else minutes * 60),
                    "message": message,
                    "created": now,
                }
            )
            save_state()
            schedule = dict(SCHEDULE)
        self.send_json(200, {"ok": True, "schedule": status_payload()["schedule"], "action": schedule["action"]})

    def handle_admin_state(self) -> None:
        jobs = []
        with JOBS_LOCK:
            for job in sorted(JOBS.values(), key=lambda j: j["created"], reverse=True)[:20]:
                jobs.append(
                    {
                        "id": job["id"],
                        "status": job["status"],
                        "phase": job["phase"],
                        "progress": round(float(job["progress"]), 1),
                        "runner": job.get("runner", "local"),
                        "filename": job["filename"],
                        "error": job["error"],
                        "url": job["url"][:120],
                    }
                )
        payload = status_payload()
        payload.update(
            {
                "jobs": jobs,
                "queue": sum(1 for j in JOBS.values() if j["status"] in ("queued", "running")),
                "agent": {
                    "online": agent_online(),
                    "state": AGENT_STATE["state"],
                    "hostname": AGENT_STATE["hostname"],
                    "version": AGENT_STATE["version"],
                    "ytdlp_version": AGENT_STATE["ytdlp_version"],
                    "platform": AGENT_STATE["platform"],
                    "last_seen": AGENT_STATE["last_seen"] or None,
                },
                "limits": {
                    "max_concurrent": MAX_CONCURRENT,
                    "max_file_size": MAX_FILE_SIZE,
                    "rate_limit": RATE_LIMIT,
                },
            }
        )
        self.send_json(200, payload)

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

        if path == "/api/status":
            self.send_json(200, status_payload())
            return

        if path == "/api/admin/state":
            if not self.require_admin():
                return
            self.handle_admin_state()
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

        if path == "/api/agent/poll":
            if not self.require_agent():
                return
            self.handle_agent_poll()
            return

        if path == "/api/agent/state":
            if not self.require_agent():
                return
            self.handle_agent_state()
            return

        if path.startswith("/api/agent/job/"):
            if not self.require_agent():
                return
            rest = path[len("/api/agent/job/"):].strip("/")
            jid, _, action = rest.partition("/")
            if not jid or not action:
                self.send_error_json(404, "Nicht gefunden.")
                return
            if action == "progress":
                self.handle_agent_progress(jid)
            elif action == "fail":
                self.handle_agent_fail(jid)
            elif action == "upload":
                self.handle_agent_upload(jid)
            else:
                self.send_error_json(404, "Nicht gefunden.")
            return

        if path == "/api/admin/command":
            if not self.require_admin():
                return
            self.handle_admin_command()
            return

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

        agent_ready = agent_online() and str(AGENT_STATE["state"]) == "running"
        tools_ready = bool(AGENT_STATE.get("tools_ready"))
        if is_youtube_url(url):
            if not agent_ready:
                self.send_error_json(
                    503,
                    "Der Download-Server (Laptop) ist ausgeschaltet. YouTube ist nur darüber erreichbar.",
                )
                return
            if not tools_ready:
                self.send_error_json(
                    503,
                    "Der Download-Server (Laptop) lädt gerade seine Werkzeuge "
                    "(yt-dlp und ffmpeg). Das dauert nur beim ersten Mal ein bis zwei Minuten – "
                    "bitte gleich erneut versuchen.",
                )
                return

        # Ohne fertige Werkzeuge übernimmt die Cloud (funktioniert für alle
        # Seiten außer YouTube).
        runner = "agent" if (agent_ready and tools_ready) else "local"
        job = create_job(url, fmt, quality, runner=runner)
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
    print(f"  Agent:   {'Token gesetzt' if AGENT_TOKEN else 'kein AGENT_TOKEN (Laptop-Modus aus)'}")
    print(f"  Admin:   {'Token gesetzt' if ADMIN_TOKEN else 'kein ADMIN_TOKEN (Fernsteuerung aus)'}")
    print(f"  Lokal:   http://localhost:{PORT}")

    load_state()
    if schedule_active():
        print(f"  Plan:    {SCHEDULE['action']} in {max(0, int(float(SCHEDULE['at']) - time.time()))} s")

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
