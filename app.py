"""Self-hosted video downloader: FastAPI + yt-dlp.

Runs anywhere Python 3.11+ and ffmpeg are available (Docker image included).
The browser talks to this server; the server does the downloading, so the
IP-locked googlevideo links are never exposed to the phone.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

APP_VERSION = "1.0.1"
BUILD_STAMP = "2026-12-23 16:15 IST"

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", "/tmp/ytdl"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

APP_PASSWORD = os.getenv("APP_PASSWORD", "").strip()
COOKIES_B64 = os.getenv("COOKIES_B64", "").strip()
MAX_CONCURRENT = max(1, int(os.getenv("MAX_CONCURRENT", "2")))
FILE_TTL_HOURS = float(os.getenv("FILE_TTL_HOURS", "6"))
MAX_DURATION_MIN = int(os.getenv("MAX_DURATION_MIN", "0"))  # 0 = no limit

COOKIE_FILE: str | None = None
if COOKIES_B64:
    import base64

    try:
        _raw = base64.b64decode(COOKIES_B64).decode("utf-8", "replace")
        _p = DATA_DIR / "cookies.txt"
        _p.write_text(_raw, encoding="utf-8")
        COOKIE_FILE = str(_p)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] COOKIES_B64 could not be decoded: {exc}")

ALLOWED_SCHEMES = ("http", "https")
JOBS: dict[str, "Job"] = {}
JOBS_LOCK = threading.Lock()
SEMAPHORE = threading.Semaphore(MAX_CONCURRENT)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _token() -> str:
    return hashlib.sha256(f"ytdl-v1::{APP_PASSWORD}".encode()).hexdigest()[:32]


def _clean_error(exc: Exception) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))
    msg = msg.replace("ERROR: ", "").strip()
    for line in reversed([ln.strip() for ln in msg.splitlines() if ln.strip()]):
        return line[:300]
    return "Unknown error"


def _validate_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise ValueError("Link khaali hai.")
    if not url.lower().startswith(ALLOWED_SCHEMES):
        raise ValueError("Link http:// ya https:// se shuru hona chahiye.")
    host = urlparse(url).netloc
    if "." not in host:
        raise ValueError("Ye valid link nahi lagta.")
    return url


def _base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "extractor_retries": 2,
    }
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    proxy = os.getenv("YTDLP_PROXY", "").strip()
    if proxy:
        opts["proxy"] = proxy
    return opts


def build_format(quality: str) -> tuple[str, bool]:
    """Return (yt-dlp format selector, audio_only)."""
    q = (quality or "360").strip().lower()
    if q == "audio":
        return "bestaudio/best", True
    if q in ("best", "max"):
        return "bv*+ba/b", False
    try:
        height = int(q)
    except ValueError:
        height = 360
    sel = (
        f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height<={height}]+ba/"
        f"b[height<={height}]/b"
    )
    return sel, False


class Cancelled(Exception):
    pass


# --------------------------------------------------------------------------- #
# job model
# --------------------------------------------------------------------------- #
class Job:
    def __init__(self, jid: str, url: str, quality: str) -> None:
        self.id = jid
        self.url = url
        self.quality = quality
        self.status = "queued"  # queued | running | done | error | cancelled
        self.percent = 0.0
        self.speed: float | None = None
        self.eta: int | None = None
        self.downloaded = 0
        self.total: int | None = None
        self.title: str | None = None
        self.filename: str | None = None
        self.filepath: str | None = None
        self.error: str | None = None
        self.cancelled = False
        self.created = time.time()
        self.updated = time.time()

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "status": self.status,
            "percent": self.percent,
            "speed": self.speed,
            "eta": self.eta,
            "downloaded": self.downloaded,
            "total": self.total,
            "title": self.title,
            "filename": self.filename,
            "error": self.error,
            "quality": self.quality,
            "elapsed": round(time.time() - self.created, 1),
        }


def _run_job(job: Job) -> None:
    outdir = DATA_DIR / job.id
    outdir.mkdir(parents=True, exist_ok=True)
    fmt, audio_only = build_format(job.quality)

    def hook(d: dict) -> None:
        if job.cancelled:
            raise Cancelled()
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            job.downloaded = int(d.get("downloaded_bytes") or 0)
            job.total = int(total) if total else None
            if job.total:
                job.percent = round(min(job.downloaded * 100.0 / job.total, 99.9), 1)
            job.speed = d.get("speed")
            job.eta = d.get("eta")
        elif d.get("status") == "finished":
            job.percent = 100.0
            job.speed = None
            job.eta = 0
        job.updated = time.time()

    opts = _base_opts()
    opts.update(
        {
            "format": fmt,
            "outtmpl": str(outdir / "%(title).120s.%(ext)s"),
            "windowsfilenames": True,
            "progress_hooks": [hook],
            "concurrent_fragment_downloads": 4,
        }
    )
    if audio_only:
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    else:
        opts["merge_output_format"] = "mp4"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(job.url, download=True)
            if info and info.get("_type") == "playlist":
                entries = info.get("entries") or []
                info = entries[0] if entries else info
            job.title = (info or {}).get("title")
    except Cancelled:
        job.status = "cancelled"
        job.error = "Cancel kar diya gaya."
        _wipe(outdir)
        return
    except Exception as exc:  # noqa: BLE001
        job.status = "error"
        job.error = _clean_error(exc)
        _wipe(outdir)
        return

    # Fix: Agar merge ya postprocess ke dauran cancel dabaya gaya ho
    if job.cancelled:
        job.status = "cancelled"
        job.error = "Cancel kar diya gaya."
        _wipe(outdir)
        return

    files = [
        p
        for p in outdir.iterdir()
        if p.is_file() and p.suffix not in (".part", ".ytdl", ".temp")
    ]
    if not files:
        job.status = "error"
        job.error = "File ban nahi payi. Doosri quality try karo."
        return
    best = max(files, key=lambda p: p.stat().st_size)
    job.filepath = str(best)
    job.filename = best.name
    job.status = "done"
    job.percent = 100.0
    job.total = best.stat().st_size
    job.downloaded = job.total
    job.updated = time.time()


def _wipe(path: Path) -> None:
    try:
        for p in path.glob("*"):
            if p.is_file():
                p.unlink()
        path.rmdir()
    except Exception:  # noqa: BLE001
        pass


def _start(job: Job) -> None:
    def runner() -> None:
        with SEMAPHORE:
            if job.cancelled:
                job.status = "cancelled"
                return
            job.status = "running"
            job.updated = time.time()
            _run_job(job)

    threading.Thread(target=runner, daemon=True).start()


def _janitor() -> None:
    while True:
        time.sleep(600)
        cutoff = time.time() - FILE_TTL_HOURS * 3600
        with JOBS_LOCK:
            for jid, job in list(JOBS.items()):
                if job.updated < cutoff:
                    if job.filepath:
                        try:
                            Path(job.filepath).unlink(missing_ok=True)
                        except OSError:
                            pass
                    _wipe(DATA_DIR / jid)
                    JOBS.pop(jid, None)


threading.Thread(target=_janitor, daemon=True).start()


# --------------------------------------------------------------------------- #
# app
# --------------------------------------------------------------------------- #
app = FastAPI(title="Video Downloader", version=APP_VERSION, docs_url=None, redoc_url=None)


LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Login</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0e1116;
color:#e8ecf1;font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:24px}
form{width:100%;max-width:340px;background:#161b22;border:1px solid #263041;
border-radius:14px;padding:22px}
h1{font-size:18px;margin:0 0 4px}
p{color:#8b98ab;font-size:13px;margin:0 0 16px}
input{width:100%;padding:12px;border-radius:10px;border:1px solid #2c3646;
background:#0e1116;color:#e8ecf1;font-size:16px}
button{margin-top:12px;width:100%;padding:12px;border:0;border-radius:10px;
background:#2f81f7;color:#fff;font-size:16px;font-weight:600}
</style></head>
<body><form method="post" action="/login">
<h1>Password chahiye</h1>
<p>Ye private tool hai. Owner ka set kiya password daalo.</p>
<input type="password" name="password" placeholder="Password" autofocus>
<button type="submit">Kholo</button>
</form></body></html>"""


