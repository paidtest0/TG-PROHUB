
import os
import gc
import re
import html
import json
import time
import secrets
import asyncio
import logging
from io import BytesIO
from aiohttp import web, ClientSession, ClientTimeout
from telegram import (
    Update,
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ParseMode, ChatAction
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

import i18n
import engines as eng

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("TGSuperHubBot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("OWNER_ID", "0").strip() or 0)
FORCE_SUB_CHANNEL = os.environ.get("FORCE_SUB_CHANNEL", "").strip()
UPI_ID = os.environ.get("UPI_ID", "yourupi@oksbi").strip()

PLANS = {
    "1m": {"label": "1 Month Pro", "days": 30, "price": 99},
    "3m": {"label": "3 Months Pro", "days": 90, "price": 249},
    "lt": {"label": "Lifetime VIP", "days": 3650, "price": 499},
}

# Strict 1 concurrent worker on Render Free 512MB so RAM NEVER fills up!
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "1"))
DL_SEMAPHORE = asyncio.Semaphore(MAX_WORKERS)
ACTIVE_USER_JOBS: set[int] = set()
WAITING_QUEUE_COUNT = 0

PENDING_INPUT: dict[int, dict] = {}
AI_HISTORY: dict[int, list[dict]] = {}
LAST_AI_OUTPUT: dict[int, tuple[str, str]] = {}
QUIZ_STATE: dict[int, dict] = {}
MERGE_BUF: dict[int, list[tuple[str, bytes]]] = {}

BOT_USERNAME = ""
BOT_REF = None


# ================= CLEAN NAVIGATION & SAFE HELPERS =================

def valid_site_url() -> str | None:
    u = (eng.SITE_URL or "").strip()
    return u if u.startswith(("http://", "https://")) else None


def extract_any_web_url(text: str) -> str | None:
    m = re.search(r"(https?://[^\s]+)", text or "")
    if not m:
        return None
    u = m.group(1)
    if "t.me/" in u.lower():
        return None
    return u


def step_kb(lang: str, back_cb: str, retry_cb: str | None = None) -> InlineKeyboardMarkup:
    rows = []
    top = []
    if retry_cb:
        top.append(InlineKeyboardButton("🔄 Do Another", callback_data=retry_cb))
    top.append(InlineKeyboardButton(i18n.tr(lang, "back"), callback_data=back_cb))
    rows.append(top)
    rows.append([
        InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main"),
        InlineKeyboardButton(i18n.tr(lang, "btn_sup"), callback_data="sup:ask"),
    ])
    return InlineKeyboardMarkup(rows)


def cancel_kb(lang: str, back_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(i18n.tr(lang, "back"), callback_data=back_cb),
        InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main"),
    ]])


