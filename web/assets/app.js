/* Video Downloader Tool – frontend logic */
(() => {
  "use strict";

  const config = window.APP_CONFIG || {};
  const apiBase = String(config.apiBase || "").replace(/\/+$/, "");
  const databaseURL = String((config.firebase && config.firebase.databaseURL) || "").replace(/\/+$/, "");

  const linkForm = document.getElementById("link-form");
  const urlInput = document.getElementById("url");
  const formError = document.getElementById("form-error");

  const dialog = document.getElementById("download-dialog");
  const closeButton = document.getElementById("dialog-close");
  const formatForm = document.getElementById("format-form");
  const formatFieldset = document.getElementById("format-fieldset");
  const qualityRow = document.getElementById("quality-row");
  const qualitySelect = document.getElementById("quality");
  const startButton = document.getElementById("start-btn");

  const progressView = document.getElementById("progress-view");
  const progressStatus = document.getElementById("progress-status");
  const progressTrack = document.getElementById("progress-track");
  const progressBar = document.getElementById("progress-bar");
  const progressPercent = document.getElementById("progress-percent");
  const cancelButton = document.getElementById("cancel-btn");

  const doneView = document.getElementById("done-view");
  const manualDownload = document.getElementById("manual-download");

  const errorView = document.getElementById("error-view");
  const errorText = document.getElementById("error-text");
  const retryButton = document.getElementById("retry-btn");
  const errorCloseButton = document.getElementById("error-close-btn");

  const serverStatus = document.getElementById("server-status");
  const statusLabel = document.getElementById("status-label");
  const statusCount = document.getElementById("status-count");
  const statusSub = document.getElementById("status-sub");
  const serverNotice = document.getElementById("server-notice");

  let statusData = null;
  let statusOffset = 0;
  let statusFetchedAt = 0;
  let statusFailures = 0;
  let statusTimer = 0;
  let statusInFlight = false;
  let tickTimer = 0;
  let lastLabel = "";
  let lastSub = "";

  let currentUrl = "";
  let linkLogPromise = null;
  let jobId = null;
  let jobState = "idle"; // idle | starting | running | done | error
  let pollTimer = 0;
  let autoCloseTimer = 0;
  let lastSelection = { format: "mp3", quality: "best" };
  let announcedPhase = "";
  let downloadFilename = "";

  /* ------------------------------------------------------------------ */
  /* Helpers                                                             */
  /* ------------------------------------------------------------------ */

  function normalizeUrl(raw) {
    let value = String(raw || "").trim();
    if (!value) return null;
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(value)) {
      if (/^[^\s/]+\.[^\s/]+/.test(value)) value = "https://" + value;
      else return null;
    }
    let parsed;
    try {
      parsed = new URL(value);
    } catch {
      return null;
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    if (!parsed.hostname || parsed.hostname === "localhost") return null;
    return parsed.toString();
  }

  function setFormError(message) {
    if (message) {
      formError.textContent = message;
      formError.hidden = false;
      urlInput.setAttribute("aria-invalid", "true");
    } else {
      formError.textContent = "";
      formError.hidden = true;
      urlInput.removeAttribute("aria-invalid");
    }
  }

  function setStatus(text, phase) {
    if (phase && phase === announcedPhase) return;
    if (phase) announcedPhase = phase;
    progressStatus.textContent = text;
  }

  function setProgress(percent) {
    const value = Math.max(0, Math.min(100, Number(percent) || 0));
    progressBar.style.width = value + "%";
    progressTrack.setAttribute("aria-valuenow", String(Math.round(value)));
    progressPercent.textContent = Math.round(value) + " %";
  }

  function showView(view) {
    formatForm.hidden = view !== "format";
    progressView.hidden = view !== "progress";
    doneView.hidden = view !== "done";
    errorView.hidden = view !== "error";
    if (view === "format") {
      startButton.disabled = false;
      startButton.textContent = "Download";
    }
  }

  function resetDialog() {
    window.clearTimeout(pollTimer);
    window.clearTimeout(autoCloseTimer);
    pollTimer = 0;
    autoCloseTimer = 0;
    jobId = null;
    jobState = "idle";
    announcedPhase = "";
    downloadFilename = "";
    setProgress(0);
    progressStatus.textContent = "Preparing …";
    errorText.textContent = "";
    setFormError("");
    showView("format");
    const checked = formatForm.querySelector('input[name="format"]:checked');
    if (checked) checked.checked = true;
    updateQualityRow();
  }

  function updateQualityRow() {
    const selected = formatForm.querySelector('input[name="format"]:checked');
    qualityRow.hidden = !selected || selected.value !== "mp4";
  }

  function triggerDownload(url, filename) {
    const link = document.createElement("a");
    link.href = url;
    if (filename) link.download = filename;
    link.rel = "noopener";
    link.style.display = "none";
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  /* ------------------------------------------------------------------ */
  /* Server status (server online? scheduled action?)                    */
  /* ------------------------------------------------------------------ */

  const ACTION_LABELS = {
    shutdown: "Shut down",
    restart: "Restart",
    start: "Start",
    poweroff: "Power off",
    reboot: "Reboot",
  };

  function isYouTubeUrl(raw) {
    try {
      const host = new URL(raw).hostname.toLowerCase();
      return (
        host === "youtu.be" ||
        host === "youtube.com" ||
        host.endsWith(".youtube.com") ||
        host.endsWith(".youtu.be")
      );
    } catch {
      return false;
    }
  }

  function youtubeReady() {
    return Boolean(
      statusData &&
        statusData.online &&
        statusData.state === "running" &&
        statusData.tools_ready &&
        !statusData.schedule
    );
  }

  function formatDuration(totalSeconds) {
    const seconds = Math.max(0, Math.round(Number(totalSeconds) || 0));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const rest = seconds % 60;
    if (hours > 0) {
      return `${hours}:${String(minutes).padStart(2, "0")}:${String(rest).padStart(2, "0")}`;
    }
    return `${minutes}:${String(rest).padStart(2, "0")}`;
  }

  function scheduleSecondsLeft() {
    const schedule = statusData && statusData.schedule;
    if (!schedule) return null;
    if (typeof schedule.at === "number" && schedule.at > 0) {
      return Math.max(0, Math.round((schedule.at * 1000 - (Date.now() + statusOffset)) / 1000));
    }
    return Math.max(0, Math.round(Number(schedule.seconds_left) || 0));
  }

  function setStatusBox(kind, label, sub) {
    serverStatus.dataset.state = kind;
    if (label !== lastLabel) {
      lastLabel = label;
      statusLabel.textContent = label;
    }
    if (sub !== lastSub) {
      lastSub = sub;
      statusSub.textContent = sub;
    }
  }

  function updateCountdown() {
    const schedule = statusData && statusData.schedule;
    if (!schedule) {
      statusCount.textContent = "";
      return;
    }
    const left = scheduleSecondsLeft();
    statusCount.textContent = left > 0 ? formatDuration(left) : "now";
  }

  function serverNowMs() {
    return Date.now() + statusOffset;
  }

  function formatCountdown(totalSeconds) {
    const seconds = Math.max(0, Math.round(Number(totalSeconds) || 0));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const rest = seconds % 60;
    if (hours > 0) {
      return `${hours}:${String(minutes).padStart(2, "0")}:${String(rest).padStart(2, "0")}`;
    }
    return `${minutes}:${String(rest).padStart(2, "0")}`;
  }

  // Offset of Europe/Berlin wall time relative to UTC, in milliseconds.
  function berlinOffsetMs(date) {
    try {
      const parts = new Intl.DateTimeFormat("en-GB", {
        timeZone: "Europe/Berlin",
        hour12: false,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      }).formatToParts(date);
      const map = {};
      for (const part of parts) {
        if (part.type !== "literal") map[part.type] = part.value;
      }
      const asUtc = Date.UTC(
        Number(map.year),
        Number(map.month) - 1,
        Number(map.day),
        Number(map.hour),
        Number(map.minute),
        Number(map.second)
      );
      return asUtc - date.getTime();
    } catch {
      return 60 * 60 * 1000;
    }
  }

  // Next occurrence of hh:mm in Europe/Berlin, as a Unix timestamp in ms.
  function nextBerlinClockMs(hh, mm, nowMs) {
    const off = berlinOffsetMs(new Date(nowMs));
    const berlin = new Date(nowMs + off);
    let target = Date.UTC(
      berlin.getUTCFullYear(),
      berlin.getUTCMonth(),
      berlin.getUTCDate(),
      hh,
      mm,
      0
    );
    // Re-check the offset at the target (handles the DST boundary).
    const offAtTarget = berlinOffsetMs(new Date(target - off));
    let targetMs = target - offAtTarget;
    if (targetMs <= nowMs) targetMs += 24 * 60 * 60 * 1000;
    return targetMs;
  }

  // Splits a /msg template into text and countdown parts.
  //   $time: 5m$     -> 5 minutes (m = minutes)
  //   $time: 2s$     -> 2 hours  (s = hours, h also works)
  //   $time2: 16:00$ -> countdown until 16:00 German time
  function parseNoticeTemplate(template, created) {
    const parts = [];
    const createdMs = Number(created) * 1000;
    const pattern =
      /\$time2:\s*([0-1]?\d|2[0-3]):([0-5]\d)\s*\$|\$time:\s*(\d+(?:[.,]\d+)?)\s*([a-zA-Z]*)\s*\$/g;
    let lastIndex = 0;
    let match;
    while ((match = pattern.exec(template)) !== null) {
      if (match.index > lastIndex) {
        parts.push({ type: "text", value: template.slice(lastIndex, match.index) });
      }
      if (match[1] !== undefined) {
        parts.push({
          type: "clock",
          endsAt: nextBerlinClockMs(Number(match[1]), Number(match[2]), createdMs),
        });
      } else {
        const amount = Number(String(match[3]).replace(",", ".")) || 0;
        const unit = String(match[4] || "m").toLowerCase();
        const isHours = unit === "s" || unit === "h" || unit === "std" || unit === "hr" || unit === "hour" || unit === "hours";
        const seconds = amount * (isHours ? 3600 : 60);
        parts.push({ type: "countdown", endsAt: createdMs + seconds * 1000 });
      }
      lastIndex = pattern.lastIndex;
    }
    if (lastIndex < template.length) {
      parts.push({ type: "text", value: template.slice(lastIndex) });
    }
    return parts;
  }

  function updateNotice() {
    const notice = statusData && statusData.notice;
    if (!notice || !notice.template) {
      serverNotice.hidden = true;
      serverNotice.textContent = "";
      return;
    }
    const nowMs = serverNowMs();
    const parts = parseNoticeTemplate(notice.template, Number(notice.created) || nowMs / 1000);
    let output = "";
    for (const part of parts) {
      if (part.type === "text") {
        output += part.value;
      } else if (part.type === "countdown" || part.type === "clock") {
        output += formatCountdown((part.endsAt - nowMs) / 1000);
      }
    }
    if (serverNotice.textContent !== output) serverNotice.textContent = output;
    serverNotice.hidden = false;
  }

  function applyStatus(data) {
    statusData = data;
    statusFetchedAt = Date.now();
    statusFailures = 0;
    statusOffset = (Number(data.server_time) || 0) * 1000 - Date.now();

    const state = String(data.state || "unknown");
    const schedule = data.schedule;
    let kind = "warn";
    let label = "Download server";
    let sub = "";

    if (!data.agent_configured) {
      kind = "warn";
      label = "Remote control not configured";
      sub = "The server has not been connected yet.";
    } else if (!data.online) {
      kind = "offline";
      label = "Download server unreachable";
      sub = "YouTube downloads are not available right now.";
    } else if (schedule) {
      kind = "warn";
      const action = ACTION_LABELS[String(schedule.action)] || "Action";
      label = `${action} in`;
      sub = schedule.message ? schedule.message : "The download server will be offline shortly.";
    } else if (state === "running" && data.tools_ready === false) {
      kind = "warn";
      label = "Download server starting …";
      sub = "Loading the tools once (about 1–2 minutes).";
    } else if (state === "running") {
      kind = "online";
      label = "Download server ready";
      sub = "YouTube downloads are available.";
    } else if (state === "stopped") {
      kind = "warn";
      label = "Download server is off";
      sub = "YouTube downloads are not available right now.";
    } else if (state === "restarting") {
      kind = "warn";
      label = "Download server restarting …";
    } else if (state === "powering_off") {
      kind = "warn";
      label = "Server shutting down …";
    }

    setStatusBox(kind, label, sub);
    updateCountdown();
    updateNotice();
  }

  function showStatusUnavailable() {
    statusData = null;
    statusFetchedAt = 0;
    if (statusFailures < 2) {
      setStatusBox("unknown", "Checking server …", "The first request can take up to a minute.");
    } else {
      setStatusBox("offline", "Server unreachable", "Please try again later.");
      serverNotice.hidden = true;
      serverNotice.textContent = "";
    }
    statusCount.textContent = "";
  }

  function pollStatus() {
    if (statusInFlight) return;
    window.clearTimeout(statusTimer);
    statusInFlight = true;
    fetch(`${apiBase}/api/status?_=${Date.now()}`, { headers: { Accept: "application/json" }, cache: "no-store" })
      .then((response) => {
        if (!response.ok) throw new Error("status");
        return response.json();
      })
      .then((data) => applyStatus(data || {}))
      .catch(() => {
        statusFailures += 1;
        showStatusUnavailable();
      })
      .finally(() => {
        statusInFlight = false;
        const delay = document.visibilityState === "hidden" ? 10000 : 2000;
        statusTimer = window.setTimeout(pollStatus, delay);
      });
  }

  function tickStatus() {
    if (statusData && statusData.schedule) updateCountdown();
    if (statusData && statusData.notice) updateNotice();
  }

  function initStatus() {
    pollStatus();
    tickTimer = window.setInterval(tickStatus, 1000);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") pollStatus();
    });
    window.addEventListener("focus", pollStatus);
    window.addEventListener("pageshow", pollStatus);
    window.addEventListener("online", pollStatus);
  }

  /* ------------------------------------------------------------------ */
  /* Firebase: store submitted links (optional, silent)                  */
  /* ------------------------------------------------------------------ */

  function saveLink(url) {
    if (!databaseURL) return Promise.resolve(null);
    return fetch(`${databaseURL}/links.json`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url,
        createdAt: { ".sv": "timestamp" },
        source: window.location.hostname || "local",
      }),
      keepalive: true,
    })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => (data && data.name ? data.name : null))
      .catch(() => null);
  }

  function saveFormat(keyPromise, format, quality) {
    if (!databaseURL) return;
    keyPromise
      .then((key) => {
        if (!key) return null;
        return fetch(`${databaseURL}/links/${encodeURIComponent(key)}.json`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ format, quality }),
          keepalive: true,
        });
      })
      .catch(() => null);
  }

  /* ------------------------------------------------------------------ */
  /* Dialog                                                              */
  /* ------------------------------------------------------------------ */

  function openDialog() {
    resetDialog();
    if (typeof dialog.showModal === "function") {
      dialog.showModal();
    } else {
      dialog.setAttribute("open", "");
    }
    window.requestAnimationFrame(() => {
      const checked = formatForm.querySelector('input[name="format"]:checked');
      if (checked) checked.focus();
    });
  }

  function closeDialog() {
    if (typeof dialog.close === "function" && dialog.open) dialog.close();
    else dialog.removeAttribute("open");
  }

  function cancelRunningJob(useBeacon) {
    if (!jobId) return;
    const url = `${apiBase}/api/jobs/${encodeURIComponent(jobId)}`;
    try {
      fetch(url, { method: "DELETE", keepalive: Boolean(useBeacon) }).catch(() => {});
    } catch {
      /* ignore */
    }
    jobId = null;
  }

  /* ------------------------------------------------------------------ */
  /* Form: submit a link                                                 */
  /* ------------------------------------------------------------------ */

  linkForm.addEventListener("submit", (event) => {
    event.preventDefault();

    if (window.location.protocol === "file:") {
      setFormError("Please open the page through the server: python server.py");
      return;
    }

    const url = normalizeUrl(urlInput.value);
    if (!url) {
      setFormError("Please enter a valid link.");
      urlInput.focus();
      return;
    }

    if (
      isYouTubeUrl(url) &&
      statusData &&
      Date.now() - statusFetchedAt < 15000 &&
      !youtubeReady()
    ) {
      const state = String(statusData.state || "");
      const reason = !statusData.online
        ? "The download server is unreachable."
        : state === "stopped"
          ? "The download server is off."
          : state === "running" && statusData.tools_ready === false
            ? "The download server is still loading its tools (about 1–2 minutes on first start)."
            : "The download server is not ready right now.";
      setFormError(`${reason} YouTube is only available through it.`);
      return;
    }

    currentUrl = url;
    urlInput.value = url;
    setFormError("");
    linkLogPromise = saveLink(url);
    openDialog();
  });

  urlInput.addEventListener("input", () => {
    if (!formError.hidden) setFormError("");
  });

  /* ------------------------------------------------------------------ */
  /* Format selection                                                    */
  /* ------------------------------------------------------------------ */

  formatForm.addEventListener("change", (event) => {
    if (event.target && event.target.name === "format") updateQualityRow();
  });

  formatForm.addEventListener("submit", (event) => {
    event.preventDefault();
    startDownload();
  });

  function startDownload() {
    if (!currentUrl) return;
    const selected = formatForm.querySelector('input[name="format"]:checked');
    const format = selected ? selected.value : "mp3";
    const quality = format === "mp4" ? qualitySelect.value : "best";
    lastSelection = { format, quality };

    saveFormat(linkLogPromise, format, quality);

    window.clearTimeout(autoCloseTimer);
    window.clearTimeout(pollTimer);
    jobId = null;
    jobState = "starting";
    announcedPhase = "";
    setProgress(0);
    progressStatus.textContent = "Preparing …";
    showView("progress");
    startButton.disabled = true;

    fetch(`${apiBase}/api/jobs`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ url: currentUrl, format, quality }),
    })
      .then(async (response) => {
        const data = await readJson(response);
        if (!response.ok) {
          throw new Error(data && data.error ? data.error : "The server rejected the request.");
        }
        if (!data || !data.id) throw new Error("Invalid response from the server.");
        jobId = data.id;
        if (!dialog.open) {
          // Dialog was closed while starting -> cancel the job immediately.
          cancelRunningJob(true);
          return;
        }
        jobState = "running";
        pollJob();
      })
      .catch((error) => {
        if (dialog.open) showError(messageFor(error));
      });
  }

  async function readJson(response) {
    const text = await response.text();
    if (!text) return {};
    try {
      return JSON.parse(text);
    } catch {
      return { error: text.slice(0, 200) };
    }
  }

  function messageFor(error) {
    const text = String((error && error.message) || error || "");
    if (/failed to fetch|networkerror|load failed/i.test(text)) {
      return "The download server is unreachable. Please check that it is running (and that the API address in assets/config.js is correct).";
    }
    if (!text || /dhtml|<!doctype/i.test(text)) {
      return "The download server is unreachable. Please check the API address in assets/config.js.";
    }
    return text;
  }

  /* ------------------------------------------------------------------ */
  /* Poll progress                                                       */
  /* ------------------------------------------------------------------ */

  function pollJob() {
    if (!jobId) return;
    fetch(`${apiBase}/api/jobs/${encodeURIComponent(jobId)}`, {
      headers: { Accept: "application/json" },
      cache: "no-store",
    })
      .then(async (response) => {
        const job = await readJson(response);
        if (!dialog.open || !jobId) return;
        if (!response.ok) throw new Error(job && job.error ? job.error : "Job not found.");
        handleJob(job);
      })
      .catch((error) => {
        if (dialog.open && jobState === "running") showError(messageFor(error));
      });
  }

  function handleJob(job) {
    if (!job || !job.status) return;

    if (job.status === "done") {
      finishJob(job);
      return;
    }

    if (job.status === "error") {
      showError(job.error || "An error occurred during the download.");
      return;
    }

    if (job.status === "canceled") {
      closeDialog();
      return;
    }

    jobState = "running";
    const progress = Number(job.progress) || 0;
    setProgress(progress);

    if (job.phase === "queued") {
      setStatus("Queued …", "queued");
    } else if (job.phase === "convert") {
      setProgress(100);
      setStatus("Converting …", "convert");
    } else if (job.phase === "upload") {
      setProgress(100);
      setStatus("Uploading to the server …", "upload");
    } else if (job.phase === "retry") {
      setStatus("Second attempt without cookies …", "retry");
    } else {
      setStatus("Downloading …", "download");
    }

    window.clearTimeout(pollTimer);
    pollTimer = window.setTimeout(pollJob, job.phase === "queued" ? 1200 : 700);
  }

  function finishJob(job) {
    window.clearTimeout(pollTimer);
    jobState = "done";
    jobId = job.id || jobId;
    downloadFilename = job.filename || "download";
    setProgress(100);
    setStatus("Done. Your download is starting.", "done");

    const fileUrl = `${apiBase}/api/files/${encodeURIComponent(jobId)}/${encodeURIComponent(downloadFilename)}`;
    manualDownload.href = fileUrl;
    manualDownload.setAttribute("download", downloadFilename);
    showView("done");
    triggerDownload(fileUrl, downloadFilename);

    autoCloseTimer = window.setTimeout(() => closeDialog(), 3500);
  }

  function showError(message) {
    if (!dialog.open) return;
    window.clearTimeout(pollTimer);
    jobState = "error";
    errorText.textContent = message;
    showView("error");
    retryButton.disabled = false;
    window.requestAnimationFrame(() => retryButton.focus());
  }

  /* ------------------------------------------------------------------ */
  /* Cancel / retry / close                                              */
  /* ------------------------------------------------------------------ */

  cancelButton.addEventListener("click", () => {
    cancelRunningJob(false);
    jobState = "idle";
    closeDialog();
  });

  errorCloseButton.addEventListener("click", () => closeDialog());

  retryButton.addEventListener("click", () => {
    retryButton.disabled = true;
    errorText.textContent = "";
    showView("progress");
    setProgress(0);
    announcedPhase = "";
    progressStatus.textContent = "Preparing …";
    jobState = "starting";
    fetch(`${apiBase}/api/jobs`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ url: currentUrl, format: lastSelection.format, quality: lastSelection.quality }),
    })
      .then(async (response) => {
        const data = await readJson(response);
        if (!response.ok) throw new Error(data && data.error ? data.error : "The server rejected the request.");
        jobId = data.id;
        if (!dialog.open) {
          cancelRunningJob(true);
          return;
        }
        jobState = "running";
        pollJob();
      })
      .catch((error) => {
        if (dialog.open) showError(messageFor(error));
      });
  });

  closeButton.addEventListener("click", () => closeDialog());

  dialog.addEventListener("close", () => {
    window.clearTimeout(pollTimer);
    window.clearTimeout(autoCloseTimer);
    if (jobState === "running" || jobState === "starting") cancelRunningJob(true);
    jobState = "idle";
    jobId = null;
  });

  dialog.addEventListener("cancel", () => {
    // Esc: the dialog closes; the close event takes care of the job.
  });

  initStatus();
})();
