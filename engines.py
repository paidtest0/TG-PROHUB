import os
import gc
import re
import html
import json
import time
import base64
import secrets
import hashlib
import asyncio
import logging
from io import BytesIO
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse, quote
import qrcode
import edge_tts
from fpdf import FPDF
from PIL import Image, ImageOps, ImageEnhance
from pypdf import PdfReader, PdfWriter
from aiohttp import ClientSession, ClientTimeout
from pymongo import AsyncMongoClient

logger = logging.getLogger("Engines")

MONGO_URI = os.environ.get("MONGO_URI", "").strip().strip('"').strip("'")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
SHORTENER_API = os.environ.get("SHORTENER_API", "").strip()
SITE_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://your-app.onrender.com").rstrip("/")
YT_COOKIES = os.environ.get("YT_COOKIES", "").strip()
FREE_DAILY_CREDITS = int(os.environ.get("FREE_DAILY_CREDITS", "10"))
COOKIES_PATH = "/tmp/yt_cookies.txt"

ACTIVE_GEMINI_MODELS = [
    m for m in [
        GEMINI_MODEL,
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.1-flash-lite",
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-helium",
        "gemini-2.5-flash-lite",
    ] if m
]

ACTIVE_GROQ_MODELS = [
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
]

AI_DISCOVERED = False

CLIENT = None
DB = None
USERS_COLL = None
CACHE_COLL = None
SEO_COLL = None
CHANNELS_COLL = None
COUPONS_COLL = None
CLAIMS_COLL = None
SETTINGS_COLL = None
ESCROW_COLL = None
DB_LAST_ERROR = ""

USER_RAM_CACHE: dict[int, dict] = {}
FSUB_CACHE: dict[int, float] = {}
URL_STORE: dict[str, str] = {}
FORMAT_STORE: dict[str, dict] = {}
LAST_DL_TIME: dict[int, float] = {}
STATS = {"downloads": 0, "cache_hits": 0, "ai_queries": 0, "files_done": 0}


def clean_and_validate_cookies(raw: str) -> str | None:
    if not raw:
        return None
    pat = re.compile(
        r"([A-Za-z0-9._-]+\.[A-Za-z]{2,})\s+(TRUE|FALSE)\s+(/\S*)\s+(TRUE|FALSE)\s+(\d+)\s+([^\s]+)\s+([^\s]+)"
    )
    matches = pat.findall(raw.replace("\r\n", "\n"))
    if len(matches) < 3:
        return None
    lines = ["# Netscape HTTP Cookie File", "# Repaired for yt-dlp", ""]
    has_yt = False
    for dom, flag, path, sec, exp, name, val in matches:
        if "youtube.com" in dom or "google.com" in dom:
            has_yt = True
        lines.append(f"{dom}\t{flag}\t{path}\t{sec}\t{exp}\t{name}\t{val}")
    return ("\n".join(lines) + "\n") if has_yt else None


def apply_cookies_safely(raw: str) -> bool:
    cleaned = clean_and_validate_cookies(raw)
    if cleaned:
        with open(COOKIES_PATH, "w", encoding="utf-8") as f:
            f.write(cleaned)
        return True
    if os.path.exists(COOKIES_PATH):
        try:
            os.remove(COOKIES_PATH)
        except Exception:
            pass
    return False


async def discover_ai_models():
    global ACTIVE_GEMINI_MODELS, ACTIVE_GROQ_MODELS, AI_DISCOVERED
    AI_DISCOVERED = True

    if GEMINI_API_KEY:
        try:
            async with ClientSession(timeout=ClientTimeout(total=8)) as sess:
                async with sess.get(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    headers={"x-goog-api-key": GEMINI_API_KEY},
                ) as r:
                    if r.status == 200:
                        data = await r.json()
                        valid = []
                        skip_words = ("image", "tts", "live", "robotics", "embedding", "aqa", "lyria", "veo", "imagen", "2.5-flash-preview", "2.0-flash-exp")
                        for m in data.get("models", []):
                            methods = m.get("supportedGenerationMethods", [])
                            name = m.get("name", "").replace("models/", "")
                            if "generateContent" in methods and not any(sw in name.lower() for sw in skip_words):
                                if any(k in name.lower() for k in ("flash", "lite", "hydrogen", "neon", "helium")):
                                    valid.append(name)
                        if valid:
                            def _rank(n: str) -> int:
                                if "3.5-flash-lite" in n: return 0
                                if "3.8-flash" in n: return 1
                                if "hydrogen" in n: return 2
                                if "3.1-flash-lite" in n: return 3
                                if "2.5-flash-lite" in n: return 4
                                return 5
                            valid.sort(key=_rank)
                            merged = ([GEMINI_MODEL] if GEMINI_MODEL else []) + valid
                            seen = set()
                            ACTIVE_GEMINI_MODELS = [x for x in merged if not (x in seen or seen.add(x))][:6]
        except Exception as e:
            logger.warning(f"Gemini discovery note: {e}")

    if GROQ_API_KEY:
        try:
            async with ClientSession(timeout=ClientTimeout(total=8)) as sess:
                async with sess.get(
                    "https://api.groq.com/openai/v1/models",
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                ) as r:
                    if r.status == 200:
                        data = await r.json()
                        ids = [m["id"] for m in data.get("data", []) if not any(x in m["id"] for x in ("whisper", "guard", "orpheus"))]
                        if ids:
                            preferred = [m for m in ACTIVE_GROQ_MODELS if m in ids]
                            ACTIVE_GROQ_MODELS = preferred + [m for m in ids if m not in preferred][:3]
        except Exception as e:
            logger.warning(f"Groq discovery note: {e}")


