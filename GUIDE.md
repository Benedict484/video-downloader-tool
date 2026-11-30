# Guide: put the website online – without keeping your own PC running

> **Goal:** you get an address like
> `https://video-downloader-tool.onrender.com`.
> This address works on any device. Your main PC can stay switched off.
> **For YouTube** the home server must also be running (section 6) – all other
> links work without it.

You do **not** need to install anything: no Git, no Node, no Docker. Everything
happens in the browser.

## Quick version (3 steps)

1. **GitHub:** new repository → upload `Dockerfile`, `requirements.txt`,
   `render.yaml`, `server.py` and the `web` folder (**without** `YT DLP`).
2. **Render:** <https://dashboard.render.com> → **New +** → **Blueprint** →
   choose the repository → **Apply** → wait until **Live** appears.
3. Open the Render address → done.

**For YouTube additionally:** enter the tokens in Render and start the server
agent (section 6). Without the server the page shows an honest message for
YouTube that the download server is off.

The detailed version with every click, Firebase, cookies and troubleshooting is
below.

---

## 0. What runs where

| Part | Where it runs | What it does |
| --- | --- | --- |
| Website (HTML/CSS/JS) | Render (cloud) | title, input field, format dialog, status display |
| Download server (`server.py`) | Render (cloud) | accepts jobs, delivers the finished file |
| Download agent (`VideoDownloaderAgent.exe`) | home server | downloads YouTube videos over the residential IP and uploads them to Render |
| Control (`ServerConsole.exe`) | your main PC | switches the server off/on/restart |
| Database | Firebase (cloud) | stores the submitted links |

**Important:** Netlify can only serve static files. It cannot start a
Windows `.exe` or convert videos. That is why the download part runs on Render.
In this guide Render hosts **the website too** – so you need only **one** address
and nothing to configure.

YouTube blocks data-center IPs. That is why the YouTube part is handled by the
home server (residential IP). It opens the connection itself – **no port is
opened** and nothing from the private network is exposed.

---

## 1. What you need

- A free **GitHub** account: <https://github.com/signup>
- A free **Render** account: <https://render.com>
  (sign-up works directly with GitHub)
- Optional: a **Netlify** account, only if you later want your own Netlify
  address (section 3).

Time needed the first time: about 10–15 minutes, 5 of them waiting.

---

## 2. Option A (recommended): everything on Render

### A1 – Upload the project to GitHub

1. Open <https://github.com/new>.
2. **Repository name:** `video-downloader-tool`
3. Choose **Public** (or Private – both work).
4. Click **Create repository**.
5. On the next page click **“uploading an existing file”**
   (or **Add file → Upload files**).
6. Open the project folder in your file explorer.
7. Drag **these files and the `web` folder** into the browser window:

   ```
   Dockerfile
   requirements.txt
   render.yaml
   server.py
   web/            ← the whole folder
   ```

   Optionally also: `README.md`, `GUIDE.md`, `netlify.toml`,
   `.gitignore`, `.dockerignore`.

   > ⛔ **Do not upload:** the `YT DLP` folder (about 700 MB) and the
   > `downloads` folder. GitHub rejects such large files, and Render does not
   > need them – yt-dlp and ffmpeg are installed there automatically.

8. Wait until all files are listed. Important: you must see
   `web/index.html` – not `video-downloader-tool/web/index.html`.
   The files must be **directly in the root** of the repo.

   > If your browser does not accept the folder via drag & drop:
   > **Add file → Create new file** → enter `web/index.html` as the file name,
   > paste the content, commit. Then create `web/assets/style.css`,
   > `web/assets/app.js` and `web/assets/config.js` the same way.
9. Click **Commit changes** at the bottom.

The repository must then look like this:

```
video-downloader-tool/
├── Dockerfile
├── requirements.txt
├── render.yaml
├── server.py
└── web/
    ├── index.html
    └── assets/
        ├── app.js
        ├── config.js
        └── style.css
```

