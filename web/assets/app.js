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
})();