async def init_db() -> bool:
    global CLIENT, DB, USERS_COLL, CACHE_COLL, SEO_COLL, CHANNELS_COLL, COUPONS_COLL, CLAIMS_COLL, SETTINGS_COLL, ESCROW_COLL, DB_LAST_ERROR
    if YT_COOKIES:
        apply_cookies_safely(YT_COOKIES)

    await discover_ai_models()

    if not MONGO_URI:
        DB_LAST_ERROR = "MONGO_URI Render me set nahi hai."
        return False

    try:
        CLIENT = AsyncMongoClient(MONGO_URI, serverSelectionTimeoutMS=8000, connectTimeoutMS=8000)
        await CLIENT.admin.command("ping")
        DB = CLIENT["tg_superhub_pro"]
        USERS_COLL = DB["users"]
        CACHE_COLL = DB["media_cache"]
        SEO_COLL = DB["seo_pages"]
        CHANNELS_COLL = DB["channels_dir"]
        COUPONS_COLL = DB["coupons"]
        CLAIMS_COLL = DB["claims"]
        SETTINGS_COLL = DB["bot_settings"]
        ESCROW_COLL = DB["escrows"]

        await USERS_COLL.create_index("user_id", unique=True)
        await CACHE_COLL.create_index("cache_key", unique=True)
        await SEO_COLL.create_index("slug", unique=True)
        await CHANNELS_COLL.create_index("username", unique=True)
        await COUPONS_COLL.create_index("code", unique=True)
        await CLAIMS_COLL.create_index("token", unique=True)
        await ESCROW_COLL.create_index("deal_id", unique=True)

        if not YT_COOKIES:
            cdoc = await SETTINGS_COLL.find_one({"_id": "yt_cookies"})
            if cdoc and cdoc.get("content"):
                if not apply_cookies_safely(cdoc["content"]):
                    await SETTINGS_COLL.delete_one({"_id": "yt_cookies"})

        DB_LAST_ERROR = ""
        logger.info("MongoDB Connected & Ping OK!")
        return True
    except Exception as e:
        DB_LAST_ERROR = str(e)
        logger.error(f"MongoDB connection failed: {e}")
        return False


async def ensure_db() -> bool:
    if DB is not None and USERS_COLL is not None:
        return True
    return await init_db()


def get_cached_user(user_id: int, name: str = "") -> dict:
    today = time.strftime("%Y-%m-%d")
    u = USER_RAM_CACHE.get(user_id)
    if not u:
        u = {
            "user_id": user_id, "name": name, "username": "",
            "lang": "", "credits": FREE_DAILY_CREDITS,
            "last_reset": today, "pro_until": 0, "referrals": 0, "total_dl": 0, "discount": 0,
        }
        USER_RAM_CACHE[user_id] = u
    return u


async def sync_user_from_db(user_id: int, name: str = "", username: str = "", ref_by: int = 0) -> tuple[dict, bool]:
    today = time.strftime("%Y-%m-%d")
    if user_id in USER_RAM_CACHE and USER_RAM_CACHE[user_id].get("last_reset") == today and USER_RAM_CACHE[user_id].get("_synced"):
        return USER_RAM_CACHE[user_id], False

    if USERS_COLL is None:
        return get_cached_user(user_id, name), False

    try:
        u = await USERS_COLL.find_one({"user_id": user_id})
        if not u:
            u = {
                "user_id": user_id, "name": name, "username": username,
                "lang": "", "credits": FREE_DAILY_CREDITS,
                "last_reset": today, "pro_until": 0, "ref_by": ref_by if ref_by != user_id else 0,
                "referrals": 0, "total_dl": 0, "discount": 0, "joined_at": time.time(),
            }
            await USERS_COLL.insert_one(u)
            if ref_by and ref_by != user_id:
                await USERS_COLL.update_one({"user_id": ref_by}, {"$inc": {"referrals": 1, "credits": 10}})
                USER_RAM_CACHE.pop(ref_by, None)
            u["_synced"] = True
            USER_RAM_CACHE[user_id] = u
            return u, True

        if u.get("last_reset") != today:
            new_cred = max(u.get("credits", 0), FREE_DAILY_CREDITS)
            await USERS_COLL.update_one({"user_id": user_id}, {"$set": {"last_reset": today, "credits": new_cred}})
            u["credits"] = new_cred
            u["last_reset"] = today

        u["_synced"] = True
        USER_RAM_CACHE[user_id] = u
        return u, False
    except Exception:
        return get_cached_user(user_id, name), False


