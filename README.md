# Video Downloader Tool

Paste a link → Enter → choose a format (MP3, MP4, WAV, M4A, FLAC) → the download
starts. Every submitted link is stored in the Firebase Realtime Database under
`links/`.

The page shows only the title, the input field and the button – no marketing
copy, fully usable with keyboard and screen reader.

> **Want to put the page online without keeping your PC running?**
> → **[GUIDE.md](GUIDE.md)** – step by step for GitHub + Render.
> No Git, no Node, no Docker required. For YouTube the home server also runs
> (residential IP), see section 6 of the guide.

---

## Architecture

```
Browser (web/)                 Render (server.py)              Server (agent.py)
   |  link + format  ────────►  POST /api/jobs
   |                            job in the queue
   |                            ◄──────  POST /api/agent/poll (every 2 s)
   |                            ──────►  job: URL + format
   |                            ◄──────  progress + finished file (streamed)
   |  progress      ◄──────────  GET /api/jobs/<id>
   |  file          ◄──────────  GET /api/files/<id>/<name>
   |
   └─► Firebase RTDB (links/)   stores URL, timestamp, format
```

YouTube jobs go to the home server because YouTube blocks data-center IPs. The
server polls Render itself (outgoing HTTPS) – **no open port, no port
forwarding, no access to private files**. If the server is off, YouTube jobs are
rejected with HTTP 503; all other links keep working directly on Render.

Everything can run together on **one** Render service: `server.py` serves both
the website from `web/` and the API. That is why normally **no** backend address
has to be configured (`apiBase: ""`).

The download is asynchronous. The API answers immediately, the browser polls the
progress, and the finished file is then delivered as a real download. This also
works on hosts with short HTTP timeouts.

---

## Run locally (optional, development only)

Requirement: Python 3.

```
start-windows.bat
```

or:

```
python server.py
```

→ <http://localhost:8000>

This uses `yt-dlp.exe` and `ffmpeg.exe` from the `YT DLP` folder. For the cloud
variant these files are **not** needed (Render installs both itself).

---

## Deployment

### Recommended: everything on Render

One Docker service, one URL, done. Details: **[GUIDE.md](GUIDE.md)**, section 2.

- `Dockerfile` installs ffmpeg, yt-dlp including the EJS solver and Deno, and starts `server.py`.
- `render.yaml` describes the service (free plan, health check).
- `web/` is served as well.

### Optional: Netlify as the frontend

Only if you want a Netlify address. Netlify cannot run `.exe` files or convert
videos – the backend stays on Render.

1. Deploy the backend on Render.
2. In `web/assets/config.js` set `apiBase` to the Render URL (the default
   already points to `https://video-downloader-tool-fqmt.onrender.com`).
3. On Netlify publish the `web` folder
   (build command empty, publish directory `web`).

Details: GUIDE.md, section 3.

