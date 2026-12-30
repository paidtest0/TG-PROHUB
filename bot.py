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
from PIL import Image, ImageOps, ImageEnhance
from pypdf import PdfReader
from aiohttp import web, ClientSession, ClientTimeout
from pymongo import AsyncMongoClient
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ParseMode
from telegram.request import HTTPXRequest
from telegram.error import RetryAfter, BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ================= LOGGING =================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("TGSuperHubPro")

# ================= ENV VARIABLES =================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("OWNER_ID", "0").strip() or 0)
MONGO_URI = os.environ.get("MONGO_URI", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()

FORCE_SUB_CHANNEL = os.environ.get("FORCE_SUB_CHANNEL", "").strip()
UPI_ID = os.environ.get("UPI_ID", "yourupi@oksbi").strip()
SITE_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://your-app.onrender.com").rstrip("/")
YT_COOKIES = os.environ.get("YT_COOKIES", "").strip()
SHORTENER_API = os.environ.get("SHORTENER_API", "").strip()  # e.g. https://gplinks.in/api?api=KEY&url={url}

MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "2"))
FREE_DAILY_CREDITS = int(os.environ.get("FREE_DAILY_CREDITS", "8"))
COOKIES_PATH = "/tmp/yt_cookies.txt"

PLANS = {
    "1m": {"label": "1 Month Pro", "days": 30, "price": 99},
    "3m": {"label": "3 Months Pro", "days": 90, "price": 249},
    "lt": {"label": "Lifetime VIP", "days": 3650, "price": 499},
}

# ================= GLOBAL STATE =================
DB = None
USERS_COLL = None
CACHE_COLL = None
SEO_COLL = None
CHANNELS_COLL = None
COUPONS_COLL = None
CLAIMS_COLL = None

DL_SEMAPHORE = asyncio.Semaphore(MAX_WORKERS)
ACTIVE_USER_JOBS: set[int] = set()
WAITING_QUEUE_COUNT = 0
URL_STORE: dict[str, str] = {}
PENDING_INPUT: dict[int, dict] = {}
QUIZ_STATE: dict[int, dict] = {}
BOT_USERNAME = ""
BOT_REF = None

STATS = {"downloads": 0, "cache_hits": 0, "ai_queries": 0, "files_done": 0}


# ================= DATABASE =================

async def init_db():
    global DB, USERS_COLL, CACHE_COLL, SEO_COLL, CHANNELS_COLL, COUPONS_COLL, CLAIMS_COLL
    if not MONGO_URI:
        logger.warning("MONGO_URI set nahi hai! Bina DB ke sirf basic temp mode chalega.")
        return

    client = AsyncMongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    DB = client["tg_superhub_pro"]
    USERS_COLL = DB["users"]
    CACHE_COLL = DB["media_cache"]
    SEO_COLL = DB["seo_pages"]
    CHANNELS_COLL = DB["channels_dir"]
    COUPONS_COLL = DB["coupons"]
    CLAIMS_COLL = DB["claims"]

    await USERS_COLL.create_index("user_id", unique=True)
    await CACHE_COLL.create_index("cache_key", unique=True)
    await SEO_COLL.create_index("slug", unique=True)
    await CHANNELS_COLL.create_index("username", unique=True)
    await COUPONS_COLL.create_index("code", unique=True)
    await CLAIMS_COLL.create_index("token", unique=True)
    logger.info("MongoDB Connected & Indexed!")


async def get_or_create_user(user_id: int, name: str = "", username: str = "", ref_by: int = 0) -> tuple[dict, bool]:
    today = time.strftime("%Y-%m-%d")
    if USERS_COLL is None:
        return {
            "user_id": user_id, "name": name, "credits": FREE_DAILY_CREDITS,
            "last_reset": today, "pro_until": 0, "referrals": 0, "total_dl": 0, "discount": 0,
        }, False

    u = await USERS_COLL.find_one({"user_id": user_id})
    if not u:
        u = {
            "user_id": user_id, "name": name, "username": username,
            "credits": FREE_DAILY_CREDITS, "last_reset": today,
            "pro_until": 0, "ref_by": ref_by if ref_by != user_id else 0,
            "referrals": 0, "total_dl": 0, "discount": 0, "joined_at": time.time(),
        }
        await USERS_COLL.insert_one(u)
        if ref_by and ref_by != user_id:
            await USERS_COLL.update_one({"user_id": ref_by}, {"$inc": {"referrals": 1, "credits": 10}})
        return u, True

    if u.get("last_reset") != today:
        new_cred = max(u.get("credits", 0), FREE_DAILY_CREDITS)
        await USERS_COLL.update_one({"user_id": user_id}, {"$set": {"last_reset": today, "credits": new_cred}})
        u["credits"] = new_cred
        u["last_reset"] = today

    return u, False


def is_pro(user: dict) -> bool:
    return user.get("user_id") == OWNER_ID or user.get("pro_until", 0) > time.time()


async def consume_credit(user_id: int, amount: int = 1) -> tuple[bool, int]:
    if user_id == OWNER_ID or USERS_COLL is None:
        return True, 999
    u, _ = await get_or_create_user(user_id)
    if is_pro(u):
        return True, 999
    if u.get("credits", 0) < amount:
        return False, u.get("credits", 0)
    await USERS_COLL.update_one({"user_id": user_id}, {"$inc": {"credits": -amount}})
    return True, u["credits"] - amount


# ================= HELPERS =================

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
        "dailymotion.com", "threads.net", "snapchat.com", "terabox",
    )
    return url if any(d in url.lower() for d in domains) else None


async def check_force_sub(bot, user_id: int) -> bool:
    if not FORCE_SUB_CHANNEL or user_id == OWNER_ID:
        return True
    try:
        chat_ref = int(FORCE_SUB_CHANNEL) if FORCE_SUB_CHANNEL.lstrip("-").isdigit() else FORCE_SUB_CHANNEL
        m = await bot.get_chat_member(chat_ref, user_id)
        return m.status in ("member", "administrator", "creator")
    except Exception:
        return True


async def safe_edit(query, text: str, markup=None):
    try:
        await query.edit_message_text(
            text=text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
        )
    except BadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


def cancel_kb(back_cb: str = "hub:main") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✖️ Cancel & Back", callback_data=back_cb)]])


# ================= 1. VIDEO DOWNLOAD ENGINE =================

async def run_ytdlp_json(url: str) -> dict | None:
    cmd = ["yt-dlp", "--dump-single-json", "--no-playlist", "--no-warnings", "--socket-timeout", "15"]
    if os.path.exists(COOKIES_PATH):
        cmd.extend(["--cookies", COOKIES_PATH])
    cmd.append(url)
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=25)
    except asyncio.TimeoutError:
        proc.kill()
        return None
    if proc.returncode != 0 or not out:
        return None
    try:
        return json.loads(out.decode(errors="ignore"))
    except Exception:
        return None


async def download_media_file(url: str, mode: str, out_prefix: str) -> tuple[str | None, str]:
    cmd = [
        "yt-dlp", "--no-playlist", "--no-warnings",
        "--max-filesize", "48M", "--socket-timeout", "15",
        "-o", f"{out_prefix}.%(ext)s",
    ]
    if os.path.exists(COOKIES_PATH):
        cmd.extend(["--cookies", COOKIES_PATH])
    if mode == "mp3":
        cmd.extend(["-x", "--audio-format", "mp3", "--audio-quality", "128K"])
    elif mode == "fast":
        cmd.extend(["-f", "b[filesize<48M][ext=mp4]/b[ext=mp4]/b", "--merge-output-format", "mp4"])
    else:
        cmd.extend(["-f", "bv*[filesize<45M]+ba/b[filesize<48M]/b", "--merge-output-format", "mp4"])

    cmd.append(url)
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=90)
    except asyncio.TimeoutError:
        proc.kill()
        return None, "Timeout (Server slow ya file badi hai)"

    for fn in os.listdir("/tmp"):
        full = os.path.join("/tmp", fn)
        if full.startswith(out_prefix) and os.path.getsize(full) > 0:
            return full, "ok"

    err_txt = err.decode(errors="ignore")
    if "Sign in to confirm" in err_txt:
        return None, "YouTube bot check laga hai (Admin YT_COOKIES lagayein)"
    if "File is larger" in err_txt or "max-filesize" in err_txt:
        return None, "TOO_LARGE"
    return None, err_txt[:140] or "Download failed"