async def update_user_field(user_id: int, updates: dict, inc: dict | None = None):
    u = get_cached_user(user_id)
    u.update(updates)
    if inc:
        for k, v in inc.items():
            u[k] = u.get(k, 0) + v
    if USERS_COLL is not None:
        op = {}
        if updates:
            op["$set"] = updates
        if inc:
            op["$inc"] = inc
        if op:
            try:
                await USERS_COLL.update_one({"user_id": user_id}, op, upsert=True)
            except Exception:
                pass


def is_pro(user: dict, owner_id: int) -> bool:
    return user.get("user_id") == owner_id or user.get("pro_until", 0) > time.time()


async def consume_credit(user_id: int, owner_id: int, amount: int = 1) -> tuple[bool, int]:
    if user_id == owner_id:
        return True, 999
    u, _ = await sync_user_from_db(user_id)
    if is_pro(u, owner_id):
        return True, 999
    if u.get("credits", 0) < amount:
        return False, u.get("credits", 0)
    await update_user_field(user_id, {}, inc={"credits": -amount})
    return True, u["credits"]


# ================= COOLDOWN ENGINE =================

def check_dl_cooldown(user_id: int, is_pro_user: bool, owner_id: int) -> int:
    if user_id == owner_id:
        return 0
    required_wait = 20 if is_pro_user else 60
    last_t = LAST_DL_TIME.get(user_id, 0)
    elapsed = time.time() - last_t
    if elapsed < required_wait:
        return int(required_wait - elapsed) + 1
    return 0


def record_dl_time(user_id: int):
    LAST_DL_TIME[user_id] = time.time()


# ================= LOW-RAM FAST DOWNLOAD ENGINE =================

def is_youtube_url(url: str) -> bool:
    low = url.lower()
    return "youtube.com" in low or "youtu.be" in low


def extract_yt_id(url: str) -> str | None:
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def normalize_url(url: str) -> str:
    try:
        p = urlparse(url.strip())
        qs = parse_qs(p.query)
        keep = {"v": qs["v"]} if ("youtube.com" in p.netloc and "v" in qs) else {}
        return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", urlencode(keep, doseq=True), ""))
    except Exception:
        return url.strip()


def url_hash(url: str) -> str:
    h = hashlib.md5(normalize_url(url).encode()).hexdigest()[:10]
    URL_STORE[h] = url.strip()
    if len(URL_STORE) > 3000:
        URL_STORE.pop(next(iter(URL_STORE)))
    return h


def is_supported_media_url(text: str) -> str | None:
    m = re.search(r"(https?://[^\s]+)", text)
    if not m:
        return None
    url = m.group(1)
    domains = (
        "youtube.com", "youtu.be", "instagram.com", "instagr.am",
        "facebook.com", "fb.watch", "fb.com", "twitter.com", "x.com",
        "tiktok.com", "pinterest.com", "pin.it", "reddit.com", "redd.it",
        "vimeo.com", "dailymotion.com", "dai.ly", "threads.net", "threads.com",
        "snapchat.com", "soundcloud.com", "twitch.tv", "terabox",
    )
    return url if any(d in url.lower() for d in domains) else None


def build_ytdlp_low_ram_args(url: str, use_impersonate: bool = False) -> list[str]:
    """Strict low-RAM flags so Render 512MB NEVER crashes."""
    args = [
        "--no-playlist", "--no-warnings", "--no-cache-dir",
        "--no-write-thumbnail", "--no-write-info-json",
        "--concurrent-fragments", "1", "--buffer-size", "16K",
        "--socket-timeout", "12", "--geo-bypass",
        "--postprocessor-args", "ffmpeg:-threads 1",
    ]
    if is_youtube_url(url):
        if os.path.exists(COOKIES_PATH):
            args.extend(["--cookies", COOKIES_PATH])
        args.extend(["--remote-components", "ejs:github"])
    if use_impersonate:
        args.extend(["--impersonate", "chrome"])
    return args


async def stream_url_to_file(url: str, out_path: str, max_mb: int = 28) -> bool:
    """Streams directly to disk in 64KB chunks using <1MB RAM."""
    limit = max_mb * 1024 * 1024
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36"}
        async with ClientSession(timeout=ClientTimeout(total=45)) as sess:
            async with sess.get(url, headers=headers) as r:
                if r.status != 200:
                    return False
                cl = int(r.headers.get("Content-Length", "0") or 0)
                if cl > limit:
                    return False
                written = 0
                with open(out_path, "wb") as f:
                    async for chunk in r.content.iter_chunked(65536):
                        written += len(chunk)
                        if written > limit:
                            return False
                        f.write(chunk)
                return written > 1000
    except Exception:
        return False