### A2 – Publish on Render

1. Open <https://dashboard.render.com> and sign in with GitHub.
2. Click **New +** → **Blueprint** in the top right.
3. Render asks for GitHub access: **Configure account** / **GitHub** → choose
   your repository (or “All repositories”) → **Install/Save**.
4. Choose the `video-downloader-tool` repository → **Connect** / **Next**.
5. Render detects `render.yaml` automatically. Click **Apply** (or **Create**).
6. Render now builds the Docker image. The first time this takes
   **3–6 minutes**. You see **Building**, then **Deploying**, finally **Live**.
7. Click the service. Your address is shown at the top, for example:

   ```
   https://video-downloader-tool.onrender.com
   ```

   (If the name is already taken, Render appends something or you change the
   name under **Settings → Name**.)

> **No payment method needed?** The free plan is free; Render usually does not
> ask for a credit card. If it does, you can still select the free plan.

### A3 – Test

1. Open your Render address + `/api/health`, e.g.:

   ```
   https://video-downloader-tool.onrender.com/api/health
   ```

   It must show: `"ok": true` and a path to `yt-dlp` and `ffmpeg`.

2. Open the address without `/api/health`.
3. Paste a link → Enter → choose format → download starts.
4. Check in Firebase whether the link was stored:
   <https://console.firebase.google.com/project/video-downloader-tool-c5603/database/video-downloader-tool-c5603-default-rtdb/data>

**Done.** You can switch off your PC and open the address on your phone.

> On the first request after a longer pause the page can take **30–60
> seconds**. The free Render service sleeps after 15 minutes of inactivity and
> wakes up on the next request. That is normal.

### A4 – Optional: keep the service awake

So the page does not fall asleep, you can monitor it for free:

1. Create an account on <https://uptimerobot.com>.
2. **Add New Monitor** → type **HTTP(s)**.
3. URL: `https://your-address.onrender.com/api/health`
4. Interval: **10 minutes**.
5. **Create Monitor**.

This keeps Render awake most of the day. (Free quota: 750 hours/month; one
service around the clock uses about 730 hours.)

---

## 3. Option B (optional): a Netlify address in front

Only needed if you really want a `…netlify.app` address or your own domain on
Netlify. The backend stays on Render.

1. First complete **Option A** (Render is running).
2. Netlify: <https://app.netlify.com> → **Add new site** →
   **Import an existing project** → **GitHub** → choose the repository.
3. Settings:
   - **Build command:** leave empty
   - **Publish directory:** `web`
4. Click **Deploy**. After about 1 minute the page is reachable at
   `https://….netlify.app`.

**No configuration needed:** `web/assets/config.js` detects automatically
whether the page is running on localhost or in production. On Netlify it talks
to the Render backend at
`https://video-downloader-tool-fqmt.onrender.com`. If your Render service has a
**different** name, edit the URL in `web/assets/config.js` (line `apiBase`) and
commit the change.

**Alternative without Git (drag & drop):** download the project folder, then on
Netlify use **Add new site → Deploy manually** and drag the **`web`** folder
into the drop area. Netlify publishes exactly that folder.

> After every change to `config.js` the Netlify page must be published again
> (Git: automatic; manual: drag the folder again).

---

## 4. Firebase

You do **not** need to configure anything in Firebase – the database is already
writable (tested). Every submitted link lands under `links/` with a timestamp
and later with format/quality.

**Nobody except you can read it** (in the Firebase Console). The website does not
display the entries.

Recommended when the page is public: in the Firebase Console →
**Realtime Database → Rules** restrict the write rules to `links/` (the exact
rules are in `README.md`, section “Firebase”). Without a restriction, in theory
anyone could write junk into the database.

---

## 5. When YouTube does not work

### 5.1 First check: is Deno installed?

Since 2026 YouTube needs a JavaScript runtime (Deno) and the EJS challenge
solver. The project installs both automatically via `requirements.txt`
(`yt-dlp[default,deno]`).