async def process_video_download(bot, chat_id: int, status_mid: int, url: str, mode: str, user_id: int):
    global WAITING_QUEUE_COUNT
    norm = normalize_url(url)
    cache_key = f"{norm}::{mode}"

    try:
        # MongoDB Instant File_ID Cache
        if CACHE_COLL is not None:
            cached = await CACHE_COLL.find_one({"cache_key": cache_key})
            if cached and cached.get("file_id"):
                STATS["cache_hits"] += 1
                STATS["downloads"] += 1
                cap = f"⚡ <b>{html.escape(cached.get('title', 'Video')[:80])}</b>\n\n🤖 @{BOT_USERNAME}"
                try:
                    if mode == "mp3":
                        await bot.send_audio(chat_id=chat_id, audio=cached["file_id"], caption=cap, parse_mode=ParseMode.HTML)
                    else:
                        await bot.send_video(chat_id=chat_id, video=cached["file_id"], caption=cap, parse_mode=ParseMode.HTML, supports_streaming=True)
                    await bot.delete_message(chat_id, status_mid)
                    if USERS_COLL is not None:
                        await USERS_COLL.update_one({"user_id": user_id}, {"$inc": {"total_dl": 1}})
                    return
                except Exception:
                    pass

        WAITING_QUEUE_COUNT += 1
        pos = WAITING_QUEUE_COUNT
        if pos > 1:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=status_mid,
                    text=f"⏳ <b>Queue Position: #{pos}</b>\nAapka number aate hi turant bhejunga...",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

        async with DL_SEMAPHORE:
            WAITING_QUEUE_COUNT = max(0, WAITING_QUEUE_COUNT - 1)
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=status_mid,
                    text="⚡ <b>Video Fetch & Process Ho Raha Hai...</b>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

            info = await run_ytdlp_json(url)
            title = (info.get("title") if info else None) or "Media Video"
            direct_url = None
            if info and mode != "mp3":
                for fmt in reversed(info.get("formats", [])):
                    if fmt.get("ext") == "mp4" and fmt.get("vcodec") != "none" and fmt.get("acodec") != "none":
                        fsize = fmt.get("filesize") or fmt.get("filesize_approx") or 0
                        if fmt.get("url") and (fsize == 0 or fsize < 47 * 1024 * 1024):
                            direct_url = fmt["url"]
                            break

            cap = f"✅ <b>{html.escape(title[:80])}</b>\n\n🤖 @{BOT_USERNAME}"
            if direct_url and mode != "mp3":
                try:
                    sent = await bot.send_video(
                        chat_id=chat_id, video=direct_url, caption=cap,
                        parse_mode=ParseMode.HTML, supports_streaming=True,
                    )
                    STATS["downloads"] += 1
                    if CACHE_COLL is not None and sent.video:
                        await CACHE_COLL.update_one(
                            {"cache_key": cache_key},
                            {"$set": {"cache_key": cache_key, "file_id": sent.video.file_id, "title": title, "ts": time.time()}},
                            upsert=True,
                        )
                    await bot.delete_message(chat_id, status_mid)
                    return
                except Exception:
                    pass

            out_prefix = f"/tmp/tgdl_{user_id}_{int(time.time())}"
            file_path, reason = await download_media_file(url, mode, out_prefix)
            if file_path and os.path.exists(file_path):
                try:
                    await bot.edit_message_text(chat_id=chat_id, message_id=status_mid, text="📤 <b>Telegram Par Upload Ho Raha Hai...</b>", parse_mode=ParseMode.HTML)
                except Exception:
                    pass
                try:
                    with open(file_path, "rb") as f:
                        if mode == "mp3":
                            sent = await bot.send_audio(chat_id=chat_id, audio=f, title=title[:60], caption=cap, parse_mode=ParseMode.HTML)
                            fid = sent.audio.file_id if sent.audio else None
                        else:
                            sent = await bot.send_video(chat_id=chat_id, video=f, caption=cap, parse_mode=ParseMode.HTML, supports_streaming=True)
                            fid = sent.video.file_id if sent.video else None
                    STATS["downloads"] += 1
                    if CACHE_COLL is not None and fid:
                        await CACHE_COLL.update_one(
                            {"cache_key": cache_key},
                            {"$set": {"cache_key": cache_key, "file_id": fid, "title": title, "ts": time.time()}},
                            upsert=True,
                        )
                    if USERS_COLL is not None:
                        await USERS_COLL.update_one({"user_id": user_id}, {"$inc": {"total_dl": 1}})
                    await bot.delete_message(chat_id, status_mid)
                finally:
                    try:
                        os.remove(file_path)
                    except Exception:
                        pass
            else:
                if info and (info.get("url") or direct_url):
                    dl_link = direct_url or info.get("url")
                    await bot.edit_message_text(
                        chat_id=chat_id, message_id=status_mid,
                        text="📦 <b>File 50MB se badi hai!</b>\nNiche button dabakar direct high-speed download karein:",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📥 Direct Fast Download", url=dl_link)]]),
                    )
                else:
                    await bot.edit_message_text(
                        chat_id=chat_id, message_id=status_mid,
                        text=f"❌ <b>Download Fail Ho Gaya!</b>\nReason: <code>{html.escape(reason)}</code>",
                        parse_mode=ParseMode.HTML,
                    )
    finally:
        ACTIVE_USER_JOBS.discard(user_id)


# ================= 2. AI & SCAM X-RAY & SEO PORTAL =================

async def ask_gemini(prompt: str, image_bytes: bytes | None = None) -> str:
    if not GEMINI_API_KEY:
        return "⚠️ Admin ne abhi `GEMINI_API_KEY` set nahi kiya hai (aistudio.google.com se free milti hai)."
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    parts = [{"text": prompt}]
    if image_bytes:
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(image_bytes).decode()}})
    payload = {"contents": [{"parts": parts}]}

    async with ClientSession(timeout=ClientTimeout(total=30)) as sess:
        async with sess.post(url, json=payload) as resp:
            if resp.status != 200:
                return f"❌ AI Error ({resp.status})"
            data = await resp.json()
            try:
                STATS["ai_queries"] += 1
                return data["candidates"][0]["content"]["parts"][0]["text"]
            except Exception:
                return "❌ AI response samajh nahi aaya."


async def publish_seo_page(title: str, body_text: str, category: str = "Knowledge") -> str | None:
    if SEO_COLL is None:
        return None
    slug_base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:50] or "post"
    slug = f"{slug_base}-{int(time.time()) % 10000}"
    await SEO_COLL.insert_one({
        "slug": slug, "title": title[:120], "body": body_text[:6500],
        "category": category, "ts": time.time(),
    })
    return f"{SITE_URL}/p/{slug}"


async def scan_scam_url(url: str) -> str:
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    final_url, status_code, ssl_ok, warnings = url, 0, url.startswith("https://"), []

    try:
        async with ClientSession(timeout=ClientTimeout(total=10)) as sess:
            async with sess.get(url, allow_redirects=True) as r:
                status_code = r.status
                final_url = str(r.url)
                if not final_url.startswith("https://"):
                    ssl_ok = False
    except Exception as e:
        warnings.append(f"Site reply nahi kar rahi ({str(e)[:35]})")

    if not ssl_ok:
        warnings.append("HTTPS Security (SSL) nahi hai")
    if any(x in domain for x in ("xyz", "top", "click", "tk", "ml", "gq", "free", "offer", "bonus", "kyc")):
        warnings.append("Shady / Scam-style Domain Extension")
    if final_url != url:
        warnings.append(f"Redirect ho rahi hai: {urlparse(final_url).netloc}")
    if url.lower().endswith(".apk"):
        warnings.append("Direct APK Download (Malware/Virus Risk!)")

    verdict = "🟢 SAFE LAG RAHI HAI" if not warnings else ("🔴 KHATARNAK / SCAM CHANCE!" if len(warnings) >= 2 else "🟡 SHAKKI LINK — SAVDHAAN RAHEIN")
    return (
        f"🛡️ <b>SCAM X-RAY REPORT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Faisla:</b> {verdict}\n"
        f"• <b>Domain:</b> <code>{html.escape(domain)}</code>\n"
        f"• <b>SSL Secure:</b> {'✅ Haan' if ssl_ok else '❌ Nahi'}\n"
        f"• <b>Status Code:</b> <code>{status_code or 'No Reply'}</code>\n"
        f"• <b>Warnings:</b>\n" + ("\n".join(f"  ⚠️ {html.escape(w)}" for w in warnings) if warnings else "  ✅ Koi khatarnaak cheez nahi mili.")
    )