async def fetch_youtube_invidious_fallback(url: str) -> dict | None:
    """Zero-RAM public Invidious REST API backup for YouTube."""
    vid = extract_yt_id(url)
    if not vid:
        return None
    instances = ["https://inv.nadeko.net", "https://invidious.nerdvpn.de", "https://invidious.tiekoetter.com"]
    async with ClientSession(timeout=ClientTimeout(total=8)) as sess:
        for base in instances:
            try:
                async with sess.get(f"{base}/api/v1/videos/{vid}") as r:
                    if r.status != 200:
                        continue
                    data = await r.json(content_type=None)
                    choices = []
                    for fs in (data.get("formatStreams") or []):
                        if "mp4" in (fs.get("type") or "") and fs.get("url"):
                            ql = fs.get("qualityLabel", "360p")
                            h = int(re.sub(r"\D", "", ql) or 360)
                            choices.append({"height": h, "size": 0, "has_audio": True, "url": fs["url"]})
                    if choices:
                        choices.sort(key=lambda x: x["height"], reverse=True)
                        return {
                            "title": data.get("title") or "YouTube Video",
                            "thumb": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                            "dur": data.get("lengthSeconds") or 0,
                            "choices": choices,
                        }
            except Exception:
                continue
    return None


async def fetch_fast_social_api(url: str) -> dict | None:
    """
    Ultra-fast (<1s, ~2MB RAM) extractor for X, TikTok, Facebook, Instagram!
    Never returns og:image thumbnails for Reel/Video links.
    """
    low = url.lower()
    is_video_url = any(k in low for k in ("/reel", "/video", "/watch", "fb.watch", "tiktok.com", "/shorts", "/tv/"))

    try:
        async with ClientSession(timeout=ClientTimeout(total=10)) as sess:
            # 1. X / Twitter
            m_tw = re.search(r"(?:x\.com|twitter\.com)/([^/]+)/status/(\d+)", url, re.IGNORECASE)
            if m_tw:
                async with sess.get(f"https://api.fxtwitter.com/{m_tw.group(1)}/status/{m_tw.group(2)}") as r:
                    if r.status == 200:
                        tw = (await r.json(content_type=None)).get("tweet", {})
                        media = tw.get("media", {})
                        vids = media.get("videos") or []
                        pics = media.get("photos") or []
                        if vids:
                            return {"title": tw.get("text", "X Video")[:75], "video_url": vids[0].get("url"), "thumb": vids[0].get("thumbnail_url", "")}
                        if pics and not is_video_url:
                            return {"title": tw.get("text", "X Photo")[:75], "image_url": pics[0].get("url")}

            # 2. TikTok (No Watermark)
            if "tiktok.com" in low:
                async with sess.get(f"https://www.tikwm.com/api/?url={quote(url, safe='')}") as r:
                    if r.status == 200:
                        d = (await r.json(content_type=None)).get("data") or {}
                        if d.get("play"):
                            return {"title": d.get("title") or "TikTok Video", "video_url": d.get("hdplay") or d.get("play"), "audio_url": d.get("music") or "", "thumb": d.get("cover") or ""}

            # 3. Facebook
            if any(k in low for k in ("facebook.com", "fb.watch", "fb.com")):
                fb_headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Sec-Fetch-Mode": "navigate",
                }
                async with sess.get(url, headers=fb_headers, allow_redirects=True) as r:
                    if r.status == 200:
                        body = await r.text(errors="ignore")
                        mt = re.search(r'<title>([^<]+)</title>', body)
                        fb_title = html.unescape(mt.group(1))[:75] if mt else "Facebook Video"
                        for key in ("browser_native_hd_url", "playable_url_quality_hd", "browser_native_sd_url", "playable_url"):
                            m_fb = re.search(rf'"{key}"\s*:\s*"([^"]+)"', body)
                            if m_fb:
                                try:
                                    vu = json.loads(f'"{m_fb.group(1)}"')
                                    if vu.startswith("http"):
                                        return {"title": fb_title, "video_url": vu, "thumb": ""}
                                except Exception:
                                    pass

            # 4. Instagram / Pinterest / Threads (ONLY video if reel/video URL!)
            if any(k in low for k in ("instagram.com", "instagr.am", "pinterest.com", "pin.it", "threads.")):
                headers = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1"}
                async with sess.get(url, headers=headers, allow_redirects=True) as r:
                    if r.status == 200:
                        body = await r.text(errors="ignore")
                        mv = re.search(r'<meta[^>]+property=["\']og:video(?::secure_url)?["\'][^>]+content=["\']([^"\']+)["\']', body)
                        mt = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', body)
                        if mv:
                            return {"title": html.unescape(mt.group(1))[:75] if mt else "Video", "video_url": html.unescape(mv.group(1)), "thumb": ""}
                        if not is_video_url:
                            mi = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', body)
                            if mi:
                                return {"title": html.unescape(mt.group(1))[:75] if mt else "Photo", "image_url": html.unescape(mi.group(1))}
    except Exception as e:
        logger.warning(f"Fast API note: {e}")
    return None


