#!/usr/bin/env python3
"""
Video Downloader Tool - local web server + download API.

Uses yt-dlp + ffmpeg from the "YT DLP" folder (Windows) or from PATH
(Linux/Docker). Serves the frontend from ./web and a small JSON API.

Start:  python server.py
Then:   http://localhost:8000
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
# Configuration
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
JOB_TTL = int(os.environ.get("JOB_TTL", str(6 * 60 * 60)))  # seconds
RATE_LIMIT = int(os.environ.get("RATE_LIMIT", "20"))  # jobs per IP/hour

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# --------------------------------------------------------------------------
# locate yt-dlp / ffmpeg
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

# Optional: cookies for YouTube/Instagram etc. (often needed on a server).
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
        print(f"[warn] Could not write cookies: {exc}")
        return None
    return target


def analyze_cookies(path: Path) -> dict[str, object]:
    """Counts YouTube cookies and checks whether a logged-in session is included."""
    info: dict[str, object] = {"set": True, "youtube": 0, "login": False}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return info
    # LOGIN_INFO is only set by Google for signed-in accounts.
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
    # Prefer Base64; also accept raw Netscape text for convenience.
    for candidate in (decoded, _cookies_env.encode("utf-8")):
        COOKIES_FILE = write_cookies(candidate)
        if COOKIES_FILE:
            break
    if COOKIES_FILE is None:
        print("[warn] YTDLP_COOKIES_B64 is neither valid Base64 nor a Netscape cookie file.")
elif os.environ.get("YTDLP_COOKIES"):
    candidate = Path(os.environ["YTDLP_COOKIES"]).expanduser()
    if candidate.is_file():
        COOKIES_FILE = candidate

if COOKIES_FILE:
    COOKIE_INFO = analyze_cookies(COOKIES_FILE)
    if not COOKIE_INFO["youtube"]:
        print("[warn] Cookie file contains no youtube.com cookies (wrong file exported?)")
    if not COOKIE_INFO["login"]:
        print("[warn] Cookie file contains no LOGIN_INFO - export was probably not logged in.")

YTDLP_PROXY = os.environ.get("YTDLP_PROXY", "").strip()
YTDLP_EXTRACTOR_ARGS = os.environ.get("YTDLP_EXTRACTOR_ARGS", "").strip()
YTDLP_SLEEP_REQUESTS = os.environ.get("YTDLP_SLEEP_REQUESTS", "1").strip()

# --------------------------------------------------------------------------
# Download agent on the home machine (residential IP)
# --------------------------------------------------------------------------

AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "").strip()
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "").strip()
AGENT_TIMEOUT = int(os.environ.get("AGENT_TIMEOUT", "30"))  # seconds without poll = offline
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
# Free-text info shown on the website (set with /msg). May contain countdown
# placeholders such as $time: 5m$ or $time2: 16:00$.
NOTICE: dict[str, object] = {"id": None, "template": "", "created": None}

SCHEDULE_ACTIONS = {"shutdown", "restart", "start", "poweroff", "reboot"}


def save_state() -> None:
    """Saves schedule/state so a Render restart does not forget anything."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = {"schedule": SCHEDULE, "last_event": LAST_EVENT, "agent": AGENT_STATE, "notice": NOTICE}
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] Could not save state: {exc}")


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
        notice = data.get("notice") or {}
        if isinstance(notice, dict) and notice.get("template"):
            NOTICE.update(notice)
        agent = data.get("agent") or {}
        if isinstance(agent, dict):
            for key in ("hostname", "version", "state", "ytdlp_version", "platform", "message", "tools_ready"):
                if agent.get(key) is not None:
                    AGENT_STATE[key] = agent[key]
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] Could not load state: {exc}")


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
        "notice": (
            {"id": NOTICE["id"], "template": NOTICE["template"], "created": NOTICE["created"]}
            if NOTICE.get("template")
            else None
        ),
        "server_time": now,
        "agent_configured": bool(AGENT_TOKEN),
    }