# ================= 3. CYBER-CAFE FILE TOOLS (SYNC IN THREAD) =================

def _compress_to_target_kb(img_bytes: bytes, target_kb: int) -> bytes:
    img = Image.open(BytesIO(img_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    target_bytes = target_kb * 1024

    for scale in (1.0, 0.85, 0.70, 0.55, 0.40, 0.25):
        work = img if scale == 1.0 else img.resize((max(100, int(img.width * scale)), max(100, int(img.height * scale))), Image.Resampling.LANCZOS)
        low, high = 10, 95
        best_buf = None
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
    img.resize((300, 300)).save(buf, format="JPEG", quality=20, optimize=True)
    return buf.getvalue()


def _make_passport_a4_pdf(img_bytes: bytes) -> bytes:
    src = Image.open(BytesIO(img_bytes)).convert("RGB")
    # Standard 3.5cm x 4.5cm at 300 DPI = 413 x 531 px
    pw, ph = 413, 531
    cropped = ImageOps.fit(src, (pw, ph), method=Image.Resampling.LANCZOS, centering=(0.5, 0.35))
    bordered = ImageOps.expand(cropped, border=4, fill="black")

    # A4 300 DPI = 2480 x 3508 px
    a4 = Image.new("RGB", (2480, 3508), "white")
    margin_x, margin_y = 260, 260
    gap_x, gap_y = 90, 90
    bw, bh = bordered.size

    # 2 rows x 4 cols = 8 photos (or 3 rows x 4 cols = 12 photos)
    for row in range(3):
        for col in range(4):
            x = margin_x + col * (bw + gap_x)
            y = margin_y + row * (bh + gap_y)
            a4.paste(bordered, (x, y))

    out = BytesIO()
    a4.save(out, format="PDF", resolution=300.0)
    return out.getvalue()


def _make_camscan_pdf(img_bytes: bytes) -> bytes:
    src = Image.open(BytesIO(img_bytes)).convert("L")  # Grayscale
    enhanced = ImageEnhance.Contrast(src).enhance(1.9)
    bright = ImageEnhance.Brightness(enhanced).enhance(1.15)
    out = BytesIO()
    bright.convert("RGB").save(out, format="PDF", resolution=200.0)
    return out.getvalue()


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    reader = PdfReader(BytesIO(pdf_bytes))
    chunks = []
    for p in reader.pages[:6]:
        t = p.extract_text()
        if t:
            chunks.append(t)
    return "\n".join(chunks)[:7000]


# ================= SHORTENER REWARD HELPER =================

async def create_shortener_reward_link(user_id: int) -> str | None:
    if not SHORTENER_API or CLAIMS_COLL is None:
        return None
    token = secrets.token_urlsafe(8)
    await CLAIMS_COLL.insert_one({"token": token, "user_id": user_id, "used": False, "ts": time.time()})
    claim_url = f"{SITE_URL}/claim/{token}"
    api_call = SHORTENER_API.replace("{url}", quote(claim_url, safe=""))
    try:
        async with ClientSession(timeout=ClientTimeout(total=10)) as sess:
            async with sess.get(api_call) as r:
                data = await r.json(content_type=None)
                return data.get("shortenedUrl") or data.get("short_url") or data.get("link") or claim_url
    except Exception:
        return claim_url


# ================= UI BUILDERS (PROPER HINGLISH) =================

def build_hub_menu(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    pro = is_pro(user)
    cred = "♾️ Unlimited (PRO)" if pro else f"⚡ {user.get('credits', 0)} Credits"
    disc = user.get("discount", 0)
    disc_txt = f"  •  🎟️ {disc}% OFF Active" if disc > 0 and not pro else ""

    text = (
        f"✦ <b>TG-SUPERHUB PRO — ALL-IN-ONE BOT</b> ✦\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Plan:</b> {'👑 PRO VIP' if pro else '🆓 Free Plan'}{disc_txt}\n"
        f"💳 <b>Balance:</b> <b>{cred}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 <i>Kisi bhi video ka link seedha yahan bhejein, ya niche se feature chunein:</i>"
    )
    kb = [
        [
            InlineKeyboardButton("🎬 Video Downloader", callback_data="hub:dl"),
            InlineKeyboardButton("🧠 AI & Scam X-Ray", callback_data="hub:ai"),
        ],
        [
            InlineKeyboardButton("🎓 Career, Govt & Quiz", callback_data="hub:career"),
            InlineKeyboardButton("📡 Creator & TG SEO", callback_data="hub:creator"),
        ],
        [
            InlineKeyboardButton("📄 Cyber-Cafe Tools", callback_data="hub:file"),
            InlineKeyboardButton("🌐 Google SEO Site", url=SITE_URL),
        ],
        [
            InlineKeyboardButton("💎 Pro Pass Plans", callback_data="hub:pro"),
            InlineKeyboardButton("🎁 Refer & Free Credits", callback_data="hub:ref"),
        ],
    ]
    if user.get("user_id") == OWNER_ID:
        kb.append([InlineKeyboardButton("👑 Admin & Earning Dashboard", callback_data="hub:admin")])
    return text, InlineKeyboardMarkup(kb)


def build_pro_menu(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    disc = user.get("discount", 0)
    lines = [
        "💎 <b>PRO PASS PLANS — UNLIMITED ACCESS</b>",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "✅ Unlimited Fast Video & MP3 Downloads",
        "✅ Unlimited AI Doubt Solver, Resume & Research",
        "✅ Priority Fast Queue (Zero Wait!)",
        "✅ Unlimited Cyber-Cafe PDF & KB Tools",
        "",
        f"💳 <b>UPI ID:</b> <code>{html.escape(UPI_ID)}</code>",
    ]
    if disc > 0:
        lines.append(f"🎟️ <b>Applied Coupon:</b> <code>{disc}% DISCOUNT!</code>")
    lines.append("\nNiche se apna Plan chunein ya Coupon lagayein:")

    kb = []
    for pid, pinfo in PLANS.items():
        final_p = max(1, int(pinfo["price"] * (100 - disc) / 100))
        kb.append([InlineKeyboardButton(f"👑 {pinfo['label']} — ₹{final_p}", callback_data=f"pro:buy:{pid}")])
    kb.append([
        InlineKeyboardButton("🎟️ Apply Coupon Code", callback_data="pro:coup"),
        InlineKeyboardButton("◀️ Back", callback_data="hub:main"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(kb)


# ================= COMMANDS & CALLBACKS =================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    PENDING_INPUT.pop(user.id, None)
    QUIZ_STATE.pop(user.id, None)

    ref_by = 0
    if context.args and context.args[0].startswith("ref_"):
        try:
            ref_by = int(context.args[0].split("_")[1])
        except Exception:
            pass

    u, is_new = await get_or_create_user(user.id, user.first_name or "", user.username or "", ref_by)
    if is_new and ref_by and ref_by != user.id:
        try:
            await context.bot.send_message(ref_by, f"🎉 <b>Referral Bonus!</b> {html.escape(user.first_name or 'Dost')} ne join kiya — aapko <b>+10 Credits</b> mile!", parse_mode=ParseMode.HTML)
        except Exception:
            pass

    if not await check_force_sub(context.bot, user.id):
        ch_url = f"https://t.me/{FORCE_SUB_CHANNEL.lstrip('@')}"
        await update.message.reply_text(
            "🔒 <b>Bot Chalane Ke Liye Hamara Official Channel Join Karein!</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📢 Join Channel", url=ch_url)],
                [InlineKeyboardButton("✅ Joined / Check Now", callback_data="fsub:check")],
            ]),
        )
        return

    text, mk = build_hub_menu(u)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=mk, disable_web_page_preview=True)


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return
    uid = query.from_user.id
    data = query.data
    answered = False

    async def ans(txt=None, alert=False):
        nonlocal answered
        if not answered:
            answered = True
            try:
                await query.answer(txt, show_alert=alert)
            except Exception:
                pass

    try:
        if data == "fsub:check":
            if await check_force_sub(context.bot, uid):
                u, _ = await get_or_create_user(uid)
                text, mk = build_hub_menu(u)
                await safe_edit(query, text, mk)
            else:
                await ans("❌ Pehle channel join kar lo bhai!", alert=True)
            return

        if data == "hub:main":
            PENDING_INPUT.pop(uid, None)
            QUIZ_STATE.pop(uid, None)
            u, _ = await get_or_create_user(uid)
            text, mk = build_hub_menu(u)
            await safe_edit(query, text, mk)
            return

        # --- Video Downloader Info ---
        if data == "hub:dl":
            await safe_edit(
                query,
                "🎬 <b>ALL-PLATFORM VIDEO DOWNLOADER</b>\n\n"
                "Bas <b>Instagram, YouTube, Facebook, X/Twitter, Pinterest, Reddit</b> kisi ka bhi link seedha yahan bhejo!\n\n"
                "• <b>1-Tap Quality</b> (Fast MP4 / HD MP4 / MP3 Audio)\n"
                "• <b>Instant Cache</b> — trending reels 0.1s me aayengi!",
                InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Main Menu", callback_data="hub:main")]]),
            )
            return

        if data.startswith("dl:"):
            _, mode, h = data.split(":", 2)
            url = URL_STORE.get(h)
            if not url:
                await ans("❌ Link expire ho gaya, dobara bhejo!", alert=True)
                return
            if uid in ACTIVE_USER_JOBS:
                await ans("⏳ Aapka ek download pehle se chal raha hai!", alert=True)
                return
            ok, rem = await consume_credit(uid, 1)
            if not ok:
                await ans("❌ Credits khatam! Refer karein ya Pro Pass lein.", alert=True)
                return
            ACTIVE_USER_JOBS.add(uid)
            await ans("🚀 Added to Fast Queue!")
            await safe_edit(query, f"🚀 <b>Download Shuru Ho Raha Hai...</b> (Credits left: {rem})")
            asyncio.create_task(process_video_download(context.bot, uid, query.message.message_id, url, mode, uid))
            return

        # --- AI & Scam X-Ray ---
        if data == "hub:ai":
            await safe_edit(
                query,
                "🧠 <b>AI SUPER STUDIO & SCAM X-RAY</b>\n\nKya use karna hai?",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔎 AI Deep Research", callback_data="ai:ask"), InlineKeyboardButton("📸 Photo Doubt Solver", callback_data="ai:doubt")],
                    [InlineKeyboardButton("✍️ Viral Hook/Caption", callback_data="ai:writer"), InlineKeyboardButton("🛡️ Scam Link X-Ray", callback_data="ai:scam")],
                    [InlineKeyboardButton("◀️ Main Menu", callback_data="hub:main")],
                ]),
            )
            return

        if data in ("ai:ask", "ai:doubt", "ai:writer", "ai:scam"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "ai:ask": "🔎 Apna sawal ya topic likho — main deep research karke Hinglish me jawab dunga (aur Google SEO page bhi banega!):",
                "ai:doubt": "📸 Kisi bhi Maths/Science/Coding sawal ki <b>Photo</b> bhejo — main 5 second me step-by-step solve karunga!",
                "ai:writer": "✍️ Apna video ya post ka topic likho — main Viral Hooks, Caption aur Hashtags likh ke dunga:",
                "ai:scam": "🛡️ Koi bhi shakki link (https://...) bhejo — main 3 second me Fake/Safe X-Ray check karunga:",
            }
            await safe_edit(query, prompts[data], cancel_kb("hub:ai"))
            return

        # --- Career, Govt Schemes & Quiz ---
        if data == "hub:career":
            await safe_edit(
                query,
                "🎓 <b>CAREER, SARKARI SCHEMES & STUDY HUB</b>\n\nApni zaroorat chunein:",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🏛️ Govt Scheme Finder", callback_data="car:scheme"), InlineKeyboardButton("📄 AI ATS Resume Fix", callback_data="car:ats")],
                    [InlineKeyboardButton("🎯 Live Topic Quiz (PYQ)", callback_data="car:quiz"), InlineKeyboardButton("◀️ Main Menu", callback_data="hub:main")],
                ]),
            )
            return

        if data in ("car:scheme", "car:ats", "car:quiz"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "car:scheme": "🏛️ Apni details 1 line me likho (jaise: <code>Age 24, UP, Small Business ya Student, OBC</code>) — main exact Sarkari Schemes & Subsidies bataunga:",
                "car:ats": "📄 Apna <b>Resume PDF</b> upload karo (ya text paste karo) — main ATS Score aur missing keywords bataunga:",
                "car:quiz": "🎯 Kis topic ka Quiz khelna hai? (jaise: <code>SSC Maths, Indian Polity, Python, UPSC History</code>):",
            }
            await safe_edit(query, prompts[data], cancel_kb("hub:career"))
            return

        if data.startswith("qz:"):
            _, idx_s, chosen_s, corr_s = data.split(":")
            idx, chosen, corr = int(idx_s), int(chosen_s), int(corr_s)
            qstate = QUIZ_STATE.get(uid)
            if not qstate or idx >= len(qstate["questions"]):
                await ans("Quiz expire ho gaya! Naya start karein.", alert=True)
                return
            qitem = qstate["questions"][idx]
            if chosen == corr:
                qstate["score"] += 1
                await ans("✅ Bilkul Sahi Jawab!", alert=False)
            else:
                await ans(f"❌ Galat! Sahi tha: {qitem['opts'][corr]}", alert=True)

            next_idx = idx + 1
            if next_idx < len(qstate["questions"]):
                nq = qstate["questions"][next_idx]
                kb = [[InlineKeyboardButton(f"{chr(65+i)}. {opt[:45]}", callback_data=f"qz:{next_idx}:{i}:{nq['ans']}")] for i, opt in enumerate(nq["opts"][:4])]
                await safe_edit(
                    query,
                    f"🎯 <b>Q{next_idx+1}/{len(qstate['questions'])}:</b> {html.escape(nq['q'])}\n\n<i>Pichhle sawal ki info: {html.escape(qitem.get('exp', ''))}</i>",
                    InlineKeyboardMarkup(kb),
                )
            else:
                tot = len(qstate["questions"])
                sc = qstate["score"]
                QUIZ_STATE.pop(uid, None)
                await safe_edit(
                    query,
                    f"🏆 <b>QUIZ COMPLETE!</b>\n\nAapka Score: <b>{sc} / {tot}</b>\n<i>{html.escape(qitem.get('exp', ''))}</i>",
                    InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Play Again", callback_data="car:quiz"), InlineKeyboardButton("◀️ Back", callback_data="hub:career")]]),
                )
            return

        # --- Creator & Channel Hub ---
        if data == "hub:creator":
            await safe_edit(
                query,
                "📡 <b>CREATOR & TELEGRAM SEO HUB</b>\n\n"
                "Apne Channel ko <b>Telegram + Google Search</b> par rank karwayein aur Trust Score check karein:",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Add Channel to SEO Dir", callback_data="cr:add"), InlineKeyboardButton("🔍 Find Channels", callback_data="cr:find")],
                    [InlineKeyboardButton("📡 Channel Bio SEO Fixer", callback_data="cr:seo"), InlineKeyboardButton("🤝 Safe Ad-Escrow", callback_data="cr:esc")],
                    [InlineKeyboardButton("◀️ Main Menu", callback_data="hub:main")],
                ]),
            )
            return

        if data in ("cr:add", "cr:find", "cr:seo", "cr:esc"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "cr:add": "➕ Apne Public Channel ka <code>@username</code> aur Category bhejo\nExample: <code>@MyTechChannel | Tech & AI</code>",
                "cr:find": "🔍 Kis topic ke channels dhoondhne hain? (jaise <code>UPSC, Movies, Trading, Jobs</code>):",
                "cr:seo": "📡 Apne Channel ka Topic aur current Bio bhejo — main Telegram Search ke liye Top SEO Title, Bio & Hashtags likh ke dunga:",
                "cr:esc": "🤝 <b>Safe Ad-Escrow Request</b>\nDetails bhejo: <code>Seller @username | Channel @target | Amount ₹</code>",
            }
            await safe_edit(query, prompts[data], cancel_kb("hub:creator"))
            return

        # --- Cyber-Cafe File Magic ---
        if data == "hub:file":
            await safe_edit(
                query,
                "📄 <b>CYBER-CAFE & EXAM FORM MAGIC</b>\n\nKya banana hai?",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🗜️ 20 KB Photo", callback_data="fl:kb:20"), InlineKeyboardButton("🗜️ 50 KB Photo", callback_data="fl:kb:50")],
                    [InlineKeyboardButton("🗜️ 100 KB Photo", callback_data="fl:kb:100"), InlineKeyboardButton("🗜️ 200 KB Photo", callback_data="fl:kb:200")],
                    [InlineKeyboardButton("🪪 A4 Passport Sheet (12 Photos)", callback_data="fl:pass"), InlineKeyboardButton("📃 CamScanner PDF", callback_data="fl:scan")],
                    [InlineKeyboardButton("◀️ Main Menu", callback_data="hub:main")],
                ]),
            )
            return

        if data.startswith("fl:kb:"):
            kb_val = int(data.split(":")[2])
            PENDING_INPUT[uid] = {"action": "file_kb", "target_kb": kb_val}
            await safe_edit(query, f"🗜️ Ab apni <b>Photo</b> bhejo — main usse exact <b>{kb_val} KB</b> ke andar compress kar dunga:", cancel_kb("hub:file"))
            return

        if data == "fl:pass":
            PENDING_INPUT[uid] = {"action": "file_pass"}
            await safe_edit(query, "🪪 Apni 1 sidhi <b>Selfie / Photo</b> bhejo — main 12 Passport Photos wali A4 Printable PDF bana dunga:", cancel_kb("hub:file"))
            return

        if data == "fl:scan":
            PENDING_INPUT[uid] = {"action": "file_scan"}
            await safe_edit(query, "📃 Kisi bhi document ki <b>Photo</b> bhejo — main usse clean white CamScanner PDF bana dunga:", cancel_kb("hub:file"))
            return

        # --- Refer & Free Credits ---
        if data == "hub:ref":
            u, _ = await get_or_create_user(uid)
            ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
            kb_rows = []
            if SHORTENER_API and CLAIMS_COLL is not None:
                kb_rows.append([InlineKeyboardButton("⚡ Claim +5 Free Credits (1 Ad)", callback_data="pro:free")])
            kb_rows.append([InlineKeyboardButton("◀️ Main Menu", callback_data="hub:main")])
            await safe_edit(
                query,
                f"🎁 <b>REFER & EARN UNLIMITED CREDITS</b>\n\n"
                f"• Aapke Total Referrals: <b>{u.get('referrals', 0)}</b>\n"
                f"• Har Dost Par Bonus: <b>+10 Credits</b>\n\n"
                f"🔗 <b>Aapka Invite Link:</b>\n<code>{ref_link}</code>",
                InlineKeyboardMarkup(kb_rows),
            )
            return

        if data == "pro:free":
            await ans("⏳ Generating reward link...")
            slink = await create_shortener_reward_link(uid)
            if slink:
                await safe_edit(
                    query,
                    "🎁 <b>+5 FREE CREDITS CLAIM KAREIN!</b>\nNiche link open karke verify karein — credits turant add ho jayenge:",
                    InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Open Reward Link", url=slink)], [InlineKeyboardButton("◀️ Back", callback_data="hub:ref")]]),
                )
            else:
                await ans("Shortener abhi configured nahi hai.", alert=True)
            return

        # --- Pro Pass & Coupons ---
        if data == "hub:pro":
            u, _ = await get_or_create_user(uid)
            text, mk = build_pro_menu(u)
            await safe_edit(query, text, mk)
            return

        if data == "pro:coup":
            PENDING_INPUT[uid] = {"action": "apply_coupon"}
            await safe_edit(query, "🎟️ Apna <b>Coupon Code</b> bhejo (e.g. <code>SAVE50</code>):", cancel_kb("hub:pro"))
            return

        if data.startswith("pro:buy:"):
            pid = data.split(":")[2]
            pinfo = PLANS.get(pid)
            if not pinfo:
                return
            u, _ = await get_or_create_user(uid)
            disc = u.get("discount", 0)
            final_p = max(1, int(pinfo["price"] * (100 - disc) / 100))
            PENDING_INPUT[uid] = {"action": "pay_proof", "plan": pid, "amount": final_p}
            await safe_edit(
                query,
                f"💳 <b>PAYMENT: {pinfo['label']} (₹{final_p})</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"UPI ID: <code>{html.escape(UPI_ID)}</code>\n\n"
                f"<b>₹{final_p}</b> pay karke uska <b>Screenshot</b> ya <b>UTR Number</b> yahin bhej dein!",
                cancel_kb("hub:pro"),
            )
            return

        # --- Admin Dashboard ---
        if data == "hub:admin" and uid == OWNER_ID:
            tot_u = await USERS_COLL.count_documents({}) if USERS_COLL is not None else 1
            tot_c = await CACHE_COLL.count_documents({}) if CACHE_COLL is not None else 0
            tot_s = await SEO_COLL.count_documents({}) if SEO_COLL is not None else 0
            tot_ch = await CHANNELS_COLL.count_documents({}) if CHANNELS_COLL is not None else 0
            await safe_edit(
                query,
                f"👑 <b>ADMIN & EARNING DASHBOARD</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Total Users: <b>{tot_u}</b>\n"
                f"• Cached Videos: <b>{tot_c}</b> (Hits: {STATS['cache_hits']})\n"
                f"• Directory Channels: <b>{tot_ch}</b>\n"
                f"• Google SEO Pages: <b>{tot_s}</b>\n"
                f"• Session Stats: DL={STATS['downloads']} | AI={STATS['ai_queries']} | Files={STATS['files_done']}",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("📢 Broadcast All", callback_data="adm:bc"), InlineKeyboardButton("🎟️ Create Coupon", callback_data="adm:coup")],
                    [InlineKeyboardButton("👑 Grant User Pro", callback_data="adm:grant"), InlineKeyboardButton("◀️ Main Menu", callback_data="hub:main")],
                ]),
            )
            return

        if data in ("adm:bc", "adm:coup", "adm:grant") and uid == OWNER_ID:
            PENDING_INPUT[uid] = {"action": data}
            msgs = {
                "adm:bc": "📢 Sabhi users ko bhejne ke liye text/photo bhejein:",
                "adm:coup": "🎟️ Format me coupon bhejein: <code>CODE | DISCOUNT_PERCENT</code>\nExample: <code>SAVE50 | 50</code>",
                "adm:grant": "👑 Jis user ko 30d Pro dena hai uski User ID bhejein:",
            }
            await safe_edit(query, msgs[data], cancel_kb("hub:admin"))
            return

        if data.startswith("payok:") and uid == OWNER_ID:
            _, t_uid_s, pid = data.split(":")
            t_uid = int(t_uid_s)
            days = PLANS.get(pid, {}).get("days", 30)
            if USERS_COLL is not None:
                await USERS_COLL.update_one({"user_id": t_uid}, {"$set": {"pro_until": time.time() + days * 86400, "discount": 0}})
            await safe_edit(query, f"✅ User <code>{t_uid}</code> ka <b>{PLANS.get(pid, {}).get('label', 'Pro')}</b> activate ho gaya!")
            try:
                await context.bot.send_message(t_uid, f"🎉 <b>Mubarak ho! Aapka {PLANS.get(pid, {}).get('label', 'Pro')} Activate Ho Gaya Hai!</b> /start", parse_mode=ParseMode.HTML)
            except Exception:
                pass
            return

        if data.startswith("payno:") and uid == OWNER_ID:
            t_uid = int(data.split(":")[1])
            await safe_edit(query, f"❌ Payment rejected for <code>{t_uid}</code>.")
            try:
                await context.bot.send_message(t_uid, "❌ Payment verify nahi ho paya. Sahi UTR/Screenshot bhejein.")
            except Exception:
                pass
            return
    finally:
        await ans()


