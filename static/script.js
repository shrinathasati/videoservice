(function () {
  const form = document.getElementById("download-form");
  const input = document.getElementById("url-input");
  const btn = document.getElementById("action-btn");
  const btnLabel = btn.querySelector(".btn-label");
  const message = document.getElementById("message");
  const videoTitle = document.getElementById("video-title");

  let currentJobId = null;
  let pollTimer = null;
  let pollStarted = 0;
  let pollFailures = 0;
  const MAX_WAIT_MS = 8 * 60 * 1000; // give up after 8 minutes

  function setState(state, label) {
    btn.dataset.state = state;
    btnLabel.textContent = label;
    btn.disabled = state === "loading";
  }

  function setMessage(text, tone) {
    message.textContent = text || "";
    if (tone) {
      message.dataset.tone = tone;
    } else {
      delete message.dataset.tone;
    }
  }

  function resetToIdle() {
    currentJobId = null;
    clearInterval(pollTimer);
    setState("idle", "Submit");
  }

  async function startJob(url) {
    setState("loading", "Loading...");
    setMessage("Fetching video info from YouTube...");
    videoTitle.textContent = "";

    let res, data;
    try {
      res = await fetch("/api/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });
      data = await res.json();
    } catch (err) {
      setMessage("Couldn't reach the server. Try again.", "error");
      resetToIdle();
      return;
    }

    if (!res.ok) {
      setMessage(data.error || "Something went wrong.", "error");
      resetToIdle();
      return;
    }

    currentJobId = data.job_id;
    pollStarted = Date.now();
    pollFailures = 0;
    clearInterval(pollTimer);
    pollTimer = setInterval(() => pollStatus(currentJobId), 1500);
  }

  async function pollStatus(jobId) {
    if (jobId !== currentJobId) return;

    if (Date.now() - pollStarted > MAX_WAIT_MS) {
      clearInterval(pollTimer);
      setMessage("This is taking too long. Please try again.", "error");
      resetToIdle();
      return;
    }

    let res, data;
    try {
      res = await fetch(`/api/status/${jobId}`, { cache: "no-store" });
      data = await res.json();
      pollFailures = 0;
    } catch (err) {
      // transient hiccup (e.g. Render waking up) - give up only after ~1 minute
      if (++pollFailures > 40) {
        clearInterval(pollTimer);
        setMessage("Lost connection to the server. Please try again.", "error");
        resetToIdle();
      }
      return;
    }

    if (data.status === "done") {
      clearInterval(pollTimer);
      setState("done", "Download");
      setMessage("Ready.", "success");
      videoTitle.textContent = data.title || "";
    } else if (data.status === "error") {
      clearInterval(pollTimer);
      setMessage(data.error || "Couldn't process that link.", "error");
      resetToIdle();
    } else if (data.status === "queued") {
      setMessage("Waiting for a free slot - other downloads are running...");
    } else {
      setMessage("Downloading and preparing your MP4...");
    }
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();

    const state = btn.dataset.state;

    if (state === "done" && currentJobId) {
      // Trigger the actual file download
      window.location.href = `/api/download/${currentJobId}`;
      setMessage("Download started.", "success");
      resetToIdle();
      input.value = "";
      videoTitle.textContent = "";
      return;
    }

    if (state === "loading") return; // already working

    const url = input.value.trim();
    if (!url) {
      setMessage("Paste a YouTube link first.", "error");
      return;
    }
    startJob(url);
  });
})();