After deployment check:

```
https://your-address.onrender.com/api/health
```

It must show:

```json
"ytdlp_version": "2026.11.23",
"deno": "deno 2.9.8 …"
```

If `deno` is `null` or the entry is missing, the old `requirements.txt` was used
→ upload the file again and run **Clear build cache & deploy**.

### 5.2 If it still fails: cookies

Servers in data centers are sometimes treated more strictly by YouTube than your
home connection. The app then shows a message like “bot protection” or
“Sign in to confirm you're not a bot”. Solution: provide YouTube cookies (only
needed if it happens).

1. In the browser install a cookie export extension, e.g.
   **“Get cookies.txt LOCALLY”** (Chrome/Firefox).
2. Log in at `youtube.com` (best with a **throwaway account**, not your main
   account) and export the cookies as `cookies.txt` (Netscape format).
3. Create Base64 from it – on Windows in PowerShell:

   ```powershell
   [Convert]::ToBase64String([IO.File]::ReadAllBytes("cookies.txt")) | Set-Clipboard
   ```

4. Render → your service → **Environment** → **Add Environment Variable**:
   - Key: `YTDLP_COOKIES_B64`
   - Value: paste the copied Base64 text
5. **Save Changes** → Render redeploys.
6. After the deploy check: `https://your-address.onrender.com/api/health`

   ```json
   "cookies": { "set": true, "youtube": 22, "login": true }
   ```

   - `set: true` and `youtube` greater than 0 → cookies arrived.
   - `youtube: 0` → you exported cookies from a different site
     (they must be `youtube.com` cookies).
   - `set: false` → the value is not valid Base64 and not a Netscape cookie
     file. Regenerate the Base64 and paste it completely.
   - `login: false` → the export came from a session that was **not logged in**.
     Then log in at youtube.com, reload the page and export again. Only
     logged-in cookies raise the trust level.

7. Only then test the YouTube link again.

> Tip: you can also enter the **raw content** of `cookies.txt` as the value – the
> server recognises both variants. Base64 is safer, though, because Render
> sometimes mangles multi-line values.

Cookies expire at some point (usually after weeks to months). Then the bot
message appears again – simply repeat the export. The server detects this and
writes in the error message that the cookies have probably expired.

Alternatively the server supports `YTDLP_PROXY` (proxy address) and
`YTDLP_COOKIES` (path to a cookie file, e.g. with Render Secret Files). Some
operators use a residential-IP proxy instead of cookies; both together is most
reliable.

> Use cookies only for content you have the rights to, and respect YouTube's
> terms of service.

### 5.3 If even cookies do not help: the IP block

Some Render IPs are permanently suspicious to YouTube. Then neither an update nor
a new cookie export helps – YouTube simply returns no video data to the server
(`Failed to extract any player response`). This is not a bug in the app.

**Diagnose first** instead of guessing:

```
https://your-address.onrender.com/api/diagnostics
```

This address runs yt-dlp for analysis only (no download) and shows the decisive
lines, e.g.:

```
[youtube] ... Downloading tv_samsung player API JSON
[debug] [youtube] [pot] PO Token Providers: none
ERROR: [youtube] ...: Sign in to confirm you're not a bot
```

This shows whether cookies, PO tokens or the IP are the problem. Optionally with
your own link: `/api/diagnostics?url=https://www.youtube.com/shorts/...`

**Typical result for an IP block** (this is what the Oregon instance looked
like):

```
WARNING: ... Unable to download webpage: HTTP Error 429: Too Many Requests
WARNING: ... Unable to download API page: HTTP Error 403: Forbidden
WARNING: The provided YouTube account cookies are no longer valid.
ERROR: ... Sign in to confirm you're not a bot.
```

`429` + `403` for **all** player clients = the IP is blocked. The cookies are
additionally invalidated by Google as soon as they are used from a different IP
(security rotation).