# ================= MESSAGE ROUTER =================

async def message_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    uid = user.id
    txt = (msg.text or msg.caption or "").strip()

    if not await check_force_sub(context.bot, uid):
        await cmd_start(update, context)
        return

    state = PENDING_INPUT.get(uid)

    # --- 1. Payment Proof ---
    if state and state["action"] == "pay_proof":
        pid = state["plan"]
        amt = state["amount"]
        PENDING_INPUT.pop(uid, None)
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Approve Pro", callback_data=f"payok:{uid}:{pid}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"payno:{uid}"),
        ]])
        if OWNER_ID:
            await msg.forward(OWNER_ID)
            await context.bot.send_message(
                OWNER_ID,
                f"💳 <b>New Pro Request</b>\nUser: {html.escape(user.first_name or '')} (<code>{uid}</code>)\nPlan: <b>{pid}</b> (₹{amt})",
                parse_mode=ParseMode.HTML, reply_markup=kb,
            )
        await msg.reply_text("✅ Payment proof Admin ko bhej diya gaya hai! 5 minute me activate ho jayega.")
        return

    # --- 2. Coupon Code ---
    if state and state["action"] == "apply_coupon" and txt:
        code = txt.upper().strip()
        if COUPONS_COLL is None:
            await msg.reply_text("❌ Coupons DB abhi inactive hai.")
            return
        c = await COUPONS_COLL.find_one({"code": code})
        if not c:
            await msg.reply_text("❌ Invalid Coupon Code! Sahi code dalein ya /start karein.")
            return
        PENDING_INPUT.pop(uid, None)
        if USERS_COLL is not None:
            await USERS_COLL.update_one({"user_id": uid}, {"$set": {"discount": c["discount"]}})
        u, _ = await get_or_create_user(uid)
        text, mk = build_pro_menu(u)
        await msg.reply_text(f"🎉 Coupon <code>{code}</code> applied ({c['discount']}% OFF)!", parse_mode=ParseMode.HTML)
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=mk)
        return

    # --- 3. Admin Actions ---
    if state and uid == OWNER_ID:
        if state["action"] == "adm:bc":
            PENDING_INPUT.pop(uid, None)
            if USERS_COLL is None:
                return
            st = await msg.reply_text("📢 Broadcasting...")
            ok_c, fail_c = 0, 0
            async for udoc in USERS_COLL.find({}, {"user_id": 1}):
                try:
                    await msg.copy(udoc["user_id"])
                    ok_c += 1
                    await asyncio.sleep(0.05)
                except RetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except Exception:
                    fail_c += 1
            await st.edit_text(f"✅ Broadcast Complete! Sent: {ok_c} | Failed: {fail_c}")
            return

        if state["action"] == "adm:coup" and "|" in txt:
            code, pct_s = txt.split("|", 1)
            if COUPONS_COLL is not None and pct_s.strip().isdigit():
                await COUPONS_COLL.update_one(
                    {"code": code.strip().upper()},
                    {"$set": {"code": code.strip().upper(), "discount": int(pct_s.strip())}},
                    upsert=True,
                )
                PENDING_INPUT.pop(uid, None)
                await msg.reply_text(f"✅ Coupon <code>{code.strip().upper()}</code> ({pct_s.strip()}% OFF) saved!", parse_mode=ParseMode.HTML)
            return

        if state["action"] == "adm:grant" and txt.isdigit():
            t_uid = int(txt)
            if USERS_COLL is not None:
                await USERS_COLL.update_one({"user_id": t_uid}, {"$set": {"pro_until": time.time() + 30 * 86400}}, upsert=True)
            PENDING_INPUT.pop(uid, None)
            await msg.reply_text(f"✅ User <code>{t_uid}</code> ko 30d Pro mil gaya!", parse_mode=ParseMode.HTML)
            return

    # --- 4. AI & Career Tools ---
    if state and state["action"] in ("ai:ask", "ai:writer", "car:scheme"):
        if not txt:
            return
        ok, _ = await consume_credit(uid, 1)
        if not ok:
            await msg.reply_text("❌ Credits khatam! Refer karein ya Pro Pass lein.")
            return
        act = state["action"]
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("🧠 Processing...")

        if act == "ai:ask":
            prompt = f"Answer clearly with headings & bullet points in simple Hinglish/English:\n{txt}"
            cat = "AI Knowledge"
        elif act == "ai:writer":
            prompt = f"Write 3 viral Hinglish Hooks, 1 engaging Telegram/Instagram caption, and 10 SEO hashtags for:\n{txt}"
            cat = "Creator Hooks"
        else:
            prompt = f"User profile in India: {txt}\nList top eligible Central/State Government Schemes, Subsidies, Loans or Scholarships with eligibility, benefits & required documents in simple Hinglish."
            cat = "Govt Schemes"

        ans_txt = await ask_gemini(prompt)
        seo_url = await publish_seo_page(txt[:80], ans_txt, cat) if act in ("ai:ask", "car:scheme") else None
        footer = f"\n\n🌐 <b>Google SEO Page:</b> {seo_url}" if seo_url else ""
        await wm.edit_text(f"{html.escape(ans_txt[:3500])}{footer}", parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return

    if state and state["action"] == "ai:doubt":
        if not msg.photo:
            await msg.reply_text("📸 Sawal ki <b>Photo</b> bhejo bhai!", parse_mode=ParseMode.HTML)
            return
        ok, _ = await consume_credit(uid, 1)
        if not ok:
            await msg.reply_text("❌ Credits khatam!")
            return
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("📸 Question padh raha hoon...")
        tg_file = await msg.photo[-1].get_file()
        img_bytes = bytes(await tg_file.download_as_bytearray())
        ans_txt = await ask_gemini("Solve the question in this image step-by-step in easy Hinglish + English.", image_bytes=img_bytes)
        await wm.edit_text(f"📝 <b>Step-by-Step Solution:</b>\n\n{html.escape(ans_txt[:3600])}", parse_mode=ParseMode.HTML)
        return

    if state and state["action"] == "ai:scam" and txt:
        m = re.search(r"(https?://[^\s]+)", txt)
        if not m:
            await msg.reply_text("❌ Sahi URL bhejo (https://... se shuru):")
            return
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("🛡️ Link X-Ray scan ho raha hai...")
        report = await scan_scam_url(m.group(1))
        await wm.edit_text(report, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return

    if state and state["action"] == "car:ats":
        ok, _ = await consume_credit(uid, 1)
        if not ok:
            await msg.reply_text("❌ Credits khatam!")
            return
        wm = await msg.reply_text("📄 Resume scan ho raha hai...")
        resume_txt = txt
        if msg.document and msg.document.file_name.lower().endswith(".pdf"):
            tg_file = await msg.document.get_file()
            pdf_bytes = bytes(await tg_file.download_as_bytearray())
            resume_txt = await asyncio.to_thread(_extract_pdf_text, pdf_bytes)
        if not resume_txt or len(resume_txt) < 30:
            await wm.edit_text("❌ PDF padh nahi paya. Resume text paste karein ya standard PDF bhejein.")
            return
        PENDING_INPUT.pop(uid, None)
        ans_txt = await ask_gemini(
            f"Act as an ATS Resume Expert. Give: 1) ATS Score out of 100, 2) Top 5 mistakes/missing keywords, 3) Improved professional summary.\n\nResume:\n{resume_txt[:4500]}"
        )
        await wm.edit_text(f"📄 <b>ATS RESUME REPORT:</b>\n\n{html.escape(ans_txt[:3600])}", parse_mode=ParseMode.HTML)
        return

    if state and state["action"] == "car:quiz" and txt:
        ok, _ = await consume_credit(uid, 1)
        if not ok:
            await msg.reply_text("❌ Credits khatam!")
            return
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text(f"🎯 <b>{html.escape(txt)}</b> par Quiz ban raha hai...", parse_mode=ParseMode.HTML)
        raw = await ask_gemini(
            f'Create 3 challenging multiple-choice questions on "{txt}". Return ONLY valid JSON array, no markdown: '
            f'[{{"q":"question","opts":["A","B","C","D"],"ans":0,"exp":"short Hinglish explanation"}}]'
        )
        clean_json = re.sub(r"```json|```", "", raw).strip()
        try:
            qs = json.loads(clean_json)
            QUIZ_STATE[uid] = {"questions": qs, "score": 0}
            q0 = qs[0]
            kb = [[InlineKeyboardButton(f"{chr(65+i)}. {opt[:45]}", callback_data=f"qz:0:{i}:{q0['ans']}")] for i, opt in enumerate(q0["opts"][:4])]
            await wm.edit_text(f"🎯 <b>Q1/{len(qs)}:</b> {html.escape(q0['q'])}", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))
        except Exception:
            await wm.edit_text("❌ Quiz generate nahi ho paya (GEMINI_API_KEY check karein). Dobara try karein!")
        return

    # --- 5. Creator & Channel Hub ---
    if state and state["action"] == "cr:add" and txt:
        if "|" not in txt:
            await msg.reply_text("❌ Format: <code>@ChannelUsername | Category</code>", parse_mode=ParseMode.HTML)
            return
        ch_u, cat = [x.strip() for x in txt.split("|", 1)]
        if not ch_u.startswith("@"):
            ch_u = "@" + ch_u
        try:
            chat = await context.bot.get_chat(ch_u)
            cnt = await context.bot.get_chat_member_count(ch_u)
            trust = "🏆 Verified Gold" if cnt >= 5000 else ("✅ Active Channel" if cnt >= 500 else "🌱 Growing")
            if CHANNELS_COLL is not None:
                await CHANNELS_COLL.update_one(
                    {"username": ch_u.lower()},
                    {"$set": {
                        "username": ch_u.lower(), "display": ch_u, "title": chat.title or ch_u,
                        "desc": chat.description or "", "subs": cnt, "category": cat, "trust": trust, "ts": time.time(),
                    }},
                    upsert=True,
                )
            PENDING_INPUT.pop(uid, None)
            await msg.reply_text(
                f"✅ <b>Channel Listed Successfully!</b>\n\n"
                f"• Name: <b>{html.escape(chat.title or ch_u)}</b>\n"
                f"• Subscribers: <b>{cnt}</b> ({trust})\n"
                f"• Google SEO Page: {SITE_URL}/c/{ch_u.lstrip('@').lower()}",
                parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            )
        except Exception as e:
            await msg.reply_text(f"❌ Channel verify nahi ho paya (Public @username sahi dalein): {e}")
        return

    if state and state["action"] == "cr:find" and txt:
        PENDING_INPUT.pop(uid, None)
        if CHANNELS_COLL is None:
            await msg.reply_text("MongoDB connected nahi hai.")
            return
        regex = re.compile(re.escape(txt), re.IGNORECASE)
        res = []
        async for doc in CHANNELS_COLL.find({"$or": [{"title": regex}, {"category": regex}, {"desc": regex}]}).sort("subs", -1).limit(8):
            res.append(f"• <b>{html.escape(doc['title'])}</b> ({doc['display']}) — {doc['subs']} subs | {doc['trust']}")
        await msg.reply_text("🔍 <b>Search Results:</b>\n\n" + ("\n".join(res) or "Koi matching channel nahi mila."), parse_mode=ParseMode.HTML)
        return

    if state and state["action"] == "cr:seo" and txt:
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("📡 Channel SEO optimize ho raha hai...")
        ans_txt = await ask_gemini(
            f"Optimize this Telegram channel for Telegram Global Search & Google SEO. Suggest: 3 Best Channel Titles, 1 High-converting Bio (under 250 chars), and 10 searchable keywords.\nInfo: {txt}"
        )
        await wm.edit_text(f"📡 <b>TELEGRAM SEO BOOST:</b>\n\n{html.escape(ans_txt[:3600])}", parse_mode=ParseMode.HTML)
        return

    if state and state["action"] == "cr:esc" and txt:
        PENDING_INPUT.pop(uid, None)
        if OWNER_ID:
            await context.bot.send_message(
                OWNER_ID,
                f"🤝 <b>NEW AD-ESCROW REQUEST</b>\nFrom: {html.escape(user.first_name or '')} (<code>{uid}</code>)\nDetails: {html.escape(txt)}",
                parse_mode=ParseMode.HTML,
            )
        await msg.reply_text("✅ Escrow Request Admin ko bhej di gayi hai! Safe deal ke liye Admin jald contact karega.")
        return

    # --- 6. Cyber-Cafe File Tools ---
    if state and state["action"] in ("file_kb", "file_pass", "file_scan"):
        if not msg.photo and not (msg.document and msg.document.mime_type and msg.document.mime_type.startswith("image/")):
            await msg.reply_text("📸 Bhai sirf <b>Photo / Image</b> bhejo!", parse_mode=ParseMode.HTML)
            return
        ok, _ = await consume_credit(uid, 1)
        if not ok:
            await msg.reply_text("❌ Credits khatam!")
            return
        act = state["action"]
        target_kb = state.get("target_kb", 50)
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("⚙️ File process ho rahi hai...")

        tg_file = await (msg.photo[-1].get_file() if msg.photo else msg.document.get_file())
        raw_bytes = bytes(await tg_file.download_as_bytearray())
        STATS["files_done"] += 1

        if act == "file_kb":
            out_bytes = await asyncio.to_thread(_compress_to_target_kb, raw_bytes, target_kb)
            bio = BytesIO(out_bytes)
            bio.name = f"compressed_{target_kb}kb.jpg"
            await msg.reply_document(bio, caption=f"✅ Done! Size: <b>{len(out_bytes)/1024:.1f} KB</b>", parse_mode=ParseMode.HTML)
        elif act == "file_pass":
            pdf_bytes = await asyncio.to_thread(_make_passport_a4_pdf, raw_bytes)
            bio = BytesIO(pdf_bytes)
            bio.name = "Passport_12_Photos_A4.pdf"
            await msg.reply_document(bio, caption="🪪 <b>A4 Print-Ready 12 Passport Photos PDF!</b>", parse_mode=ParseMode.HTML)
        elif act == "file_scan":
            pdf_bytes = await asyncio.to_thread(_make_camscan_pdf, raw_bytes)
            bio = BytesIO(pdf_bytes)
            bio.name = "Clean_Scan_Doc.pdf"
            await msg.reply_document(bio, caption="📃 <b>Clean CamScanner PDF Ready!</b>", parse_mode=ParseMode.HTML)
        await wm.delete()
        return

    # --- 7. Direct Video Link Auto-Detect ---
    media_url = is_supported_media_url(txt)
    if media_url:
        h = url_hash(media_url)
        await msg.reply_text(
            "🎬 <b>Video Link Mil Gaya!</b>\nFormat chuno:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("⚡ Fast MP4", callback_data=f"dl:fast:{h}"),
                    InlineKeyboardButton("🎬 HD MP4", callback_data=f"dl:hd:{h}"),
                ],
                [InlineKeyboardButton("🎵 Only MP3 Audio", callback_data=f"dl:mp3:{h}")],
            ]),
        )


