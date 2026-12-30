import os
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
STATS = {"downloads": 0, "cache_hits": 0, "ai_queries": 0, "files_done": 0}


async def discover_ai_models():
    """Discovers live text-capable Gemini & Groq models for the configured API keys."""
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
                            logger.info(f"Discovered Gemini models: {ACTIVE_GEMINI_MODELS}")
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
                            logger.info(f"Discovered Groq models: {ACTIVE_GROQ_MODELS}")
        except Exception as e:
            logger.warning(f"Groq discovery note: {e}")


async def init_db() -> bool:
    global CLIENT, DB, USERS_COLL, CACHE_COLL, SEO_COLL, CHANNELS_COLL, COUPONS_COLL, CLAIMS_COLL, SETTINGS_COLL, ESCROW_COLL, DB_LAST_ERROR
    if YT_COOKIES:
        with open(COOKIES_PATH, "w", encoding="utf-8") as f:
            f.write(YT_COOKIES)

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
                with open(COOKIES_PATH, "w", encoding="utf-8") as f:
                    f.write(cdoc["content"])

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


# ================= URL & MEDIA ENGINE =================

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
    if len(URL_STORE) > 5000:
        URL_STORE.pop(next(iter(URL_STORE)))
    return h


def is_supported_media_url(text: str) -> str | None:
    m = re.search(r"(https?://[^\s]+)", text)
    if not m:
        return None
    url = m.group(1)
    domains = (
        "youtube.com", "youtu.be", "instagram.com", "facebook.com", "fb.watch",
        "twitter.com", "x.com", "pinterest.com", "pin.it", "reddit.com", "vimeo.com",
        "dailymotion.com", "threads.net", "snapchat.com", "soundcloud.com", "terabox",
    )
    return url if any(d in url.lower() for d in domains) else None


def build_ytdlp_base_args(url: str) -> list[str]:
    args = ["--no-playlist", "--no-warnings", "--socket-timeout", "12"]
    if os.path.exists(COOKIES_PATH):
        args.extend(["--cookies", COOKIES_PATH])
    elif "youtube.com" in url.lower() or "youtu.be" in url.lower():
        args.extend(["--extractor-args", "youtube:player_client=android_vr,ios"])
    return args


async def inspect_available_qualities(url: str) -> tuple[dict | None, str]:
    cmd = ["yt-dlp", "--dump-single-json"] + build_ytdlp_base_args(url) + [url]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=22)
    except asyncio.TimeoutError:
        proc.kill()
        return None, "Timeout"

    if proc.returncode != 0 or not out:
        err_s = err.decode(errors="ignore")
        if "Sign in to confirm" in err_s or "confirm you" in err_s:
            return None, "YT_BOT_CHECK"
        return None, err_s[:180] or "Inspect failed"

    try:
        info = json.loads(out.decode(errors="ignore"))
    except Exception:
        return None, "JSON error"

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
    return {"title": info.get("title") or "Media Video", "thumb": info.get("thumbnail") or "", "dur": info.get("duration") or 0, "choices": choices}, "ok"


async def download_exact_quality(url: str, height: int | None, is_mp3: bool, out_prefix: str) -> tuple[str | None, str]:
    cmd = ["yt-dlp", "--max-filesize", "48M", "-o", f"{out_prefix}.%(ext)s"] + build_ytdlp_base_args(url)
    if is_mp3:
        cmd.extend(["-x", "--audio-format", "mp3", "--audio-quality", "128K"])
    elif height:
        cmd.extend(["-f", f"bestvideo[height<={height}][filesize<44M]+bestaudio/best[height<={height}][filesize<48M]/best[height<={height}]", "--merge-output-format", "mp4"])
    else:
        cmd.extend(["-f", "b[filesize<48M][ext=mp4]/b[ext=mp4]/b", "--merge-output-format", "mp4"])

    cmd.append(url)
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=85)
    except asyncio.TimeoutError:
        proc.kill()
        return None, "Timeout"

    for fn in os.listdir("/tmp"):
        full = os.path.join("/tmp", fn)
        if full.startswith(out_prefix) and os.path.getsize(full) > 0:
            return full, "ok"

    err_txt = err.decode(errors="ignore")
    if "Sign in to confirm" in err_txt or "confirm you" in err_txt:
        return None, "YT_BOT_CHECK"
    if "File is larger" in err_txt or "max-filesize" in err_txt:
        return None, "TOO_LARGE"
    return None, err_txt[:150] or "Download failed"


async def search_music_tracks(query_str: str) -> list[dict]:
    search_targets = (
        [f"ytsearch5:{query_str}", f"scsearch5:{query_str}"]
        if os.path.exists(COOKIES_PATH)
        else [f"scsearch5:{query_str}", f"ytsearch5:{query_str}"]
    )
    for target in search_targets:
        cmd = ["yt-dlp", "--flat-playlist", "--dump-single-json", "--no-warnings", "--socket-timeout", "12"]
        if os.path.exists(COOKIES_PATH):
            cmd.extend(["--cookies", COOKIES_PATH])
        cmd.append(target)
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=18)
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
            "ffmpeg", "-y", "-i", in_p, "-vn", "-ab", "128k", out_p,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.communicate(), timeout=45)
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
    return None


# ================= AI ENGINE (GEMINI + GROQ DEC 2026 ACTIVE MODELS) =================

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
                            txt = body["candidates"][0]["content"]["parts"][0]["text"]
                            return txt, True, f"Gemini ({model_name})"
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
        g_txt, g_ok, g_prov = await _call_gemini("Say OK", None, None, "")
        gem_status = f"🟢 Working ({g_prov})" if g_ok else f"🔴 {g_txt}"
    else:
        gem_status = "🟡 Key Not Set"

    if GROQ_API_KEY:
        q_txt, q_ok, q_prov = await _call_groq("Say OK", None, "")
        groq_status = f"🟢 Working ({q_prov})" if q_ok else f"🔴 {q_txt}"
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