async def safe_send(bot, uid: int, text: str, markup=None):
    try:
        return await bot.send_message(uid, text[:4090], parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
    except BadRequest:
        plain = re.sub(r"<[^>]+>", "", text)
        return await bot.send_message(uid, plain[:4090], reply_markup=markup, disable_web_page_preview=True)


async def safe_edit(target, text: str, markup=None, bot=None, uid: int | None = None):
    chat_id = uid or (target.chat_id if target else None)
    if target is None or getattr(target, "text", None) is None:
        if bot and chat_id:
            return await safe_send(bot, chat_id, text, markup)
        if target:
            return await target.reply_text(text[:4090], parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
        return None

    try:
        return await target.edit_message_text(text=text[:4090], parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
    except BadRequest as e:
        err_l = str(e).lower()
        if "message is not modified" in err_l:
            return target
        if "parse" in err_l or "entities" in err_l:
            try:
                plain = re.sub(r"<[^>]+>", "", text)
                return await target.edit_message_text(text=plain[:4090], reply_markup=markup, disable_web_page_preview=True)
            except Exception:
                pass
        if bot and chat_id:
            return await safe_send(bot, chat_id, text, markup)
    except Exception:
        if bot and chat_id:
            return await safe_send(bot, chat_id, text, markup)
    return None


async def check_force_sub_fast(bot, user_id: int) -> bool:
    if not FORCE_SUB_CHANNEL or user_id == OWNER_ID:
        return True
    if time.time() - eng.FSUB_CACHE.get(user_id, 0) < 300:
        return True
    try:
        chat_ref = int(FORCE_SUB_CHANNEL) if FORCE_SUB_CHANNEL.lstrip("-").isdigit() else FORCE_SUB_CHANNEL
        m = await bot.get_chat_member(chat_ref, user_id)
        if m.status in ("member", "administrator", "creator"):
            eng.FSUB_CACHE[user_id] = time.time()
            return True
        return False
    except Exception:
        return True


async def notify_owner_error(bot, uid: int, feature: str, tech_err: str):
    if not OWNER_ID or uid == OWNER_ID:
        return
    try:
        await bot.send_message(
            OWNER_ID,
            f"⚠️ <b>System Alert</b>\n• User: <code>{uid}</code>\n• Feature: <code>{feature}</code>\n• Error: <code>{html.escape(tech_err[:350])}</code>",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass


# ================= PROFESSIONAL UI BUILDERS =================

def build_lang_menu(is_first: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    txt = i18n.tr("hinglish", "choose_lang") if is_first else "🌐 <b>Language Settings</b>\n<i>Apni pasandida language select karein:</i>"
    kb = [
        [InlineKeyboardButton("🇮🇳 Hinglish", callback_data="lang:set:hinglish"), InlineKeyboardButton("🇮🇳 हिंदी (Hindi)", callback_data="lang:set:hindi")],
        [InlineKeyboardButton("🇬🇧 English", callback_data="lang:set:english"), InlineKeyboardButton("🇮🇳 मराठी", callback_data="lang:set:marathi")],
        [InlineKeyboardButton("🇮🇳 ગુજરાતી", callback_data="lang:set:gujarati"), InlineKeyboardButton("🇮🇳 தமிழ்", callback_data="lang:set:tamil")],
        [InlineKeyboardButton("🇮🇳 বাংলা", callback_data="lang:set:bengali")],
    ]
    if not is_first:
        kb.append([InlineKeyboardButton("◀️ Back to Profile", callback_data="hub:prof"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")])
    return txt, InlineKeyboardMarkup(kb)


def build_hub_menu(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    uid = user.get("user_id", 0)
    lang = user.get("lang") or "hinglish"
    pro = eng.is_pro(user, OWNER_ID)
    cred = "♾️ Unlimited" if pro else f"⚡ {user.get('credits', 0)} Credits"
    lang_badge = i18n.LANGUAGES.get(lang, "🇮🇳 Hinglish")
    site_u = valid_site_url()
    seo_btn = InlineKeyboardButton(i18n.tr(lang, "btn_seo"), url=site_u) if site_u else InlineKeyboardButton(i18n.tr(lang, "btn_seo"), callback_data="hub:seo_info")

    text = (
        f"{i18n.tr(lang, 'welcome_title')}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Account:</b> {html.escape(user.get('name') or 'Member')}\n"
        f"💳 <b>Status:</b> {'👑 PRO VIP' if pro else 'Standard Free'}  •  <b>{cred}</b>\n"
        f"⏱️ <b>DL Cooldown:</b> {'20s Fast' if pro else '60s Free'}  •  🌐 {lang_badge}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{i18n.tr(lang, 'home_hint')}"
    )
    kb = [
        [InlineKeyboardButton(i18n.tr(lang, "btn_dl"), callback_data="hub:dl"), InlineKeyboardButton(i18n.tr(lang, "btn_ai"), callback_data="hub:ai")],
        [InlineKeyboardButton(i18n.tr(lang, "btn_car"), callback_data="hub:car"), InlineKeyboardButton(i18n.tr(lang, "btn_cr"), callback_data="hub:cr")],
        [InlineKeyboardButton(i18n.tr(lang, "btn_fl"), callback_data="hub:fl"), seo_btn],
        [InlineKeyboardButton(i18n.tr(lang, "btn_pro"), callback_data="hub:pro"), InlineKeyboardButton(i18n.tr(lang, "btn_ref"), callback_data="hub:ref")],
        [InlineKeyboardButton(i18n.tr(lang, "btn_prof"), callback_data="hub:prof"), InlineKeyboardButton(i18n.tr(lang, "btn_sup"), callback_data="sup:ask")],
    ]
    if uid == OWNER_ID:
        kb.append([InlineKeyboardButton(i18n.tr(lang, "btn_own"), callback_data="hub:adm")])
    return text, InlineKeyboardMarkup(kb)


def build_pro_menu(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    disc = user.get("discount", 0)
    lines = [
        "💎 <b>PRO VIP MEMBERSHIP</b>",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "▸ Fast 20s Download Cooldown (vs 60s Free)",
        "▸ Unlimited HD Video, Song & File Downloads",
        "▸ Unlimited AI Chat, PDF Exports & Translator",
        "▸ Unlimited Custom Quizzes, ATS & Utility Tools",
        "",
        f"💳 <b>UPI ID:</b> <code>{html.escape(UPI_ID)}</code>",
    ]
    if disc > 0:
        lines.append(f"🎟️ <b>Active Coupon:</b> <code>{disc}% OFF</code>")
    kb = [[InlineKeyboardButton(f"👑 {p['label']} — ₹{max(1, int(p['price'] * (100 - disc) / 100))}", callback_data=f"pro:buy:{pid}")] for pid, p in PLANS.items()]
    kb.append([InlineKeyboardButton("🎟️ Apply Coupon", callback_data="pro:coup"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")])
    return "\n".join(lines), InlineKeyboardMarkup(kb)


# ================= FAST SPLIT DOWNLOADER (YT MULTI-QUALITY vs OTHER INSTANT ORG) =================

async def send_quality_picker(bot, uid: int, url: str, msg_obj=None):
    h = eng.url_hash(url)

    # 1. NON-YOUTUBE LINKS: INSTANT 0.05s MENU (Original Quality + MP3, Zero Scan Delay!)
    if not eng.is_youtube_url(url):
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎬 Original Quality (Fast)", callback_data=f"dl:do:{h}:org"), InlineKeyboardButton("🎵 MP3 Audio", callback_data=f"dl:do:{h}:mp3")],
            [InlineKeyboardButton("◀️ Back", callback_data="hub:dl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
        ])
        await safe_send(bot, uid, "⚡ <b>Media Link Ready</b>\nSelect format to download:", kb)
        return

    # 2. YOUTUBE LINKS: Scan & Show Multiple Qualities!
    loader_msg = await safe_send(bot, uid, "🔍 <b>Scanning YouTube Qualities...</b>\n<code>🟩🟩⬜⬜⬜⬜⬜⬜⬜⬜</code> <b>20%</b>")
    info, _ = await eng.inspect_youtube_qualities(url)

    if not info:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚡ 480p Fast", callback_data=f"dl:do:{h}:480"), InlineKeyboardButton("🎬 720p HD", callback_data=f"dl:do:{h}:720")],
            [InlineKeyboardButton("🎬 360p Lite", callback_data=f"dl:do:{h}:360"), InlineKeyboardButton("🎵 MP3 Audio", callback_data=f"dl:do:{h}:mp3")],
            [InlineKeyboardButton("🖼️ HD Thumbnail", callback_data=f"dl:do:{h}:thumb")],
            [InlineKeyboardButton("◀️ Back", callback_data="hub:dl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
        ])
        await safe_edit(loader_msg, "🎬 <b>YouTube Link Ready</b>\nSelect format:", kb, bot=bot, uid=uid)
        return

    eng.FORMAT_STORE[h] = info
    if len(eng.FORMAT_STORE) > 2000:
        eng.FORMAT_STORE.pop(next(iter(eng.FORMAT_STORE)))

    kb_rows, row = [], []
    for ch in info["choices"]:
        sz_mb = ch["size"] / (1024 * 1024) if ch["size"] else 0
        sz_txt = f" ({sz_mb:.0f}MB)" if sz_mb > 0 else ""
        link_tag = " 🔗" if sz_mb > 28 else ""
        row.append(InlineKeyboardButton(f"🎬 {ch['height']}p{sz_txt}{link_tag}", callback_data=f"dl:do:{h}:{ch['height']}"))
        if len(row) == 2:
            kb_rows.append(row)
            row = []
    if row:
        kb_rows.append(row)

    if not info["choices"]:
        kb_rows.append([InlineKeyboardButton("⚡ 480p Fast", callback_data=f"dl:do:{h}:480"), InlineKeyboardButton("🎬 720p HD", callback_data=f"dl:do:{h}:720")])

    kb_rows.append([InlineKeyboardButton("🎵 MP3 Audio", callback_data=f"dl:do:{h}:mp3"), InlineKeyboardButton("🖼️ HD Thumbnail", callback_data=f"dl:do:{h}:thumb")])
    kb_rows.append([InlineKeyboardButton("◀️ Back", callback_data="hub:dl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")])

    dur_s = f"⏱️ Duration: {int(info['dur'])//60}:{int(info['dur'])%60:02d}\n" if info["dur"] else ""
    await safe_edit(loader_msg, f"🎬 <b>{html.escape(info['title'][:85])}</b>\n{dur_s}\n👇 <b>Select YouTube Quality:</b>", InlineKeyboardMarkup(kb_rows), bot=bot, uid=uid)


async def _deliver_fast_api_media(bot, chat_id: int, status_mid: int, url: str, choice: str, fkb, cache_key: str) -> bool:
    """Delivers via fast APIs (fxtwitter / tikwm / Facebook HD / Insta video) using ~2MB RAM."""
    fb = await eng.fetch_fast_social_api(url)
    if not fb:
        return False

    title = fb.get("title") or "Media"
    if fb.get("image_url") and not fb.get("video_url"):
        try:
            await bot.send_photo(chat_id, fb["image_url"], caption=f"🖼️ <b>{html.escape(title[:75])}</b>\n@{BOT_USERNAME}", parse_mode=ParseMode.HTML, reply_markup=fkb)
            await bot.delete_message(chat_id, status_mid)
            return True
        except Exception:
            pass

    if choice == "mp3" and fb.get("audio_url"):
        try:
            await bot.send_audio(chat_id, fb["audio_url"], title=title[:55], caption=f"🎵 @{BOT_USERNAME}", reply_markup=fkb)
            await bot.delete_message(chat_id, status_mid)
            return True
        except Exception:
            pass

    v_url = fb.get("video_url")
    if v_url and choice != "mp3":
        cap = f"⚡ <b>{html.escape(title[:80])}</b>\n@{BOT_USERNAME}"
        # 1. Try Telegram direct CDN fetch (0 MB Render RAM!)
        try:
            sent = await bot.send_video(chat_id, v_url, caption=cap, parse_mode=ParseMode.HTML, supports_streaming=True, reply_markup=fkb)
            if eng.CACHE_COLL is not None and sent.video:
                await eng.CACHE_COLL.update_one({"cache_key": cache_key}, {"$set": {"cache_key": cache_key, "file_id": sent.video.file_id, "title": title, "ts": time.time()}}, upsert=True)
            await bot.delete_message(chat_id, status_mid)
            return True
        except Exception:
            pass

        # 2. Stream in 64KB chunks to disk (max 28MB, <1MB RAM!)
        tmp_p = f"/tmp/fb_{secrets.token_hex(5)}.mp4"
        try:
            if await eng.stream_url_to_file(v_url, tmp_p, max_mb=28):
                with open(tmp_p, "rb") as f:
                    sent = await bot.send_video(chat_id, f, caption=cap, parse_mode=ParseMode.HTML, supports_streaming=True, reply_markup=fkb)
                if eng.CACHE_COLL is not None and sent.video:
                    await eng.CACHE_COLL.update_one({"cache_key": cache_key}, {"$set": {"cache_key": cache_key, "file_id": sent.video.file_id, "title": title, "ts": time.time()}}, upsert=True)
                await bot.delete_message(chat_id, status_mid)
                return True
        except Exception:
            pass
        finally:
            try:
                os.remove(tmp_p)
            except Exception:
                pass

        # 3. >28MB -> Instant Direct HD Button (0MB RAM!)
        await bot.edit_message_text(
            chat_id=chat_id, message_id=status_mid,
            text=f"⚡ <b>{html.escape(title[:75])}</b>\n\n📦 High-speed HD link ready! Tap below to download directly:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📥 Download Original HD", url=v_url)], [InlineKeyboardButton("◀️ Back", callback_data="hub:dl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]),
        )
        return True
    return False


async def run_video_download(bot, chat_id: int, status_mid: int, url: str, choice: str, user_id: int, lang: str):
    global WAITING_QUEUE_COUNT
    norm = eng.normalize_url(url)
    cache_key = f"{norm}::{choice}"
    fkb = step_kb(lang, "hub:dl", "dl:vid")

    try:
        # 1. Instant MongoDB Cache
        if eng.CACHE_COLL is not None and choice != "thumb":
            cached = await eng.CACHE_COLL.find_one({"cache_key": cache_key})
            if cached and cached.get("file_id"):
                eng.STATS["cache_hits"] += 1
                eng.STATS["downloads"] += 1
                eng.record_dl_time(user_id)
                cap = f"⚡ <b>{html.escape(cached.get('title', 'Media')[:80])}</b>\n@{BOT_USERNAME}"
                try:
                    if choice == "mp3":
                        await bot.send_audio(chat_id, cached["file_id"], caption=cap, parse_mode=ParseMode.HTML, reply_markup=fkb)
                    else:
                        await bot.send_video(chat_id, cached["file_id"], caption=cap, parse_mode=ParseMode.HTML, supports_streaming=True, reply_markup=fkb)
                    await bot.delete_message(chat_id, status_mid)
                    return
                except Exception:
                    pass

        WAITING_QUEUE_COUNT += 1
        pos = WAITING_QUEUE_COUNT
        if pos > 1:
            try:
                await bot.edit_message_text(chat_id=chat_id, message_id=status_mid, text=f"⏳ <b>Queue Position: #{pos}</b>\n<code>▰▱▱▱▱▱▱▱▱▱</code> Starting soon...", parse_mode=ParseMode.HTML)
            except Exception:
                pass

        async with DL_SEMAPHORE:
            WAITING_QUEUE_COUNT = max(0, WAITING_QUEUE_COUNT - 1)
            info = eng.FORMAT_STORE.get(eng.url_hash(url)) or {}
            title = info.get("title") or "Media"

            if choice == "thumb":
                thumb = info.get("thumb")
                if not thumb and eng.is_youtube_url(url):
                    vid = eng.extract_yt_id(url)
                    if vid:
                        thumb = f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg"
                if thumb:
                    try:
                        await bot.send_photo(chat_id, thumb, caption=f"🖼️ <b>{html.escape(title[:75])}</b>\n@{BOT_USERNAME}", parse_mode=ParseMode.HTML, reply_markup=fkb)
                        await bot.delete_message(chat_id, status_mid)
                        eng.record_dl_time(user_id)
                        return
                    except Exception:
                        pass

            # 2. For Non-YouTube: Try Ultra-Fast Direct Social API FIRST (<1s, ~2MB RAM!)
            if not eng.is_youtube_url(url):
                if await _deliver_fast_api_media(bot, chat_id, status_mid, url, choice, fkb, cache_key):
                    eng.STATS["downloads"] += 1
                    eng.record_dl_time(user_id)
                    await eng.update_user_field(user_id, {}, inc={"total_dl": 1})
                    return

            # 3. For YouTube: Check direct progressive URL (<28MB) or Direct Link (>28MB)
            direct_url = None
            if choice.isdigit():
                for ch in info.get("choices", []):
                    if ch["height"] == int(choice) and ch.get("url"):
                        if ch["size"] == 0 or ch["size"] < 27 * 1024 * 1024:
                            direct_url = ch["url"]
                        else:
                            eng.record_dl_time(user_id)
                            await bot.edit_message_text(
                                chat_id=chat_id, message_id=status_mid,
                                text=f"📦 <b>{choice}p HD Stream Ready!</b>\nFile size is large — tap below for instant full-speed download:",
                                parse_mode=ParseMode.HTML,
                                reply_markup=InlineKeyboardMarkup([
                                    [InlineKeyboardButton("📥 Direct Fast Download", url=ch["url"])],
                                    [InlineKeyboardButton(i18n.tr(lang, "back"), callback_data="hub:dl"), InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                                ]),
                            )
                            return

            cap = f"✅ <b>{html.escape(title[:80])}</b>\n@{BOT_USERNAME}"
            if direct_url:
                try:
                    sent = await bot.send_video(chat_id, direct_url, caption=cap, parse_mode=ParseMode.HTML, supports_streaming=True, reply_markup=fkb)
                    eng.STATS["downloads"] += 1
                    eng.record_dl_time(user_id)
                    if eng.CACHE_COLL is not None and sent.video:
                        await eng.CACHE_COLL.update_one({"cache_key": cache_key}, {"$set": {"cache_key": cache_key, "file_id": sent.video.file_id, "title": title, "ts": time.time()}}, upsert=True)
                    await bot.delete_message(chat_id, status_mid)
                    return
                except Exception:
                    pass

            # 4. Low-RAM yt-dlp with Live Progress Bar
            async def on_dl_progress(pct: float, sz: str, spd: str, eta: str):
                filled = max(1, min(10, int(pct // 10)))
                bar = "🟩" * filled + "⬜" * (10 - filled)
                try:
                    await bot.edit_message_text(
                        chat_id=chat_id, message_id=status_mid,
                        text=(
                            f"⚡ <b>DOWNLOADING MEDIA</b>\n"
                            f"🎬 <b>{html.escape(title[:50])}</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"<code>{bar}</code> <b>{pct:.0f}%</b>\n"
                            f"📦 Size: <code>{html.escape(sz)}</code>  •  🚀 Speed: <code>{html.escape(spd)}</code>\n"
                            f"⏳ ETA: <code>{html.escape(eta)}</code>"
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass

            await on_dl_progress(10, "Connecting", "Fast", "00:05")
            h_val = int(choice) if choice.isdigit() else None
            out_prefix = f"/tmp/tgdl_{user_id}_{int(time.time())}"
            file_path, reason = await eng.download_with_progress(url, h_val, choice == "mp3", out_prefix, progress_cb=on_dl_progress)

            if file_path and os.path.exists(file_path):
                try:
                    try:
                        await bot.edit_message_text(
                            chat_id=chat_id, message_id=status_mid,
                            text="📤 <b>UPLOADING TO TELEGRAM...</b>\n<code>🟩🟩🟩🟩🟩🟩🟩🟩🟩⬜</code> <b>95%</b>",
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass
                    await bot.send_chat_action(chat_id, ChatAction.UPLOAD_VIDEO if choice != "mp3" else ChatAction.UPLOAD_AUDIO)
                    with open(file_path, "rb") as f:
                        if choice == "mp3":
                            sent = await bot.send_audio(chat_id, f, title=title[:60], caption=cap, parse_mode=ParseMode.HTML, reply_markup=fkb)
                            fid = sent.audio.file_id if sent.audio else None
                        else:
                            sent = await bot.send_video(chat_id, f, caption=cap, parse_mode=ParseMode.HTML, supports_streaming=True, reply_markup=fkb)
                            fid = sent.video.file_id if sent.video else None
                    eng.STATS["downloads"] += 1
                    eng.record_dl_time(user_id)
                    if eng.CACHE_COLL is not None and fid:
                        await eng.CACHE_COLL.update_one({"cache_key": cache_key}, {"$set": {"cache_key": cache_key, "file_id": fid, "title": title, "ts": time.time()}}, upsert=True)
                    await eng.update_user_field(user_id, {}, inc={"total_dl": 1})
                    await bot.delete_message(chat_id, status_mid)
                finally:
                    try:
                        os.remove(file_path)
                    except Exception:
                        pass
            else:
                # 5. Final Invidious / Web Mirror Clean Fallback (Zero Errors!)
                if eng.is_youtube_url(url):
                    inv = await eng.fetch_youtube_invidious_fallback(url)
                    if inv and inv.get("choices"):
                        best_u = inv["choices"][0]["url"]
                        eng.record_dl_time(user_id)
                        await bot.edit_message_text(
                            chat_id=chat_id, message_id=status_mid,
                            text=f"⚡ <b>{html.escape(inv['title'][:75])}</b>\n\nHigh-speed stream ready! Tap below to download directly:",
                            parse_mode=ParseMode.HTML,
                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📥 Direct Fast Download", url=best_u)], [InlineKeyboardButton("◀️ Back", callback_data="hub:dl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]),
                        )
                        return

                await notify_owner_error(bot, user_id, f"Downloader ({choice})", f"{url} -> {reason}")
                msg_note = (
                    "📦 File 28MB se badi hai — niche Fast Web Downloader se direct full HD me download karein:"
                    if reason == "TOO_LARGE"
                    else "⚡ Is link par security lock hai — niche Fast Web Downloader se 1-tap me download karein:"
                )
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=status_mid,
                    text=f"⚡ <b>FAST WEB DOWNLOADER READY</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n{msg_note}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🌐 Open Fast Web Downloader", url="https://cobalt.tools/")],
                        [InlineKeyboardButton("🔄 Try Another Link", callback_data="dl:vid"), InlineKeyboardButton(i18n.tr(lang, "back"), callback_data="hub:dl")],
                        [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                    ]),
                )
    finally:
        ACTIVE_USER_JOBS.discard(user_id)
        gc.collect()


# ================= COMMANDS =================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return
    uid = user.id
    PENDING_INPUT.pop(uid, None)
    AI_HISTORY.pop(uid, None)
    QUIZ_STATE.pop(uid, None)
    MERGE_BUF.pop(uid, None)

    ref_by = 0
    if context.args and context.args[0].startswith("ref_"):
        try:
            ref_by = int(context.args[0].split("_")[1])
        except Exception:
            pass

    u, is_new = await eng.sync_user_from_db(uid, user.first_name or "", user.username or "", ref_by)
    if is_new and ref_by and ref_by != uid:
        try:
            await context.bot.send_message(ref_by, f"🎉 <b>Referral Bonus:</b> {html.escape(user.first_name or 'New Member')} joined via your link (+10 Credits).", parse_mode=ParseMode.HTML)
        except Exception:
            pass

    if not await check_force_sub_fast(context.bot, uid):
        ch_url = f"https://t.me/{FORCE_SUB_CHANNEL.lstrip('@')}"
        await safe_send(
            context.bot, uid,
            "🔒 <b>Channel Verification Required</b>\n\nPlease join our official channel to continue:",
            InlineKeyboardMarkup([[InlineKeyboardButton("📢 Join Official Channel", url=ch_url)], [InlineKeyboardButton("✅ Verify Membership", callback_data="fsub:check")]]),
        )
        return

    if not u.get("lang"):
        txt, mk = build_lang_menu(is_first=True)
        await safe_send(context.bot, uid, txt, mk)
        return

    text, mk = build_hub_menu(u)
    await safe_send(context.bot, uid, text, mk)


async def cmd_shortcut(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return
    uid = user.id
    u = eng.get_cached_user(uid, user.first_name or "")
    lang = u.get("lang") or "hinglish"
    cmd = update.message.text.split()[0].lstrip("/").lower()

    if cmd == "ai":
        PENDING_INPUT[uid] = {"action": "ai:chat"}
        await safe_send(context.bot, uid, "🤖 <b>AI Assistant — Chat Mode</b>\n\nSend any question, photo, or PDF document:", InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data="hub:ai"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]))
    elif cmd == "dl":
        await safe_send(context.bot, uid, "🎬 <b>Media Downloader</b>\n\nPaste any video link or select an option:", InlineKeyboardMarkup([[InlineKeyboardButton("🎵 Song Search", callback_data="dl:sng"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]))
    elif cmd == "quiz":
        PENDING_INPUT[uid] = {"action": "qz:topic"}
        await safe_send(context.bot, uid, "🎯 <b>Custom Quiz Builder</b>\n\nEnter topic name (e.g. <code>SSC Maths, Polity, Python</code>):", cancel_kb(lang, "hub:car"))
    elif cmd == "tools":
        await safe_send(context.bot, uid, "🧰 <b>Utility Tools</b>\n\nSelect a tool:", InlineKeyboardMarkup([[InlineKeyboardButton("🗜️ 50KB Photo", callback_data="fl:kb:50"), InlineKeyboardButton("🎙️ Text to Voice", callback_data="fl:tts")], [InlineKeyboardButton("◀️ All Tools", callback_data="hub:fl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]))
    elif cmd == "support":
        PENDING_INPUT[uid] = {"action": "sup:send"}
        await safe_send(context.bot, uid, "🆘 <b>Support Desk</b>\n\nDescribe your issue or attach a screenshot:", cancel_kb(lang, "hub:main"))


# ================= CALLBACK HANDLER =================

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return

    uid = query.from_user.id
    data = query.data or ""
    u = eng.get_cached_user(uid, query.from_user.first_name or "")
    lang = u.get("lang") or "hinglish"
    bot = context.bot

    instant_ack_skip = data.startswith("qz:ans:") or data == "fsub:check"
    if not instant_ack_skip:
        try:
            await query.answer()
        except Exception:
            pass

    try:
        if data.startswith(("hub:", "lang:", "esc:menu", "esc:list")) or data in ("ai:pdf", "fl:merge_go"):
            if data != "hub:main":
                PENDING_INPUT.pop(uid, None)

        if data.startswith("lang:set:"):
            chosen_lang = data.split(":")[2]
            await eng.update_user_field(uid, {"lang": chosen_lang})
            text, mk = build_hub_menu(u)
            await safe_edit(query.message, text, mk, bot=bot, uid=uid)
            return

        if data == "hub:lang":
            txt, mk = build_lang_menu(is_first=False)
            await safe_edit(query.message, txt, mk, bot=bot, uid=uid)
            return

        if data == "hub:seo_info":
            await safe_edit(query.message, "🌐 <b>Web Portal</b>\n\nSet <code>RENDER_EXTERNAL_URL</code> in Render to enable direct web portal links.", cancel_kb(lang, "hub:main"), bot=bot, uid=uid)
            return

        if data == "fsub:check":
            ok_sub = await check_force_sub_fast(bot, uid)
            try:
                await query.answer("✅ Verified!" if ok_sub else "❌ Please join the channel first.", show_alert=not ok_sub)
            except Exception:
                pass
            if ok_sub:
                text, mk = build_hub_menu(u)
                await safe_edit(query.message, text, mk, bot=bot, uid=uid)
            return

        if data == "hub:main":
            PENDING_INPUT.pop(uid, None)
            AI_HISTORY.pop(uid, None)
            QUIZ_STATE.pop(uid, None)
            MERGE_BUF.pop(uid, None)
            text, mk = build_hub_menu(u)
            await safe_edit(query.message, text, mk, bot=bot, uid=uid)
            return

        if data == "hub:prof":
            pro = eng.is_pro(u, OWNER_ID)
            exp = time.strftime("%d-%b-%Y", time.localtime(u.get("pro_until", 0))) if pro and uid != OWNER_ID else ("Owner" if uid == OWNER_ID else "Free")
            await safe_edit(
                query.message,
                f"👤 <b>ACCOUNT PROFILE</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Name:</b> {html.escape(u.get('name') or 'Member')}\n"
                f"• <b>User ID:</b> <code>{uid}</code>\n"
                f"• <b>Language:</b> {i18n.LANGUAGES.get(lang, lang)}\n"
                f"• <b>Plan:</b> {'👑 PRO VIP (20s Wait)' if pro else 'Standard Free (60s Wait)'} ({exp})\n"
                f"• <b>Credits:</b> {'♾️ Unlimited' if pro else u.get('credits', 0)}\n"
                f"• <b>Downloads:</b> {u.get('total_dl', 0)}  |  <b>Referrals:</b> {u.get('referrals', 0)}",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🌐 Change Language", callback_data="hub:lang"), InlineKeyboardButton("💎 Upgrade Pro", callback_data="hub:pro")],
                    [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
                bot=bot, uid=uid,
            )
            return

        # --- Support ---
        if data == "sup:ask":
            PENDING_INPUT[uid] = {"action": "sup:send"}
            await safe_edit(query.message, "🆘 <b>SUPPORT DESK</b>\n\nSend your message, feedback, or screenshot below. Our admin team will respond directly here:", cancel_kb(lang, "hub:main"), bot=bot, uid=uid)
            return

        if data.startswith("sup:rep:") and uid == OWNER_ID:
            t_uid = int(data.split(":")[2])
            PENDING_INPUT[uid] = {"action": "adm:reply_user", "target_uid": t_uid}
            await safe_edit(query.message, f"💬 Send reply for User <code>{t_uid}</code>:", cancel_kb(lang, "hub:adm"), bot=bot, uid=uid)
            return

        # --- Download Studio ---
        if data == "hub:dl":
            pro = eng.is_pro(u, OWNER_ID)
            cd_txt = "⚡ 20s Cooldown (PRO)" if pro else "⏱️ 60s Cooldown (Free) • 💎 20s (Pro)"
            await safe_edit(
                query.message,
                f"🎬 <b>MEDIA DOWNLOAD STUDIO</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"▸ <b>YouTube:</b> Multiple Qualities (1080p/720p/480p/360p/MP3)\n"
                f"▸ <b>Insta, FB, TikTok, X, Pinterest, Reddit:</b> Instant Original Quality & MP3\n"
                f"▸ <b>Song Search, Video-to-MP3 & Direct File Upload</b>\n"
                f"▸ <b>Cooldown:</b> <code>{cd_txt}</code>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎥 Video / Reel Link", callback_data="dl:vid"), InlineKeyboardButton("🎵 Song Search (MP3)", callback_data="dl:sng")],
                    [InlineKeyboardButton("🎧 Video to MP3", callback_data="dl:v2a"), InlineKeyboardButton("🖼️ HD Thumbnail", callback_data="dl:th")],
                    [InlineKeyboardButton("🔗 Direct File URL", callback_data="dl:dir"), InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
                bot=bot, uid=uid,
            )
            return

        if data in ("dl:vid", "dl:sng", "dl:th", "dl:dir", "dl:v2a"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "dl:vid": "🎥 <b>Video / Reel / Photo Downloader</b>\n\nPaste link from Instagram, TikTok, X, Facebook, Pinterest, Reddit or YouTube:",
                "dl:sng": "🎵 <b>Music Search</b>\n\nEnter song name (e.g. <code>Kesariya Arijit Singh</code>):",
                "dl:th": "🖼️ <b>HD Thumbnail Grabber</b>\n\nPaste any video or post link:",
                "dl:dir": "🔗 <b>Direct URL Uploader</b>\n\nPaste a direct <code>.mp4 / .pdf / .mp3 / .zip</code> link (max 28MB):",
                "dl:v2a": "🎧 <b>Video to MP3 Extractor</b>\n\nUpload or forward any video file (max 20MB):",
            }
            await safe_edit(query.message, prompts[data], cancel_kb(lang, "hub:dl"), bot=bot, uid=uid)
            return

        if data.startswith("dl:do:"):
            _, _, h, choice = data.split(":", 3)
            url = eng.URL_STORE.get(h)
            if not url:
                await safe_edit(query.message, "❌ Session expired. Please paste the link again.", step_kb(lang, "hub:dl", "dl:vid"), bot=bot, uid=uid)
                return
            if uid in ACTIVE_USER_JOBS:
                await safe_edit(query.message, "⏳ One download is already in progress. Please wait a moment.", cancel_kb(lang, "hub:dl"), bot=bot, uid=uid)
                return

            pro = eng.is_pro(u, OWNER_ID)
            rem_cd = eng.check_dl_cooldown(uid, pro, OWNER_ID)
            if rem_cd > 0:
                await safe_edit(
                    query.message,
                    f"⏳ <b>DOWNLOAD COOLDOWN ACTIVE</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"Please wait <b>{rem_cd} seconds</b> before starting your next download.\n\n"
                    f"• Free Plan Wait: <code>60 seconds</code>\n"
                    f"• 💎 Pro VIP Wait: <code>20 seconds</code>",
                    InlineKeyboardMarkup([
                        [InlineKeyboardButton(f"🔄 Retry ({rem_cd}s)", callback_data=data), InlineKeyboardButton("💎 Upgrade Pro (20s)", callback_data="hub:pro")],
                        [InlineKeyboardButton("◀️ Back", callback_data="hub:dl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
                    ]),
                    bot=bot, uid=uid,
                )
                return

            ok, rem = await eng.consume_credit(uid, OWNER_ID, 1)
            if not ok:
                await safe_edit(query.message, i18n.tr(lang, "no_credits"), step_kb(lang, "hub:dl", "hub:pro"), bot=bot, uid=uid)
                return

            ACTIVE_USER_JOBS.add(uid)
            m = await safe_edit(
                query.message,
                f"⚡ <b>INITIALIZING ENGINE ({choice.upper()})</b>\n<code>🟩⬜⬜⬜⬜⬜⬜⬜⬜⬜</code> <b>10%</b>\nCredits remaining: <b>{rem}</b>",
                bot=bot, uid=uid,
            )
            mid = m.message_id if hasattr(m, "message_id") else query.message.message_id
            asyncio.create_task(run_video_download(bot, uid, mid, url, choice, uid, lang))
            return

        # --- AI Assistant ---
        if data == "hub:ai":
            await safe_edit(
                query.message,
                "🤖 <b>AI ASSISTANT STUDIO</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "▸ <b>Continuous Chat:</b> Ask follow-up questions with full context & PDF export\n"
                "▸ <b>Photo Doubt Solver & PDF Summarizer</b>\n"
                "▸ <b>Letter/App PDF, Translator, Viral Hooks & Scam Scanner</b>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("💬 Start AI Chat", callback_data="ai:chat"), InlineKeyboardButton("📸 Photo Doubt Solver", callback_data="ai:doubt")],
                    [InlineKeyboardButton("📄 PDF Summarizer", callback_data="ai:pdfsum"), InlineKeyboardButton("✉️ Letter / App PDF", callback_data="ai:letter")],
                    [InlineKeyboardButton("🌐 Translator", callback_data="ai:trans"), InlineKeyboardButton("✍️ Viral Hooks", callback_data="ai:writer")],
                    [InlineKeyboardButton("🛡️ Scam Link X-Ray", callback_data="ai:scam"), InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
                bot=bot, uid=uid,
            )
            return

        if data == "ai:chat":
            PENDING_INPUT[uid] = {"action": "ai:chat"}
            AI_HISTORY[uid] = []
            await safe_edit(
                query.message,
                f"🤖 <b>AI Chat Mode Active</b> ({i18n.LANGUAGES.get(lang, lang)})\n\nSend any question, photo, or PDF document below:",
                InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back to AI Studio", callback_data="hub:ai"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]),
                bot=bot, uid=uid,
            )
            return

        if data == "ai:pdf":
            last = LAST_AI_OUTPUT.get(uid)
            if not last:
                await safe_edit(query.message, "❌ No recent AI response found to export.", step_kb(lang, "hub:ai"), bot=bot, uid=uid)
                return
            pdf_bytes = await asyncio.to_thread(eng._make_clean_text_pdf, last[0], last[1])
            bio = BytesIO(pdf_bytes); bio.name = "AI_Notes.pdf"
            await bot.send_document(uid, bio, caption="📄 <b>Clean AI Notes PDF</b>", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:ai"))
            return

        if data in ("ai:doubt", "ai:pdfsum", "ai:letter", "ai:trans", "ai:writer", "ai:scam"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "ai:doubt": "📸 <b>Photo Doubt Solver</b>\n\nSend a clear photo of any question:",
                "ai:pdfsum": "📄 <b>PDF Summarizer</b>\n\nUpload your PDF document below:",
                "ai:letter": "✉️ <b>Formal Letter & PDF Writer</b>\n\nEnter topic (e.g. <code>2 days sick leave application</code>):",
                "ai:trans": "🌐 <b>Pro Translator</b>\n\nSend text & target language (e.g. <code>Translate to Marathi: Good morning</code>):",
                "ai:writer": "✍️ <b>Viral Caption & Hooks</b>\n\nEnter your post or video topic:",
                "ai:scam": "🛡️ <b>Scam Link X-Ray</b>\n\nPaste any URL (https://...) to scan for safety:",
            }
            await safe_edit(query.message, prompts[data], cancel_kb(lang, "hub:ai"), bot=bot, uid=uid)
            return

        # --- Study, Custom Quiz & Career ---
        if data == "hub:car":
            await safe_edit(
                query.message,
                "🎓 <b>STUDY & CAREER SUITE</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "▸ <b>Custom Quiz:</b> Choose Topic, Question Count (5–20) & Difficulty\n"
                "▸ <b>Flashcards, Interview Prep, Govt Schemes & ATS Resume</b>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎯 Custom Quiz Builder", callback_data="car:quiz"), InlineKeyboardButton("🃏 AI Flashcards", callback_data="car:flash")],
                    [InlineKeyboardButton("🏛️ Govt Scheme Finder", callback_data="car:scheme"), InlineKeyboardButton("📄 ATS Resume Check", callback_data="car:ats")],
                    [InlineKeyboardButton("🗣️ Interview Coach", callback_data="car:int"), InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
                bot=bot, uid=uid,
            )
            return

        if data == "car:quiz":
            PENDING_INPUT[uid] = {"action": "qz:topic"}
            await safe_edit(query.message, "🎯 <b>Custom Quiz Builder (Step 1/3)</b>\n\nEnter topic name (e.g. <code>SSC Maths, Indian Polity, Python</code>):", cancel_kb(lang, "hub:car"), bot=bot, uid=uid)
            return

        if data.startswith("qz:cnt:"):
            cnt = int(data.split(":")[2])
            qdata = QUIZ_STATE.get(uid, {})
            qdata["count"] = cnt
            QUIZ_STATE[uid] = qdata
            await safe_edit(
                query.message,
                f"🎯 <b>Select Difficulty (Step 3/3)</b>\n\n• Topic: <b>{html.escape(qdata.get('topic', ''))}</b>\n• Questions: <b>{cnt}</b>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🟢 Easy", callback_data="qz:dif:Easy"), InlineKeyboardButton("🟡 Medium", callback_data="qz:dif:Medium")],
                    [InlineKeyboardButton("🔴 Hard (Exam)", callback_data="qz:dif:Hard"), InlineKeyboardButton("◀️ Back", callback_data="car:quiz")],
                    [InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
                ]),
                bot=bot, uid=uid,
            )
            return

        if data.startswith("qz:dif:"):
            diff = data.split(":")[2]
            qdata = QUIZ_STATE.get(uid, {})
            topic, cnt = qdata.get("topic", "GK"), qdata.get("count", 5)
            ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
            if not ok:
                await safe_edit(query.message, i18n.tr(lang, "no_credits"), step_kb(lang, "hub:car", "hub:pro"), bot=bot, uid=uid)
                return
            await safe_edit(query.message, f"⚡ <b>Generating {cnt} {diff} Questions...</b>\n<code>🟩🟩🟩🟩⬜⬜⬜⬜⬜⬜</code>", bot=bot, uid=uid)
            raw, ok_ai, _ = await eng.ask_ai(
                f'Create {cnt} {diff}-level MCQs on "{topic}". {i18n.ai_lang_instruction(lang)} '
                f'Return ONLY valid JSON array: [{{"q":"question","opts":["A","B","C","D"],"ans":0,"exp":"short explanation"}}]'
            )
            if not ok_ai:
                await notify_owner_error(bot, uid, "Quiz AI", raw)
                await safe_edit(query.message, i18n.tr(lang, "err_friendly"), step_kb(lang, "hub:car", "car:quiz"), bot=bot, uid=uid)
                return
            try:
                qs = json.loads(re.sub(r"```json|```", "", raw).strip())
                QUIZ_STATE[uid] = {"topic": topic, "questions": qs, "score": 0, "wrong": []}
                q0 = qs[0]
                kb = [[InlineKeyboardButton(f"{chr(65+i)}. {opt[:42]}", callback_data=f"qz:ans:0:{i}:{q0['ans']}")] for i, opt in enumerate(q0["opts"][:4])]
                kb.append([InlineKeyboardButton("◀️ Back", callback_data="car:quiz"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")])
                await safe_edit(query.message, f"🎯 <b>Q1/{len(qs)} ({diff})</b>\n\n{html.escape(q0['q'])}", InlineKeyboardMarkup(kb), bot=bot, uid=uid)
            except Exception as e:
                await notify_owner_error(bot, uid, "Quiz Parse", str(e))
                await safe_edit(query.message, i18n.tr(lang, "err_friendly"), step_kb(lang, "hub:car", "car:quiz"), bot=bot, uid=uid)
            return

        if data.startswith("qz:ans:"):
            _, idx_s, chosen_s, corr_s = data.split(":")
            idx, chosen, corr = int(idx_s), int(chosen_s), int(corr_s)
            qstate = QUIZ_STATE.get(uid)
            if not qstate or idx >= len(qstate["questions"]):
                try:
                    await query.answer("Quiz session expired.", show_alert=True)
                except Exception:
                    pass
                return
            qitem = qstate["questions"][idx]
            if chosen == corr:
                qstate["score"] += 1
                try:
                    await query.answer("✅ Correct!")
                except Exception:
                    pass
            else:
                qstate["wrong"].append(f"Q{idx+1}: {qitem['q']}\n✅ Answer: {qitem['opts'][corr]}")
                try:
                    await query.answer(f"❌ Wrong! Answer: {qitem['opts'][corr]}", show_alert=True)
                except Exception:
                    pass

            next_idx = idx + 1
            if next_idx < len(qstate["questions"]):
                nq = qstate["questions"][next_idx]
                kb = [[InlineKeyboardButton(f"{chr(65+i)}. {opt[:42]}", callback_data=f"qz:ans:{next_idx}:{i}:{nq['ans']}")] for i, opt in enumerate(nq["opts"][:4])]
                kb.append([InlineKeyboardButton("◀️ Back", callback_data="car:quiz"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")])
                await safe_edit(query.message, f"🎯 <b>Q{next_idx+1}/{len(qstate['questions'])}</b>\n\n{html.escape(nq['q'])}\n\n<i>Previous: {html.escape(qitem.get('exp', ''))}</i>", InlineKeyboardMarkup(kb), bot=bot, uid=uid)
            else:
                tot, sc = len(qstate["questions"]), qstate["score"]
                wrong_txt = "\n\n".join(qstate["wrong"][:6]) or "🎉 100% Accuracy — All answers correct!"
                LAST_AI_OUTPUT[uid] = (f"Quiz: {qstate.get('topic', 'Study')}", "\n\n".join(f"Q{i+1}: {x['q']}\nAns: {x['opts'][x['ans']]}" for i, x in enumerate(qstate["questions"])))
                QUIZ_STATE.pop(uid, None)
                await safe_edit(
                    query.message,
                    f"🏆 <b>QUIZ SUMMARY</b>\nScore: <b>{sc} / {tot}</b>\n\n<b>Review:</b>\n{html.escape(wrong_txt[:1800])}",
                    InlineKeyboardMarkup([
                        [InlineKeyboardButton("📄 Export Quiz PDF", callback_data="ai:pdf"), InlineKeyboardButton("🔄 New Quiz", callback_data="car:quiz")],
                        [InlineKeyboardButton("◀️ Back", callback_data="hub:car"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
                    ]),
                    bot=bot, uid=uid,
                )
            return

        if data in ("car:scheme", "car:ats", "car:flash", "car:int"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "car:scheme": "🏛️ <b>Govt Scheme Finder</b>\n\nEnter your details (e.g. <code>Age 24, UP, Small Business or Student</code>):",
                "car:ats": "📄 <b>ATS Resume Checker</b>\n\nUpload your Resume PDF or paste resume text:",
                "car:flash": "🃏 <b>Rapid Revision Flashcards</b>\n\nEnter chapter or topic name:",
                "car:int": "🗣️ <b>Interview Coach</b>\n\nEnter target job role (e.g. <code>Python Developer Fresher</code>):",
            }
            await safe_edit(query.message, prompts[data], cancel_kb(lang, "hub:car"), bot=bot, uid=uid)
            return

        # --- Creator & Ad-Escrow ---
        if data == "hub:cr":
            await safe_edit(
                query.message,
                "📡 <b>CREATOR & ESCROW SUITE</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "▸ Google + Telegram Channel Directory\n"
                "▸ Bio SEO Optimizer & Viral Post Formatter\n"
                "▸ Verified Safe Ad-Escrow Deal Rooms",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ List Channel (SEO)", callback_data="cr:add"), InlineKeyboardButton("🔍 Find Channels", callback_data="cr:find")],
                    [InlineKeyboardButton("📡 Bio SEO Fixer", callback_data="cr:seo"), InlineKeyboardButton("✨ Post Formatter", callback_data="cr:postfmt")],
                    [InlineKeyboardButton("🤝 Safe Ad-Escrow", callback_data="esc:menu"), InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
                bot=bot, uid=uid,
            )
            return

        if data in ("cr:add", "cr:find", "cr:seo", "cr:postfmt"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "cr:add": "➕ Send <code>@ChannelUsername | Category</code> (e.g. <code>@MyTech | Tech</code>):",
                "cr:find": "🔍 Enter niche/keyword to search channels:",
                "cr:seo": "📡 Send your Channel Topic & current Bio for SEO optimization:",
                "cr:postfmt": "✨ Paste your draft text to format into a structured Telegram post:",
            }
            await safe_edit(query.message, prompts[data], cancel_kb(lang, "hub:cr"), bot=bot, uid=uid)
            return

        if data == "esc:menu":
            await safe_edit(
                query.message,
                "🤝 <b>SAFE AD-ESCROW DESK</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "1. Buyer initiates deal (Seller ID + Channel + Amount)\n"
                "2. Seller accepts ➔ Buyer locks payment with Admin\n"
                "3. Ad posted ➔ Payment safely released",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Start New Deal", callback_data="esc:new"), InlineKeyboardButton("📋 My Deals", callback_data="esc:list")],
                    [InlineKeyboardButton("◀️ Back", callback_data="hub:cr"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
                ]),
                bot=bot, uid=uid,
            )
            return

        if data == "esc:new":
            PENDING_INPUT[uid] = {"action": "esc:seller"}
            await safe_edit(query.message, "🤝 <b>New Ad Deal (Step 1/3)</b>\n\nEnter Seller's numeric User ID (available in Seller's Profile):", cancel_kb(lang, "esc:menu"), bot=bot, uid=uid)
            return

        if data == "esc:list":
            if not await eng.ensure_db():
                await safe_edit(query.message, i18n.tr(lang, "err_friendly"), step_kb(lang, "esc:menu"), bot=bot, uid=uid)
                return
            kb = [[InlineKeyboardButton(f"#{d['deal_id']} • ₹{d['amount']} • {d['status']}", callback_data=f"esc:v:{d['deal_id']}")] async for d in eng.ESCROW_COLL.find({"$or": [{"buyer_id": uid}, {"seller_id": uid}]}).sort("ts", -1).limit(8)]
            if not kb:
                kb.append([InlineKeyboardButton("➕ Start New Deal", callback_data="esc:new")])
            kb.append([InlineKeyboardButton("◀️ Back", callback_data="esc:menu"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")])
            await safe_edit(query.message, "📋 <b>YOUR AD-ESCROW DEALS</b>", InlineKeyboardMarkup(kb), bot=bot, uid=uid)
            return

        if data.startswith("esc:v:"):
            did = data.split(":")[2]
            d = await eng.ESCROW_COLL.find_one({"deal_id": did}) if eng.ESCROW_COLL is not None else None
            if not d:
                await safe_edit(query.message, "❌ Deal not found.", step_kb(lang, "esc:list"), bot=bot, uid=uid)
                return
            kb = []
            if d["status"] == "PENDING_SELLER" and uid == d["seller_id"]:
                kb.append([InlineKeyboardButton("✅ Accept Deal", callback_data=f"esc:acc:{did}"), InlineKeyboardButton("❌ Decline", callback_data=f"esc:dec:{did}")])
            elif d["status"] == "ACCEPTED" and uid == d["buyer_id"]:
                kb.append([InlineKeyboardButton("💳 Upload Payment Proof", callback_data=f"esc:pay:{did}")])
            elif d["status"] == "LOCKED" and uid == d["seller_id"]:
                kb.append([InlineKeyboardButton("📢 Mark Ad Posted", callback_data=f"esc:post:{did}")])
            elif d["status"] in ("LOCKED", "AD_POSTED") and uid == d["buyer_id"]:
                kb.append([InlineKeyboardButton("✅ Release Funds", callback_data=f"esc:rel:{did}"), InlineKeyboardButton("⚠️ Dispute", callback_data=f"esc:disp:{did}")])
            kb.append([InlineKeyboardButton("◀️ Back", callback_data="esc:list"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")])
            await safe_edit(query.message, f"🤝 <b>DEAL #{did}</b>\n• Status: <b>{d['status']}</b>\n• Channel: <code>{html.escape(d['channel'])}</code>\n• Amount: <b>₹{d['amount']}</b>", InlineKeyboardMarkup(kb), bot=bot, uid=uid)
            return

        if data.startswith("esc:acc:") or data.startswith("esc:dec:"):
            _, act, did = data.split(":")
            d = await eng.ESCROW_COLL.find_one({"deal_id": did}) if eng.ESCROW_COLL is not None else None
            if d:
                new_st = "ACCEPTED" if act == "acc" else "CANCELLED"
                await eng.ESCROW_COLL.update_one({"deal_id": did}, {"$set": {"status": new_st}})
                await safe_edit(query.message, f"✅ Deal #{did} updated: <b>{new_st}</b>", step_kb(lang, "esc:list"), bot=bot, uid=uid)
                try:
                    await bot.send_message(d["buyer_id"], f"🤝 Deal <b>#{did}</b> is now <b>{new_st}</b>. Check 'My Deals'.", parse_mode=ParseMode.HTML)
                except Exception:
                    pass
            return

        if data.startswith("esc:pay:"):
            did = data.split(":")[2]
            PENDING_INPUT[uid] = {"action": "esc:proof", "deal_id": did}
            await safe_edit(query.message, f"💳 <b>Deal #{did} Payment</b>\nPay to UPI <code>{html.escape(UPI_ID)}</code> and upload screenshot:", cancel_kb(lang, f"esc:v:{did}"), bot=bot, uid=uid)
            return

        if data.startswith("esc:lock:") and uid == OWNER_ID:
            did = data.split(":")[2]
            d = await eng.ESCROW_COLL.find_one({"deal_id": did}) if eng.ESCROW_COLL is not None else None
            if d:
                await eng.ESCROW_COLL.update_one({"deal_id": did}, {"$set": {"status": "LOCKED"}})
                await safe_edit(query.message, f"🔒 Deal #{did} Funds LOCKED!", bot=bot, uid=uid)
                for t in (d["buyer_id"], d["seller_id"]):
                    try:
                        await bot.send_message(t, f"🔒 <b>Deal #{did} Payment Locked!</b> Seller may now publish the ad.", parse_mode=ParseMode.HTML)
                    except Exception:
                        pass
            return

        if data.startswith("esc:post:"):
            did = data.split(":")[2]
            d = await eng.ESCROW_COLL.find_one({"deal_id": did}) if eng.ESCROW_COLL is not None else None
            if d:
                await eng.ESCROW_COLL.update_one({"deal_id": did}, {"$set": {"status": "AD_POSTED"}})
                await safe_edit(query.message, "📢 Buyer notified!", step_kb(lang, "esc:list"), bot=bot, uid=uid)
                try:
                    await bot.send_message(d["buyer_id"], f"📢 Seller posted the ad for Deal <b>#{did}</b>. Verify & release funds in 'My Deals'.", parse_mode=ParseMode.HTML)
                except Exception:
                    pass
            return

        if data.startswith("esc:rel:") or data.startswith("esc:disp:"):
            _, act, did = data.split(":")
            d = await eng.ESCROW_COLL.find_one({"deal_id": did}) if eng.ESCROW_COLL is not None else None
            if d:
                new_st = "RELEASED" if act == "rel" else "DISPUTED"
                await eng.ESCROW_COLL.update_one({"deal_id": did}, {"$set": {"status": new_st}})
                await safe_edit(query.message, f"✅ Deal #{did} marked <b>{new_st}</b>.", step_kb(lang, "esc:list"), bot=bot, uid=uid)
                if OWNER_ID:
                    await bot.send_message(OWNER_ID, f"💰 <b>ESCROW {new_st}: #{did}</b> (₹{d['amount']})\nBuyer: <code>{d['buyer_id']}</code> | Seller: <code>{d['seller_id']}</code>", parse_mode=ParseMode.HTML)
            return

        # --- 10 Utility Tools ---
        if data == "hub:fl":
            await safe_edit(
                query.message,
                "🧰 <b>UTILITY & DOCUMENT STUDIO</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\nSelect a tool:",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🗜️ 20KB Photo", callback_data="fl:kb:20"), InlineKeyboardButton("🗜️ 50KB Photo", callback_data="fl:kb:50")],
                    [InlineKeyboardButton("🗜️ Custom KB", callback_data="fl:kbcust"), InlineKeyboardButton("🪪 Passport A4 PDF", callback_data="fl:pass")],
                    [InlineKeyboardButton("📃 CamScanner PDF", callback_data="fl:scan"), InlineKeyboardButton("📚 Merge Photos/PDF", callback_data="fl:merge")],
                    [InlineKeyboardButton("✂️ Split PDF Pages", callback_data="fl:split"), InlineKeyboardButton("🔐 Lock PDF Pass", callback_data="fl:lock")],
                    [InlineKeyboardButton("🔄 Img ➔ JPG+PDF", callback_data="fl:imgconv"), InlineKeyboardButton("📲 QR Code Maker", callback_data="fl:qr")],
                    [InlineKeyboardButton("🎙️ Text to Voice", callback_data="fl:tts"), InlineKeyboardButton("📝 Text to PDF", callback_data="fl:tpdf")],
                    [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
                bot=bot, uid=uid,
            )
            return

        if data.startswith("fl:kb:"):
            kb_val = int(data.split(":")[2])
            PENDING_INPUT[uid] = {"action": "fl:kb_img", "target_kb": kb_val}
            await safe_edit(query.message, f"🗜️ Send your <b>Photo</b> to compress strictly under <b>{kb_val} KB</b>:", cancel_kb(lang, "hub:fl"), bot=bot, uid=uid)
            return

        if data == "fl:kbcust":
            PENDING_INPUT[uid] = {"action": "fl:kb_ask"}
            await safe_edit(query.message, "🔢 Enter target size in KB (e.g. <code>35</code>):", cancel_kb(lang, "hub:fl"), bot=bot, uid=uid)
            return

        if data == "fl:merge":
            MERGE_BUF[uid] = []
            PENDING_INPUT[uid] = {"action": "fl:merge_collect"}
            await safe_edit(query.message, "📚 <b>PDF / Photo Merger</b>\n\nSend Photos or PDFs one by one, then tap <b>Create Merged PDF</b>:", InlineKeyboardMarkup([[InlineKeyboardButton("📑 Create Merged PDF", callback_data="fl:merge_go")], [InlineKeyboardButton("◀️ Back", callback_data="hub:fl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]), bot=bot, uid=uid)
            return

        if data == "fl:merge_go":
            items = MERGE_BUF.pop(uid, [])
            PENDING_INPUT.pop(uid, None)
            if not items:
                await safe_edit(query.message, "❌ Please send at least 1 Photo or PDF first.", step_kb(lang, "hub:fl", "fl:merge"), bot=bot, uid=uid)
                return
            await safe_edit(query.message, "📑 <b>Merging files...</b>", bot=bot, uid=uid)
            pdf_bytes = await asyncio.to_thread(eng._merge_items_to_pdf, items)
            bio = BytesIO(pdf_bytes); bio.name = "Merged.pdf"
            await bot.send_document(uid, bio, caption=f"✅ Merged <b>{len(items)}</b> files.", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "fl:merge"))
            return

        if data in ("fl:pass", "fl:scan", "fl:split", "fl:lock", "fl:imgconv", "fl:qr", "fl:tts", "fl:tpdf"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "fl:pass": "🪪 Send 1 straight <b>Photo</b> to generate a 12-photo A4 Passport PDF:",
                "fl:scan": "📃 Send a document <b>Photo</b> to generate a crisp B&W PDF:",
                "fl:split": "✂️ Send a <b>PDF</b> with page range in caption (e.g. <code>1-3</code>):",
                "fl:lock": "🔐 Send a <b>PDF</b> with your desired password in caption:",
                "fl:imgconv": "🔄 Send any <b>Image (PNG/WEBP)</b> to get JPG + PDF:",
                "fl:qr": "📲 Send any <b>URL, Text, or UPI ID</b> to generate an HD QR Code:",
                "fl:tts": "🎙️ Send any <b>Hindi or English text</b> to generate studio MP3 audio:",
                "fl:tpdf": "📝 Send your text to generate a clean formatted PDF:",
            }
            await safe_edit(query.message, prompts[data], cancel_kb(lang, "hub:fl"), bot=bot, uid=uid)
            return

        # --- Pro & Refer ---
        if data == "hub:ref":
            ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
            kb_rows = []
            if eng.SHORTENER_API and eng.CLAIMS_COLL is not None:
                kb_rows.append([InlineKeyboardButton("⚡ Claim +5 Free Credits", callback_data="pro:free")])
            kb_rows.append([InlineKeyboardButton("🏠 Home", callback_data="hub:main")])
            await safe_edit(query.message, f"🎁 <b>REFER & EARN CREDITS</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n• Total Referrals: <b>{u.get('referrals', 0)}</b>\n• Bonus: <b>+10 Credits per friend</b>\n\n🔗 <b>Your Invite Link:</b>\n<code>{ref_link}</code>", InlineKeyboardMarkup(kb_rows), bot=bot, uid=uid)
            return

        if data == "pro:free":
            slink = await eng.create_shortener_reward_link(uid)
            if slink:
                await safe_edit(query.message, "🎁 Open the link below to verify & claim +5 Credits:", InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Claim +5 Credits", url=slink)], [InlineKeyboardButton("◀️ Back", callback_data="hub:ref"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]), bot=bot, uid=uid)
            return

        if data == "hub:pro":
            text, mk = build_pro_menu(u)
            await safe_edit(query.message, text, mk, bot=bot, uid=uid)
            return

        if data == "pro:coup":
            PENDING_INPUT[uid] = {"action": "apply_coupon"}
            await safe_edit(query.message, "🎟️ Enter your <b>Coupon Code</b> (e.g. <code>SAVE50</code>):", cancel_kb(lang, "hub:pro"), bot=bot, uid=uid)
            return

        if data.startswith("pro:buy:"):
            pid = data.split(":")[2]
            pinfo = PLANS.get(pid)
            if not pinfo:
                return
            final_p = max(1, int(pinfo["price"] * (100 - u.get("discount", 0)) / 100))
            PENDING_INPUT[uid] = {"action": "pay_proof", "plan": pid, "amount": final_p}
            await safe_edit(query.message, f"💳 <b>{pinfo['label']} — ₹{final_p}</b>\n\nUPI ID: <code>{html.escape(UPI_ID)}</code>\n\nPay ₹{final_p} and send your <b>Screenshot / UTR</b> here:", cancel_kb(lang, "hub:pro"), bot=bot, uid=uid)
            return

        # --- ADMIN CONTROL PANEL ---
        if data == "hub:adm" and uid == OWNER_ID:
            tot_u = await eng.USERS_COLL.count_documents({}) if eng.USERS_COLL is not None else len(eng.USER_RAM_CACHE)
            tot_c = await eng.CACHE_COLL.count_documents({}) if eng.CACHE_COLL is not None else 0
            db_stat = "🟢 Connected" if eng.DB is not None else "🔴 Disconnected"
            await safe_edit(
                query.message,
                f"⚙️ <b>ADMIN CONTROL PANEL</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Database:</b> {db_stat}\n• <b>Users:</b> {tot_u}  |  <b>Cached Media:</b> {tot_c}\n"
                f"• <b>YT Cookies:</b> {'🟢 Loaded' if os.path.exists(eng.COOKIES_PATH) else '🟡 Not Set'}\n"
                f"• <b>Stats:</b> DL={eng.STATS['downloads']} (Hits: {eng.STATS['cache_hits']}) | AI={eng.STATS['ai_queries']}",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🩺 System Diagnostics", callback_data="adm:test"), InlineKeyboardButton("🍪 Upload YT Cookies", callback_data="adm:cookies")],
                    [InlineKeyboardButton("🗑️ Clear YT Cookies", callback_data="adm:delcook"), InlineKeyboardButton("📢 Broadcast All", callback_data="adm:bc")],
                    [InlineKeyboardButton("🎟️ Create Coupon", callback_data="adm:coup"), InlineKeyboardButton("👑 Grant Pro / Credits", callback_data="adm:grant")],
                    [InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
                ]),
                bot=bot, uid=uid,
            )
            return

        if data == "adm:delcook" and uid == OWNER_ID:
            if os.path.exists(eng.COOKIES_PATH):
                try:
                    os.remove(eng.COOKIES_PATH)
                except Exception:
                    pass
            if await eng.ensure_db():
                await eng.SETTINGS_COLL.delete_one({"_id": "yt_cookies"})
            await safe_edit(query.message, "🗑️ <b>YouTube Cookies Cleared!</b>", InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data="hub:adm")], [InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]), bot=bot, uid=uid)
            return

        if data == "adm:test" and uid == OWNER_ID:
            await safe_edit(query.message, "🩺 <b>Running System Diagnostics...</b>", bot=bot, uid=uid)
            db_ok = await eng.ensure_db()
            if db_ok and eng.CLIENT is not None:
                try:
                    await eng.CLIENT.admin.command("ping")
                except Exception as pe:
                    db_ok = False
                    eng.DB_LAST_ERROR = str(pe)
            gem_st, groq_st = await eng.test_ai_providers()
            yt_p = await asyncio.create_subprocess_exec("yt-dlp", "--version", stdout=asyncio.subprocess.PIPE)
            yt_o, _ = await yt_p.communicate()
            yt_v = yt_o.decode().strip() if yt_o else "Missing"
            await safe_edit(
                query.message,
                f"🩺 <b>SYSTEM DIAGNOSTICS REPORT</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>MongoDB:</b> {'🟢 Ping OK' if db_ok else '🔴 ' + html.escape(eng.DB_LAST_ERROR[:100])}\n"
                f"• <b>Gemini AI:</b> {html.escape(gem_st)}\n"
                f"• <b>Groq AI:</b> {html.escape(groq_st)}\n"
                f"• <b>yt-dlp:</b> <code>{html.escape(yt_v)}</code> | Cookies: {'🟢 Valid' if os.path.exists(eng.COOKIES_PATH) else '🟡 Not Set'}",
                InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Re-Test", callback_data="adm:test"), InlineKeyboardButton("◀️ Back", callback_data="hub:adm")], [InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]),
                bot=bot, uid=uid,
            )
            return

        if data == "adm:cookies" and uid == OWNER_ID:
            PENDING_INPUT[uid] = {"action": "adm:cookies"}
            await safe_edit(query.message, "🍪 Upload your <code>cookies.txt</code> <b>FILE</b> (Note: Text paste mat karein kyunki 4096 char limit se kat jata hai):", cancel_kb(lang, "hub:adm"), bot=bot, uid=uid)
            return

        if data in ("adm:bc", "adm:coup", "adm:grant") and uid == OWNER_ID:
            PENDING_INPUT[uid] = {"action": data}
            msgs = {
                "adm:bc": "📢 Send broadcast message (text, photo, or video):",
                "adm:coup": "🎟️ Format: <code>CODE | DISCOUNT_PERCENT</code> (e.g. <code>SAVE50 | 50</code>):",
                "adm:grant": "👑 Format: <code>USER_ID</code> (30d Pro) or <code>USER_ID | CREDITS</code>:",
            }
            await safe_edit(query.message, msgs[data], cancel_kb(lang, "hub:adm"), bot=bot, uid=uid)
            return

        if data.startswith("payok:") and uid == OWNER_ID:
            _, t_uid_s, pid = data.split(":")
            t_uid = int(t_uid_s)
            days = PLANS.get(pid, {}).get("days", 30)
            await eng.update_user_field(t_uid, {"pro_until": time.time() + days * 86400, "discount": 0})
            await safe_edit(query.message, f"✅ User <code>{t_uid}</code> upgraded to <b>{PLANS.get(pid, {}).get('label', 'Pro')}</b>!", bot=bot, uid=uid)
            try:
                await bot.send_message(t_uid, f"🎉 <b>Pro Pass Activated!</b> Your <b>{PLANS.get(pid, {}).get('label', 'Pro')}</b> is now active (20s fast download cooldown).", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Open Studio", callback_data="hub:main")]]))
            except Exception:
                pass
            return

        if data.startswith("payno:") and uid == OWNER_ID:
            t_uid = int(data.split(":")[1])
            await safe_edit(query.message, f"❌ Payment rejected for <code>{t_uid}</code>.", bot=bot, uid=uid)
            try:
                await bot.send_message(t_uid, "❌ Payment could not be verified. Please submit a valid UTR or screenshot.")
            except Exception:
                pass
            return

        text, mk = build_hub_menu(u)
        await safe_edit(query.message, text, mk, bot=bot, uid=uid)

    except Exception as e:
        logger.error(f"Callback error ({data}): {e}", exc_info=e)
        await notify_owner_error(bot, uid, f"Button:{data}", str(e))
        text, mk = build_hub_menu(u)
        await safe_send(bot, uid, text, mk)


# ================= MESSAGE ROUTER =================

async def message_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    uid = user.id
    txt = (msg.text or msg.caption or "").strip()

    if not await check_force_sub_fast(context.bot, uid):
        await cmd_start(update, context)
        return

    u, _ = await eng.sync_user_from_db(uid, user.first_name or "", user.username or "")
    lang = u.get("lang") or "hinglish"
    state = PENDING_INPUT.get(uid)

    # --- 1. Support ---
    if state and state["action"] == "sup:send":
        PENDING_INPUT.pop(uid, None)
        if OWNER_ID:
            await msg.forward(OWNER_ID)
            await context.bot.send_message(
                OWNER_ID,
                f"🆘 <b>SUPPORT TICKET</b>\nFrom: {html.escape(user.first_name or '')} (<code>{uid}</code>)",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💬 Reply to User", callback_data=f"sup:rep:{uid}")]]),
            )
        await msg.reply_text("✅ Your message has been forwarded to Support. You will receive a reply here shortly.", reply_markup=step_kb(lang, "hub:main"))
        return

    if state and state["action"] == "adm:reply_user" and uid == OWNER_ID:
        t_uid = state["target_uid"]
        PENDING_INPUT.pop(uid, None)
        try:
            await context.bot.send_message(t_uid, f"💬 <b>Support Response:</b>\n\n{html.escape(txt)}", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:main"))
            await msg.reply_text(f"✅ Reply delivered to <code>{t_uid}</code>.", parse_mode=ParseMode.HTML)
        except Exception as e:
            await msg.reply_text(f"❌ Delivery failed: {e}")
        return

    # --- 2. AI Chat / Doubt / PDF Summarizer ---
    if state and state["action"] in ("ai:chat", "ai:doubt", "ai:pdfsum"):
        act = state["action"]
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:ai", "hub:pro"))
            return

        wm = await msg.reply_text("🤖 <b>Analyzing & preparing response...</b>", parse_mode=ParseMode.HTML)
        await context.bot.send_chat_action(uid, ChatAction.TYPING)

        img_bytes, prompt_txt = None, txt
        if msg.photo:
            img_bytes = bytes(await (await msg.photo[-1].get_file()).download_as_bytearray())
            prompt_txt = txt or "Solve or explain this image clearly step-by-step."
        elif msg.document and (msg.document.file_name or "").lower().endswith(".pdf"):
            pdf_txt = await asyncio.to_thread(eng._extract_pdf_text, bytes(await (await msg.document.get_file()).download_as_bytearray()))
            prompt_txt = f"{txt or 'Summarize this PDF clearly with key bullet points:'}\n\n{pdf_txt}"

        if not prompt_txt:
            await safe_edit(wm, "❌ Please send text, a photo, or a PDF.", cancel_kb(lang, "hub:ai"), bot=context.bot, uid=uid)
            return

        hist = AI_HISTORY.setdefault(uid, []) if act == "ai:chat" else None
        ans_raw, ok_ai, _ = await eng.ask_ai(prompt_txt, image_bytes=img_bytes, history=hist, system_hint=i18n.ai_lang_instruction(lang))
        if not ok_ai:
            await notify_owner_error(context.bot, uid, act, ans_raw)
            await safe_edit(wm, i18n.tr(lang, "err_friendly"), step_kb(lang, "hub:ai", act), bot=context.bot, uid=uid)
            return

        if act == "ai:chat":
            hist.append({"role": "user", "text": prompt_txt[:1000]})
            hist.append({"role": "model", "text": ans_raw[:1500]})
            if len(hist) > 10:
                AI_HISTORY[uid] = hist[-10:]
        else:
            PENDING_INPUT.pop(uid, None)

        LAST_AI_OUTPUT[uid] = (prompt_txt[:60], ans_raw)
        clean_html = i18n.format_ai_html(ans_raw)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📄 Export PDF", callback_data="ai:pdf"), InlineKeyboardButton("◀️ Back to AI Studio", callback_data="hub:ai")],
            [InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
        ])
        if len(clean_html) > 3800:
            await safe_edit(wm, clean_html[:3800] + "\n\n<i>Full response available in PDF below.</i>", kb, bot=context.bot, uid=uid)
        else:
            await safe_edit(wm, clean_html, kb, bot=context.bot, uid=uid)
        return

    # --- 3. Custom Quiz Step 1 ---
    if state and state["action"] == "qz:topic" and txt:
        PENDING_INPUT.pop(uid, None)
        QUIZ_STATE[uid] = {"topic": txt[:80]}
        await msg.reply_text(
            f"🎯 <b>Topic: {html.escape(txt[:60])}</b>\n\nSelect number of questions (Step 2/3):",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("5 Qs", callback_data="qz:cnt:5"), InlineKeyboardButton("10 Qs", callback_data="qz:cnt:10"),
                 InlineKeyboardButton("15 Qs", callback_data="qz:cnt:15"), InlineKeyboardButton("20 Qs", callback_data="qz:cnt:20")],
                [InlineKeyboardButton("◀️ Back", callback_data="car:quiz"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
            ]),
        )
        return

    # --- 4. Ad-Escrow Wizard ---
    if state and state["action"] == "esc:seller":
        if not txt.isdigit():
            await msg.reply_text("❌ Please enter a valid numeric User ID:", reply_markup=cancel_kb(lang, "esc:menu"))
            return
        PENDING_INPUT[uid] = {"action": "esc:channel", "seller_id": int(txt)}
        await msg.reply_text("📡 <b>Step 2/3:</b> Enter Target Channel (e.g. <code>@TargetChannel</code>):", parse_mode=ParseMode.HTML, reply_markup=cancel_kb(lang, "esc:new"))
        return

    if state and state["action"] == "esc:channel" and txt:
        PENDING_INPUT[uid] = {"action": "esc:amount", "seller_id": state["seller_id"], "channel": txt}
        await msg.reply_text("💰 <b>Step 3/3:</b> Enter Deal Amount in ₹ (e.g. <code>500</code>):", parse_mode=ParseMode.HTML, reply_markup=cancel_kb(lang, "esc:new"))
        return

    if state and state["action"] == "esc:amount":
        if not txt.isdigit():
            await msg.reply_text("❌ Please enter amount in numbers only:")
            return
        if not await eng.ensure_db():
            await msg.reply_text(i18n.tr(lang, "err_friendly"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "esc:menu"))
            return
        did = f"DEAL{secrets.token_hex(2).upper()}"
        deal_doc = {"deal_id": did, "buyer_id": uid, "seller_id": state["seller_id"], "channel": state["channel"], "amount": int(txt), "status": "PENDING_SELLER", "ts": time.time()}
        await eng.ESCROW_COLL.insert_one(deal_doc)
        PENDING_INPUT.pop(uid, None)
        await msg.reply_text(f"✅ Deal <b>#{did}</b> created! Seller has been notified.", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "esc:menu"))
        try:
            await context.bot.send_message(
                deal_doc["seller_id"],
                f"🤝 <b>NEW AD-ESCROW DEAL #{did}</b>\n• Channel: <code>{html.escape(deal_doc['channel'])}</code>\n• Amount: <b>₹{deal_doc['amount']}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Accept Deal", callback_data=f"esc:acc:{did}"), InlineKeyboardButton("❌ Decline", callback_data=f"esc:dec:{did}")]]),
            )
        except Exception:
            pass
        return

    if state and state["action"] == "esc:proof":
        did = state["deal_id"]
        PENDING_INPUT.pop(uid, None)
        if OWNER_ID:
            await msg.forward(OWNER_ID)
            await context.bot.send_message(OWNER_ID, f"🔒 <b>ESCROW PROOF (#{did})</b>\nBuyer: <code>{uid}</code>", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔒 Lock Funds", callback_data=f"esc:lock:{did}")]]))
        await msg.reply_text("✅ Payment proof submitted to Admin for verification.", reply_markup=step_kb(lang, "esc:list"))
        return

    # --- 5. Payment & Coupons & Owner Actions ---
    if state and state["action"] == "pay_proof":
        pid, amt = state["plan"], state["amount"]
        PENDING_INPUT.pop(uid, None)
        if OWNER_ID:
            await msg.forward(OWNER_ID)
            await context.bot.send_message(OWNER_ID, f"💳 <b>PRO PASS REQUEST</b>\nUser: <code>{uid}</code> | Plan: <b>{pid}</b> (₹{amt})", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve Pro", callback_data=f"payok:{uid}:{pid}"), InlineKeyboardButton("❌ Reject", callback_data=f"payno:{uid}")]]))
        await msg.reply_text("✅ Payment proof sent to Admin. Activation takes 2–5 minutes.", reply_markup=step_kb(lang, "hub:pro"))
        return

    if state and state["action"] == "apply_coupon" and txt:
        if not await eng.ensure_db():
            await msg.reply_text(i18n.tr(lang, "err_friendly"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:pro"))
            return
        c = await eng.COUPONS_COLL.find_one({"code": txt.upper().strip()})
        if not c:
            await msg.reply_text("❌ Invalid Coupon Code.", reply_markup=step_kb(lang, "hub:pro", "pro:coup"))
            return
        PENDING_INPUT.pop(uid, None)
        await eng.update_user_field(uid, {"discount": c["discount"]})
        text, mk = build_pro_menu(u)
        await msg.reply_text(f"🎉 Coupon applied ({c['discount']}% OFF)!\n\n{text}", parse_mode=ParseMode.HTML, reply_markup=mk)
        return

    if state and uid == OWNER_ID:
        if state["action"] == "adm:cookies":
            if msg.document:
                c_txt = (await (await msg.document.get_file()).download_as_bytearray()).decode("utf-8", errors="ignore")
            else:
                c_txt = txt
            cleaned = eng.clean_and_validate_cookies(c_txt)
            if not cleaned:
                await msg.reply_text(
                    "❌ <b>Cookies incomplete ya invalid format me hain!</b>\n"
                    "(Telegram me text paste karne par 4096 character limit se aadha kat jata hai.)\n\n"
                    "Kripya <code>cookies.txt</code> <b>FILE</b> upload karein ya Render ke <code>YT_COOKIES</code> me dalein.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=cancel_kb(lang, "hub:adm"),
                )
                return
            with open(eng.COOKIES_PATH, "w", encoding="utf-8") as f:
                f.write(cleaned)
            if await eng.ensure_db():
                await eng.SETTINGS_COLL.replace_one({"_id": "yt_cookies"}, {"_id": "yt_cookies", "content": cleaned}, upsert=True)
            PENDING_INPUT.pop(uid, None)
            await msg.reply_text("✅ <b>Valid Netscape YouTube Cookies Saved Permanently!</b>", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:adm"))
            return

        if state["action"] == "adm:bc":
            PENDING_INPUT.pop(uid, None)
            if not await eng.ensure_db():
                return
            st = await msg.reply_text("📢 Broadcasting...")
            ok_c, fail_c = 0, 0
            async for udoc in eng.USERS_COLL.find({}, {"user_id": 1}):
                try:
                    await msg.copy(udoc["user_id"])
                    ok_c += 1
                    await asyncio.sleep(0.05)
                except RetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except Exception:
                    fail_c += 1
            await st.edit_text(f"✅ Broadcast Complete! Sent: {ok_c} | Failed: {fail_c}", reply_markup=step_kb(lang, "hub:adm"))
            return

        if state["action"] == "adm:coup" and "|" in txt:
            code, pct_s = txt.split("|", 1)
            if await eng.ensure_db() and pct_s.strip().isdigit():
                await eng.COUPONS_COLL.update_one({"code": code.strip().upper()}, {"$set": {"code": code.strip().upper(), "discount": int(pct_s.strip())}}, upsert=True)
                PENDING_INPUT.pop(uid, None)
                await msg.reply_text(f"✅ Coupon <code>{code.strip().upper()}</code> saved!", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:adm"))
            return

        if state["action"] == "adm:grant":
            if not await eng.ensure_db():
                return
            if "|" in txt:
                u_s, c_s = txt.split("|", 1)
                if u_s.strip().isdigit() and c_s.strip().isdigit():
                    await eng.update_user_field(int(u_s.strip()), {}, inc={"credits": int(c_s.strip())})
                    PENDING_INPUT.pop(uid, None)
                    await msg.reply_text(f"✅ Added +{c_s.strip()} credits to <code>{u_s.strip()}</code>.", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:adm"))
            elif txt.isdigit():
                await eng.update_user_field(int(txt), {"pro_until": time.time() + 30 * 86400})
                PENDING_INPUT.pop(uid, None)
                await msg.reply_text(f"✅ 30d Pro granted to <code>{txt}</code>.", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:adm"))
            return

    # --- 6. Download Sub-Actions ---
    if state and state["action"] == "dl:v2a":
        vid_obj = msg.video or (msg.document if msg.document and msg.document.mime_type and msg.document.mime_type.startswith("video/") else None)
        if not vid_obj:
            await msg.reply_text("🎧 Please upload a valid <b>Video File</b>.", parse_mode=ParseMode.HTML, reply_markup=cancel_kb(lang, "hub:dl"))
            return
        if (vid_obj.file_size or 0) > 20 * 1024 * 1024:
            await msg.reply_text("❌ Video must be under 20MB.", reply_markup=cancel_kb(lang, "hub:dl"))
            return
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:dl", "hub:pro"))
            return
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("🎧 <b>Extracting MP3 Audio...</b>", parse_mode=ParseMode.HTML)
        vbytes = bytes(await (await vid_obj.get_file()).download_as_bytearray())
        mp3_b = await eng.video_bytes_to_mp3(vbytes)
        if mp3_b:
            bio = BytesIO(mp3_b); bio.name = "Extracted_Audio.mp3"
            await msg.reply_audio(bio, title="Extracted MP3", caption=f"🎧 @{BOT_USERNAME}", reply_markup=step_kb(lang, "hub:dl", "dl:v2a"))
            await wm.delete()
        else:
            await safe_edit(wm, i18n.tr(lang, "err_friendly"), step_kb(lang, "hub:dl", "dl:v2a"), bot=context.bot, uid=uid)
        return

    if state and state["action"] == "dl:sng" and txt:
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text(f"🎵 <b>Searching: {html.escape(txt)}...</b>", parse_mode=ParseMode.HTML)
        tracks = await eng.search_music_tracks(txt)
        if not tracks:
            await safe_edit(wm, "❌ No matching tracks found. Try another query.", step_kb(lang, "hub:dl", "dl:sng"), bot=context.bot, uid=uid)
            return
        kb = [[InlineKeyboardButton(f"🎵 {t['title']}", callback_data=f"dl:do:{eng.url_hash(t['url'])}:mp3")] for t in tracks]
        kb.append([InlineKeyboardButton("◀️ Back", callback_data="hub:dl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")])
        await safe_edit(wm, "🎵 <b>Select track to download MP3:</b>", InlineKeyboardMarkup(kb), bot=context.bot, uid=uid)
        return

    if state and state["action"] == "dl:dir" and txt:
        m = re.search(r"(https?://[^\s]+)", txt)
        if not m:
            await msg.reply_text("❌ Enter a valid URL starting with https://", reply_markup=cancel_kb(lang, "hub:dl"))
            return
        PENDING_INPUT.pop(uid, None)
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:dl", "hub:pro"))
            return
        wm = await msg.reply_text("🔗 <b>Streaming file...</b>", parse_mode=ParseMode.HTML)
        tmp_p = f"/tmp/dir_{uid}_{int(time.time())}"
        try:
            if await eng.stream_url_to_file(m.group(1), tmp_p, max_mb=28):
                fname = os.path.basename(m.group(1).split("?")[0])[:45] or "file.bin"
                with open(tmp_p, "rb") as f:
                    await msg.reply_document(f, filename=fname, caption=f"✅ @{BOT_USERNAME}", reply_markup=step_kb(lang, "hub:dl", "dl:dir"))
                await wm.delete()
            else:
                await safe_edit(wm, "📦 File is over 28MB or unavailable — tap below to download directly:", InlineKeyboardMarkup([[InlineKeyboardButton("📥 Direct Download", url=m.group(1))], [InlineKeyboardButton("◀️ Back", callback_data="hub:dl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]), bot=context.bot, uid=uid)
        finally:
            try:
                os.remove(tmp_p)
            except Exception:
                pass
            gc.collect()
        return

    if state and state["action"] in ("dl:vid", "dl:th") and txt:
        media_url = eng.is_supported_media_url(txt) or extract_any_web_url(txt)
        if not media_url:
            await msg.reply_text("❌ Please send a valid video link (starting with https://):", reply_markup=cancel_kb(lang, "hub:dl"))
            return
        act = state["action"]
        PENDING_INPUT.pop(uid, None)
        if act == "dl:th":
            wm = await msg.reply_text("🖼️ <b>Extracting Thumbnail...</b>", parse_mode=ParseMode.HTML)
            asyncio.create_task(run_video_download(context.bot, uid, wm.message_id, media_url, "thumb", uid, lang))
        else:
            await send_quality_picker(context.bot, uid, media_url, msg)
        return

    # --- 7. Text AI Tools ---
    if state and state["action"] in ("ai:letter", "ai:trans", "ai:writer", "car:scheme", "car:flash", "car:int", "cr:seo", "cr:postfmt") and txt:
        act = state["action"]
        back_map = {
            "ai:letter": "hub:ai", "ai:trans": "hub:ai", "ai:writer": "hub:ai",
            "car:scheme": "hub:car", "car:flash": "hub:car", "car:int": "hub:car",
            "cr:seo": "hub:cr", "cr:postfmt": "hub:cr",
        }
        back_cb = back_map[act]
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, back_cb, "hub:pro"))
            return

        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("✨ <b>Generating response...</b>", parse_mode=ParseMode.HTML)

        prompts = {
            "ai:letter": f"Write a formal, clean, ready-to-send Application / Letter / Notice for: {txt}. {i18n.ai_lang_instruction(lang)}",
            "ai:trans": f"Translate accurately and naturally as requested: {txt}",
            "ai:writer": f"Write 3 viral hooks, 1 clean caption & 10 hashtags for: {txt}. {i18n.ai_lang_instruction(lang)}",
            "car:scheme": f"List eligible Indian Central/State Govt Schemes, Subsidies & Loans for: {txt}. {i18n.ai_lang_instruction(lang)}",
            "car:flash": f"Create 10 crisp Q&A Rapid Revision Flashcards on: {txt}. {i18n.ai_lang_instruction(lang)}",
            "car:int": f"Give Top 5 Interview Questions with winning sample answers for: {txt}. {i18n.ai_lang_instruction(lang)}",
            "cr:seo": f"Optimize this Telegram channel for Telegram & Google Search (3 Titles, 1 Bio <250 chars, 10 Keywords): {txt}. {i18n.ai_lang_instruction(lang)}",
            "cr:postfmt": f"Reformat this messy text into a clean, professional Telegram Channel Post with structured bullet points and emojis: {txt}",
        }
        ans_raw, ok_ai, _ = await eng.ask_ai(prompts[act])
        if not ok_ai:
            await notify_owner_error(context.bot, uid, act, ans_raw)
            await safe_edit(wm, i18n.tr(lang, "err_friendly"), step_kb(lang, back_cb, act), bot=context.bot, uid=uid)
            return

        LAST_AI_OUTPUT[uid] = (txt[:60], ans_raw)
        clean_html = i18n.format_ai_html(ans_raw)
        seo_url = await eng.publish_seo_page(txt[:80], ans_raw, "Guide") if act == "car:scheme" else None
        extra = f"\n\n🌐 <b>Web Link:</b> {seo_url}" if seo_url else ""

        if act == "ai:letter":
            pdf_b = await asyncio.to_thread(eng._make_clean_text_pdf, "Formal Application / Letter", ans_raw)
            bio = BytesIO(pdf_b); bio.name = "Application_Letter.pdf"
            await context.bot.send_document(uid, bio, caption="✉️ <b>Ready-to-Print Application PDF</b>", parse_mode=ParseMode.HTML)

        await safe_edit(
            wm,
            clean_html[:3700] + extra,
            InlineKeyboardMarkup([
                [InlineKeyboardButton("📄 Export PDF", callback_data="ai:pdf"), InlineKeyboardButton("🔄 Do Another", callback_data=act)],
                [InlineKeyboardButton("◀️ Back", callback_data=back_cb), InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
            ]),
            bot=context.bot, uid=uid,
        )
        return

    if state and state["action"] == "ai:scam" and txt:
        m = re.search(r"(https?://[^\s]+)", txt)
        if not m:
            await msg.reply_text("❌ Enter a valid URL starting with https://", reply_markup=cancel_kb(lang, "hub:ai"))
            return
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("🛡️ <b>Scanning URL...</b>", parse_mode=ParseMode.HTML)
        rep = await eng.scan_scam_url(m.group(1))
        await safe_edit(wm, rep, step_kb(lang, "hub:ai", "ai:scam"), bot=context.bot, uid=uid)
        return

    if state and state["action"] == "car:ats":
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:car", "hub:pro"))
            return
        wm = await msg.reply_text("📄 <b>Analyzing Resume...</b>", parse_mode=ParseMode.HTML)
        res_txt = txt
        if msg.document and (msg.document.file_name or "").lower().endswith(".pdf"):
            res_txt = await asyncio.to_thread(eng._extract_pdf_text, bytes(await (await msg.document.get_file()).download_as_bytearray()))
        if len(res_txt) < 30:
            await safe_edit(wm, "❌ Please upload a valid PDF or paste resume text.", step_kb(lang, "hub:car", "car:ats"), bot=context.bot, uid=uid)
            return
        PENDING_INPUT.pop(uid, None)
        ans_raw, ok_ai, _ = await eng.ask_ai(f"Analyze this resume: give ATS score/100, 5 missing keywords/fixes, and improved summary. {i18n.ai_lang_instruction(lang)}\n\n{res_txt[:4500]}")
        if not ok_ai:
            await notify_owner_error(context.bot, uid, "ATS", ans_raw)
            await safe_edit(wm, i18n.tr(lang, "err_friendly"), step_kb(lang, "hub:car", "car:ats"), bot=context.bot, uid=uid)
            return
        LAST_AI_OUTPUT[uid] = ("ATS Resume Report", ans_raw)
        await safe_edit(
            wm, i18n.format_ai_html(ans_raw)[:3800],
            InlineKeyboardMarkup([
                [InlineKeyboardButton("📄 PDF Report", callback_data="ai:pdf"), InlineKeyboardButton("◀️ Back", callback_data="hub:car")],
                [InlineKeyboardButton("🏠 Home", callback_data="hub:main")],
            ]),
            bot=context.bot, uid=uid,
        )
        return

    if state and state["action"] == "cr:add" and txt:
        if "|" not in txt:
            await msg.reply_text("❌ Format: <code>@ChannelUsername | Category</code>", parse_mode=ParseMode.HTML, reply_markup=cancel_kb(lang, "hub:cr"))
            return
        ch_u, cat = [x.strip() for x in txt.split("|", 1)]
        if not ch_u.startswith("@"):
            ch_u = "@" + ch_u
        try:
            chat = await context.bot.get_chat(ch_u)
            cnt = await context.bot.get_chat_member_count(ch_u)
            trust = "🏆 Verified Gold" if cnt >= 5000 else ("✅ Active" if cnt >= 500 else "🌱 Growing")
            if await eng.ensure_db():
                await eng.CHANNELS_COLL.update_one(
                    {"username": ch_u.lower()},
                    {"$set": {"username": ch_u.lower(), "display": ch_u, "title": chat.title or ch_u, "desc": chat.description or "", "subs": cnt, "category": cat, "trust": trust, "ts": time.time()}},
                    upsert=True,
                )
            PENDING_INPUT.pop(uid, None)
            await msg.reply_text(
                f"✅ <b>Channel Listed Successfully</b>\n• Name: <b>{html.escape(chat.title or ch_u)}</b> ({cnt} subs)\n• SEO URL: {eng.SITE_URL}/c/{ch_u.lstrip('@').lower()}",
                parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:cr", "cr:add"),
            )
        except Exception as e:
            await msg.reply_text(f"❌ Verification failed: {e}", reply_markup=step_kb(lang, "hub:cr", "cr:add"))
        return

    if state and state["action"] == "cr:find" and txt:
        PENDING_INPUT.pop(uid, None)
        if not await eng.ensure_db():
            await msg.reply_text(i18n.tr(lang, "err_friendly"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:cr"))
            return
        regex = re.compile(re.escape(txt), re.IGNORECASE)
        res = [f"• <b>{html.escape(d['title'])}</b> ({d['display']}) — {d['subs']} subs | {d['trust']}" async for d in eng.CHANNELS_COLL.find({"$or": [{"title": regex}, {"category": regex}, {"desc": regex}]}).sort("subs", -1).limit(8)]
        await msg.reply_text("🔍 <b>Search Results</b>\n\n" + ("\n".join(res) or "No matching channels found."), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:cr", "cr:find"))
        return

    # --- 8. 10 Utility Tools ---
    if state and state["action"] == "fl:kb_ask":
        if not txt.isdigit() or int(txt) < 5 or int(txt) > 5000:
            await msg.reply_text("❌ Enter a number between 5 and 5000 (e.g. <code>35</code>):", parse_mode=ParseMode.HTML, reply_markup=cancel_kb(lang, "hub:fl"))
            return
        PENDING_INPUT[uid] = {"action": "fl:kb_img", "target_kb": int(txt)}
        await msg.reply_text(f"🗜️ Send your <b>Photo</b> to compress strictly under <b>{txt} KB</b>:", parse_mode=ParseMode.HTML, reply_markup=cancel_kb(lang, "hub:fl"))
        return

    if state and state["action"] == "fl:merge_collect":
        buf = MERGE_BUF.setdefault(uid, [])
        if len(buf) >= 15:
            await msg.reply_text("⚠️ Max 15 files limit reached. Tap 'Create Merged PDF'.")
            return
        if msg.photo:
            buf.append(("img", bytes(await (await msg.photo[-1].get_file()).download_as_bytearray())))
        elif msg.document and (msg.document.file_name or "").lower().endswith(".pdf"):
            buf.append(("pdf", bytes(await (await msg.document.get_file()).download_as_bytearray())))
        elif msg.document and msg.document.mime_type and msg.document.mime_type.startswith("image/"):
            buf.append(("img", bytes(await (await msg.document.get_file()).download_as_bytearray())))
        else:
            await msg.reply_text("❌ Please send only Photos or PDFs.", reply_markup=cancel_kb(lang, "hub:fl"))
            return
        await msg.reply_text(
            f"✅ File #{len(buf)} added.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"📑 Create Merged PDF ({len(buf)})", callback_data="fl:merge_go")], [InlineKeyboardButton("◀️ Back", callback_data="hub:fl"), InlineKeyboardButton("🏠 Home", callback_data="hub:main")]]),
        )
        return

    if state and state["action"] in ("fl:split", "fl:lock"):
        if not msg.document or not (msg.document.file_name or "").lower().endswith(".pdf") or not txt:
            await msg.reply_text("❌ Please send a PDF with range/password in the caption.", reply_markup=cancel_kb(lang, "hub:fl"))
            return
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "hub:pro"))
            return
        act = state["action"]
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("⚙️ <b>Processing PDF...</b>", parse_mode=ParseMode.HTML)
        pdf_b = bytes(await (await msg.document.get_file()).download_as_bytearray())
        try:
            if act == "fl:split":
                m = re.match(r"(\d+)\s*-\s*(\d+)", txt)
                s_p, e_p = (int(m.group(1)), int(m.group(2))) if m else (1, int(re.sub(r"\D", "", txt) or 1))
                out_b = await asyncio.to_thread(eng._split_pdf_pages, pdf_b, s_p, e_p)
                bio = BytesIO(out_b); bio.name = f"Pages_{s_p}_{e_p}.pdf"
                await msg.reply_document(bio, caption=f"✂️ Pages {s_p}-{e_p} extracted.", reply_markup=step_kb(lang, "hub:fl", "fl:split"))
            else:
                out_b = await asyncio.to_thread(eng._lock_pdf, pdf_b, txt)
                bio = BytesIO(out_b); bio.name = "Locked_Protected.pdf"
                await msg.reply_document(bio, caption=f"🔐 PDF Locked. Password: <code>{html.escape(txt)}</code>", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "fl:lock"))
            await wm.delete()
        except Exception as e:
            await notify_owner_error(context.bot, uid, act, str(e))
            await safe_edit(wm, i18n.tr(lang, "err_friendly"), step_kb(lang, "hub:fl", act), bot=context.bot, uid=uid)
        return

    if state and state["action"] in ("fl:kb_img", "fl:pass", "fl:scan", "fl:imgconv"):
        if not msg.photo and not (msg.document and msg.document.mime_type and msg.document.mime_type.startswith("image/")):
            await msg.reply_text("📸 Please upload an <b>Image / Photo</b>.", parse_mode=ParseMode.HTML, reply_markup=cancel_kb(lang, "hub:fl"))
            return
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "hub:pro"))
            return
        act, tkb = state["action"], state.get("target_kb", 50)
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("⚙️ <b>Processing image...</b>", parse_mode=ParseMode.HTML)
        raw = bytes(await (await (msg.photo[-1].get_file() if msg.photo else msg.document.get_file())).download_as_bytearray())
        eng.STATS["files_done"] += 1

        if act == "fl:kb_img":
            out_b = await asyncio.to_thread(eng._compress_to_target_kb, raw, tkb)
            bio = BytesIO(out_b); bio.name = f"photo_{tkb}kb.jpg"
            await msg.reply_document(bio, caption=f"✅ Compressed Size: <b>{len(out_b)/1024:.1f} KB</b>", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl"))
        elif act == "fl:pass":
            out_b = await asyncio.to_thread(eng._make_passport_a4_pdf, raw)
            bio = BytesIO(out_b); bio.name = "Passport_12_A4.pdf"
            await msg.reply_document(bio, caption="🪪 <b>12 Passport Photos A4 PDF</b>", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "fl:pass"))
        elif act == "fl:scan":
            out_b = await asyncio.to_thread(eng._make_camscan_pdf, raw)
            bio = BytesIO(out_b); bio.name = "Clean_Scan.pdf"
            await msg.reply_document(bio, caption="📃 <b>CamScanner Clean PDF</b>", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "fl:scan"))
        elif act == "fl:imgconv":
            jpg_b, pdf_b = await asyncio.to_thread(eng._convert_img_to_jpg_and_pdf, raw)
            b1 = BytesIO(jpg_b); b1.name = "Converted.jpg"
            b2 = BytesIO(pdf_b); b2.name = "Converted.pdf"
            await msg.reply_document(b1, caption="🖼️ Converted JPG")
            await msg.reply_document(b2, caption="📄 Converted PDF", reply_markup=step_kb(lang, "hub:fl", "fl:imgconv"))
        await wm.delete()
        return

    if state and state["action"] in ("fl:qr", "fl:tts", "fl:tpdf") and txt:
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "hub:pro"))
            return
        act = state["action"]
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("⚡ <b>Generating output...</b>", parse_mode=ParseMode.HTML)
        eng.STATS["files_done"] += 1

        if act == "fl:qr":
            png_b = await asyncio.to_thread(eng._make_qr_png, txt)
            bio = BytesIO(png_b); bio.name = "qrcode.png"
            await msg.reply_photo(bio, caption="📲 <b>HD QR Code</b>", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "fl:qr"))
        elif act == "fl:tts":
            mp3_b = await eng.make_tts_voice(txt, lang)
            bio = BytesIO(mp3_b); bio.name = "AI_Voice.mp3"
            await msg.reply_audio(bio, title="AI Voice", caption="🎙️ <b>Studio AI Voice</b>", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "fl:tts"))
        elif act == "fl:tpdf":
            pdf_b = await asyncio.to_thread(eng._make_clean_text_pdf, "Document Notes", txt)
            bio = BytesIO(pdf_b); bio.name = "Notes.pdf"
            await msg.reply_document(bio, caption="📝 <b>Formatted PDF</b>", parse_mode=ParseMode.HTML, reply_markup=step_kb(lang, "hub:fl", "fl:tpdf"))
        await wm.delete()
        return

    # --- 9. Direct Link Auto-Detect (Supports 1,000+ Video Platforms!) ---
    media_url = eng.is_supported_media_url(txt) or extract_any_web_url(txt)
    if media_url:
        await send_quality_picker(context.bot, uid, media_url, msg)
        return

    # --- 10. Helpful Prompt on Random Text ---
    if txt:
        text, mk = build_hub_menu(u)
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=mk, disable_web_page_preview=True)


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error(f"Unhandled error: {context.error}", exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text("⚠️ Something went wrong. Please tap /start to continue.")
    except Exception:
        pass


# ================= GOOGLE SEO WEB PORTAL =================

async def web_home(request):
    posts_html, chans_html = "", ""
    if eng.SEO_COLL is not None:
        async for doc in eng.SEO_COLL.find().sort("ts", -1).limit(15):
            posts_html += f'<li><a href="/p/{doc["slug"]}">{html.escape(doc["title"])}</a> <small>({html.escape(doc.get("category", "Guide"))})</small></li>'
    if eng.CHANNELS_COLL is not None:
        async for doc in eng.CHANNELS_COLL.find().sort("subs", -1).limit(15):
            chans_html += f'<li><a href="/c/{doc["username"].lstrip("@")}">{html.escape(doc["title"])}</a> — {doc["subs"]} subs</li>'

    page = f"""<!DOCTYPE html><html lang="en"><head>
    <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>SuperHub Pro — AI, Media, Career & Channel Directory</title>
    <style>body{{font-family:system-ui,sans-serif;max-width:800px;margin:30px auto;padding:0 16px;line-height:1.65;color:#111}}
    .btn{{display:inline-block;background:#0088cc;color:#fff;padding:12px 24px;border-radius:8px;text-decoration:none;font-weight:700}}
    .card{{background:#f5f7fa;padding:16px;border-radius:10px;margin:16px 0}}</style></head><body>
    <h1>💎 SuperHub Pro Portal</h1>
    <p><a class="btn" href="https://t.me/{BOT_USERNAME}">📲 Open Telegram Bot</a></p>
    <div class="card"><h2>📡 Verified Channels</h2><ul>{chans_html or '<li>Submit via bot!</li>'}</ul></div>
    <div class="card"><h2>📚 Latest Guides</h2><ul>{posts_html or '<li>Updating daily...</li>'}</ul></div>
    </body></html>"""
    return web.Response(text=page, content_type="text/html")


async def web_seo_post(request):
    slug = request.match_info["slug"]
    doc = await eng.SEO_COLL.find_one({"slug": slug}) if eng.SEO_COLL is not None else None
    if not doc:
        return web.Response(text="Not Found", status=404)
    title = html.escape(doc["title"])
    body = html.escape(doc["body"]).replace("\n", "<br>")
    return web.Response(text=f"<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>{title}</title></head><body style='font-family:system-ui;max-width:780px;margin:30px auto;padding:0 16px;line-height:1.7'><h1>{title}</h1><p>{body}</p><hr><p><a href='https://t.me/{BOT_USERNAME}'>🚀 Open on Telegram</a></p></body></html>", content_type="text/html")


async def web_channel_page(request):
    uname = "@" + request.match_info["uname"].lower().lstrip("@")
    doc = await eng.CHANNELS_COLL.find_one({"username": uname}) if eng.CHANNELS_COLL is not None else None
    if not doc:
        return web.Response(text="Not Found", status=404)
    return web.Response(text=f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(doc['title'])}</title></head><body style='font-family:system-ui;max-width:720px;margin:40px auto;padding:0 16px'><h1>📡 {html.escape(doc['title'])}</h1><p>{doc['subs']} subscribers</p><p><a href='https://t.me/{uname.lstrip('@')}'>📲 Join Channel</a></p></body></html>", content_type="text/html")


async def web_sitemap(request):
    urls = [f"<url><loc>{eng.SITE_URL}/</loc></url>"]
    if eng.SEO_COLL is not None:
        async for doc in eng.SEO_COLL.find({}, {"slug": 1}).sort("ts", -1).limit(500):
            urls.append(f"<url><loc>{eng.SITE_URL}/p/{doc['slug']}</loc></url>")
    if eng.CHANNELS_COLL is not None:
        async for doc in eng.CHANNELS_COLL.find({}, {"username": 1}).sort("ts", -1).limit(500):
            urls.append(f"<url><loc>{eng.SITE_URL}/c/{doc['username'].lstrip('@')}</loc></url>")
    return web.Response(text=f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{"".join(urls)}</urlset>', content_type="application/xml")


async def web_robots(request):
    return web.Response(text=f"User-agent: *\nAllow: /\nSitemap: {eng.SITE_URL}/sitemap.xml\n")


async def web_claim_reward(request):
    token = request.match_info["token"]
    if eng.CLAIMS_COLL is None:
        return web.Response(text="Database Error", status=500)
    claim = await eng.CLAIMS_COLL.find_one({"token": token, "used": False})
    if not claim:
        return web.Response(text="Expired!", status=400)
    await eng.CLAIMS_COLL.update_one({"token": token}, {"$set": {"used": True}})
    uid = claim["user_id"]
    await eng.update_user_field(uid, {}, inc={"credits": 5})
    if BOT_REF:
        try:
            await BOT_REF.send_message(uid, "🎉 <b>+5 Free Credits</b> added to your account!", parse_mode=ParseMode.HTML)
        except Exception:
            pass
    return web.Response(text=f"<h2>✅ +5 Credits Added!</h2><a href='https://t.me/{BOT_USERNAME}'>Back to Bot</a>", content_type="text/html")


# ================= MAIN =================

async def main():
    global BOT_USERNAME, BOT_REF
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN zaroori hai!")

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
    logger.info(f"HTTP server live on port {port}")

    await eng.init_db()

    req = HTTPXRequest(connection_pool_size=256, read_timeout=60.0, write_timeout=60.0, connect_timeout=20.0, pool_timeout=60.0)
    app = ApplicationBuilder().token(BOT_TOKEN).request(req).concurrent_updates(True).build()
    BOT_REF = app.bot

    me = await app.bot.get_me()
    BOT_USERNAME = me.username

    await app.bot.set_my_commands([
        BotCommand("start", "🏠 Main Studio Menu"),
        BotCommand("ai", "🤖 AI Assistant Chat"),
        BotCommand("dl", "🎬 Media Downloader"),
        BotCommand("quiz", "🎯 Custom Quiz Builder"),
        BotCommand("tools", "🧰 Utility Tools"),
        BotCommand("support", "🆘 Support Desk"),
    ])

    app.add_handler(CommandHandler(["start", "menu", "help"], cmd_start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler(["ai", "dl", "quiz", "tools", "support"], cmd_shortcut, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, message_router))
    app.add_error_handler(global_error_handler)

    await app.initialize()
    await app.start()
    await app.updater.start_polling(allowed_updates=["message", "callback_query"])
    logger.info(f"SuperHub Pro @{BOT_USERNAME} Started!")

    try:
        await asyncio.Event().wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