async def inspect_youtube_qualities(url: str) -> tuple[dict | None, str]:
    """Only called for YouTube links! Uses yt-dlp + Invidious fallback."""
    cmd = ["yt-dlp", "--dump-single-json"] + build_ytdlp_low_ram_args(url, False) + [url]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=22)
    except asyncio.TimeoutError:
        proc.kill()
        out, err = b"", b"Timeout"

    if proc.returncode == 0 and out:
        try:
            info = json.loads(out.decode(errors="ignore"))
            height_map: dict[int, dict] = {}
            for f in (info.get("formats") or []):
                if f.get("vcodec", "none") == "none":
                    continue
                h = f.get("height")
                if not h or h < 144:
                    continue
                bucket = min([144, 240, 360, 480, 720, 1080, 1440, 2160], key=lambda x: abs(x - h))
                fsize = f.get("filesize") or f.get("filesize_approx") or 0
                has_audio = f.get("acodec", "none") != "none"
                cur = height_map.get(bucket)
                if not cur or (has_audio and not cur["has_audio"]) or (fsize > 0 and cur["size"] == 0):
                    height_map[bucket] = {
                        "height": bucket, "size": fsize, "has_audio": has_audio,
                        "url": f.get("url") if has_audio else None,
                    }
            choices = sorted(height_map.values(), key=lambda x: x["height"], reverse=True)[:5]
            return {
                "title": info.get("title") or "YouTube Video",
                "thumb": info.get("thumbnail") or "",
                "dur": info.get("duration") or 0,
                "choices": choices,
            }, "ok"
        except Exception:
            pass
    finally:
        gc.collect()

    # Zero-RAM Invidious Fallback
    inv = await fetch_youtube_invidious_fallback(url)
    if inv:
        return inv, "ok"

    err_s = err.decode(errors="ignore")
    return None, "YT_BOT_CHECK" if ("Sign in" in err_s or "confirm" in err_s) else "YT_ERROR"


async def download_with_progress(url: str, height: int | None, is_mp3: bool, out_prefix: str, progress_cb=None) -> tuple[str | None, str]:
    """Low-RAM yt-dlp downloader (max 28MB to prevent Render 512MB OOM)."""
    is_yt = is_youtube_url(url)
    attempts = [(False, None)] if is_yt else [(True, None), (False, "bv*+ba/b")]
    last_err = "Download failed"

    for use_imp, override_fmt in attempts:
        cmd = ["yt-dlp", "--newline", "--progress", "--max-filesize", "28M", "-o", f"{out_prefix}.%(ext)s"] + build_ytdlp_low_ram_args(url, use_imp)

        if is_mp3:
            cmd.extend(["-x", "--audio-format", "mp3", "--audio-quality", "128K"])
        elif override_fmt:
            cmd.extend(["-f", override_fmt, "--merge-output-format", "mp4"])
        elif height:
            cmd.extend([
                "-f",
                f"bv*[height<={height}][filesize?<26M]+ba[filesize?<26M]/b[height<={height}][filesize?<28M]/bv*[height<={height}]+ba/b",
                "--merge-output-format", "mp4",
            ])
        else:
            cmd.extend(["-f", "b[filesize?<28M][ext=mp4]/bv*[filesize?<25M]+ba/b/bv*+ba", "--merge-output-format", "mp4"])

        cmd.append(url)
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)

        last_cb_time = 0.0
        last_lines = []
        dl_regex = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%\s+of\s+~?(\S+)(?:\s+at\s+(\S+))?(?:\s+ETA\s+(\S+))?")

        try:
            async def _read_stream():
                nonlocal last_cb_time
                while True:
                    line_b = await proc.stdout.readline()
                    if not line_b:
                        break
                    line = line_b.decode(errors="ignore").strip()
                    if line:
                        last_lines.append(line)
                        if len(last_lines) > 8:
                            last_lines.pop(0)
                    m = dl_regex.search(line)
                    if m and progress_cb and (time.time() - last_cb_time >= 1.5):
                        last_cb_time = time.time()
                        await progress_cb(float(m.group(1)), m.group(2) or "", m.group(3) or "Fast", m.group(4) or "00:02")

            await asyncio.wait_for(_read_stream(), timeout=70)
            await proc.wait()
        except asyncio.TimeoutError:
            proc.kill()
            last_err = "TIMEOUT"
            continue
        finally:
            gc.collect()

        for fn in os.listdir("/tmp"):
            full = os.path.join("/tmp", fn)
            if full.startswith(out_prefix) and os.path.getsize(full) > 0:
                return full, "ok"

        joined = " | ".join(last_lines)
        last_err = joined[-180:] if joined else "Unknown yt-dlp error"
        if "Sign in to confirm" in joined or "confirm you" in joined:
            return None, "YT_BOT_CHECK"
        if "File is larger" in joined or "max-filesize" in joined:
            return None, "TOO_LARGE"

    return None, last_err


