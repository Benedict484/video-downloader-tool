#!/usr/bin/env python3
"""
ServerConsole – steuert den Laptop-Server (Video Downloader Agent) aus der Ferne.

Die Befehle werden zu 100 % auf dem Laptop ausgeführt. Diese Konsole schickt
nur den Auftrag an den Server (Render), der Laptop holt ihn sich ab.

Befehle:
  /shutdown [Minuten] ["Nachricht"]   Download-Server ausschalten
  /restart  [Minuten] ["Nachricht"]   Download-Server neu starten
  /start    ["Nachricht"]             Download-Server wieder starten
  /poweroff [Minuten] ["Nachricht"]   Laptop wirklich herunterfahren
  /reboot   [Minuten] ["Nachricht"]   Laptop wirklich neu starten
  /cancel                             Geplante Aktion abbrechen
  /status                             Zustand, Zeitplan und letzte Meldung
  /jobs                               Aufträge anzeigen
  /ping                               Verbindung und Server prüfen
  /help                               Hilfe
  /exit                               Beenden

Alles nach dem Befehl ist optional. Beispiele:
  /shutdown
  /shutdown 5
  /shutdown 5 "Wartung – bitte später erneut versuchen"
  /restart 2 "Update wird eingespielt"
  /start
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

APP_NAME = "VideoDownloaderConsole"
VERSION = "1.0.0"

API_BASE_DEFAULT = "https://video-downloader-tool-fqmt.onrender.com"
ADMIN_TOKEN_DEFAULT = "7fc314b409dca8a7327343cf8aa0e2ef6af26117bdf84656"

CONFIG_DIR = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")) / APP_NAME
CONFIG_FILE = CONFIG_DIR / "config.json"

USE_COLOR = True


# --------------------------------------------------------------------------
# Farben
# --------------------------------------------------------------------------

def enable_ansi() -> None:
    global USE_COLOR
    if not sys.stdout.isatty():
        USE_COLOR = False
        return
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleOutputCP(65001)
        kernel32.SetConsoleCP(65001)
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        USE_COLOR = False


def color(text: str, code: str) -> str:
    if not USE_COLOR:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def green(text: str) -> str:
    return color(text, "32")


def red(text: str) -> str:
    return color(text, "31")


def yellow(text: str) -> str:
    return color(text, "33")


def cyan(text: str) -> str:
    return color(text, "36")


def dim(text: str) -> str:
    return color(text, "90")


# --------------------------------------------------------------------------
# Konfiguration
# --------------------------------------------------------------------------

class ConsoleError(Exception):
    pass


def load_config() -> dict:
    cfg = {"api_base": API_BASE_DEFAULT, "admin_token": ADMIN_TOKEN_DEFAULT}
    if CONFIG_FILE.is_file():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in cfg:
                    value = data.get(key)
                    if value not in (None, ""):
                        cfg[key] = value
        except Exception as exc:  # noqa: BLE001
            print(yellow(f"Hinweis: config.json konnte nicht gelesen werden ({exc})."))

    env_api = os.environ.get("VDT_API_BASE", "").strip()
    env_token = os.environ.get("VDT_ADMIN_TOKEN", "").strip()
    if env_api:
        cfg["api_base"] = env_api
    if env_token:
        cfg["admin_token"] = env_token
    cfg["api_base"] = str(cfg["api_base"]).rstrip("/")

    if not CONFIG_FILE.is_file():
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_text(
                json.dumps(cfg, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass
    return cfg


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def request(api: str, method: str, path: str, payload: dict | None = None,
            admin_token: str = "", timeout: float = 90) -> tuple[int, dict]:
    data = None
    headers = {
        "Accept": "application/json",
        "User-Agent": f"{APP_NAME}/{VERSION}",
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if admin_token:
        headers["X-Admin-Token"] = admin_token

    req = urllib.request.Request(api + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            try:
                return response.status, json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                return response.status, {"error": raw.decode("utf-8", "replace")[:300]}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"error": raw[:300]}
    except urllib.error.URLError as exc:
        raise ConsoleError(
            f"Server nicht erreichbar ({exc.reason}).\n"
            "Bitte Internetverbindung prüfen. Render schläft nach 15 Minuten Ruhe ein – "
            "der erste Aufruf kann bis zu 60 Sekunden dauern."
        ) from exc
    except TimeoutError as exc:
        raise ConsoleError(
            "Zeitüberschreitung. Der Server wacht vielleicht gerade auf – "
            "bitte den Befehl noch einmal senden."
        ) from exc


# --------------------------------------------------------------------------
# Formatierung
# --------------------------------------------------------------------------

ACTION_LABELS = {
    "shutdown": "Ausschalten",
    "restart": "Neustart",
    "start": "Starten",
    "poweroff": "Herunterfahren (PC)",
    "reboot": "Neustart (PC)",
}

STATE_LABELS = {
    "running": ("läuft", green),
    "stopped": ("ausgeschaltet", yellow),
    "restarting": ("Neustart läuft", yellow),
    "powering_off": ("fährt herunter", yellow),
    "offline": ("nicht erreichbar", red),
    "unknown": ("unbekannt", yellow),
}


def human_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes}:{sec:02d}"


def human_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"vor {seconds} Sek."
    if seconds < 3600:
        return f"vor {seconds // 60} Min."
    if seconds < 86400:
        return f"vor {seconds // 3600} Std."
    return f"vor {seconds // 86400} Tagen"


def state_label(state: str) -> str:
    label, paint = STATE_LABELS.get(state, (state, yellow))
    return paint(label)


def print_status(api: str, token: str) -> None:
    status, data = request(api, "GET", "/api/status", timeout=45)
    if status != 200:
        raise ConsoleError(f"Status konnte nicht geladen werden: {data.get('error') or status}")

    online = bool(data.get("online"))
    state = str(data.get("state") or "unknown")
    dot = green("●") if online else red("●")
    line = f"{dot} Download-Server: {state_label(state)}"
    if data.get("hostname"):
        line += dim(f"  ({data['hostname']})")
    print(line)
    if data.get("ytdlp_version"):
        print(dim(f"  yt-dlp: {data['ytdlp_version']}"))

    if not data.get("agent_configured"):
        print(red("  Auf dem Server ist kein Agent-Token eingerichtet (AGENT_TOKEN in Render)."))

    schedule = data.get("schedule")
    if schedule:
        left = human_duration(int(schedule.get("seconds_left") or 0))
        label = ACTION_LABELS.get(str(schedule.get("action")), str(schedule.get("action")))
        text = f"  Geplant: {label} in {left}"
        message = str(schedule.get("message") or "")
        if message:
            text += f' – "{message}"'
        print(yellow(text))

    event = data.get("last_event")
    if event and event.get("text"):
        server_time = float(data.get("server_time") or time.time())
        age = human_age(server_time - float(event.get("at") or server_time))
        print(dim(f"  Zuletzt: {event['text']}  ({age})"))


def print_jobs(api: str, token: str) -> None:
    status, data = request(api, "GET", "/api/admin/state", admin_token=token, timeout=45)
    if status == 401:
        raise ConsoleError("Admin-Token ist ungültig. Bitte config.json prüfen.")
    if status == 503:
        raise ConsoleError(str(data.get("error") or "Fernsteuerung ist auf dem Server nicht eingerichtet."))
    if status != 200:
        raise ConsoleError(f"Aufträge konnten nicht geladen werden: {data.get('error') or status}")

    jobs = data.get("jobs") or []
    if not jobs:
        print(dim("  Keine Aufträge."))
        return
    print(dim(f"  {data.get('queue', 0)} offen/in Arbeit, {len(jobs)} angezeigt:"))
    for job in jobs[:12]:
        state = str(job.get("status"))
        marker = {
            "queued": yellow("…"),
            "running": cyan("▶"),
            "done": green("✔"),
            "error": red("✖"),
            "canceled": dim("–"),
        }.get(state, "?")
        progress = f"{float(job.get('progress') or 0):3.0f}%"
        runner = "Laptop" if job.get("runner") == "agent" else "Cloud"
        name = job.get("filename") or job.get("url") or job.get("id", "")[:8]
        print(f"  {marker} {job.get('id', '')[:8]}  {runner:6}  {progress}  {str(name)[:70]}")
        if job.get("error"):
            print(red(f"      {str(job['error'])[:150]}"))


def print_health(api: str) -> float:
    started = time.perf_counter()
    status, data = request(api, "GET", "/api/health", timeout=90)
    elapsed = (time.perf_counter() - started) * 1000
    if status != 200:
        raise ConsoleError(f"Server antwortet mit HTTP {status}.")
    print(green(f"✔ Server erreichbar ({elapsed:.0f} ms)"))
    print(dim(f"  yt-dlp: {data.get('ytdlp_version')} · max. Datei: {data.get('max_file_size')}"))
    return elapsed


# --------------------------------------------------------------------------
# Befehle
# --------------------------------------------------------------------------

def parse_minutes_and_message(rest: str) -> tuple[float, str]:
    """Liest '5 "Text"' oder '5 Text' oder nur 'Text'."""
    rest = (rest or "").strip()
    if not rest:
        return 0.0, ""

    minutes = 0.0
    message = ""

    quoted = re.search(r'"([^"]*)"', rest) or re.search(r"'([^']*)'", rest)
    if quoted:
        message = quoted.group(1).strip()
        rest = (rest[:quoted.start()] + " " + rest[quoted.end():]).strip()

    if rest:
        first, _, remainder = rest.partition(" ")
        first = first.replace(",", ".")
        if re.fullmatch(r"\d+(?:\.\d+)?", first):
            minutes = float(first)
            if remainder.strip():
                message = (message + " " + remainder.strip()).strip()
        else:
            message = (message + " " + rest).strip()

    if minutes < 0 or minutes > 1440:
        raise ConsoleError("Die Zeit muss zwischen 0 und 1440 Minuten liegen.")
    return minutes, message[:200]


def send_command(api: str, token: str, command: str, minutes: float, message: str) -> dict:
    status, data = request(
        api,
        "POST",
        "/api/admin/command",
        {"command": command, "minutes": minutes, "message": message},
        admin_token=token,
        timeout=45,
    )
    if status == 401:
        raise ConsoleError("Admin-Token ist ungültig. Bitte config.json prüfen.")
    if status == 503:
        raise ConsoleError(str(data.get("error") or "Fernsteuerung ist auf dem Server nicht eingerichtet."))
    if status == 409:
        raise ConsoleError(str(data.get("error") or "Der Laptop ist nicht erreichbar."))
    if status != 200:
        raise ConsoleError(str(data.get("error") or f"Server antwortet mit HTTP {status}."))
    return data


def watch_schedule(api: str, token: str, seconds: int = 15) -> None:
    """Zeigt die Restzeit live an, bis die Aktion ausgeführt wurde."""
    end = time.monotonic() + seconds
    live = sys.stdout.isatty()
    last_line = ""
    while time.monotonic() < end:
        try:
            status, data = request(api, "GET", "/api/status", timeout=20)
        except ConsoleError:
            return
        if status != 200:
            return
        schedule = data.get("schedule")
        if not schedule:
            if live and last_line:
                print("\r" + " " * len(last_line) + "\r", end="")
            state = str(data.get("state") or "unknown")
            event = (data.get("last_event") or {}).get("text") or ""
            print(green(f"✔ Ausgeführt. Status: {STATE_LABELS.get(state, (state,))[0]}") + (f" · {event}" if event else ""))
            return
        label = ACTION_LABELS.get(str(schedule.get("action")), str(schedule.get("action")))
        left = human_duration(int(schedule.get("seconds_left") or 0))
        message = str(schedule.get("message") or "")
        line = f"  {label} in {left}" + (f' – "{message}"' if message else "")
        if live:
            print("\r" + line.ljust(len(last_line)), end="", flush=True)
            last_line = line
        time.sleep(1.5)
    if live and last_line:
        print()


HELP_TEXT = """
Verfügbare Befehle
──────────────────
  /shutdown [Minuten] ["Nachricht"]
      Schaltet den Download-Server aus. Ohne Zeit sofort.
      Beispiel: /shutdown 5 "Wartung bis 18 Uhr"

  /restart [Minuten] ["Nachricht"]
      Startet den Download-Server neu.
      Beispiel: /restart 2 "Update wird eingespielt"

  /start ["Nachricht"]
      Startet den Download-Server wieder (nur wenn der Laptop läuft).

  /poweroff [Minuten] ["Nachricht"]
      Fährt den LAPTOP wirklich herunter. Danach ist /start NICHT möglich,
      weil ein ausgeschalteter Laptop nicht aus der Ferne hochfahren kann.

  /reboot [Minuten] ["Nachricht"]
      Startet den LAPTOP wirklich neu. Der Agent startet danach automatisch
      wieder (Autostart), sofern er auf dem Laptop eingerichtet ist.

  /cancel      Geplante Aktion abbrechen
  /status      Zustand, Zeitplan und letzte Meldung anzeigen
  /jobs        Aufträge anzeigen
  /ping        Verbindung zum Server prüfen
  /help        Diese Hilfe
  /exit        Konsole beenden