To test other player clients (sometimes helps against IP blocks):
`/api/diagnostics?clients=web_safari` – allowed values include `web_safari`,
`mweb`, `tv`, `tv_simply`, `web_embedded`, `android_vr`, `visionos`. If one of
them works, set it permanently in Render as
`YTDLP_EXTRACTOR_ARGS=youtube:player_client=web_safari`.

**What really helps – step 1 (free): test another Render region**

Render assigns different IP ranges per region. Oregon is heavily loaded at
YouTube, Frankfurt often less.

> **Tested on 27.11.2026:** Oregon **and** Frankfurt both return
> `HTTP 403 Forbidden` on the player API – for all 11 player clients
> (`tv_samsung`, `visionos`, `web`, `web_safari`, `mweb`, `tv`, `tv_simply`,
> `tv_embedded`, `android`, `android_vr`, `ios`). So switching the region alone
> is currently **not** enough. The test costs only 5 minutes and can pay off if
> Render assigns new IP ranges – that is why it stays in as the first, free
> attempt.
>
> **Free workarounds were also checked and do not work:** public Invidious
> instances (`Endpoint disabled`, `access_denied`), Piped instances
> (`SignInConfirmNotBotException`, HTTP 502) and cobalt instances (now require a
> JWT/API key). All rely on the same kind of servers and are blocked by YouTube
> just the same.

1. Render → **New +** → **Web Service** → choose your repository.
2. Name: `video-downloader-tool-fra`
3. **Region: Frankfurt** (important!)
4. Runtime: **Docker**, Dockerfile Path: `./Dockerfile`
5. Plan: **Free**, Health Check Path: `/api/health`
6. Under **Environment** optionally add `YTDLP_COOKIES_B64` with the same value.
7. **Create Web Service** → wait until **Live**.
8. Open `https://video-downloader-tool-fra.onrender.com/api/diagnostics`.

If there is a `VIDEO:` line instead of `ERROR`, YouTube works in Frankfurt. Then
delete the old Oregon instance and use the new address.

> ⚠️ A second free service uses extra free hours. Delete the test service
> `video-downloader-tool-fra` again right after testing so you stay within the
> 750 free hours per month.

**Step 2 (paid): residential-IP proxy**

If the 403 remains, only a proxy with a residential IP helps. These are billed
per GB used (typically 2–7 € to start, e.g. at IPRoyal, Decodo or
Proxy-Seller). Data-center proxies and VPNs do **not** help – that is the same
IP category as Render.

1. Buy a “residential” proxy with username/password from the provider.
2. Render → **Environment** → new variable:
   ```
   YTDLP_PROXY = http://user:password@host:port
   ```
3. Save, let it deploy, check `/api/diagnostics`.
4. Tip: with a proxy, **remove** cookies first – they often become invalid when
   the IP changes. Test without cookies first, then add a fresh export if needed.

> Watch the data volume: for MP4 the whole video file goes through the proxy
> (300 MB video = 300 MB traffic). For MP3 only the audio track (about 1 MB per
> minute) – much cheaper.

**Step 3: local or another host**

| Solution | Effort | Chance of success |
| --- | --- | --- |
| Render Frankfurt | 5 minutes, free | medium |
| residential-IP proxy as `YTDLP_PROXY` | paid, per GB | high |
| test another host (Hetzner, Fly.io …) | medium | uncertain |
| start the download locally (`start-windows.bat`) | PC must run | very high |

A PO token provider only helps against 403 errors when fetching the finished
file, not against an IP block during extraction.

**Tip:** on a block the server automatically tries a second time **without**
cookies. If your cookies contain an expired session, this can save the download.
The progress dialog then shows “Second attempt without cookies …”.

---

## 6. YouTube via the home server (residential IP)

### 6.1 Why a separate server?

Render IPs are blocked at YouTube (tested in Oregon and Frankfurt, see section
5.3). A residential IP works. The home server therefore fetches the videos at
home and uploads them to Render. The website stays online and is reachable
normally for visitors.

