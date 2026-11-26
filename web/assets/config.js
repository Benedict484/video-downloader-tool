/**
 * Konfiguration
 * -----------------------------------------------------------------
 * Empfohlen: Alles auf Render hosten (siehe ANLEITUNG.md).
 * Dann bleibt apiBase leer, weil Website und Download-API unter
 * derselben Adresse laufen.
 *
 * Nur wenn das Frontend woanders läuft (z. B. auf Netlify), hier die
 * Adresse des Render-Backends eintragen:
 *   apiBase: "https://video-downloader-tool.onrender.com"
 */
window.APP_CONFIG = {
  apiBase: "",

  firebase: {
    databaseURL: "https://video-downloader-tool-c5603-default-rtdb.europe-west1.firebasedatabase.app",
  },
};