def _authed(request: Request) -> bool:
    if not APP_PASSWORD:
        return True
    return request.cookies.get("k") == _token()


@app.middleware("http")
async def _auth_mw(request: Request, call_next):
    path = request.url.path
    if path in ("/login", "/healthz"):
        return await call_next(request)
    if _authed(request):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "Login required."}, status_code=401)
    return HTMLResponse(LOGIN_PAGE, status_code=401)


@app.post("/login")
def login(password: str = Form("")):
    if APP_PASSWORD and password.strip() != APP_PASSWORD:
        return HTMLResponse(
            LOGIN_PAGE.replace("<h1>Password chahiye</h1>", "<h1>Galat password</h1>"),
            status_code=401,
        )
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie("k", _token(), max_age=60 * 60 * 24 * 30, httponly=True, samesite="lax")
    return resp


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": APP_VERSION, "jobs": len(JOBS)}


@app.get("/", response_class=HTMLResponse)
def index():
    page = (BASE_DIR / "index.html").read_text(encoding="utf-8")
    return page.replace("__VERSION__", APP_VERSION).replace("__STAMP__", BUILD_STAMP)


@app.get("/api/info")
def api_info(url: str):
    try:
        url = _validate_url(url)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    try:
        with yt_dlp.YoutubeDL(_base_opts()) as ydl:
            data = ydl.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"detail": _clean_error(exc)}, status_code=400)

    if data.get("_type") == "playlist":
        entries = [e for e in (data.get("entries") or []) if e]
        if not entries:
            return JSONResponse({"detail": "Playlist khaali hai."}, status_code=400)
        data = entries[0]

    heights = sorted(
        {
            f["height"]
            for f in (data.get("formats") or [])
            if f.get("height") and f.get("vcodec") not in (None, "none")
        }
    )
    duration = data.get("duration") or 0
    if MAX_DURATION_MIN and duration > MAX_DURATION_MIN * 60:
        return JSONResponse(
            {"detail": f"Video bahut lambi hai (limit {MAX_DURATION_MIN} min)."},
            status_code=400,
        )

    return {
        "title": data.get("title"),
        "uploader": data.get("uploader") or data.get("channel"),
        "duration": duration,
        "thumbnail": data.get("thumbnail"),
        "webpage_url": data.get("webpage_url") or url,
        "is_live": bool(data.get("is_live")),
        "heights": heights,
        "has_audio": any(
            f.get("acodec") not in (None, "none") for f in (data.get("formats") or [])
        ),
    }