Flow:

1. A visitor enters a YouTube link.
2. Render creates a job.
3. The server asks Render every 2 seconds (outgoing, HTTPS).
4. The server downloads the video over the residential IP and uploads the
   finished file back to Render.
5. The visitor downloads the file from the Render address.

The server opens **no port** and shares **no files**. It only asks Render itself.
Private files on the server are not read, changed or deleted.

### 6.2 Enter tokens in Render (once)

The tokens are in the file `ZUGANGSDATEN-video-downloader.txt` (next to the
project folder, **do not** upload it).

1. Render → open your service → **Environment**.
2. Create two variables:
   ```
   AGENT_TOKEN = <value from the file>
   ADMIN_TOKEN = <value from the file>
   ```
3. **Save** – Render redeploys automatically.
4. Check: `https://your-address.onrender.com/api/health` must still return
   `"ok": true`.

Without these tokens the website shows “Remote control not configured” and
YouTube jobs are rejected.

### 6.3 Prepare the server

1. Copy `VideoDownloaderAgent.exe` into a fixed folder, e.g.
   `C:\VideoDownloaderAgent\`. Do not put it in `Downloads` or on a USB stick –
   autostart remembers the path.
2. Double-click. Windows SmartScreen reports “Unknown publisher”:
   **More info** → **Run anyway**. That is normal for self-built EXEs without a
   purchased signature.
3. On the first start the agent downloads automatically (about 180 MB, once
   only):
   - yt-dlp (YouTube downloader)
   - ffmpeg (converting and merging)
   - deno (JavaScript runtime for YouTube)

   The progress is shown in the window. The server then starts automatically.
4. The window must stay open (minimising is fine). It shows
   `Status: running · Server online`.
5. The website shows “Download server ready”.
6. Test: enter a YouTube link on the website.

**Autostart:** on the first start the agent registers itself automatically in
`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. After a restart of the
server it runs again. No administrator rights are needed.

**Windows sign-in:** after a reboot Windows may ask for your PIN or password.
That is normal and intentional. After you sign in, the agent starts
automatically and continues where it left off. The tool never stores or changes
your Windows password.

**Where the agent works (only these folders):**

```
%APPDATA%\VideoDownloaderAgent\            settings, optional cookies
%LOCALAPPDATA%\VideoDownloaderAgent\tools  yt-dlp, ffmpeg, deno
%LOCALAPPDATA%\VideoDownloaderAgent\work   temporary downloads (deleted afterwards)
%LOCALAPPDATA%\VideoDownloaderAgent\logs   agent.log
```

No other folders are touched.

**Sleep mode:** Windows must not put the server to sleep while on mains power, or
downloads pause. Manually: Settings → System → Power & battery → Power options →
“Sleep: Never” (plugged in).

