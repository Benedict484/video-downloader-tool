/* Video Downloader Tool – Frontend-Logik */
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
  /* Hilfsfunktionen                                                     */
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
      startButton.textContent = "Herunterladen";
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
    progressStatus.textContent = "Wird vorbereitet …";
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
  /* Server-Status (Laptop erreichbar? Geplante Aktion?)                */
  /* ------------------------------------------------------------------ */

  const ACTION_LABELS = {
    shutdown: "Ausschalten",
    restart: "Neustart",
    start: "Starten",
    poweroff: "Herunterfahren",
    reboot: "Neustart",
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
    statusCount.textContent = left > 0 ? formatDuration(left) : "jetzt";
  }

  function renderNotice(event) {
    if (!event || !event.text || event.action === "cancel") {
      serverNotice.hidden = true;
      serverNotice.textContent = "";
      return;
    }
    if (serverNotice.textContent !== event.text) serverNotice.textContent = event.text;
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
    let label = "Download-Server";
    let sub = "";

    if (!data.agent_configured) {
      kind = "warn";
      label = "Fernsteuerung nicht eingerichtet";
      sub = "Der Laptop ist auf dem Server noch nicht verbunden.";
    } else if (!data.online) {
      kind = "offline";
      label = "Download-Server nicht erreichbar";
      sub = "YouTube-Downloads sind gerade nicht möglich.";
    } else if (schedule) {
      kind = "warn";
      const action = ACTION_LABELS[String(schedule.action)] || "Aktion";
      label = `${action} in`;
      sub = schedule.message
        ? `„${schedule.message}“`
        : "Der Download-Server ist gleich nicht mehr erreichbar.";
    } else if (state === "running" && data.tools_ready === false) {
      kind = "warn";
      label = "Download-Server startet …";
      sub = "Die Werkzeuge werden einmalig geladen (ca. 1–2 Minuten).";
    } else if (state === "running") {
      kind = "online";
      label = "Download-Server bereit";
      sub = "YouTube-Downloads sind möglich.";
    } else if (state === "stopped") {
      kind = "warn";
      label = "Download-Server ausgeschaltet";
      sub = "YouTube-Downloads sind gerade nicht möglich.";
    } else if (state === "restarting") {
      kind = "warn";
      label = "Download-Server startet neu …";
    } else if (state === "powering_off") {
      kind = "warn";
      label = "Laptop fährt herunter …";
    }

    setStatusBox(kind, label, sub);
    updateCountdown();
    renderNotice(data.last_event);
  }

  function showStatusUnavailable() {
    statusData = null;
    statusFetchedAt = 0;
    if (statusFailures < 2) {
      setStatusBox("unknown", "Server wird geprüft …", "Der erste Aufruf kann bis zu einer Minute dauern.");
    } else {
      setStatusBox("offline", "Server nicht erreichbar", "Bitte später erneut versuchen.");
    }
    statusCount.textContent = "";
  }

  function pollStatus() {
    window.clearTimeout(statusTimer);
    fetch(`${apiBase}/api/status`, { headers: { Accept: "application/json" }, cache: "no-store" })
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
        const delay = document.visibilityState === "hidden" ? 15000 : 5000;
        statusTimer = window.setTimeout(pollStatus, delay);
      });
  }

  function tickStatus() {
    if (statusData && statusData.schedule) updateCountdown();
  }

  function initStatus() {
    pollStatus();
    tickTimer = window.setInterval(tickStatus, 1000);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") pollStatus();
    });
  }

  /* ------------------------------------------------------------------ */
  /* Firebase: eingegebene Links speichern (optional, still)             */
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
      /* ignorieren */
    }
    jobId = null;
  }

  /* ------------------------------------------------------------------ */
  /* Formular: Link absenden                                             */
  /* ------------------------------------------------------------------ */

  linkForm.addEventListener("submit", (event) => {
    event.preventDefault();

    if (window.location.protocol === "file:") {
      setFormError("Bitte die Seite über den Server öffnen: python server.py");
      return;
    }

    const url = normalizeUrl(urlInput.value);
    if (!url) {
      setFormError("Bitte einen gültigen Link eingeben.");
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
        ? "Der Download-Server (Laptop) ist nicht erreichbar."
        : state === "stopped"
          ? "Der Download-Server (Laptop) ist ausgeschaltet."
          : state === "running" && statusData.tools_ready === false
            ? "Der Download-Server (Laptop) lädt noch seine Werkzeuge (einmalig ca. 1–2 Minuten)."
            : "Der Download-Server (Laptop) ist gerade nicht bereit.";
      setFormError(`${reason} YouTube ist nur darüber erreichbar.`);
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
  /* Formatauswahl                                                       */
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
    progressStatus.textContent = "Wird vorbereitet …";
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
          throw new Error(data && data.error ? data.error : "Der Server hat die Anfrage abgelehnt.");
        }
        if (!data || !data.id) throw new Error("Ungültige Antwort vom Server.");
        jobId = data.id;
        if (!dialog.open) {
          // Dialog wurde während des Starts geschlossen -> Job sofort abbrechen.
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
      return "Der Download-Server ist nicht erreichbar. Bitte prüfen, ob er läuft (oder die API-Adresse in assets/config.js stimmt).";
    }
    if (!text || /dhtml|<!doctype/i.test(text)) {
      return "Der Download-Server ist nicht erreichbar. Bitte die API-Adresse in assets/config.js prüfen.";
    }
    return text;
  }

  /* ------------------------------------------------------------------ */
  /* Fortschritt abfragen                                                */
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
        if (!response.ok) throw new Error(job && job.error ? job.error : "Auftrag nicht gefunden.");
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
      showError(job.error || "Beim Herunterladen ist ein Fehler aufgetreten.");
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
      setStatus("In der Warteschlange …", "queued");
    } else if (job.phase === "convert") {
      setProgress(100);
      setStatus("Wird konvertiert …", "convert");
    } else if (job.phase === "upload") {
      setProgress(100);
      setStatus("Wird zum Server hochgeladen …", "upload");
    } else if (job.phase === "retry") {
      setStatus("Zweiter Versuch ohne Cookies …", "retry");
    } else {
      setStatus("Wird heruntergeladen …", "download");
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
    setStatus("Fertig. Der Download startet.", "done");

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
  /* Abbrechen / erneut versuchen / schließen                            */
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
    progressStatus.textContent = "Wird vorbereitet …";
    jobState = "starting";
    fetch(`${apiBase}/api/jobs`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ url: currentUrl, format: lastSelection.format, quality: lastSelection.quality }),
    })
      .then(async (response) => {
        const data = await readJson(response);
        if (!response.ok) throw new Error(data && data.error ? data.error : "Der Server hat die Anfrage abgelehnt.");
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
    // Esc: Dialog schließt; das close-Event kümmert sich um den Auftrag.
  });

  initStatus();
})();