# ================= GOOGLE SEO WEB PORTAL =================

async def web_home(request):
    posts_html, chans_html = "", ""
    if SEO_COLL is not None:
        async for doc in SEO_COLL.find().sort("ts", -1).limit(15):
            posts_html += f'<li><a href="/p/{doc["slug"]}">{html.escape(doc["title"])}</a> <small>({html.escape(doc.get("category", "Guide"))})</small></li>'
    if CHANNELS_COLL is not None:
        async for doc in CHANNELS_COLL.find().sort("subs", -1).limit(15):
            chans_html += f'<li><a href="/c/{doc["username"].lstrip("@")}">{html.escape(doc["title"])}</a> — {doc["subs"]} subs ({html.escape(doc["category"])})</li>'

    page = f"""<!DOCTYPE html><html lang="en"><head>
    <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>TG-SuperHub Pro — AI, Video Downloader, Govt Schemes & Channel Directory</title>
    <meta name="description" content="Free AI research, Govt scheme finder, Cyber-Cafe PDF tools, Video Downloader & Verified Telegram Channels Directory.">
    <style>body{{font-family:system-ui,sans-serif;max-width:800px;margin:30px auto;padding:0 16px;line-height:1.65;color:#111}}
    .btn{{display:inline-block;background:#0088cc;color:#fff;padding:12px 24px;border-radius:8px;text-decoration:none;font-weight:700}}
    .card{{background:#f5f7fa;padding:16px;border-radius:10px;margin:16px 0}}</style>
    </head><body>
    <h1>🚀 TG-SuperHub Pro Portal</h1>
    <p>All-in-One Video Downloader, AI Doubt Solver, Govt Schemes, Exam Tools & Verified Telegram Channels.</p>
    <p><a class="btn" href="https://t.me/{BOT_USERNAME}">📲 Open Telegram Bot</a></p>
    <div class="card"><h2>📡 Verified Telegram Channels</h2><ul>{chans_html or '<li>Submit your channel via bot!</li>'}</ul></div>
    <div class="card"><h2>📚 Latest AI Guides & Govt Schemes</h2><ul>{posts_html or '<li>Guides updating daily...</li>'}</ul></div>
    </body></html>"""
    return web.Response(text=page, content_type="text/html")