@app.post("/api/jobs")
async def api_create_job(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"detail": "Bad request."}, status_code=400)
    try:
        url = _validate_url(str(body.get("url", "")))
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    quality = str(body.get("quality") or "360")
    jid = uuid.uuid4().hex[:12]
    job = Job(jid, url, quality)
    with JOBS_LOCK:
        JOBS[jid] = job
    _start(job)
    return {"id": jid, "status": job.status}


@app.get("/api/jobs/{jid}")
def api_job(jid: str):
    job = JOBS.get(jid)
    if not job:
        return JSONResponse({"detail": "Job nahi mila."}, status_code=404)
    return job.as_dict()


@app.post("/api/jobs/{jid}/cancel")
def api_cancel(jid: str):
    job = JOBS.get(jid)
    if not job:
        return JSONResponse({"detail": "Job nahi mila."}, status_code=404)
    job.cancelled = True
    if job.status in ("queued", "running"):
        job.status = "cancelled"
        job.error = "Cancel kar diya gaya."
    return job.as_dict()


@app.get("/api/jobs/{jid}/file")
def api_file(jid: str):
    job = JOBS.get(jid)
    if not job or not job.filepath:
        return JSONResponse({"detail": "File taiyaar nahi hai."}, status_code=404)
    path = Path(job.filepath)
    if not path.exists():
        return JSONResponse({"detail": "File delete ho gayi. Dobara download karo."}, status_code=410)
    return FileResponse(
        path,
        filename=job.filename or path.name,
        media_type="application/octet-stream",
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "7860")),
        log_level="info",
    )
