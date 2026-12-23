---
title: Video Downloader
emoji: ⬇️
colorFrom: blue
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: Paste a video link, pick a quality, get the file
---

# Video Downloader (self-hosted)

A small web app: paste a video link in your phone's browser, pick a quality
(144p – 4K, or MP3 audio only), and the server downloads it and hands you the
file. Nothing to install on the phone.

Built with FastAPI + [yt-dlp](https://github.com/yt-dlp/yt-dlp) and ffmpeg.

## Why a server is needed

YouTube's media links are locked to the IP address and session that requested
them, so a plain web page can never download the file itself. Here the server
requests the video with yt-dlp, saves it to its own disk, then streams the
finished file to your browser. The phone only ever talks to your server.

## Files

| File | What it is |
|---|---|
| `app.py` | FastAPI backend: `/api/info`, `/api/jobs`, job status, file download |
| `index.html` | The whole frontend — one file, no build step |
| `Dockerfile` | Python 3.12 + ffmpeg image |
| `requirements.txt` | Python dependencies |
| `render.yaml` | One-click blueprint for Render.com |

## Settings (environment variables)

| Name | Default | Meaning |
|---|---|---|
| `APP_PASSWORD` | *(empty)* | If set, the site asks for this password. **Set it** — otherwise anyone with the URL can use it. |
| `MAX_CONCURRENT` | `2` | How many downloads run at once. |
| `FILE_TTL_HOURS` | `6` | Finished files are deleted after this many hours. |
| `MAX_DURATION_MIN` | `0` | Reject videos longer than N minutes. `0` = no limit. |
| `COOKIES_B64` | *(empty)* | Base64 of a `cookies.txt` export. Only needed if YouTube asks the server to "confirm you're not a bot". |
| `YTDLP_PROXY` | *(empty)* | Optional HTTP proxy, e.g. `http://user:pass@host:port`. |
| `PORT` | `7860` | Port the server listens on. |

## Run locally (optional)

```bash
pip install -r requirements.txt
# ffmpeg must be installed
uvicorn app:app --host 0.0.0.0 --port 7860
```

Open http://localhost:7860

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/info?url=…` | Title, thumbnail, duration, available heights |
| POST | `/api/jobs` | `{"url": "...", "quality": "360"}` → `{"id": "..."}` |
| GET | `/api/jobs/{id}` | Status, percent, speed, ETA, error |
| POST | `/api/jobs/{id}/cancel` | Stop a running job |
| GET | `/api/jobs/{id}/file` | The finished file |
| GET | `/healthz` | Health check |

`quality` accepts a height (`144`, `240`, `360`, `480`, `720`, `1080`, `1440`,
`2160`), `best`, or `audio` (MP3 192 kbps).

## Limits worth knowing

- **Datacenter IPs get blocked.** YouTube sometimes answers cloud servers with
  "Sign in to confirm you're not a bot". Fix: export cookies from a logged-in
  browser (browser extension *Get cookies.txt LOCALLY*), base64 the file
  (`base64 -w0 cookies.txt`) and set it as `COOKIES_B64`.
- **Free hosts sleep.** Hugging Face Spaces sleeps after 48 h idle; Render's
  free tier sleeps after 15 min idle. First request after that takes ~30–60 s
  to wake up.
- **Free hosts have no permanent disk.** Files live in `/tmp` and vanish on
  restart. Download them promptly.
- **Long videos are slow on 0.1 CPU** (Render free). Hugging Face Spaces gives
  2 vCPU / 16 GB, which is the better free option for 1–2 hour videos.

## Legal

Use it for content you own or that is licensed for download (Creative Commons,
public domain, your own uploads). Downloading copyrighted videos without
permission breaks YouTube's Terms of Service and may break copyright law where
you live. This tool is for personal use; you are responsible for what you
download.