async def search_music_tracks(query_str: str) -> list[dict]:
    search_targets = (
        [f"ytsearch5:{query_str}", f"scsearch5:{query_str}"]
        if os.path.exists(COOKIES_PATH)
        else [f"scsearch5:{query_str}", f"ytsearch5:{query_str}"]
    )
    for target in search_targets:
        cmd = ["yt-dlp", "--flat-playlist", "--dump-single-json", "--no-warnings", "--no-cache-dir", "--socket-timeout", "12"]
        if target.startswith("ytsearch") and os.path.exists(COOKIES_PATH):
            cmd.extend(["--cookies", COOKIES_PATH])
        cmd.append(target)
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=16)
            if proc.returncode == 0 and out:
                data = json.loads(out.decode(errors="ignore"))
                results = []
                for e in (data.get("entries") or [])[:5]:
                    u = e.get("url") or e.get("webpage_url")
                    if u and not u.startswith("http") and e.get("id"):
                        u = f"https://www.youtube.com/watch?v={e['id']}"
                    if u:
                        results.append({"title": e.get("title", "Track")[:42], "url": u, "dur": e.get("duration") or 0})
                if results:
                    return results
        except Exception:
            pass
    return []


async def video_bytes_to_mp3(video_bytes: bytes) -> bytes | None:
    uid = secrets.token_hex(6)
    in_p, out_p = f"/tmp/v2a_{uid}.mp4", f"/tmp/v2a_{uid}.mp3"
    try:
        with open(in_p, "wb") as f:
            f.write(video_bytes)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-threads", "1", "-i", in_p, "-vn", "-ab", "128k", out_p,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.communicate(), timeout=40)
        if os.path.exists(out_p) and os.path.getsize(out_p) > 0:
            with open(out_p, "rb") as f:
                return f.read()
    except Exception:
        pass
    finally:
        for p in (in_p, out_p):
            try:
                os.remove(p)
            except Exception:
                pass
        gc.collect()
    return None


# ================= AI ENGINE =================

async def _call_gemini(prompt: str, image_bytes: bytes | None, history: list[dict] | None, system_hint: str) -> tuple[str, bool, str]:
    if not GEMINI_API_KEY:
        return "GEMINI_API_KEY set nahi hai", False, ""
    contents = []
    if system_hint:
        contents.append({"role": "user", "parts": [{"text": f"[Instruction: {system_hint}]"}]})
        contents.append({"role": "model", "parts": [{"text": "Understood."}]})
    if history:
        for h_item in history[-6:]:
            contents.append({"role": h_item["role"], "parts": [{"text": h_item["text"]}]})

    cur_parts = [{"text": prompt}]
    if image_bytes:
        cur_parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(image_bytes).decode()}})
    contents.append({"role": "user", "parts": cur_parts})

    errs = []
    async with ClientSession(timeout=ClientTimeout(total=15)) as sess:
        for model_name in ACTIVE_GEMINI_MODELS[:6]:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
            try:
                async with sess.post(
                    url,
                    headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
                    json={"contents": contents},
                ) as resp:
                    body = await resp.json(content_type=None)
                    if resp.status == 200:
                        try:
                            return body["candidates"][0]["content"]["parts"][0]["text"], True, f"Gemini ({model_name})"
                        except Exception:
                            errs.append(f"{model_name}: Empty response")
                    else:
                        emsg = body.get("error", {}).get("message", f"HTTP {resp.status}")
                        errs.append(f"{model_name}: {emsg[:65]}")
                        if "API_KEY_INVALID" in str(body) or "API key not valid" in emsg:
                            return f"Invalid GEMINI_API_KEY ({emsg[:60]})", False, ""
            except Exception as e:
                errs.append(f"{model_name}: {str(e)[:45]}")
    return " | ".join(errs[:2]), False, ""


async def _call_groq(prompt: str, history: list[dict] | None, system_hint: str) -> tuple[str, bool, str]:
    if not GROQ_API_KEY:
        return "GROQ_API_KEY set nahi hai", False, ""
    msgs = []
    if system_hint:
        msgs.append({"role": "system", "content": system_hint})
    if history:
        for h_item in history[-6:]:
            msgs.append({"role": "assistant" if h_item["role"] == "model" else "user", "content": h_item["text"]})
    msgs.append({"role": "user", "content": prompt})

    errs = []
    async with ClientSession(timeout=ClientTimeout(total=15)) as sess:
        for gmodel in ACTIVE_GROQ_MODELS[:4]:
            try:
                async with sess.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                    json={"model": gmodel, "messages": msgs, "max_tokens": 1800},
                ) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status == 200:
                        return data["choices"][0]["message"]["content"], True, f"Groq ({gmodel})"
                    emsg = data.get("error", {}).get("message", f"HTTP {resp.status}")
                    errs.append(f"{gmodel}: {emsg[:60]}")
                    if resp.status == 401:
                        return "Invalid GROQ_API_KEY", False, ""
            except Exception as e:
                errs.append(f"{gmodel}: {str(e)[:45]}")
    return " | ".join(errs[:2]), False, ""


