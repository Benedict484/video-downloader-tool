/**
 * Configuration
 * -----------------------------------------------------------------
 * Recommended: host everything on Render (see GUIDE.md). Then the
 * website and the download API share the same address.
 *
 * When the frontend is hosted somewhere else (for example on Netlify),
 * the browser has to talk to the Render backend instead. This is
 * detected automatically:
 *   - on localhost / file://  -> same-origin server (apiBase is empty)
 *   - anywhere else           -> the Render backend URL below
 *
 * You normally do not need to change anything here.
 */
(function () {
  const host = location.hostname;
  const isLocal =
    host === "localhost" ||
    host === "127.0.0.1" ||
    host === "::1" ||
    host === "[::1]" ||
    location.protocol === "file:";

  window.APP_CONFIG = {
    apiBase: isLocal ? "" : "https://video-downloader-tool-fqmt.onrender.com",

    firebase: {
      databaseURL: "https://video-downloader-tool-c5603-default-rtdb.europe-west1.firebasedatabase.app",
    },
  };
})();
