# Shrinath's Web Service — YouTube Downloader

A single-page, mobile-responsive site that downloads a YouTube video (or Short)
as an MP4 file.

## How it works

1. Paste a YouTube video or Shorts link and press **Submit**.
2. The button switches to a loading spinner while the server fetches and
   merges the video with `yt-dlp`.
3. Once it's ready, the button turns into **Download** — press it again to
   save the MP4 to your device.

## Deploy on Render

| Setting | Value |
|---|---|
| Build Command | `bash build.sh` |
| Start Command | `bash start.sh` |
| Health Check Path | `/healthz` |

**Environment variables**

| Key | Example | Notes |
|---|---|---|
| `PROXY_URLS` | `http://user:pass@1.2.3.4:6014` | Comma-separate several proxies for automatic failover. Residential proxies work far better than datacenter ones. |
| `NODE_VERSION` | `22` | Fixes the "node-26.10.0 does not exist" build warning. |
| `MAX_CONCURRENT_DOWNLOADS` | `2` | Keep at 1–2 on the free 512 MB plan. |
| `MAX_HEIGHT` | `1080` | Lower (e.g. 720) for faster downloads. |

**Secret file** `cookies.txt` (Render → Environment → Secret Files). Export it like this
so YouTube doesn't rotate it after a few hours:

1. Open a **new private/incognito window** and sign in to YouTube (a spare account is best).
2. In that same tab open `https://www.youtube.com/robots.txt`.
3. Export cookies for youtube.com with the "Get cookies.txt LOCALLY" extension.
4. **Close the private window without browsing anything else.** Upload the file as the secret.

The app filters the file down to YouTube cookies, notices when they expire (they stop being
sent automatically, and `/healthz` shows `"cookies_ok": false`), and picks up a newly uploaded
secret without a restart.

## How it stays up

* Tries several YouTube player clients × proxies × with/without cookies until one works.
* Runs the bgutil PO-token server and restarts it if it dies.
* Updates yt-dlp on every cold start (the most common reason downloads stop working).
* Concurrency limit, per-video de-duplication, a 30-minute cache, and a hard time limit per job.

## Run it locally

```bash
bash build.sh
PORT=5000 bash start.sh
```

Requires `ffmpeg`, `node` and `git`. Only download videos you have the right to save.