async def web_seo_post(request):
    slug = request.match_info["slug"]
    doc = await SEO_COLL.find_one({"slug": slug}) if SEO_COLL is not None else None
    if not doc:
        return web.Response(text="Not Found", status=404)
    title = html.escape(doc["title"])
    body = html.escape(doc["body"]).replace("\n", "<br>")
    page = f"""<!DOCTYPE html><html lang="en"><head>
    <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{title} | TG-SuperHub</title>
    <meta name="description" content="{html.escape(doc['body'][:155])}">
    <style>body{{font-family:system-ui,sans-serif;max-width:780px;margin:30px auto;padding:0 16px;line-height:1.7}}
    .btn{{display:inline-block;background:#0088cc;color:#fff;padding:12px 22px;border-radius:8px;text-decoration:none;font-weight:700}}</style>
    </head><body>
    <h1>{title}</h1><p>{body}</p><hr>
    <p><a class="btn" href="https://t.me/{BOT_USERNAME}">🚀 Use This Tool Free on Telegram</a></p>
    </body></html>"""
    return web.Response(text=page, content_type="text/html")


async def web_channel_page(request):
    uname = "@" + request.match_info["uname"].lower().lstrip("@")
    doc = await CHANNELS_COLL.find_one({"username": uname}) if CHANNELS_COLL is not None else None
    if not doc:
        return web.Response(text="Channel Not Found", status=404)
    title = html.escape(doc["title"])
    desc = html.escape(doc.get("desc") or f"Join {doc['title']} on Telegram")
    page = f"""<!DOCTYPE html><html lang="en"><head>
    <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{title} ({doc['display']}) — Telegram Channel</title>
    <meta name="description" content="{desc[:155]}">
    <style>body{{font-family:system-ui,sans-serif;max-width:720px;margin:40px auto;padding:0 16px;line-height:1.6}}
    .btn{{display:inline-block;background:#0088cc;color:#fff;padding:12px 22px;border-radius:8px;text-decoration:none;font-weight:700}}</style>
    </head><body>
    <h1>📡 {title}</h1>
    <p><b>Username:</b> {html.escape(doc['display'])} | <b>Subscribers:</b> {doc['subs']} | <b>Badge:</b> {html.escape(doc['trust'])}</p>
    <p>{desc}</p>
    <p><a class="btn" href="https://t.me/{uname.lstrip('@')}">📲 Join Telegram Channel</a></p>
    </body></html>"""
    return web.Response(text=page, content_type="text/html")