# --------------------------------------------------------------------------
# Formats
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
# Job management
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
    """Runs yt-dlp for analysis only (no download) and returns the relevant log lines."""
    if not YTDLP:
        return {"ok": False, "error": "yt-dlp not found."}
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
        return {"ok": False, "error": "Diagnostics timed out (100 s)."}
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
        return None, "Invalid link."
    value = raw.strip()
    if not value:
        return None, "Please enter a link."
    if len(value) > 2048:
        return None, "The link is too long."
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None, "Please enter a full link starting with http:// or https://."
    host = parsed.hostname.lower().strip("[]")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return None, "This link is not allowed."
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
            return None, "This link is not allowed."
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
                "YouTube requires a login for this video (bot protection). "
                "Please provide a cookies file on the server – guide: "
                "GUIDE.md, section 6.3."
            )
        return (
            "YouTube blocks this server (bot protection due to the data-center IP). "
            "The link itself is fine. On a cloud host only a residential IP helps "
            "(YTDLP_PROXY) – cookies are invalidated by YouTube in that case. "
            "Details: GUIDE.md, section 5.3."
        )
    if (
        "winerror 2" in low
        or "das system kann die angegebene datei nicht finden" in low
        or "the system cannot find the file specified" in low
    ):
        return (
            "A tool is still missing on the server (yt-dlp or ffmpeg). "
            "The agent is downloading it right now – please try again in a few minutes."
        )
    if "certificate verify failed" in low or "certificate_verify_failed" in low:
        return (
            "The server could not download the tools securely "
            "(certificate verification). Please check the server's date and time; "
            "the agent retries automatically."
        )
    if "private video" in low:
        return "This video is private."
    if "video unavailable" in low or "this video is unavailable" in low:
        return "This video is not available."
    if "unsupported url" in low:
        return "This link is not supported."
    if "http error 403" in low or "403 forbidden" in low:
        return "The provider denied access (403)."
    if "http error 429" in low or "too many requests" in low:
        return "Too many requests at the provider. Please try again later."
    if "is not a valid url" in low:
        return "The link is invalid."
    if cleaned.upper().startswith("ERROR:"):
        cleaned = cleaned[6:].strip()
    if not cleaned:
        cleaned = "Unknown error while downloading."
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
        # Do not keep too many jobs in memory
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
    """Cleanly finish jobs that an agent picked up but no longer reports."""
    now = time.time()
    with JOBS_LOCK:
        for job in JOBS.values():
            if job.get("runner") != "agent" or job["status"] not in ("queued", "running"):
                continue
            last = max(float(job.get("updated") or 0), float(job.get("assigned") or 0))
            if last and now - last > AGENT_JOB_TIMEOUT:
                job["status"] = "error"
                job["phase"] = "error"
                job["error"] = "The download server lost the connection. Please try again."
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
    """Starts yt-dlp once and returns the exit code and the last log lines."""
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
            # Invalid cookies can even make extraction worse:
            # then retry once without cookies.
            if use_cookies and len(attempts) > 1 and is_block_error(message):
                print(f"[job {job['id'][:8]}] Blocked with cookies, retrying without cookies.", flush=True)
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
            job["error"] = "No file was produced."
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
            # Remove leftovers (e.g. .part), keep the finished file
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
    """Hand the oldest waiting job to the agent (only ever one)."""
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