**If YouTube still asks for a login** (rare): export cookies from a browser, put
them as `cookies.txt` in `%APPDATA%\VideoDownloaderAgent\` and add them in
`config.json`:

```json
"cookies_file": "C:\\Users\\YOURNAME\\AppData\\Roaming\\VideoDownloaderAgent\\cookies.txt"
```

Then restart the agent.

### 6.4 Control from the main PC

Copy `ServerConsole.exe` to the main PC and double-click it. A command line
opens:

```
server> /status
server> /shutdown 5 "Maintenance until 6 pm"
server> /start
```

| Command | Effect |
| --- | --- |
| `/shutdown` | switch the download server off immediately |
| `/shutdown 5` | switch off in 5 minutes (countdown on the website) |
| `/shutdown 5 "Text"` | as above; the text appears **only during the countdown** |
| `/restart 5 "Text"` | restart the download server in 5 minutes |
| `/start` | switch the download server back on |
| `/cancel` | cancel a scheduled action |
| `/msg "Text"` | show a free-text info notice on the website (replaces the current one) |
| `/delmsg` | delete the current info notice |
| `/msg clear` | remove the info notice |
| `/status` | state, countdown and last message |
| `/jobs` | running and recent jobs |
| `/ping` | check the connection |
| `/poweroff 5 "Text"` | **really shut down the server** |
| `/reboot 5 "Text"` | **really reboot the server** |

All commands are executed 100 % on the server. The console only sends the job to
Render; the server picks it up.

A message from `/shutdown 5 "Text"` is shown only while the countdown runs. After
the action it disappears and only the plain result is shown.

`/msg` shows exactly the text you enter, with nothing added before or after it
and without quotes. Only **one** notice can be shown at a time: a new `/msg`
replaces the current one, and `/delmsg` (or `/msg clear`) removes it. It
supports live countdowns (German time for the clock format):

| Placeholder | Meaning |
| --- | --- |
| `$time: 5m$` | counts down 5 minutes (`m` = minutes) |
| `$time: 2s$` | counts down 2 hours (`s` = hours; `h` also works) |
| `$time2: 16:00$` | counts down until the next 16:00 German time (from when you send it) |

Examples:

```
/msg "Update in: $time: 5m$"
/msg "Maintenance until $time2: 16:00$"
/delmsg
```

**Important about `/shutdown`:** the agent stays reachable; only the download
part is off. That is why `/start` works reliably afterwards.

**Important about `/poweroff`:** the command runs exclusively on the **server**.
Your PC, on which `ServerConsole.exe` runs, stays on. A switched-off server can
then, however, **not** be started remotely; `/start` then reports “unreachable”.
Only `/reboot` is safe, because autostart starts the agent again after the
reboot.

After `/reboot` or after the server has been idle, Windows may ask for your PIN
or password (see section 6.3). That is normal. Sign in and the agent continues
automatically.

### 6.5 Uninstall

1. On the server: run `VideoDownloaderAgent.exe --uninstall`
   (removes autostart).
2. Delete the EXE.
3. Optionally delete the folders `%APPDATA%\VideoDownloaderAgent` and
   `%LOCALAPPDATA%\VideoDownloaderAgent`.

On the main PC it is enough to delete `ServerConsole.exe`.

### 6.6 Limits (honest)

- The server must be on and have internet. If it is off, YouTube downloads are
  not possible; other links keep working.
- The upload goes over the home internet connection. On a slow line a 300 MB
  video takes correspondingly long.
- Render Free: a service kept awake permanently uses about 730 of the 750 free
  hours per month. That fits **one** service; more free services would exceed the
  quota.
- The tokens are inside the EXEs. Do not pass the EXEs on. If lost: set new
  tokens in Render and rebuild the EXEs.
- Only download content you have the rights to.

---

## 7. Cost and limits (free plan)

| Point | Value |
| --- | --- |
| Cost | 0 € |
| Server | must run for YouTube (electricity at home, no subscription) |
| Sleep mode | after 15 min. without access; first request 30–60 sec. |
| RAM / CPU | 512 MB / 0.1 CPU |
| Max. file size | 300 MB (`MAX_FILE_SIZE` in `render.yaml`) |
| Concurrent downloads | 1 (`MAX_CONCURRENT`) |
| Retention | files are deleted after 6 hours (`JOB_TTL`) |
| Storage | temporary; after a service restart old downloads are gone |

This is enough for music videos and normal videos. For regularly large 4K files
you would need the paid plan or raise `MAX_FILE_SIZE` (but then watch the storage
space).

---

## 8. Troubleshooting

| Problem | Cause / solution |
| --- | --- |
| Render deploy fails | Open the **Logs**. Usually the `YT DLP` folder was uploaded → delete it from the repo. Or `Dockerfile`/`render.yaml` is not in the root folder. |
| Page shows `{"error": "Not found."}` | `web/index.html` is missing in the repo or is one level too deep. Structure see A1. |
| `/api/health` shows `"ok": false` | yt-dlp could not be installed. Check Render logs, then **Manual Deploy → Clear build cache & deploy**. |
| “The download server is unreachable” (Netlify only) | `apiBase` in `web/assets/config.js` is wrong or Netlify was not redeployed after the change. |
| “Sign in to confirm you're not a bot” | Section 5: check Deno first, then set cookies. |
| “Failed to extract any player response” | YouTube blocks the Render IP → section 5.3 (diagnose, test Frankfurt, proxy). |
| `/api/diagnostics` shows `403 Forbidden` + `429 Too Many Requests` | The server IP is blocked. Cookies do not help → section 5.3. |
| `/api/health` shows `"cookies": {"set": false}` | `YTDLP_COOKIES_B64` is empty/invalid → regenerate the Base64 and paste it. |
| `/api/health` shows `"youtube": 0` | Cookies exported from a different site → re-export with youtube.com open. |
| `/api/health` shows `"login": false` | The export was not logged in → log in, re-export. |
| `/api/health` shows `"deno": null` | `requirements.txt` is outdated → upload again, clear the build cache, redeploy. |
| First request takes long | Render is asleep – normal. See A4. |
| Download aborts on large files | 300 MB limit / free plan. Raise the value in `render.yaml`. |
| 429 / “Too many requests” | Rate limit (20 jobs/hour per IP). Wait an hour. |
| After the download: “File not found” | The Render service was restarted. Download again. |
| Website: “Download server starting …” | Normal on the first start of the server: yt-dlp/ffmpeg are loaded once (about 1–2 minutes). |
| Website: `WinError 2` / “file not found” | The server's tools are still missing. The agent loads them in the background; the page rejects YouTube jobs until they are ready. |
| Server log: `CERTIFICATE_VERIFY_FAILED` | Usually missing root certificates or a wrong clock. The agent uses certifi and Windows `curl` automatically. Check date/time; on company networks add `"proxy"` to `config.json` if needed. |

---

## 9. FAQ

**Does my PC have to run?**
Not the main PC. For YouTube the home server must run (section 6). All other
links work without it.

**Can I use the page on my phone?**
Yes, just open the Render address in the browser.

**Are my links stored?**
Yes, in Firebase under `links/`. Visible only in the Firebase Console. The
website does not display them.

**Can I use my own domain?**
Yes. On Render under **Settings → Custom Domains** or on Netlify under
**Domain settings**. You have to set the DNS records at your domain provider.

**Can I download several videos at once?**
On the free plan deliberately only one job runs at a time. Further requests wait
briefly in the queue or are rejected when overloaded.

**How do I update yt-dlp?**
Render installs the latest version on each deploy. Rebuild under
**Manual Deploy → Clear build cache & deploy**.

**Where do I change the design?**
Edit `web/index.html`, `web/assets/style.css` and `web/assets/app.js`, then
commit or redeploy.

---

## 10. Checklist

- [ ] GitHub repository created
- [ ] `Dockerfile`, `requirements.txt`, `render.yaml`, `server.py`, `web/` in the root
- [ ] `YT DLP` **not** uploaded
- [ ] Render blueprint created, status **Live**
- [ ] `/api/health` shows `"ok": true`
- [ ] `AGENT_TOKEN` and `ADMIN_TOKEN` set in Render
- [ ] `VideoDownloaderAgent.exe` started on the server
- [ ] Website shows “Download server ready”
- [ ] `ServerConsole.exe` tested on the main PC (`/status`)
- [ ] Test download works
- [ ] Link appears in Firebase
- [ ] Optional: UptimeRobot monitor set up
- [ ] Optional: Netlify page connected (works automatically via `config.js`)

---

## 11. Publishing updates

1. Edit a file in the GitHub repository (pencil icon) or upload it again.
2. **Commit changes**.
3. Render redeploys automatically (about 2–5 minutes). Netlify too, if the repo
   is connected.
4. Replace `VideoDownloaderAgent.exe` on the server and `ServerConsole.exe` on
   the main PC with the freshly built files from `dist/`.

Done.