async def ask_ai(prompt: str, image_bytes: bytes | None = None, history: list[dict] | None = None, system_hint: str = "") -> tuple[str, bool, str]:
    if not AI_DISCOVERED:
        await discover_ai_models()
    errs = []
    if GEMINI_API_KEY:
        txt, ok, prov = await _call_gemini(prompt, image_bytes, history, system_hint)
        if ok:
            STATS["ai_queries"] += 1
            return txt, True, prov
        errs.append(f"Gemini -> {txt}")

    if GROQ_API_KEY and image_bytes is None:
        txt, ok, prov = await _call_groq(prompt, history, system_hint)
        if ok:
            STATS["ai_queries"] += 1
            return txt, True, prov
        errs.append(f"Groq -> {txt}")

    if not GEMINI_API_KEY and not GROQ_API_KEY:
        return "Render me GEMINI_API_KEY ya GROQ_API_KEY add nahi ki gayi hai!", False, "None"
    return "\n".join(errs), False, "Failed"


async def test_ai_providers() -> tuple[str, str]:
    await discover_ai_models()
    if GEMINI_API_KEY:
        _, g_ok, g_prov = await _call_gemini("Say OK", None, None, "")
        gem_status = f"🟢 Working ({g_prov})" if g_ok else "🔴 Key/Quota Error"
    else:
        gem_status = "🟡 Key Not Set"

    if GROQ_API_KEY:
        _, q_ok, q_prov = await _call_groq("Say OK", None, "")
        groq_status = f"🟢 Working ({q_prov})" if q_ok else "🔴 Key/Quota Error"
    else:
        groq_status = "🟡 Key Not Set"

    return gem_status, groq_status


async def publish_seo_page(title: str, body_text: str, category: str = "Knowledge") -> str | None:
    if SEO_COLL is None:
        return None
    slug_base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:50] or "post"
    slug = f"{slug_base}-{int(time.time()) % 10000}"
    try:
        await SEO_COLL.insert_one({"slug": slug, "title": title[:120], "body": body_text[:6500], "category": category, "ts": time.time()})
        return f"{SITE_URL}/p/{slug}"
    except Exception:
        return None


async def scan_scam_url(url: str) -> str:
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    final_url, status_code, ssl_ok, warnings = url, 0, url.startswith("https://"), []
    try:
        async with ClientSession(timeout=ClientTimeout(total=8)) as sess:
            async with sess.get(url, allow_redirects=True) as r:
                status_code, final_url = r.status, str(r.url)
                if not final_url.startswith("https://"):
                    ssl_ok = False
    except Exception as e:
        warnings.append(f"Unreachable ({str(e)[:35]})")

    if not ssl_ok:
        warnings.append("No HTTPS Security")
    if any(x in domain for x in ("xyz", "top", "click", "tk", "ml", "gq", "free", "offer", "bonus", "kyc")):
        warnings.append("High-Risk Scam TLD/Keyword")
    if final_url != url:
        warnings.append(f"Redirects to: {urlparse(final_url).netloc}")
    if url.lower().endswith(".apk"):
        warnings.append("Direct APK Download (Malware Risk!)")

    verdict = "🟢 LIKELY SAFE" if not warnings else ("🔴 HIGH SCAM RISK!" if len(warnings) >= 2 else "🟡 SUSPICIOUS LINK")
    return (
        f"🛡️ <b>SCAM X-RAY REPORT</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Verdict:</b> {verdict}\n• <b>Domain:</b> <code>{html.escape(domain)}</code>\n"
        f"• <b>SSL:</b> {'✅ Secure' if ssl_ok else '❌ Unsafe'} | HTTP: <code>{status_code}</code>\n"
        f"• <b>Findings:</b>\n" + ("\n".join(f"  ⚠️ {html.escape(w)}" for w in warnings) if warnings else "  ✅ No threats detected.")
    )


# ================= 10 UTILITY FILE TOOLS =================