def event_text(action: str) -> str:
    # The custom message is intentionally NOT appended here. It is only shown
    # during the countdown (as part of the schedule) and disappears afterwards.
    return {
        "shutdown": "Server was switched off.",
        "restart": "Server was restarted.",
        "start": "Server was started.",
        "poweroff": "Server was powered off.",
        "reboot": "Server was rebooted.",
    }.get(action, "Action executed.")


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "VideoDownloaderTool/1.0"
    protocol_version = "HTTP/1.0"

    # ----- Helpers -------------------------------------------------------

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
            raise ValueError("Empty request.")
        if length > 64 * 1024:
            raise ValueError("Request is too large.")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid request.")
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
            self.send_error_json(503, "Agent is not configured on the server (AGENT_TOKEN missing).")
            return False
        if not self.token_ok("X-Agent-Token", AGENT_TOKEN):
            self.send_error_json(401, "Agent token invalid.")
            return False
        return True

    def require_admin(self) -> bool:
        if not ADMIN_TOKEN:
            self.send_error_json(503, "Admin is not configured on the server (ADMIN_TOKEN missing).")
            return False
        if not self.token_ok("X-Admin-Token", ADMIN_TOKEN):
            self.send_error_json(401, "Admin token invalid.")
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
                clear_schedule()
                LAST_EVENT.update({"text": event_text(action), "at": now, "action": action})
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
            self.send_error_json(400, f"Invalid request: {exc}")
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
                clear_schedule()
                LAST_EVENT.update({"text": event_text(action), "at": now, "action": action})
                save_state()
        self.send_json(200, {"ok": True, "status": status_payload()})

    def handle_agent_progress(self, jid: str) -> None:
        job = JOBS.get(jid)
        if not job or job.get("runner") != "agent":
            self.send_error_json(404, "Job not found.")
            return
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_error_json(400, f"Invalid request: {exc}")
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
            self.send_error_json(404, "Job not found.")
            return
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError):
            data = {}
        message = str(data.get("error") or "Unknown error while downloading.")
        if job["canceled"] or data.get("canceled"):
            # The user (or a shutdown) canceled the job.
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
            self.send_error_json(404, "Job not found.")
            return
        if job["status"] in ("done", "canceled"):
            self.send_error_json(409, "Job is already finished.")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            self.send_error_json(400, "Empty file.")
            return
        if length > MAX_FILE_BYTES + 8 * 1024 * 1024:
            self.send_error_json(413, "The file is too large.")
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
                        # Sign of life so the reaper does not treat a long upload
                        # on a slow connection as an error.
                        job["updated"] = time.time()
                        last_touch = time.time()
        except OSError as exc:  # noqa: BLE001
            self.send_error_json(500, f"Could not save the file: {exc}")
            return
        if remaining > 0 or not target.is_file() or target.stat().st_size == 0:
            try:
                target.unlink()
            except OSError:
                pass
            self.send_error_json(400, "Transfer incomplete.")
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
            self.send_error_json(400, f"Invalid request: {exc}")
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
                LAST_EVENT.update({"text": "Scheduled action was canceled.", "at": now, "action": "cancel"})
                save_state()
            self.send_json(200, {"ok": True, "status": status_payload()})
            return

        # /msg: publish or clear a free-text info notice on the website.
        # Works without the agent being online and never triggers an action.
        if command in ("msg", "message"):
            template = str(data.get("text") or "").strip()[:500]
            with STATE_LOCK:
                if template:
                    NOTICE.update({"id": uuid.uuid4().hex, "template": template, "created": now})
                else:
                    NOTICE.update({"id": None, "template": "", "created": None})
                save_state()
            self.send_json(200, {"ok": True, "status": status_payload()})
            return

        if command not in SCHEDULE_ACTIONS:
            self.send_error_json(400, "Unknown command.")
            return

        if not agent_online():
            self.send_error_json(
                409,
                "The download server is unreachable. Please start the agent on the server.",
            )
            return

        if command == "start" and str(AGENT_STATE["state"]) not in ("stopped", "running"):
            self.send_error_json(409, "The server is not in a startable state right now.")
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

    # ----- Methods --------------------------------------------------------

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
                self.send_error_json(400, "Invalid clients parameter.")
                return
            if active_jobs() >= MAX_CONCURRENT:
                self.send_error_json(429, "A download is running right now. Please try again shortly.")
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
                self.send_error_json(404, "Job not found.")
                return
            self.send_json(200, public_job(job))
            return

        if path.startswith("/api/files/"):
            self.serve_file(path)
            return

        if path.startswith("/api/"):
            self.send_error_json(404, "Not found.")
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
                self.send_error_json(404, "Not found.")
                return
            if action == "progress":
                self.handle_agent_progress(jid)
            elif action == "fail":
                self.handle_agent_fail(jid)
            elif action == "upload":
                self.handle_agent_upload(jid)
            else:
                self.send_error_json(404, "Not found.")
            return

        if path == "/api/admin/command":
            if not self.require_admin():
                return
            self.handle_admin_command()
            return

        if path != "/api/jobs":
            self.send_error_json(404, "Not found.")
            return

        if YTDLP is None:
            self.send_error_json(500, "yt-dlp was not found.")
            return

        ip = self.client_ip()
        if not rate_limit_ok(ip):
            self.send_error_json(429, "Too many requests. Please try again later.")
            return

        if active_jobs() >= MAX_CONCURRENT + 4:
            self.send_error_json(429, "The server is busy right now. Please wait a moment.")
            return

        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_error_json(400, f"Invalid request: {exc}")
            return

        url, error = validate_url(data.get("url", ""))
        if error or not url:
            self.send_error_json(400, error or "Invalid link.")
            return

        fmt = str(data.get("format", "mp3")).lower()
        if fmt not in ALL_FORMATS:
            self.send_error_json(400, "Unknown format.")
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
                    "The download server is off. YouTube is only available through it.",
                )
                return
            if not tools_ready:
                self.send_error_json(
                    503,
                    "The download server is loading its tools right now "
                    "(yt-dlp and ffmpeg). This only takes a minute or two the first time – "
                    "please try again shortly.",
                )
                return

        # Without ready tools the cloud takes over (works for all
        # sites except YouTube).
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
            self.send_error_json(404, "Not found.")
            return
        jid = path[len("/api/jobs/"):].strip("/")
        job = JOBS.get(jid)
        if not job:
            self.send_error_json(404, "Job not found.")
            return
        job["canceled"] = True
        proc = job.get("process")
        if proc:
            stop_process(proc)
        if job["status"] == "queued":
            job["status"] = "canceled"
            job["phase"] = "canceled"
        self.send_json(200, {"ok": True})
        # Clean up once the worker is done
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

    # ----- Files -----------------------------------------------------------

    def serve_file(self, path: str) -> None:
        rest = path[len("/api/files/"):]
        parts = rest.split("/", 1)
        if len(parts) != 2:
            self.send_error_json(404, "File not found.")
            return
        jid = unquote(parts[0])
        name = unquote(parts[1])
        job = JOBS.get(jid)
        if not job or job["status"] != "done" or not job.get("filename"):
            self.send_error_json(404, "File not found.")
            return
        if name != job["filename"]:
            self.send_error_json(404, "File not found.")
            return
        file_path = Path(job["dir"]) / name
        try:
            file_path = file_path.resolve()
            file_path.relative_to(Path(job["dir"]).resolve())
        except (OSError, ValueError):
            self.send_error_json(404, "File not found.")
            return
        if not file_path.is_file():
            self.send_error_json(404, "File not found.")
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
            self.send_error_json(404, "Not found.")
            return
        if not target.is_file():
            self.send_error_json(404, "Not found.")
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

    def log_message(self, fmt: str, *args) -> None:  # log quietly
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {self.client_ip()} {fmt % args}\n")