---

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/jobs` | `{ "url": "...", "format": "mp3", "quality": "best" }` → job ID |
| `GET` | `/api/jobs/<id>` | status, phase, progress, filename, error |
| `DELETE` | `/api/jobs/<id>` | cancel a job |
| `GET` | `/api/files/<id>/<name>` | download the finished file |
| `GET` | `/api/health` | yt-dlp/ffmpeg status, cookies and limits |
| `GET` | `/api/diagnostics[?url=…]` | yt-dlp analysis without download (troubleshooting) |
| `GET` | `/api/status` | public: server online?, state, schedule, last message, notice |
| `POST` | `/api/agent/poll` | agent fetches schedule + next job (`X-Agent-Token`) |
| `POST` | `/api/agent/state` | agent reports its state (`X-Agent-Token`) |
| `POST` | `/api/agent/job/<id>/progress` | report progress, fetch cancel signal |
| `POST` | `/api/agent/job/<id>/fail` | report an error |
| `POST` | `/api/agent/job/<id>/upload` | upload the finished file streamed (`X-Filename`) |
| `POST` | `/api/admin/command` | `shutdown`, `restart`, `start`, `poweroff`, `reboot`, `cancel`, `msg` (`X-Admin-Token`) |
| `GET` | `/api/admin/state` | jobs + agent details (`X-Admin-Token`) |

Supported formats: `mp3`, `mp4` (quality `best`, `2160`, `1440`, `1080`,
`720`, `480`, `360`), `wav`, `m4a`, `flac`.

`GET /api/health` additionally returns:

```json
{
  "ok": true,
  "ytdlp_version": "2026.11.23",
  "deno": "deno 2.9.8 (stable, …)",
  "cookies": { "set": true, "youtube": 22, "login": true }
}
```

`cookies.set` says whether a cookie file was loaded, `cookies.youtube` counts the
YouTube/Google cookies it contains (0 = wrong file exported), `cookies.login`
checks for `LOGIN_INFO` & co. (false = export came from a session that was not
logged in).

`GET /api/diagnostics[?url=…&clients=…]` runs yt-dlp for analysis only (no
download) and returns the relevant log lines – including `PO Token Providers`,
the player clients used and the cause of the error. Useful when the server
behaves differently than local. With `clients` a player client can be forced,
e.g. `?clients=web_safari` (allowed: `web_safari`, `mweb`, `tv`, `tv_simply`,
`web_embedded`, `android_vr`, `visionos`).

Example of a blocked data-center IP (Render Oregon, tested):

```
HTTP Error 429: Too Many Requests   (website)
HTTP Error 403: Forbidden           (player API, all clients)
The provided YouTube account cookies are no longer valid.
→ ERROR: Sign in to confirm you're not a bot.
```

Countermeasures in this order: test the Render region **Frankfurt** (free, new
IP range – as of 27.11.2026 also 403 there), then `YTDLP_PROXY` with a
residential IP (paid, per GB). Data-center proxies/VPNs and PO token providers
do not help here.

Tested and also blocked: all 11 player clients on Render Oregon **and**
Frankfurt (`tv_samsung`, `visionos`, `web`, `web_safari`, `mweb`, `tv`,
`tv_simply`, `tv_embedded`, `android`, `android_vr`, `ios`).

`notice` is the free-text info published with `/msg`. Only one notice exists at
a time: a new `/msg` replaces it, and `/delmsg` (or `/msg clear`) removes it.
The browser resolves the countdown placeholders `$time: 5m$` (minutes),
`$time: 2s$` (hours; `h` also works) and `$time2: 16:00$` (next occurrence in
Europe/Berlin). The custom message of a scheduled action is intentionally not
stored in `last_event`, so it disappears once the countdown ends.

---

## Firebase

`web/assets/config.js` only contains the `databaseURL`; writing happens via REST,
so no Firebase SDK is needed.

Stored when the link is submitted:

```json
{
  "url": "https://…",
  "createdAt": 1764160000000,
  "source": "your-site.onrender.com",
  "format": "mp3",
  "quality": "best"
}
```

`format`/`quality` are added once the download starts.

**Current state:** the database already accepts writes (tested). To tighten the
rules (recommended for a public page), enter the following in the Firebase
Console → Realtime Database → Rules:

```json
{
  "rules": {
    "links": {
      ".read": false,
      ".write": true,
      "$link": {
        ".validate": "newData.hasChildren(['url'])",
        "url": { ".validate": "newData.isString() && newData.val().length < 2048" },
        "format": { ".validate": "newData.isString()" },
        "quality": { ".validate": "newData.isString()" },
        "createdAt": { ".validate": "newData.isNumber()" },
        "source": { ".validate": "newData.isString()" },
        "$other": { ".validate": false }
      }
    }
  }
}
```

Reading stays blocked, writing only allowed under `links/`. For real spam
protection you would need Firebase App Check or Anonymous Auth.

---

## Configuration (environment variables)

| Variable | Default | Meaning |
| --- | --- | --- |
| `PORT` | `8000` | server port (Render sets it automatically) |
| `HOST` | `0.0.0.0` | bind address |
| `ALLOWED_ORIGINS` | `*` | CORS allow-list, comma-separated |
| `MAX_CONCURRENT` | `2` | concurrent downloads |
| `MAX_FILE_SIZE` | `2500M` | abort above this size |
| `JOB_TTL` | `21600` | seconds until finished files are deleted |
| `RATE_LIMIT` | `20` | jobs per IP and hour |
| `YTDLP_COOKIES_B64` | – | Base64 of a Netscape cookie file |
| `YTDLP_COOKIES` | – | path to a cookie file |
| `YTDLP_PROXY` | – | proxy for yt-dlp |
| `YTDLP_EXTRACTOR_ARGS` | – | e.g. `youtube:player_client=default,-web_embedded` |
| `YTDLP_SLEEP_REQUESTS` | `1` | pause between requests (spares rate limits) |
| `AGENT_TOKEN` | – | token for the server agent (empty = agent mode off) |
| `ADMIN_TOKEN` | – | token for `ServerConsole.exe` (empty = remote control off) |
| `AGENT_TIMEOUT` | `30` | seconds without poll until the server counts as offline |
| `AGENT_JOB_TIMEOUT` | `180` | seconds without a sign of life until an agent job counts as an error |

`render.yaml` presets `MAX_CONCURRENT=1`, `MAX_FILE_SIZE=300M` and
`JOB_TTL=21600` for the free plan.

---

## Agent (server side)

`agent.py` / `VideoDownloaderAgent.exe` is configured in
`%APPDATA%\VideoDownloaderAgent\config.json`. Useful command-line options:

| Option | Effect |
| --- | --- |
| _(none)_ | start normally and enable autostart |
| `--no-autostart` | do not register autostart |
| `--uninstall` | remove autostart and exit |
| `--update` | update yt-dlp/ffmpeg/deno now |
| `--version` / `--help` | version / help |

After a reboot or after being idle, Windows may ask for the PIN or password.
That is normal: sign in and the agent continues automatically. The agent never
stores or changes the Windows password.

---

## Limits & security

- **Render Free:** sleeps after 15 minutes of inactivity (first request
  30–60 seconds). 512 MB RAM, 0.1 CPU, temporary storage.
- **YouTube:** since 2026 requires Deno + EJS. Both are installed via
  `requirements.txt` (`yt-dlp[default,deno]`). Check `/api/health` for `"deno"`.
  In addition, data-center IPs are sometimes blocked → provide cookies via
  `YTDLP_COOKIES_B64` (GUIDE.md, section 5).
- **yt-dlp version:** `requirements.txt` requires `>=2026.11.23`. Each deploy
  installs the latest version; clear the build cache if an old version gets
  stuck.
- **One process:** jobs live in memory and files on local disk.
  Do not run autoscaling / multiple instances.
- **Access protection:** download URLs are random job IDs. Anyone who knows the
  URL can fetch the file while it exists (max. 6 hours).
- **Rate limit:** 20 jobs per IP/hour, at most 2 at once (local) or 1 (free
  plan).
- **Agent mode (YouTube):** `agent.py` runs on a machine with a residential IP.
  It polls Render every 2 seconds and uploads finished files streamed. If it is
  offline, `POST /api/jobs` answers with HTTP 503 for YouTube; other links keep
  running in the cloud. The agent opens no port.
- **Legal:** only download content you have the rights to, and respect the terms
  of service of the respective platform.

---

## Project structure

```
.
├─ GUIDE.md               step-by-step guide for putting it online
├─ server.py              Python server + download API + serves web/
├─ agent.py               server agent (residential IP) → built into VideoDownloaderAgent.exe
├─ console.py             remote control → built into ServerConsole.exe
├─ start-windows.bat      local start (development only)
├─ web/
│  ├─ index.html          title + input field + format dialog
│  └─ assets/
│     ├─ style.css        design (dark/light, responsive, focus styles)
│     ├─ app.js           flow, progress, Firebase logging
│     └─ config.js        apiBase + Firebase databaseURL
├─ YT DLP/                yt-dlp.exe, ffmpeg.exe (local only)
├─ Dockerfile             cloud backend (ffmpeg + yt-dlp)
├─ requirements.txt       yt-dlp for Linux
├─ render.yaml            Render blueprint (free plan)
├─ netlify.toml           Netlify: publish = "web"
├─ .dockerignore          keeps the 700 MB .exe out of the Docker build
├─ dist/                  finished EXEs (built locally, not in the repo)
└─ downloads/             temporary downloads (cleared automatically)
```

---

## Troubleshooting

The detailed table is in [GUIDE.md](GUIDE.md), section 8.

| Problem | Solution |
| --- | --- |
| “The download server is unreachable” | Is the Render service running? Is `apiBase` correct on Netlify? |
| Website: “Download server unreachable” | Server off, asleep or without internet. Open the agent window and check `%LOCALAPPDATA%\VideoDownloaderAgent\logs\agent.log`. |
| YouTube: “Download server is off” | The agent runs but is in the “stopped” state → `/start` in the console. |
| `ServerConsole`: “Admin token invalid” | `ADMIN_TOKEN` differs between Render and the EXE/`config.json`. |
| Agent does not download tools | Check internet/firewall. The agent retries every 5 minutes; `--update` forces a new attempt. |
| “Sign in to confirm you're not a bot” | Set cookies (GUIDE.md, section 5). |
| “Failed to extract any player response” | YouTube blocks the server IP → check `/api/diagnostics`, then test the Render region Frankfurt or set `YTDLP_PROXY` (residential IP). |
| `/api/diagnostics` shows `403` + `429` | YouTube IP block. Cookies do not help; see `GUIDE.md`, section 5.3. |
| `/api/health` shows `"cookies": {"set": false}` | `YTDLP_COOKIES_B64` is empty/invalid → regenerate the Base64 and paste it. |
| `/api/health` shows `"youtube": 0` | Cookies exported from a different site → re-export with youtube.com open. |
| `/api/health` shows `"login": false` | The export was not logged in → log in and re-export cookies. |
| `/api/health` shows `"ok": false` | Check Render logs, clear the build cache and redeploy. |
| Page shows JSON 404 | `web/index.html` is missing in the repo / wrong folder structure. |
| 429 / “Too many requests” | Rate limit reached – try again later. |

---

## Updating

- **yt-dlp:** Render installs the latest version on each deploy →
  **Manual Deploy → Clear build cache & deploy**.
- **Website:** change a file in the GitHub repo → Render/Netlify deploys
  automatically.
