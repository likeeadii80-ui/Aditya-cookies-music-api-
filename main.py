import asyncio
import glob
import logging
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

import yt_dlp
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse

# ================== SETTINGS ==================
API_KEY = "aditya"   # fixed key
BASE = Path(__file__).resolve().parent
DL_DIR = BASE / "downloads"
MAX_HEIGHT = int(os.getenv("MAX_HEIGHT", "720"))
PARALLEL = int(os.getenv("PARALLEL", "2"))
KEEP_FILES = int(os.getenv("KEEP_FILES", "30"))   # cache me max itni files
# Render Secret File: /etc/secrets/cookies.txt  (ya repo me cookies.txt)
COOKIE_CANDIDATES = [str(BASE / "cookies.txt"), "/etc/secrets/cookies.txt"]
# ==============================================

DL_DIR.mkdir(exist_ok=True)
log = logging.getLogger("api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(title="Aditya Music API")
SEM = asyncio.Semaphore(PARALLEL)
LOCKS: dict = {}
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
HAS_FFMPEG = shutil.which("ffmpeg") is not None
CLIENTS = [None, "tv", "web_safari", "mweb", "android_vr"]


def find_cookies():
    for p in COOKIE_CANDIDATES:
        if p and Path(p).is_file() and Path(p).stat().st_size > 0:
            return Path(p)
    return None


def find_js_runtime():
    extra = [str(Path(sys.executable).parent), str(Path.home() / ".local" / "bin")]
    path = os.pathsep.join(extra + [os.environ.get("PATH", "")])
    for name in ("deno", "node", "bun"):
        p = shutil.which(name, path=path)
        if p:
            return name, p
    return None, None


JS_NAME, JS_PATH = find_js_runtime()
log.info("ffmpeg=%s cookies=%s js=%s", HAS_FFMPEG, bool(find_cookies()), JS_NAME or "NONE")


def check_key(header_key, query_key):
    if (header_key or query_key) != API_KEY:
        raise HTTPException(401, "Invalid API key")


def build_opts(kind, uid, cookie_copy, client):
    opts = {
        "outtmpl": str(DL_DIR / f"{uid}.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "remote_components": ["ejs:github"],
    }
    if JS_NAME:
        opts["js_runtimes"] = {JS_NAME: {"path": JS_PATH}}
    if cookie_copy:
        opts["cookiefile"] = str(cookie_copy)
    if client:
        opts["extractor_args"] = {"youtube": {"player_client": [client]}}

    if kind == "audio":
        if HAS_FFMPEG:
            opts["format"] = "ba/b"
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        else:
            opts["format"] = "ba[ext=m4a]/ba/b"
    else:
        h = MAX_HEIGHT
        if HAS_FFMPEG:
            opts["format"] = f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/b[height<={h}][ext=mp4]/b[height<={h}]/b"
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = f"b[height<={h}][ext=mp4]/b[ext=mp4]/b"
    return opts


def cached_file(video_id, kind):
    prefix = f"{video_id}_{kind}."
    files = [f for f in glob.glob(str(DL_DIR / (prefix + "*"))) if not f.endswith((".part", ".ytdl"))]
    return files[0] if files else None


def do_download(video_id, kind):
    uid = f"{video_id}_{kind}"
    url = f"https://www.youtube.com/watch?v={video_id}"
    cookies = find_cookies()
    cookie_copy = None
    if cookies:
        cookie_copy = DL_DIR / f"{uuid.uuid4().hex}_cookies.txt"
        shutil.copy(cookies, cookie_copy)

    info, last_err = None, None
    try:
        for client in CLIENTS:
            try:
                log.info("%s %s client=%s", video_id, kind, client or "default")
                with yt_dlp.YoutubeDL(build_opts(kind, uid, cookie_copy, client)) as ydl:
                    info = ydl.extract_info(url, download=True)
                break
            except Exception as e:  # noqa
                last_err = e
                msg = str(e)
                log.warning("client %s failed: %s", client or "default", msg[:150])
                if "Sign in to confirm" in msg or "not a bot" in msg:
                    break
    finally:
        if cookie_copy and cookie_copy.exists():
            cookie_copy.unlink()

    path = cached_file(video_id, kind)
    if not path:
        raise RuntimeError(str(last_err)[:300] if last_err else "Download failed")
    return path, (info or {}).get("title", video_id)


def cleanup():
    files = sorted(
        [f for f in glob.glob(str(DL_DIR / "*")) if not f.endswith("_cookies.txt")],
        key=os.path.getmtime,
    )
    for f in files[:-KEEP_FILES]:
        try:
            os.remove(f)
        except OSError:
            pass


@app.get("/")
def root():
    return {
        "status": "ok",
        "ffmpeg": HAS_FFMPEG,
        "cookies": bool(find_cookies()),
        "js_runtime": JS_NAME,
        "usage": "/download/{video_id}/audio  |  /download/{video_id}/video  (header x-api-key)",
    }


@app.get("/download/{video_id}/{kind}")
async def download(
    video_id: str,
    kind: str,
    x_api_key: str = Header(default=None),
    key: str = Query(default=None),
):
    check_key(x_api_key, key)
    kind = kind.lower()
    if kind not in ("audio", "video"):
        raise HTTPException(400, "Last me 'audio' ya 'video' likho")
    if not ID_RE.match(video_id):
        raise HTTPException(400, "Invalid YouTube video id")

    lock = LOCKS.setdefault((video_id, kind), asyncio.Lock())
    async with lock:
        path = cached_file(video_id, kind)
        title = video_id
        if not path:
            async with SEM:
                try:
                    loop = asyncio.get_running_loop()
                    path, title = await loop.run_in_executor(None, do_download, video_id, kind)
                except Exception as e:
                    raise HTTPException(502, str(e)[:300])
            cleanup()
        else:
            os.utime(path)

    ext = Path(path).suffix.lstrip(".")
    media = "audio/mpeg" if ext == "mp3" else ("audio/mp4" if kind == "audio" else "video/mp4")
    safe = re.sub(r'[\\/:*?"<>|]', "", title)[:80] or video_id
    return FileResponse(path, media_type=media, filename=f"{safe}.{ext}")