def main() -> None:
    if YTDLP is None:
        print("ERROR: yt-dlp was not found.")
        print("Place yt-dlp.exe in 'YT DLP' or install it (pip install yt-dlp).")
        sys.exit(1)

    print("Video Downloader Tool")
    print(f"  yt-dlp:  {' '.join(YTDLP)} ({YTDLP_VERSION or 'unknown'})")
    print(f"  deno:    {DENO_VERSION or 'not found'}")
    print(f"  ffmpeg:  {FFMPEG_DIR or 'not found'}")
    if COOKIES_FILE:
        cookie_label = "set ({} YouTube cookies)".format(COOKIE_INFO["youtube"])
    else:
        cookie_label = "none"
    print(f"  Cookies: {cookie_label}")
    print(f"  Agent:   {'token set' if AGENT_TOKEN else 'no AGENT_TOKEN (agent mode off)'}")
    print(f"  Admin:   {'token set' if ADMIN_TOKEN else 'no ADMIN_TOKEN (remote control off)'}")
    print(f"  Local:   http://localhost:{PORT}")

    load_state()
    if schedule_active():
        print(f"  Plan:    {SCHEDULE['action']} in {max(0, int(float(SCHEDULE['at']) - time.time()))} s")

    # Remove old downloads on startup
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
        print("\nStopping server ...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