Zeit und Nachricht sind optional. Die Nachricht erscheint auf der Website.
""".strip()


def print_help() -> None:
    print(HELP_TEXT)


def run_command(line: str, api: str, token: str, *, interactive: bool, assume_yes: bool) -> bool:
    """Führt einen Befehl aus. Rückgabe False bedeutet: Konsole beenden."""
    line = line.strip()
    if not line:
        return True
    if not line.startswith("/"):
        line = "/" + line

    name, _, rest = line.partition(" ")
    name = name.lower()
    rest = rest.strip()

    try:
        if name in ("/exit", "/quit"):
            return False

        if name in ("/help", "/h", "/?"):
            print_help()
            return True

        if name == "/status":
            print_status(api, token)
            return True

        if name in ("/jobs", "/queue"):
            print_jobs(api, token)
            return True

        if name == "/ping":
            print_health(api)
            print_status(api, token)
            return True

        if name == "/cancel":
            send_command(api, token, "cancel", 0, "")
            print(green("✔ Geplante Aktion abgebrochen."))
            print_status(api, token)
            return True

        if name in ("/shutdown", "/restart", "/start", "/poweroff", "/reboot"):
            command = name[1:]
            minutes, message = parse_minutes_and_message(rest)

            if command in ("poweroff", "reboot"):
                if command == "poweroff":
                    warning = (
                        "ACHTUNG: Der Laptop wird wirklich heruntergefahren. "
                        "Ein ausgeschalteter Laptop kann NICHT aus der Ferne gestartet werden."
                    )
                else:
                    warning = (
                        "ACHTUNG: Der Laptop wird wirklich neu gestartet. "
                        "Der Agent startet danach automatisch wieder (Autostart)."
                    )
                print(yellow(warning))
                if interactive and not assume_yes:
                    answer = input("Wirklich? (ja/nein) ").strip().lower()
                    if answer not in ("ja", "j", "yes", "y"):
                        print(dim("Abgebrochen."))
                        return True
                elif not assume_yes:
                    raise ConsoleError(
                        "Sicherheitsabfrage nötig: Bitte --yes anhängen "
                        "(z. B. ServerConsole.exe /poweroff --yes)."
                    )

            data = send_command(api, token, command, minutes, message)
            label = ACTION_LABELS.get(command, command)
            schedule = data.get("schedule") or {}
            left = int(schedule.get("seconds_left") or 0)
            text = f"✔ {label} geplant"
            text += " – wird sofort ausgeführt" if left <= 0 else f" in {human_duration(left)}"
            if message:
                text += f' – "{message}"'
            print(green(text))
            print(dim("  Die Meldung erscheint auf der Website."))
            watch_schedule(api, token, seconds=20 if left <= 5 else 6)
            return True

        print(red(f"Unbekannter Befehl: {name}") + dim("  (/help zeigt alle Befehle)"))
        return True

    except ConsoleError as exc:
        print(red(f"✖ {exc}"))
        return True
    except KeyboardInterrupt:
        print()
        return False


def banner(api: str) -> None:
    print(cyan("=" * 66))
    print(cyan("  Video Downloader – ServerConsole"))
    print(cyan(f"  Verbunden mit: {api}"))
    print(cyan("=" * 66))
    print(dim("  /help zeigt alle Befehle. Mit /exit beendest du die Konsole.\n"))


def main(argv: list[str]) -> int:
    enable_ansi()
    args = list(argv[1:])

    assume_yes = "--yes" in args or "-y" in args
    args = [a for a in args if a not in ("--yes", "-y")]

    api_override = ""
    token_override = ""
    if "--url" in args:
        index = args.index("--url")
        if index + 1 < len(args):
            api_override = args[index + 1]
            del args[index:index + 2]
    if "--token" in args:
        index = args.index("--token")
        if index + 1 < len(args):
            token_override = args[index + 1]
            del args[index:index + 2]

    if "--version" in args:
        print(f"{APP_NAME} {VERSION}")
        return 0

    cfg = load_config()
    api = (api_override or cfg["api_base"]).rstrip("/")
    token = token_override or str(cfg["admin_token"])

    if "--help" in args or "-h" in args:
        print(f"{APP_NAME} {VERSION}\n")
        print(HELP_TEXT)
        print("\nOptionen: --url <Adresse> · --token <Token> · --yes · --version")
        return 0

    if not token:
        print(red("FEHLER: Kein Admin-Token vorhanden. Bitte config.json prüfen."))
        return 1

    one_shot = " ".join(args).strip()

    if one_shot:
        return 0 if run_command(one_shot, api, token, interactive=False, assume_yes=assume_yes) else 0

    banner(api)
    try:
        print(dim("Prüfe Verbindung …"))
        print_health(api)
        print()
    except ConsoleError as exc:
        print(red(f"✖ {exc}"))
        print(dim("Die Befehle funktionieren trotzdem – bitte später erneut versuchen.\n"))

    while True:
        try:
            line = input(cyan("laptop") + "> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not run_command(line, api, token, interactive=True, assume_yes=assume_yes):
            break
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    raise SystemExit(main(sys.argv))
