"""
Shrinath's Web Service — YouTube downloader (Flask + yt-dlp).

Reliability features
--------------------
* Multi-strategy extraction: several YouTube player clients x proxies x
  (with / without cookies) are tried in order until one works.
* Expired cookies are detected automatically and stop being sent (dead cookies
  make YouTube answer "Video unavailable"). Uploading a new cookies secret is
  picked up without a restart.
* Proxy credentials come from the PROXY_URLS env var and are never logged.
* bgutil PO-token server is started, health-checked and restarted if it dies.
* Concurrency limit + per-video de-duplication + 30 min result cache.
* Hard time limit per job, so the UI never spins forever.

Speed features
--------------
* Prefers H.264 MP4 + M4A (pure remux, no re-encode, plays everywhere).
* Parallel fragment downloads and chunked HTTP to dodge throttling.
* Same video requested again within 30 min is served instantly from cache.
"""

import hashlib
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid

from flask import Flask, jsonify, render_template, request, send_file

try:
    import yt_dlp
    from yt_dlp.utils import DownloadError
except ImportError:  # pragma: no cover
    yt_dlp = None
    DownloadError = Exception

# --------------------------------------------------------------------------- #
# Configuration (all overridable with environment variables)
# --------------------------------------------------------------------------- #
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", os.path.join(BASE_DIR, "downloads"))
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# Comma-separated list, e.g. "http://user:pass@1.2.3.4:6014,http://user:pass@5.6.7.8:6014"
PROXY_URLS = [p.strip() for p in os.environ.get("PROXY_URLS", os.environ.get("PROXY_URL", "")).split(",") if p.strip()]
# Also try without a proxy as a last resort (Render IPs are often blocked, but it costs little).
TRY_DIRECT = os.environ.get("TRY_DIRECT", "1") == "1"

MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "2"))
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT_SECONDS", "420"))
MAX_HEIGHT = int(os.environ.get("MAX_HEIGHT", "1080"))
CACHE_MINUTES = int(os.environ.get("CACHE_MINUTES", "30"))
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS", "8"))

COOKIE_SOURCES = [
    os.environ.get("COOKIES_FILE", ""),
    "/etc/secrets/cookies.txt",           # Render secret file
    os.path.join(BASE_DIR, "cookies.txt"),  # local dev
]
COOKIE_WORK = "/tmp/yt_cookies.txt"