def _compress_to_target_kb(img_bytes: bytes, target_kb: int) -> bytes:
    img = Image.open(BytesIO(img_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    target_bytes = target_kb * 1024
    for scale in (1.0, 0.85, 0.70, 0.55, 0.40, 0.25):
        work = img if scale == 1.0 else img.resize((max(80, int(img.width * scale)), max(80, int(img.height * scale))), Image.Resampling.LANCZOS)
        low, high, best_buf = 10, 95, None
        while low <= high:
            mid = (low + high) // 2
            buf = BytesIO()
            work.save(buf, format="JPEG", quality=mid, optimize=True)
            if buf.tell() <= target_bytes:
                best_buf = buf.getvalue()
                low = mid + 1
            else:
                high = mid - 1
        if best_buf:
            return best_buf
    buf = BytesIO()
    img.resize((250, 250)).save(buf, format="JPEG", quality=18, optimize=True)
    return buf.getvalue()


def _make_passport_a4_pdf(img_bytes: bytes) -> bytes:
    src = Image.open(BytesIO(img_bytes)).convert("RGB")
    cropped = ImageOps.fit(src, (413, 531), method=Image.Resampling.LANCZOS, centering=(0.5, 0.35))
    bordered = ImageOps.expand(cropped, border=4, fill="black")
    a4 = Image.new("RGB", (2480, 3508), "white")
    bw, bh = bordered.size
    for row in range(3):
        for col in range(4):
            a4.paste(bordered, (260 + col * (bw + 90), 260 + row * (bh + 90)))
    out = BytesIO()
    a4.save(out, format="PDF", resolution=300.0)
    return out.getvalue()


def _make_camscan_pdf(img_bytes: bytes) -> bytes:
    src = Image.open(BytesIO(img_bytes)).convert("L")
    bright = ImageEnhance.Brightness(ImageEnhance.Contrast(src).enhance(1.9)).enhance(1.15)
    out = BytesIO()
    bright.convert("RGB").save(out, format="PDF", resolution=200.0)
    return out.getvalue()


def _merge_items_to_pdf(items: list[tuple[str, bytes]]) -> bytes:
    writer = PdfWriter()
    for kind, raw in items:
        if kind == "pdf":
            for page in PdfReader(BytesIO(raw)).pages:
                writer.add_page(page)
        else:
            buf = BytesIO()
            Image.open(BytesIO(raw)).convert("RGB").save(buf, format="PDF", resolution=150.0)
            buf.seek(0)
            for page in PdfReader(buf).pages:
                writer.add_page(page)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def _split_pdf_pages(pdf_bytes: bytes, start_p: int, end_p: int) -> bytes:
    reader = PdfReader(BytesIO(pdf_bytes))
    writer = PdfWriter()
    for i in range(max(1, start_p) - 1, min(len(reader.pages), end_p)):
        writer.add_page(reader.pages[i])
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def _lock_pdf(pdf_bytes: bytes, password: str) -> bytes:
    writer = PdfWriter()
    for p in PdfReader(BytesIO(pdf_bytes)).pages:
        writer.add_page(p)
    writer.encrypt(password)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def _convert_img_to_jpg_and_pdf(img_bytes: bytes) -> tuple[bytes, bytes]:
    img = Image.open(BytesIO(img_bytes)).convert("RGB")
    jpg_b, pdf_b = BytesIO(), BytesIO()
    img.save(jpg_b, format="JPEG", quality=92)
    img.save(pdf_b, format="PDF", resolution=150.0)
    return jpg_b.getvalue(), pdf_b.getvalue()


def _make_qr_png(text: str) -> bytes:
    buf = BytesIO()
    qrcode.make(text).save(buf, format="PNG")
    return buf.getvalue()


def _make_clean_text_pdf(title: str, body: str) -> bytes:
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    deva_font = "/usr/share/fonts/truetype/lohit-devanagari/Lohit-Devanagari.ttf"
    dejavu_font = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    clean_body = re.sub(r"[*_`#]", "", body)

    if re.search(r"[\u0900-\u097F]", title + body) and os.path.exists(deva_font):
        pdf.add_font("Deva", "", deva_font)
        pdf.set_font("Deva", size=14); pdf.multi_cell(0, 8, title); pdf.ln(4)
        pdf.set_font("Deva", size=11); pdf.multi_cell(0, 7, clean_body)
    elif os.path.exists(dejavu_font):
        pdf.add_font("DV", "", dejavu_font)
        pdf.set_font("DV", size=14); pdf.multi_cell(0, 8, title); pdf.ln(4)
        pdf.set_font("DV", size=11); pdf.multi_cell(0, 7, clean_body)
    else:
        pdf.set_font("Helvetica", style="B", size=14)
        pdf.multi_cell(0, 8, title.encode("latin-1", "replace").decode("latin-1")); pdf.ln(4)
        pdf.set_font("Helvetica", size=11)
        pdf.multi_cell(0, 7, clean_body.encode("latin-1", "replace").decode("latin-1"))
    return bytes(pdf.output())


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    return "\n".join(p.extract_text() or "" for p in PdfReader(BytesIO(pdf_bytes)).pages[:8])[:8000]


async def make_tts_voice(text: str, lang: str) -> bytes:
    voice = "hi-IN-SwaraNeural" if lang in ("hindi", "hinglish", "marathi") else "en-IN-NeerjaNeural"
    out_path = f"/tmp/tts_{secrets.token_hex(6)}.mp3"
    try:
        await edge_tts.Communicate(text[:1500], voice).save(out_path)
        with open(out_path, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(out_path)
        except Exception:
            pass


async def create_shortener_reward_link(user_id: int) -> str | None:
    if not SHORTENER_API or CLAIMS_COLL is None:
        return None
    token = secrets.token_urlsafe(8)
    await CLAIMS_COLL.insert_one({"token": token, "user_id": user_id, "used": False, "ts": time.time()})
    claim_url = f"{SITE_URL}/claim/{token}"
    try:
        async with ClientSession(timeout=ClientTimeout(total=8)) as sess:
            async with sess.get(SHORTENER_API.replace("{url}", quote(claim_url, safe=""))) as r:
                data = await r.json(content_type=None)
                return data.get("shortenedUrl") or data.get("short_url") or data.get("link") or claim_url
    except Exception:
        return claim_url