async def web_sitemap(request):
    urls = [f"<url><loc>{SITE_URL}/</loc></url>"]
    if SEO_COLL is not None:
        async for doc in SEO_COLL.find({}, {"slug": 1}).sort("ts", -1).limit(500):
            urls.append(f"<url><loc>{SITE_URL}/p/{doc['slug']}</loc></url>")
    if CHANNELS_COLL is not None:
        async for doc in CHANNELS_COLL.find({}, {"username": 1}).sort("ts", -1).limit(500):
            urls.append(f"<url><loc>{SITE_URL}/c/{doc['username'].lstrip('@')}</loc></url>")
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{"".join(urls)}</urlset>'
    return web.Response(text=xml, content_type="application/xml")


async def web_robots(request):
    return web.Response(text=f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n")


async def web_claim_reward(request):
    token = request.match_info["token"]
    if CLAIMS_COLL is None or USERS_COLL is None:
        return web.Response(text="Database Error", status=500)
    claim = await CLAIMS_COLL.find_one({"token": token, "used": False})
    if not claim:
        return web.Response(text="Link already used or expired!", status=400)
    await CLAIMS_COLL.update_one({"token": token}, {"$set": {"used": True}})
    uid = claim["user_id"]
    await USERS_COLL.update_one({"user_id": uid}, {"$inc": {"credits": 5}})
    if BOT_REF:
        try:
            await BOT_REF.send_message(uid, "🎉 <b>+5 Free Credits</b> aapke account me add ho gaye!", parse_mode=ParseMode.HTML)
        except Exception:
            pass
    return web.Response(
        text=f"<h2>✅ +5 Credits Added!</h2><p><a href='https://t.me/{BOT_USERNAME}'>Return to Telegram Bot</a></p>",
        content_type="text/html",
    )


# ================= MAIN =================

async def main():
    global BOT_USERNAME, BOT_REF
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN zaroori hai!")

    if YT_COOKIES:
        with open(COOKIES_PATH, "w", encoding="utf-8") as f:
            f.write(YT_COOKIES)

    await init_db()

    req = HTTPXRequest(connection_pool_size=256, read_timeout=60.0, write_timeout=60.0, connect_timeout=20.0, pool_timeout=60.0)
    app = ApplicationBuilder().token(BOT_TOKEN).request(req).concurrent_updates(True).build()
    BOT_REF = app.bot

    me = await app.bot.get_me()
    BOT_USERNAME = me.username

    app.add_handler(CommandHandler(["start", "menu", "help"], cmd_start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, message_router))

    web_app = web.Application()
    web_app.router.add_get("/", web_home)
    web_app.router.add_get("/p/{slug}", web_seo_post)
    web_app.router.add_get("/c/{uname}", web_channel_page)
    web_app.router.add_get("/sitemap.xml", web_sitemap)
    web_app.router.add_get("/robots.txt", web_robots)
    web_app.router.add_get("/claim/{token}", web_claim_reward)

    runner = web.AppRunner(web_app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    await web.TCPSite(runner, "0.0.0.0", port).start()

    await app.initialize()
    await app.start()
    await app.updater.start_polling(allowed_updates=["message", "callback_query"])
    logger.info(f"TG-SuperHub Pro @{BOT_USERNAME} Started!")

    try:
        await asyncio.Event().wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