BGUTIL_PORT = int(os.environ.get("BGUTIL_PORT", "4416"))
BGUTIL_CANDIDATES = [
    os.environ.get("BGUTIL_SERVER_DIR", ""),
    os.path.join(BASE_DIR, "bgutil-ytdlp-pot-provider", "server"),
    "/opt/render/project/src/bgutil-ytdlp-pot-provider/server",
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ytdl")
logging.getLogger("werkzeug").setLevel(logging.WARNING)  # hide the polling spam

app = Flask(__name__)

_PROXY_RE = re.compile(r"(https?|socks5h?)://[^\s'\"@]*@")


def redact(text) -> str:
    """Remove proxy credentials from anything we log or show."""
    return _PROXY_RE.sub(r"\1://***@", str(text))


# --------------------------------------------------------------------------- #
# bgutil PO-token server (keeps YouTube from flagging requests as bots)
# --------------------------------------------------------------------------- #
_bgutil_proc = None


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _bgutil_dir():
    for d in BGUTIL_CANDIDATES:
        if d and os.path.exists(os.path.join(d, "build", "main.js")):
            return d
    return None


def ensure_bgutil():
    global _bgutil_proc
    if _port_open(BGUTIL_PORT):
        return True
    server_dir = _bgutil_dir()
    node = shutil.which("node")
    if not server_dir or not node:
        log.warning("bgutil PO-token server not available (dir=%s, node=%s) - continuing without it", server_dir, node)
        return False
    if _bgutil_proc is None or _bgutil_proc.poll() is not None:
        _bgutil_proc = subprocess.Popen(
            [node, "build/main.js"] + (["--port", str(BGUTIL_PORT)] if BGUTIL_PORT != 4416 else []),
            cwd=server_dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    for _ in range(40):
        if _port_open(BGUTIL_PORT):
            log.info("bgutil PO-token server is up on :%s", BGUTIL_PORT)
            return True
        time.sleep(0.25)
    log.warning("bgutil PO-token server did not come up")
    return False


# --------------------------------------------------------------------------- #
# Cookies: auto-reseed when the secret changes, auto-disable when expired
# --------------------------------------------------------------------------- #
_cookie_lock = threading.Lock()
_cookie_state = {"src_hash": None, "bad": False}


def _file_hash(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _filter_youtube_cookies(src, dst):
    """Keep only Google/YouTube cookies - smaller file, faster parsing."""
    keep = (".youtube.com", "youtube.com", ".google.com", "google.com", ".googlevideo.com")
    out = ["# Netscape HTTP Cookie File\n"]
    with open(src, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if line.startswith("#HttpOnly_"):
                domain = line[len("#HttpOnly_"):].split("\t", 1)[0]
            elif line.startswith("#") or not line.strip():
                continue
            else:
                domain = line.split("\t", 1)[0]
            if domain.endswith(keep):
                out.append(line if line.endswith("\n") else line + "\n")
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.writelines(out)
    os.replace(tmp, dst)
    return len(out) - 1


def cookies_for_job():
    """Return a private copy of the cookie file for one job, or None."""
    with _cookie_lock:
        src = next((p for p in COOKIE_SOURCES if p and os.path.isfile(p)), None)
        if not src:
            return None
        h = _file_hash(src)
        if h != _cookie_state["src_hash"]:
            n = _filter_youtube_cookies(src, COOKIE_WORK)
            _cookie_state.update(src_hash=h, bad=False)
            log.info("Loaded %d YouTube cookies from %s", n, src)
        if _cookie_state["bad"] or not os.path.isfile(COOKIE_WORK):
            return None
        job_copy = f"/tmp/yt_cookies_{uuid.uuid4().hex}.txt"
        shutil.copyfile(COOKIE_WORK, job_copy)
        return job_copy


def cookies_job_finished(job_copy, success):
    """Save refreshed cookies back (yt-dlp updates them) and delete the job copy."""
    if not job_copy:
        return
    with _cookie_lock:
        try:
            if success and not _cookie_state["bad"] and os.path.getsize(job_copy) > 0:
                os.replace(job_copy, COOKIE_WORK)
                return
        except OSError:
            pass
    try:
        os.remove(job_copy)
    except OSError:
        pass


def mark_cookies_bad():
    with _cookie_lock:
        if not _cookie_state["bad"]:
            log.warning("YouTube cookies have expired - disabling them until a new cookies file is uploaded")
        _cookie_state["bad"] = True


# --------------------------------------------------------------------------- #
# yt-dlp helpers
# --------------------------------------------------------------------------- #
YOUTUBE_URL_PATTERN = re.compile(r"^(https?://)?([\w-]+\.)?(youtube\.com|youtu\.be|youtube-nocookie\.com)/.+", re.I)
VIDEO_ID_PATTERN = re.compile(
    r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/|/v/)([A-Za-z0-9_-]{11})", re.I
)

FATAL_HINTS = (
    "private video", "has been removed", "account associated with this video has been terminated",
    "members-only", "join this channel", "premieres in", "live event will begin",
    "this live event", "is not a valid url", "unsupported url",
)

# Each entry: player clients to request (None = yt-dlp's own up-to-date defaults)
CLIENT_SETS = [None, ["tv", "web_safari"], ["mweb", "android_vr"], ["tv_simply", "web_embedded"]]


class YdlLogger:
    def __init__(self):
        self.cookies_expired = False
        self.last_error = ""

    def debug(self, msg):
        if not msg.startswith("[debug]"):
            log.info(redact(msg))

    def info(self, msg):
        log.info(redact(msg))

    def warning(self, msg):
        if "cookies are no longer valid" in msg:
            self.cookies_expired = True
            return  # one summary line is logged elsewhere
        log.warning(redact(msg))

    def error(self, msg):
        self.last_error = msg
        log.error(redact(msg))


def build_attempts(have_cookies):
    routes = list(PROXY_URLS) + ([None] if TRY_DIRECT or not PROXY_URLS else [])
    attempts = []
    for route in routes:
        for clients in CLIENT_SETS:
            if have_cookies:
                attempts.append((route, clients, True))
            attempts.append((route, clients, False))
    # interleave so we switch proxy early instead of exhausting all clients on one dead proxy
    if len(routes) > 1:
        per_route = len(attempts) // len(routes)
        attempts = [attempts[r * per_route + i] for i in range(per_route) for r in range(len(routes))]
    return attempts[:MAX_ATTEMPTS]


def base_opts(job_id, logger):
    fmt_h = f"[height<={MAX_HEIGHT}]"
    return {
        # H.264 + AAC first (fast remux, plays on every phone), then anything.
        "format": (
            f"bv*{fmt_h}[vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*{fmt_h}[ext=mp4]+ba[ext=m4a]/"
            f"bv*{fmt_h}+ba/b{fmt_h}/bv*+ba/b"
        ),
        "outtmpl": os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "restrictfilenames": True,
        "logger": logger,
        "quiet": True,
        "noprogress": True,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 2,
        "socket_timeout": 20,
        "concurrent_fragment_downloads": 8,
        "http_chunk_size": 10 * 1024 * 1024,
        "js_runtimes": {"node": {}},
        "remote_components": {"ejs:github"},  # only used if yt-dlp-ejs isn't installed
        "cachedir": "/tmp/yt-dlp-cache",
        "overwrites": True,
    }


def remove_partials(job_id):
    for fname in os.listdir(DOWNLOAD_DIR):
        if fname.startswith(job_id):
            try:
                os.remove(os.path.join(DOWNLOAD_DIR, fname))
            except OSError:
                pass


def friendly_error(raw: str) -> str:
    msg = raw.lower()
    if "private video" in msg:
        return "This video is private."
    if "has been removed" in msg or "terminated" in msg:
        return "This video has been removed from YouTube."
    if "members-only" in msg or "join this channel" in msg:
        return "This is a members-only video."
    if "premieres in" in msg or "live event" in msg:
        return "This is an upcoming premiere/live stream - try again after it has finished."
    if "confirm your age" in msg or "age-restricted" in msg:
        return "This video is age-restricted. The server needs fresh YouTube cookies to download it."
    if "sign in to confirm" in msg or "not a bot" in msg or "unavailable" in msg or "403" in msg:
        return ("YouTube is blocking the server right now. Please try again in a minute. "
                "(Admin: refresh the cookies file / proxy.)")
    if "timed out" in msg or "time limit" in msg:
        return "YouTube took too long to respond. Please try again."
    return "Couldn't download this video. Please try again."


def download_with_fallbacks(job_id, url, deadline):
    last_error = "unknown error"
    cookie_file = cookies_for_job()
    attempts = build_attempts(cookie_file is not None)

    for n, (proxy, clients, use_cookies) in enumerate(attempts, 1):
        if time.time() > deadline:
            raise TimeoutError("time limit reached")
        if use_cookies and _cookie_state["bad"]:
            continue  # cookies were found to be dead during an earlier attempt

        logger = YdlLogger()
        opts = base_opts(job_id, logger)
        if proxy:
            opts["proxy"] = proxy
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        if use_cookies and cookie_file:
            opts["cookiefile"] = cookie_file

        label = f"attempt {n}/{len(attempts)} proxy={'yes' if proxy else 'direct'} clients={clients or 'default'} cookies={use_cookies}"
        log.info("[%s] %s", job_id[:8], label)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if info.get("_type") == "playlist" and info.get("entries"):
                    info = next(e for e in info["entries"] if e)
                path = ydl.prepare_filename(info)
            final = os.path.splitext(path)[0] + ".mp4"
            if not os.path.exists(final):
                final = path
            if not os.path.exists(final) or os.path.getsize(final) == 0:
                raise DownloadError("output file missing after download")
            cookies_job_finished(cookie_file, success=use_cookies)
            if logger.cookies_expired:
                mark_cookies_bad()
            return final, info.get("title") or "video"
        except Exception as exc:  # noqa: BLE001 - we really want to try the next strategy
            last_error = str(exc)
            if logger.cookies_expired:
                mark_cookies_bad()
            remove_partials(job_id)
            log.warning("[%s] %s failed: %s", job_id[:8], label, redact(last_error)[:300])
            if any(h in last_error.lower() for h in FATAL_HINTS):
                break  # retrying won't help (private / removed / members-only ...)

    cookies_job_finished(cookie_file, success=False)
    raise DownloadError(last_error)


# --------------------------------------------------------------------------- #
# Job management
# --------------------------------------------------------------------------- #
JOBS = {}            # job_id -> dict
VIDEO_JOBS = {}      # video_id -> job_id (dedupe + cache)
JOBS_LOCK = threading.Lock()
SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)


def set_job(job_id, **fields):
    with JOBS_LOCK:
        JOBS.setdefault(job_id, {}).update(fields, updated=time.time())


def run_job(job_id, url):
    deadline = time.time() + JOB_TIMEOUT
    set_job(job_id, status="queued")
    acquired = False
    try:
        while not acquired:
            if time.time() > deadline:
                raise TimeoutError("time limit reached while queued")
            acquired = SLOTS.acquire(timeout=2)
        set_job(job_id, status="processing")
        ensure_bgutil()
        path, title = download_with_fallbacks(job_id, url, deadline)
        set_job(job_id, status="done", filepath=path, title=title, error=None)
        log.info("[%s] done: %s (%.1f MB)", job_id[:8], title, os.path.getsize(path) / 1e6)
    except Exception as exc:  # noqa: BLE001
        log.error("[%s] giving up: %s", job_id[:8], redact(exc)[:300])
        set_job(job_id, status="error", error=friendly_error(str(exc)))
        with JOBS_LOCK:
            for vid, jid in list(VIDEO_JOBS.items()):
                if jid == job_id:
                    VIDEO_JOBS.pop(vid, None)
    finally:
        if acquired:
            SLOTS.release()


def janitor():
    """Delete old files and forget old jobs; keep bgutil alive."""
    while True:
        time.sleep(120)
        try:
            cutoff = time.time() - CACHE_MINUTES * 60
            with JOBS_LOCK:
                for jid, job in list(JOBS.items()):
                    if job.get("updated", 0) < cutoff and job.get("status") in ("done", "error"):
                        JOBS.pop(jid, None)
                        for vid, j in list(VIDEO_JOBS.items()):
                            if j == jid:
                                VIDEO_JOBS.pop(vid, None)
                live_files = {j.get("filepath") for j in JOBS.values()}
            for fname in os.listdir(DOWNLOAD_DIR):
                fpath = os.path.join(DOWNLOAD_DIR, fname)
                if fpath not in live_files and os.path.getmtime(fpath) < cutoff:
                    os.remove(fpath)
            for fname in os.listdir("/tmp"):
                fpath = os.path.join("/tmp", fname)
                if fname.startswith("yt_cookies_") and os.path.getmtime(fpath) < time.time() - 3600:
                    os.remove(fpath)
            ensure_bgutil()
        except Exception as exc:  # noqa: BLE001
            log.warning("janitor: %s", exc)


_started = False
_start_lock = threading.Lock()


def startup():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    log.info("yt-dlp %s | proxies configured: %d | max concurrent: %d",
             getattr(getattr(yt_dlp, "version", None), "__version__", "?"), len(PROXY_URLS), MAX_CONCURRENT)
    threading.Thread(target=ensure_bgutil, daemon=True).start()
    threading.Thread(target=janitor, daemon=True).start()


startup()


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/healthz")
def healthz():
    return jsonify(ok=True, bgutil=_port_open(BGUTIL_PORT), cookies_ok=not _cookie_state["bad"], jobs=len(JOBS))


@app.route("/api/start", methods=["POST"])
def start_download():
    if yt_dlp is None:
        return jsonify({"error": "Server is missing yt-dlp."}), 500

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Paste a YouTube video or Shorts link first."}), 400
    if not YOUTUBE_URL_PATTERN.match(url):
        return jsonify({"error": "That doesn't look like a YouTube link."}), 400

    m = VIDEO_ID_PATTERN.search(url)
    video_id = m.group(1) if m else None
    if video_id:
        url = f"https://www.youtube.com/watch?v={video_id}"  # clean URL, no tracking params

    with JOBS_LOCK:
        existing = VIDEO_JOBS.get(video_id) if video_id else None
        job = JOBS.get(existing) if existing else None
        if job and (
            job.get("status") in ("queued", "processing")
            or (job.get("status") == "done" and job.get("filepath") and os.path.exists(job["filepath"]))
        ):
            return jsonify({"job_id": existing})  # reuse running job / cached file

        job_id = uuid.uuid4().hex
        JOBS[job_id] = {"status": "queued", "filepath": None, "title": None, "error": None, "updated": time.time()}
        if video_id:
            VIDEO_JOBS[video_id] = job_id

    threading.Thread(target=run_job, args=(job_id, url), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    with JOBS_LOCK:
        job = dict(JOBS.get(job_id) or {})
    if not job:
        return jsonify({"status": "error", "error": "This request expired (server restarted). Please submit the link again."}), 404
    return jsonify({"status": job["status"], "title": job.get("title"), "error": job.get("error")})


@app.route("/api/download/<job_id>")
def download_file(job_id):
    with JOBS_LOCK:
        job = dict(JOBS.get(job_id) or {})
    path = job.get("filepath")
    if job.get("status") != "done" or not path or not os.path.exists(path):
        return jsonify({"error": "File isn't ready or has expired. Please submit the link again."}), 404

    safe_title = re.sub(r'[\\/*?:"<>|\r\n]', "", job.get("title") or "video")[:80].strip() or "video"
    # File is kept for CACHE_MINUTES so retries / range requests work; the janitor deletes it.
    return send_file(path, as_attachment=True, download_name=f"{safe_title}.mp4",
                     mimetype="video/mp4", conditional=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=False, host="0.0.0.0", port=port, threaded=True)
