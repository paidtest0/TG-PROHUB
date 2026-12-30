import os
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

MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "2"))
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


# ================= HELPERS =================

def user_footer_kb(lang: str, retry_cb: str | None = None) -> InlineKeyboardMarkup:
    rows = []
    top = []
    if retry_cb:
        top.append(InlineKeyboardButton("🔄 Do Another", callback_data=retry_cb))
    top.append(InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main"))
    rows.append(top)
    rows.append([InlineKeyboardButton(i18n.tr(lang, "btn_sup"), callback_data="sup:ask")])
    return InlineKeyboardMarkup(rows)


async def check_force_sub_fast(bot, user_id: int) -> bool:
    if not FORCE_SUB_CHANNEL or user_id == OWNER_ID:
        return True
    last_ok = eng.FSUB_CACHE.get(user_id, 0)
    if time.time() - last_ok < 300:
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


async def safe_edit(target, text: str, markup=None):
    try:
        await target.edit_message_text(
            text=text[:4090], parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
        )
    except BadRequest as e:
        if "message is not modified" not in str(e).lower():
            logger.warning(f"Edit HTML error ({e}), falling back to plain.")
            plain = re.sub(r"<[^>]+>", "", text)
            try:
                await target.edit_message_text(text=plain[:4090], reply_markup=markup, disable_web_page_preview=True)
            except Exception:
                pass


async def notify_owner_error(bot, uid: int, feature: str, tech_err: str):
    if not OWNER_ID or uid == OWNER_ID:
        return
    try:
        await bot.send_message(
            OWNER_ID,
            f"⚠️ <b>System Error Alert</b>\n• User: <code>{uid}</code>\n• Feature: <code>{feature}</code>\n• Error: <code>{html.escape(tech_err[:400])}</code>",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass


class SmoothLoader:
    """Clean animated progress bar."""
    def __init__(self, msg):
        self.msg = msg
        self.done = False
        self.stage = "Connecting..."
        self.pct = 15
        self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        frames = ["▱▱▱▱▱", "▰▱▱▱▱", "▰▰▱▱▱", "▰▰▰▱▱", "▰▰▰▰▱", "▰▰▰▰▰"]
        i = 0
        try:
            while not self.done:
                bar = frames[i % len(frames)]
                try:
                    await self.msg.edit_text(
                        f"⚡ <b>{html.escape(self.stage)}</b>\n<code>{bar}</code> <b>{self.pct}%</b>",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
                i += 1
                if self.pct < 90:
                    self.pct += 12
                await asyncio.sleep(1.3)
        except asyncio.CancelledError:
            pass

    def set_stage(self, stage: str, pct: int):
        self.stage = stage
        self.pct = pct

    def stop(self):
        self.done = True
        self._task.cancel()


# ================= UI BUILDERS =================

def build_lang_menu(is_first: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    txt = i18n.tr("hinglish", "choose_lang") if is_first else "🌐 <b>Select / Change Language:</b>"
    kb = [
        [
            InlineKeyboardButton("🇮🇳 Hinglish", callback_data="lang:set:hinglish"),
            InlineKeyboardButton("🇮🇳 हिंदी (Hindi)", callback_data="lang:set:hindi"),
        ],
        [
            InlineKeyboardButton("🇬🇧 English", callback_data="lang:set:english"),
            InlineKeyboardButton("🇮🇳 मराठी", callback_data="lang:set:marathi"),
        ],
        [
            InlineKeyboardButton("🇮🇳 ગુજરાતી", callback_data="lang:set:gujarati"),
            InlineKeyboardButton("🇮🇳 தமிழ்", callback_data="lang:set:tamil"),
        ],
        [
            InlineKeyboardButton("🇮🇳 বাংলা", callback_data="lang:set:bengali"),
        ],
    ]
    if not is_first:
        kb.append([InlineKeyboardButton("🏠 Main Menu", callback_data="hub:main")])
    return txt, InlineKeyboardMarkup(kb)


def build_hub_menu(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    uid = user.get("user_id", 0)
    lang = user.get("lang") or "hinglish"
    pro = eng.is_pro(user, OWNER_ID)
    cred = "♾️ Unlimited (VIP)" if pro else f"⚡ {user.get('credits', 0)} Credits"
    lang_badge = i18n.LANGUAGES.get(lang, "🇮🇳 Hinglish")

    text = (
        f"{i18n.tr(lang, 'welcome_title')}\n"
        f"╭──────────────────────╮\n"
        f"  👤 <b>User:</b> {html.escape(user.get('name') or 'Friend')}\n"
        f"  💎 <b>Plan:</b> {'👑 PRO VIP' if pro else '🆓 Free'}  |  {cred}\n"
        f"  🌐 <b>Lang:</b> {lang_badge}\n"
        f"╰──────────────────────╯\n"
        f"{i18n.tr(lang, 'home_hint')}"
    )
    kb = [
        [
            InlineKeyboardButton(i18n.tr(lang, "btn_dl"), callback_data="hub:dl"),
            InlineKeyboardButton(i18n.tr(lang, "btn_ai"), callback_data="hub:ai"),
        ],
        [
            InlineKeyboardButton(i18n.tr(lang, "btn_car"), callback_data="hub:car"),
            InlineKeyboardButton(i18n.tr(lang, "btn_cr"), callback_data="hub:cr"),
        ],
        [
            InlineKeyboardButton(i18n.tr(lang, "btn_fl"), callback_data="hub:fl"),
            InlineKeyboardButton(i18n.tr(lang, "btn_seo"), url=eng.SITE_URL),
        ],
        [
            InlineKeyboardButton(i18n.tr(lang, "btn_pro"), callback_data="hub:pro"),
            InlineKeyboardButton(i18n.tr(lang, "btn_ref"), callback_data="hub:ref"),
        ],
        [
            InlineKeyboardButton(i18n.tr(lang, "btn_prof"), callback_data="hub:prof"),
            InlineKeyboardButton(i18n.tr(lang, "btn_lang"), callback_data="hub:lang"),
            InlineKeyboardButton(i18n.tr(lang, "btn_sup"), callback_data="sup:ask"),
        ],
    ]
    if uid == OWNER_ID:
        kb.append([InlineKeyboardButton(i18n.tr(lang, "btn_own"), callback_data="hub:adm")])
    return text, InlineKeyboardMarkup(kb)


def build_pro_menu(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    disc = user.get("discount", 0)
    lines = [
        "💎 <b>PRO VIP PASS — UNLIMITED ACCESS</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "✅ Unlimited HD Video, Song & Direct Downloads",
        "✅ Unlimited ChatGPT-Style AI Chat & PDF Export",
        "✅ Unlimited Custom Quizzes, Resume & Cyber Tools",
        "✅ Priority Zero-Wait Queue",
        "",
        f"💳 <b>UPI ID:</b> <code>{html.escape(UPI_ID)}</code>",
    ]
    if disc > 0:
        lines.append(f"🎟️ <b>Applied Coupon:</b> <code>{disc}% DISCOUNT!</code>")
    kb = []
    for pid, pinfo in PLANS.items():
        final_p = max(1, int(pinfo["price"] * (100 - disc) / 100))
        kb.append([InlineKeyboardButton(f"👑 {pinfo['label']} — ₹{final_p}", callback_data=f"pro:buy:{pid}")])
    kb.append([InlineKeyboardButton("🎟️ Apply Coupon", callback_data="pro:coup"), InlineKeyboardButton("🏠 Main Menu", callback_data="hub:main")])
    return "\n".join(lines), InlineKeyboardMarkup(kb)


# ================= VIDEO DOWNLOAD WORKER =================

async def send_quality_picker(msg_or_query, url: str, is_edit: bool = False):
    h = eng.url_hash(url)
    loader_msg = msg_or_query if is_edit else await msg_or_query.reply_text("🔍 <b>Available Qualities check kar raha hoon...</b>", parse_mode=ParseMode.HTML)
    info, err = await eng.inspect_available_qualities(url)

    if not info:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚡ Fast MP4", callback_data=f"dl:do:{h}:fast"), InlineKeyboardButton("🎬 HD MP4", callback_data=f"dl:do:{h}:hd")],
            [InlineKeyboardButton("🎵 MP3 Audio", callback_data=f"dl:do:{h}:mp3"), InlineKeyboardButton("🖼️ Thumbnail", callback_data=f"dl:do:{h}:thumb")],
            [InlineKeyboardButton("🏠 Main Menu", callback_data="hub:main")],
        ])
        note = "\n⚠️ <i>YouTube ne cloud IP pe verification manga hai (Owner YT Cookies dalne par chalega; Insta/FB/X ready hain).</i>" if err == "YT_BOT_CHECK" else ""
        await safe_edit(loader_msg, f"🎬 <b>Video Link Ready!</b> Format chunein:{note}", kb)
        return

    eng.FORMAT_STORE[h] = info
    if len(eng.FORMAT_STORE) > 3000:
        eng.FORMAT_STORE.pop(next(iter(eng.FORMAT_STORE)))

    kb_rows, row = [], []
    for ch in info["choices"]:
        sz_mb = ch["size"] / (1024 * 1024) if ch["size"] else 0
        sz_txt = f" (~{sz_mb:.0f}MB)" if sz_mb > 0 else ""
        link_tag = " 🔗" if sz_mb > 48 else ""
        row.append(InlineKeyboardButton(f"🎬 {ch['height']}p{sz_txt}{link_tag}", callback_data=f"dl:do:{h}:{ch['height']}"))
        if len(row) == 2:
            kb_rows.append(row)
            row = []
    if row:
        kb_rows.append(row)

    if not info["choices"]:
        kb_rows.append([InlineKeyboardButton("⚡ Fast MP4", callback_data=f"dl:do:{h}:fast"), InlineKeyboardButton("🎬 HD MP4", callback_data=f"dl:do:{h}:hd")])

    kb_rows.append([InlineKeyboardButton("🎵 MP3 Audio", callback_data=f"dl:do:{h}:mp3"), InlineKeyboardButton("🖼️ HD Thumbnail", callback_data=f"dl:do:{h}:thumb")])
    kb_rows.append([InlineKeyboardButton("🏠 Main Menu", callback_data="hub:main")])

    dur_s = f"⏱️ {int(info['dur'])//60}:{int(info['dur'])%60:02d}" if info["dur"] else ""
    await safe_edit(
        loader_msg,
        f"🎬 <b>{html.escape(info['title'][:85])}</b>\n{dur_s}\n\n👇 <b>Available Quality Chunein:</b>",
        InlineKeyboardMarkup(kb_rows),
    )


async def run_video_download(bot, chat_id: int, status_mid: int, url: str, choice: str, user_id: int, lang: str):
    global WAITING_QUEUE_COUNT
    norm = eng.normalize_url(url)
    cache_key = f"{norm}::{choice}"
    fkb = user_footer_kb(lang, "hub:dl")

    try:
        if eng.CACHE_COLL is not None and choice != "thumb":
            cached = await eng.CACHE_COLL.find_one({"cache_key": cache_key})
            if cached and cached.get("file_id"):
                eng.STATS["cache_hits"] += 1
                eng.STATS["downloads"] += 1
                cap = f"⚡ <b>{html.escape(cached.get('title', 'Media')[:80])}</b>\n🤖 @{BOT_USERNAME}"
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
                await bot.edit_message_text(chat_id=chat_id, message_id=status_mid, text=f"⏳ <b>Queue Position: #{pos}</b>\nLine me hai, turant aa raha hai...", parse_mode=ParseMode.HTML)
            except Exception:
                pass

        async with DL_SEMAPHORE:
            WAITING_QUEUE_COUNT = max(0, WAITING_QUEUE_COUNT - 1)
            info = eng.FORMAT_STORE.get(eng.url_hash(url)) or {}
            title = info.get("title") or "Media"

            if choice == "thumb":
                thumb = info.get("thumb")
                if not thumb:
                    fresh, _ = await eng.inspect_available_qualities(url)
                    thumb = fresh.get("thumb") if fresh else None
                if thumb:
                    await bot.send_photo(chat_id, thumb, caption="🖼️ <b>HD Thumbnail</b>", parse_mode=ParseMode.HTML, reply_markup=fkb)
                    await bot.delete_message(chat_id, status_mid)
                else:
                    await bot.edit_message_text(chat_id=chat_id, message_id=status_mid, text="❌ Thumbnail available nahi hai.", reply_markup=fkb)
                return

            direct_url = None
            if choice.isdigit():
                for ch in info.get("choices", []):
                    if ch["height"] == int(choice) and ch.get("url"):
                        if ch["size"] == 0 or ch["size"] < 47 * 1024 * 1024:
                            direct_url = ch["url"]
                        elif ch["size"] >= 48 * 1024 * 1024:
                            await bot.edit_message_text(
                                chat_id=chat_id, message_id=status_mid,
                                text=f"📦 <b>{choice}p File 50MB se badi hai!</b>\nNiche button se Direct Fast Download karein:",
                                parse_mode=ParseMode.HTML,
                                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📥 Direct Fast Download", url=ch["url"])], [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")]]),
                            )
                            return

            cap = f"✅ <b>{html.escape(title[:80])}</b>\n🤖 @{BOT_USERNAME}"
            if direct_url:
                try:
                    sent = await bot.send_video(chat_id, direct_url, caption=cap, parse_mode=ParseMode.HTML, supports_streaming=True, reply_markup=fkb)
                    eng.STATS["downloads"] += 1
                    if eng.CACHE_COLL is not None and sent.video:
                        await eng.CACHE_COLL.update_one({"cache_key": cache_key}, {"$set": {"cache_key": cache_key, "file_id": sent.video.file_id, "title": title, "ts": time.time()}}, upsert=True)
                    await bot.delete_message(chat_id, status_mid)
                    return
                except Exception:
                    pass

            try:
                await bot.edit_message_text(chat_id=chat_id, message_id=status_mid, text=f"⚡ <b>Downloading ({choice})...</b>\n<code>▰▰▱▱▱</code>", parse_mode=ParseMode.HTML)
            except Exception:
                pass

            await bot.send_chat_action(chat_id, ChatAction.UPLOAD_VIDEO if choice != "mp3" else ChatAction.UPLOAD_AUDIO)
            h_val = int(choice) if choice.isdigit() else (480 if choice == "fast" else None)
            out_prefix = f"/tmp/tgdl_{user_id}_{int(time.time())}"
            file_path, reason = await eng.download_exact_quality(url, h_val, choice == "mp3", out_prefix)

            if file_path and os.path.exists(file_path):
                try:
                    with open(file_path, "rb") as f:
                        if choice == "mp3":
                            sent = await bot.send_audio(chat_id, f, title=title[:60], caption=cap, parse_mode=ParseMode.HTML, reply_markup=fkb)
                            fid = sent.audio.file_id if sent.audio else None
                        else:
                            sent = await bot.send_video(chat_id, f, caption=cap, parse_mode=ParseMode.HTML, supports_streaming=True, reply_markup=fkb)
                            fid = sent.video.file_id if sent.video else None
                    eng.STATS["downloads"] += 1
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
                await notify_owner_error(bot, user_id, f"Downloader ({choice})", f"{url} -> {reason}")
                user_msg = (
                    "⚠️ <b>YouTube abhi server par verification maang raha hai.</b>\nAap <b>Instagram, Facebook, X, SoundCloud</b> try kar sakte hain ya Support ko batayein!"
                    if reason == "YT_BOT_CHECK"
                    else i18n.tr(lang, "err_friendly")
                )
                await bot.edit_message_text(chat_id=chat_id, message_id=status_mid, text=user_msg, parse_mode=ParseMode.HTML, reply_markup=fkb)
    finally:
        ACTIVE_USER_JOBS.discard(user_id)


# ================= COMMANDS =================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    PENDING_INPUT.pop(user.id, None)
    AI_HISTORY.pop(user.id, None)
    QUIZ_STATE.pop(user.id, None)

    ref_by = 0
    if context.args and context.args[0].startswith("ref_"):
        try:
            ref_by = int(context.args[0].split("_")[1])
        except Exception:
            pass

    u, is_new = await eng.get_or_create_user(user.id, user.first_name or "", user.username or "", ref_by)
    if is_new and ref_by and ref_by != user.id:
        try:
            await context.bot.send_message(ref_by, f"🎉 <b>Referral Bonus!</b> {html.escape(user.first_name or 'Dost')} ne join kiya — <b>+10 Credits</b> mile!", parse_mode=ParseMode.HTML)
        except Exception:
            pass

    if not await check_force_sub_fast(context.bot, user.id):
        ch_url = f"https://t.me/{FORCE_SUB_CHANNEL.lstrip('@')}"
        await update.message.reply_text(
            "🔒 <b>Bot Use Karne Ke Liye Channel Join Karein!</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📢 Join Official Channel", url=ch_url)],
                [InlineKeyboardButton("✅ Joined / Check Now", callback_data="fsub:check")],
            ]),
        )
        return

    if not u.get("lang"):
        txt, mk = build_lang_menu(is_first=True)
        await update.message.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=mk)
        return

    text, mk = build_hub_menu(u)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=mk, disable_web_page_preview=True)


async def cmd_shortcut(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return
    await eng.get_or_create_user(user.id, user.first_name or "")
    cmd = update.message.text.split()[0].lstrip("/").lower()

    if cmd == "ai":
        PENDING_INPUT[user.id] = {"action": "ai:chat"}
        await update.message.reply_text(
            "🤖 <b>AI CHAT MODE ON!</b>\nKuch bhi puchho (Text / Photo / PDF) — bilkul ChatGPT ki tarah lagatar baatein karo!",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🚪 Exit AI Chat", callback_data="hub:main")]]),
        )
    elif cmd == "dl":
        await update.message.reply_text("🎬 Koi bhi Video Link bhejo ya option chuno:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎵 Song Search", callback_data="dl:sng"), InlineKeyboardButton("🏠 Main Menu", callback_data="hub:main")]]))
    elif cmd == "quiz":
        PENDING_INPUT[user.id] = {"action": "qz:topic"}
        await update.message.reply_text("🎯 Kis topic par Quiz khelna hai? (e.g. <code>SSC Maths, Polity, Python</code>):", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="hub:main")]]))
    elif cmd == "tools":
        await update.message.reply_text("🧰 <b>Smart Tools</b>:", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🗜️ KB Photo", callback_data="fl:kb:50"), InlineKeyboardButton("🎙️ AI Voice MP3", callback_data="fl:tts")], [InlineKeyboardButton("🏠 Main Menu", callback_data="hub:main")]]))
    elif cmd == "support":
        PENDING_INPUT[user.id] = {"action": "sup:send"}
        await update.message.reply_text("🆘 Apni problem ya message likh kar bhejo (screenshot bhi bhej sakte ho) — seedha Owner ke paas jayega:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✖️ Cancel", callback_data="hub:main")]]))


# ================= CALLBACK HANDLER =================

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return
    uid = query.from_user.id
    data = query.data
    u, _ = await eng.get_or_create_user(uid, query.from_user.first_name or "")
    lang = u.get("lang") or "hinglish"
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
        if data.startswith("lang:set:"):
            chosen_lang = data.split(":")[2]
            await eng.update_user_field(uid, {"lang": chosen_lang})
            u["lang"] = chosen_lang
            await ans(f"✅ Language set: {i18n.LANGUAGES.get(chosen_lang, chosen_lang)}")
            text, mk = build_hub_menu(u)
            await safe_edit(query, text, mk)
            return

        if data == "hub:lang":
            txt, mk = build_lang_menu(is_first=False)
            await safe_edit(query, txt, mk)
            return

        if data == "fsub:check":
            if await check_force_sub_fast(context.bot, uid):
                text, mk = build_hub_menu(u)
                await safe_edit(query, text, mk)
            else:
                await ans("❌ Pehle channel join kar lo bhai!", alert=True)
            return

        if data == "hub:main":
            PENDING_INPUT.pop(uid, None)
            AI_HISTORY.pop(uid, None)
            QUIZ_STATE.pop(uid, None)
            MERGE_BUF.pop(uid, None)
            text, mk = build_hub_menu(u)
            await safe_edit(query, text, mk)
            return

        if data == "hub:prof":
            pro = eng.is_pro(u, OWNER_ID)
            exp = time.strftime("%d-%b-%Y", time.localtime(u.get("pro_until", 0))) if pro and uid != OWNER_ID else ("Owner" if uid == OWNER_ID else "Free")
            await safe_edit(
                query,
                f"👤 <b>MY PROFILE</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Name: <b>{html.escape(u.get('name') or 'User')}</b> (<code>{uid}</code>)\n"
                f"• Language: <b>{i18n.LANGUAGES.get(lang, lang)}</b>\n"
                f"• Plan: <b>{'👑 PRO VIP' if pro else '🆓 Free'}</b> (Expiry: <code>{exp}</code>)\n"
                f"• Credits: <b>{'♾️ Unlimited' if pro else u.get('credits', 0)}</b>\n"
                f"• Downloads: <b>{u.get('total_dl', 0)}</b> | Referrals: <b>{u.get('referrals', 0)}</b>",
                InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Change Language", callback_data="hub:lang")], [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")]]),
            )
            return

        if data == "sup:ask":
            PENDING_INPUT[uid] = {"action": "sup:send"}
            await safe_edit(
                query,
                "🆘 <b>INSTANT HELP & SUPPORT</b>\n\n"
                "Aapko jo bhi problem aa rahi hai (ya koi naya feature chahiye), apna message ya screenshot yahin bhejein — seedha Admin ko mil jayega aur wapas yahin reply aayega!",
                InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:main")]]),
            )
            return

        if data.startswith("sup:rep:") and uid == OWNER_ID:
            target_uid = int(data.split(":")[2])
            PENDING_INPUT[uid] = {"action": "adm:reply_user", "target_uid": target_uid}
            await safe_edit(query, f"💬 User <code>{target_uid}</code> ko bhejne ke liye apna reply likhein:", InlineKeyboardMarkup([[InlineKeyboardButton("✖️ Cancel", callback_data="hub:adm")]]))
            return

        # --- Download Studio ---
        if data == "hub:dl":
            await safe_edit(
                query,
                "🎬 <b>ALL-IN-ONE DOWNLOAD STUDIO</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "• <b>Video/Reels/Shorts:</b> Insta, FB, X, YT, Pinterest, Reddit (Real Available Qualities ke saath!)\n"
                "• <b>Song Finder:</b> Naam likh kar seedha MP3 download!\n"
                "• <b>HD Thumbnail & Direct URL Uploader</b>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎥 Video / Reel Link", callback_data="dl:vid"), InlineKeyboardButton("🎵 Song Search (MP3)", callback_data="dl:sng")],
                    [InlineKeyboardButton("🖼️ HD Thumbnail", callback_data="dl:th"), InlineKeyboardButton("🔗 Direct File URL", callback_data="dl:dir")],
                    [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
            )
            return

        if data in ("dl:vid", "dl:sng", "dl:th", "dl:dir"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "dl:vid": "🎥 Video/Reel ka Link paste karein — main available qualities dikhaunga:",
                "dl:sng": "🎵 Gane ka naam likhein (Example: <code>Tum Hi Ho Arijit</code>):",
                "dl:th": "🖼️ YouTube/Insta post ka link bhejein (HD Thumbnail ke liye):",
                "dl:dir": "🔗 Direct file URL (<code>.mp4 / .pdf / .mp3 / .zip</code>) bhejein (max 45MB):",
            }
            await safe_edit(query, prompts[data], InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:dl")]]))
            return

        if data.startswith("dl:do:"):
            _, _, h, choice = data.split(":", 3)
            url = eng.URL_STORE.get(h)
            if not url:
                await ans("❌ Link expire ho gaya, dobara bhejo!", alert=True)
                return
            if uid in ACTIVE_USER_JOBS:
                await ans("⏳ Aapka ek download pehle se chal raha hai!", alert=True)
                return
            ok, rem = await eng.consume_credit(uid, OWNER_ID, 1)
            if not ok:
                await ans(i18n.tr(lang, "no_credits"), alert=True)
                return
            ACTIVE_USER_JOBS.add(uid)
            await ans("🚀 Download Started!")
            await safe_edit(query, f"⚡ <b>Downloading ({choice})...</b>\n<code>▰▱▱▱▱</code> (Credits left: {rem})")
            asyncio.create_task(run_video_download(context.bot, uid, query.message.message_id, url, choice, uid, lang))
            return

        # --- AI Studio ---
        if data == "hub:ai":
            await safe_edit(
                query,
                "🤖 <b>AI SUPER STUDIO (ChatGPT + Gemini Style)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "• <b>Continuous AI Chat:</b> Lagatar baatein/sawal karein (Text, Photo, PDF sab padhta hai!)\n"
                "• <b>Clean Formatting + 1-Tap PDF Download</b>\n"
                "• <b>Viral Hook Writer & Scam Link X-Ray</b>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("💬 Start AI Chat (Continuous)", callback_data="ai:chat")],
                    [InlineKeyboardButton("✍️ Viral Hook/Caption", callback_data="ai:writer"), InlineKeyboardButton("🛡️ Scam Link X-Ray", callback_data="ai:scam")],
                    [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
            )
            return

        if data == "ai:chat":
            PENDING_INPUT[uid] = {"action": "ai:chat"}
            AI_HISTORY[uid] = []
            await safe_edit(
                query,
                f"🤖 <b>AI CHAT ACTIVE ({i18n.LANGUAGES.get(lang, lang)})</b>\n\n"
                "Koi bhi <b>Sawal likhein</b>, <b>Question ki Photo bhejein</b>, ya <b>PDF bhejein</b> — main bilkul ChatGPT/Gemini ki tarah saaf jawab dunga!\n"
                "<i>(Baat khatam hone par '🚪 Exit Chat' dabao.)</i>",
                InlineKeyboardMarkup([[InlineKeyboardButton("🚪 Exit Chat", callback_data="hub:main")]]),
            )
            return

        if data == "ai:pdf":
            last = LAST_AI_OUTPUT.get(uid)
            if not last:
                await ans("❌ Koi recent AI answer nahi mila!", alert=True)
                return
            await ans("📄 Creating Clean PDF...")
            pdf_bytes = await asyncio.to_thread(eng._make_clean_text_pdf, last[0], last[1])
            bio = BytesIO(pdf_bytes)
            bio.name = "AI_Notes_Answer.pdf"
            await context.bot.send_document(uid, bio, caption="📄 <b>Clean AI Answer PDF Ready!</b>", parse_mode=ParseMode.HTML)
            return

        if data in ("ai:writer", "ai:scam"):
            PENDING_INPUT[uid] = {"action": data}
            txt = "✍️ Video/Post ka topic likhein — Viral Hooks, Caption & Hashtags banaunga:" if data == "ai:writer" else "🛡️ Koi bhi shakki link (https://...) bhejein — Fake/Safe X-Ray report dunga:"
            await safe_edit(query, txt, InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:ai")]]))
            return

        # --- Study, Custom Quiz & Govt ---
        if data == "hub:car":
            await safe_edit(
                query,
                "🎓 <b>STUDY, CUSTOM QUIZ & CAREER HUB</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "• <b>Custom Quiz Builder:</b> Apni marzi ka Topic, Question Count (5–20) aur Level chuno!\n"
                "• <b>Govt Scheme Finder & ATS Resume Fixer</b>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎯 Custom Quiz Builder", callback_data="car:quiz")],
                    [InlineKeyboardButton("🏛️ Govt Scheme Finder", callback_data="car:scheme"), InlineKeyboardButton("📄 ATS Resume Fix", callback_data="car:ats")],
                    [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
            )
            return

        if data == "car:quiz":
            PENDING_INPUT[uid] = {"action": "qz:topic"}
            await safe_edit(
                query,
                "🎯 <b>CUSTOM QUIZ BUILDER (Step 1/3)</b>\n\n"
                "Kis Topic par Quiz banana hai? Likhein (jaise: <code>SSC Maths, Indian Polity, Python, Current Affairs</code>):",
                InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:car")]]),
            )
            return

        if data.startswith("qz:cnt:"):
            cnt = int(data.split(":")[2])
            qdata = QUIZ_STATE.get(uid, {})
            qdata["count"] = cnt
            QUIZ_STATE[uid] = qdata
            await safe_edit(
                query,
                f"🎯 <b>Difficulty Level Chunein (Step 3/3)</b>\nTopic: <b>{html.escape(qdata.get('topic', ''))}</b> | Questions: <b>{cnt}</b>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🟢 Easy", callback_data="qz:dif:Easy"), InlineKeyboardButton("🟡 Medium", callback_data="qz:dif:Medium"), InlineKeyboardButton("🔴 Hard (Exam)", callback_data="qz:dif:Hard")],
                    [InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:car")],
                ]),
            )
            return

        if data.startswith("qz:dif:"):
            diff = data.split(":")[2]
            qdata = QUIZ_STATE.get(uid, {})
            topic = qdata.get("topic", "General Knowledge")
            cnt = qdata.get("count", 5)

            ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
            if not ok:
                await ans(i18n.tr(lang, "no_credits"), alert=True)
                return

            await ans("🎯 Generating Quiz...")
            loader = SmoothLoader(query.message)
            loader.set_stage(f"Creating {cnt} {diff} Questions...", 25)
            try:
                raw, ok_ai, _ = await eng.ask_ai(
                    f'Create {cnt} {diff}-level multiple-choice questions on "{topic}". {i18n.ai_lang_instruction(lang)} '
                    f'Return ONLY valid JSON array, no markdown: [{{"q":"question","opts":["A","B","C","D"],"ans":0,"exp":"1-line explanation"}}]'
                )
            finally:
                loader.stop()

            if not ok_ai:
                await notify_owner_error(context.bot, uid, "Quiz AI", raw)
                await safe_edit(query, i18n.tr(lang, "err_friendly"), user_footer_kb(lang, "car:quiz"))
                return

            clean_json = re.sub(r"```json|```", "", raw).strip()
            try:
                qs = json.loads(clean_json)
                QUIZ_STATE[uid] = {"topic": topic, "questions": qs, "score": 0, "wrong": []}
                q0 = qs[0]
                kb = [[InlineKeyboardButton(f"{chr(65+i)}. {opt[:42]}", callback_data=f"qz:ans:0:{i}:{q0['ans']}")] for i, opt in enumerate(q0["opts"][:4])]
                kb.append([InlineKeyboardButton("🚪 Quit Quiz", callback_data="hub:car")])
                await safe_edit(query, f"🎯 <b>Q1/{len(qs)} ({diff}):</b>\n\n{html.escape(q0['q'])}", InlineKeyboardMarkup(kb))
            except Exception as e:
                await notify_owner_error(context.bot, uid, "Quiz Parse", str(e))
                await safe_edit(query, i18n.tr(lang, "err_friendly"), user_footer_kb(lang, "car:quiz"))
            return

        if data.startswith("qz:ans:"):
            _, idx_s, chosen_s, corr_s = data.split(":")
            idx, chosen, corr = int(idx_s), int(chosen_s), int(corr_s)
            qstate = QUIZ_STATE.get(uid)
            if not qstate or idx >= len(qstate["questions"]):
                await ans("Quiz expire ho gaya!", alert=True)
                return
            qitem = qstate["questions"][idx]
            if chosen == corr:
                qstate["score"] += 1
                await ans("✅ Bilkul Sahi!")
            else:
                qstate["wrong"].append(f"Q{idx+1}: {qitem['q']}\n✅ Sahi: {qitem['opts'][corr]}")
                await ans(f"❌ Galat! Sahi: {qitem['opts'][corr]}", alert=True)

            next_idx = idx + 1
            if next_idx < len(qstate["questions"]):
                nq = qstate["questions"][next_idx]
                kb = [[InlineKeyboardButton(f"{chr(65+i)}. {opt[:42]}", callback_data=f"qz:ans:{next_idx}:{i}:{nq['ans']}")] for i, opt in enumerate(nq["opts"][:4])]
                kb.append([InlineKeyboardButton("🚪 Quit Quiz", callback_data="hub:car")])
                await safe_edit(query, f"🎯 <b>Q{next_idx+1}/{len(qstate['questions'])}:</b>\n\n{html.escape(nq['q'])}\n\n<i>Pichhla Info: {html.escape(qitem.get('exp', ''))}</i>", InlineKeyboardMarkup(kb))
            else:
                tot, sc = len(qstate["questions"]), qstate["score"]
                wrong_txt = "\n\n".join(qstate["wrong"][:6]) or "🎉 Saare jawab sahi the!"
                full_summary = "\n\n".join(f"Q{i+1}: {x['q']}\nAns: {x['opts'][x['ans']]}\nExp: {x.get('exp','')}" for i, x in enumerate(qstate["questions"]))
                LAST_AI_OUTPUT[uid] = (f"Quiz: {qstate.get('topic', 'Study')}", full_summary)
                QUIZ_STATE.pop(uid, None)
                await safe_edit(
                    query,
                    f"🏆 <b>QUIZ COMPLETE!</b>\nScore: <b>{sc} / {tot}</b>\n\n<b>Review (Wrong Answers):</b>\n{html.escape(wrong_txt[:1800])}",
                    InlineKeyboardMarkup([
                        [InlineKeyboardButton("📄 Download Quiz PDF", callback_data="ai:pdf"), InlineKeyboardButton("🔄 New Quiz", callback_data="car:quiz")],
                        [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                    ]),
                )
            return

        if data in ("car:scheme", "car:ats"):
            PENDING_INPUT[uid] = {"action": data}
            txt = "🏛️ Apni details likho (e.g. <code>Age 24, UP, Business ya Student, OBC</code>):" if data == "car:scheme" else "📄 Apna <b>Resume PDF</b> upload karo (ya text paste karo):"
            await safe_edit(query, txt, InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:car")]]))
            return

        # --- Creator & Ad-Escrow ---
        if data == "hub:cr":
            await safe_edit(
                query,
                "📡 <b>CREATOR SEO & SAFE AD-ESCROW</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "• <b>SEO Directory:</b> Apne Channel ka Google + Telegram page banayein.\n"
                "• <b>Live Ad-Escrow:</b> Bina scam ke Safe Promotion Deal Room banayein!",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ List Channel (SEO)", callback_data="cr:add"), InlineKeyboardButton("🔍 Find Channels", callback_data="cr:find")],
                    [InlineKeyboardButton("📡 Bio SEO Fixer", callback_data="cr:seo"), InlineKeyboardButton("🤝 Ad-Escrow Center", callback_data="esc:menu")],
                    [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
            )
            return

        if data == "esc:menu":
            await safe_edit(
                query,
                "🤝 <b>SAFE AD-ESCROW SYSTEM</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "1️⃣ Buyer nayi Deal shuru karega (Seller ID + Channel + ₹ Amount).\n"
                "2️⃣ Seller ko turant Deal Notification jayega (`Accept / Decline`).\n"
                "3️⃣ Payment Admin ke paas lock hogi ➔ Ad post hone par Seller ko milegi!",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Start New Ad Deal", callback_data="esc:new"), InlineKeyboardButton("📋 My Deals", callback_data="esc:list")],
                    [InlineKeyboardButton("◀️ Back", callback_data="hub:cr")],
                ]),
            )
            return

        if data == "esc:new":
            PENDING_INPUT[uid] = {"action": "esc:seller"}
            await safe_edit(
                query,
                "🤝 <b>NEW AD DEAL (Step 1/3)</b>\n\n"
                "Seller ki <b>Numeric User ID</b> bhejein (Seller bot me <code>/start</code> dabakar Profile se apni ID de sakta hai):",
                InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="esc:menu")]]),
            )
            return

        if data == "esc:list":
            if not await eng.ensure_db():
                await ans("Database connect ho raha hai, 2s baad try karein.", alert=True)
                return
            kb = []
            async for d in eng.ESCROW_COLL.find({"$or": [{"buyer_id": uid}, {"seller_id": uid}]}).sort("ts", -1).limit(8):
                kb.append([InlineKeyboardButton(f"#{d['deal_id']} | ₹{d['amount']} | {d['status']}", callback_data=f"esc:v:{d['deal_id']}")])
            kb.append([InlineKeyboardButton("◀️ Back", callback_data="esc:menu")])
            await safe_edit(query, "📋 <b>AAPKI AD-ESCROW DEALS:</b>", InlineKeyboardMarkup(kb))
            return

        if data.startswith("esc:v:"):
            did = data.split(":")[2]
            d = await eng.ESCROW_COLL.find_one({"deal_id": did}) if eng.ESCROW_COLL is not None else None
            if not d:
                await ans("Deal nahi mili!", alert=True)
                return
            txt = (
                f"🤝 <b>DEAL #{did}</b>\n"
                f"• Status: <b>{d['status']}</b>\n"
                f"• Buyer: <code>{d['buyer_id']}</code> | Seller: <code>{d['seller_id']}</code>\n"
                f"• Channel: <code>{html.escape(d['channel'])}</code> | Amount: <b>₹{d['amount']}</b>"
            )
            kb = []
            if d["status"] == "PENDING_SELLER" and uid == d["seller_id"]:
                kb.append([InlineKeyboardButton("✅ Accept Deal", callback_data=f"esc:acc:{did}"), InlineKeyboardButton("❌ Decline", callback_data=f"esc:dec:{did}")])
            elif d["status"] == "ACCEPTED" and uid == d["buyer_id"]:
                kb.append([InlineKeyboardButton("💳 Upload Payment Proof", callback_data=f"esc:pay:{did}")])
            elif d["status"] == "LOCKED" and uid == d["seller_id"]:
                kb.append([InlineKeyboardButton("📢 Ad Posted (Notify Buyer)", callback_data=f"esc:post:{did}")])
            elif d["status"] in ("LOCKED", "AD_POSTED") and uid == d["buyer_id"]:
                kb.append([InlineKeyboardButton("✅ Release Funds to Seller", callback_data=f"esc:rel:{did}"), InlineKeyboardButton("⚠️ Dispute", callback_data=f"esc:disp:{did}")])
            kb.append([InlineKeyboardButton("◀️ Back", callback_data="esc:list")])
            await safe_edit(query, txt, InlineKeyboardMarkup(kb))
            return

        if data.startswith("esc:acc:") or data.startswith("esc:dec:"):
            _, act, did = data.split(":")
            d = await eng.ESCROW_COLL.find_one({"deal_id": did}) if eng.ESCROW_COLL is not None else None
            if not d:
                return
            new_st = "ACCEPTED" if act == "acc" else "CANCELLED"
            await eng.ESCROW_COLL.update_one({"deal_id": did}, {"$set": {"status": new_st}})
            await safe_edit(query, f"✅ Deal #{did} status: <b>{new_st}</b>")
            try:
                msg_b = (
                    f"🎉 Seller ne Deal <b>#{did}</b> Accept kar li hai!\nAb '🤝 Ad-Escrow ➔ 📋 My Deals' me jaakar Payment Lock karein."
                    if act == "acc" else f"❌ Seller ne Deal <b>#{did}</b> Decline kar di."
                )
                await context.bot.send_message(d["buyer_id"], msg_b, parse_mode=ParseMode.HTML)
            except Exception:
                pass
            return

        if data.startswith("esc:pay:"):
            did = data.split(":")[2]
            PENDING_INPUT[uid] = {"action": "esc:proof", "deal_id": did}
            await safe_edit(query, f"💳 Deal <b>#{did}</b> ke liye UPI <code>{html.escape(UPI_ID)}</code> par pay karke Screenshot bhejein:", InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="esc:list")]]))
            return

        if data.startswith("esc:lock:") and uid == OWNER_ID:
            did = data.split(":")[2]
            d = await eng.ESCROW_COLL.find_one({"deal_id": did})
            if d:
                await eng.ESCROW_COLL.update_one({"deal_id": did}, {"$set": {"status": "LOCKED"}})
                await safe_edit(query, f"🔒 Deal #{did} Payment LOCKED!")
                for target in (d["buyer_id"], d["seller_id"]):
                    try:
                        await context.bot.send_message(target, f"🔒 <b>Deal #{did} Payment Locked!</b> Seller ab channel me Ad post karein.", parse_mode=ParseMode.HTML)
                    except Exception:
                        pass
            return

        if data.startswith("esc:post:"):
            did = data.split(":")[2]
            d = await eng.ESCROW_COLL.find_one({"deal_id": did})
            if d:
                await eng.ESCROW_COLL.update_one({"deal_id": did}, {"$set": {"status": "AD_POSTED"}})
                await safe_edit(query, "📢 Buyer ko notify kar diya gaya hai!")
                try:
                    await context.bot.send_message(d["buyer_id"], f"📢 Seller ne Deal <b>#{did}</b> ka Ad post kar diya! Check karke 'My Deals' me Release ya Dispute karein.", parse_mode=ParseMode.HTML)
                except Exception:
                    pass
            return

        if data.startswith("esc:rel:") or data.startswith("esc:disp:"):
            _, act, did = data.split(":")
            d = await eng.ESCROW_COLL.find_one({"deal_id": did})
            if d:
                new_st = "RELEASED" if act == "rel" else "DISPUTED"
                await eng.ESCROW_COLL.update_one({"deal_id": did}, {"$set": {"status": new_st}})
                await safe_edit(query, f"✅ Deal #{did} marked as <b>{new_st}</b>! Owner ko update bhej diya gaya hai.")
                if OWNER_ID:
                    await context.bot.send_message(OWNER_ID, f"💰 <b>ESCROW {new_st}: #{did}</b>\nAmount: ₹{d['amount']}\nBuyer: <code>{d['buyer_id']}</code> | Seller: <code>{d['seller_id']}</code>", parse_mode=ParseMode.HTML)
            return

        if data in ("cr:add", "cr:find", "cr:seo"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "cr:add": "➕ Public Channel ka <code>@username | Category</code> bhejein (e.g. <code>@MyTech | Tech</code>):",
                "cr:find": "🔍 Kis topic ke channels dhoondhne hain?",
                "cr:seo": "📡 Apne Channel ka Topic & Bio bhejein — SEO Title, Bio & Keywords banaunga:",
            }
            await safe_edit(query, prompts[data], InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:cr")]]))
            return

        # --- Smart Utility Tools (8 Tools!) ---
        if data == "hub:fl":
            await safe_edit(
                query,
                "🧰 <b>SMART UTILITY & CYBER-CAFE STUDIO</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "Students, Cyber Cafes aur Creators ke liye 8 Pro Tools:",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🗜️ 20KB Photo", callback_data="fl:kb:20"), InlineKeyboardButton("🗜️ 50KB Photo", callback_data="fl:kb:50"), InlineKeyboardButton("🗜️ Custom KB", callback_data="fl:kbcust")],
                    [InlineKeyboardButton("🪪 Passport A4 PDF", callback_data="fl:pass"), InlineKeyboardButton("📃 CamScanner PDF", callback_data="fl:scan")],
                    [InlineKeyboardButton("📚 Merge Photos/PDF", callback_data="fl:merge"), InlineKeyboardButton("📲 QR Code Maker", callback_data="fl:qr")],
                    [InlineKeyboardButton("🎙️ Text-to-Voice MP3", callback_data="fl:tts"), InlineKeyboardButton("📝 Text-to-PDF", callback_data="fl:tpdf")],
                    [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
                ]),
            )
            return

        if data.startswith("fl:kb:"):
            kb_val = int(data.split(":")[2])
            PENDING_INPUT[uid] = {"action": "fl:kb_img", "target_kb": kb_val}
            await safe_edit(query, f"🗜️ Apni <b>Photo</b> bhejein — exact <b>{kb_val} KB</b> ke andar compress kar dunga:", InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:fl")]]))
            return

        if data == "fl:kbcust":
            PENDING_INPUT[uid] = {"action": "fl:kb_ask"}
            await safe_edit(query, "🔢 Kitne KB ki photo chahiye? Number likhein (jaise <code>35</code> ya <code>120</code>):", InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:fl")]]))
            return

        if data == "fl:merge":
            MERGE_BUF[uid] = []
            PENDING_INPUT[uid] = {"action": "fl:merge_collect"}
            await safe_edit(
                query,
                "📚 <b>PDF / PHOTO MERGER</b>\n\nAb ek-ek karke jitni chahein <b>Photos ya PDFs</b> bhejein.\nSab bhejne ke baad niche <b>Merge PDF</b> dabao!",
                InlineKeyboardMarkup([[InlineKeyboardButton("📑 Create Merged PDF", callback_data="fl:merge_go")], [InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:fl")]]),
            )
            return

        if data == "fl:merge_go":
            items = MERGE_BUF.pop(uid, [])
            PENDING_INPUT.pop(uid, None)
            if len(items) < 1:
                await ans("❌ Kam se kam 1 photo/PDF pehle bhejein!", alert=True)
                return
            await ans("📑 Merging...")
            pdf_bytes = await asyncio.to_thread(eng._merge_items_to_pdf, items)
            bio = BytesIO(pdf_bytes)
            bio.name = "Merged_Document.pdf"
            await context.bot.send_document(uid, bio, caption=f"✅ Merged <b>{len(items)}</b> files!", parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "fl:merge"))
            return

        if data in ("fl:pass", "fl:scan", "fl:qr", "fl:tts", "fl:tpdf"):
            PENDING_INPUT[uid] = {"action": data}
            prompts = {
                "fl:pass": "🪪 Apni 1 sidhi <b>Selfie / Photo</b> bhejein — 12 Passport Photos wali A4 PDF banaunga:",
                "fl:scan": "📃 Document ki <b>Photo</b> bhejein — clean white CamScanner PDF banaunga:",
                "fl:qr": "📲 Koi bhi <b>Link, Text, ya UPI ID</b> bhejein — HD QR Code PNG banaunga:",
                "fl:tts": "🎙️ Koi bhi <b>Hindi ya English Text</b> bhejein — Studio AI Voice MP3 banaunga:",
                "fl:tpdf": "📝 Apna Text bhejein — clean formatted PDF banaunga:",
            }
            await safe_edit(query, prompts[data], InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:fl")]]))
            return

        # --- Pro & Refer ---
        if data == "hub:ref":
            ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
            kb_rows = []
            if eng.SHORTENER_API and eng.CLAIMS_COLL is not None:
                kb_rows.append([InlineKeyboardButton("⚡ Claim +5 Free Credits (1 Ad)", callback_data="pro:free")])
            kb_rows.append([InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")])
            await safe_edit(
                query,
                f"🎁 <b>REFER & EARN CREDITS</b>\n• Referrals: <b>{u.get('referrals', 0)}</b> | Bonus: <b>+10 Credits/friend</b>\n\n🔗 <b>Invite Link:</b>\n<code>{ref_link}</code>",
                InlineKeyboardMarkup(kb_rows),
            )
            return

        if data == "pro:free":
            await ans("⏳ Generating link...")
            slink = await eng.create_shortener_reward_link(uid)
            if slink:
                await safe_edit(query, "🎁 Link open karke +5 Credits pao:", InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Claim +5 Credits", url=slink)], [InlineKeyboardButton("◀️ Back", callback_data="hub:ref")]]))
            return

        if data == "hub:pro":
            text, mk = build_pro_menu(u)
            await safe_edit(query, text, mk)
            return

        if data == "pro:coup":
            PENDING_INPUT[uid] = {"action": "apply_coupon"}
            await safe_edit(query, "🎟️ Coupon Code bhejein (e.g. <code>SAVE50</code>):", InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:pro")]]))
            return

        if data.startswith("pro:buy:"):
            pid = data.split(":")[2]
            pinfo = PLANS.get(pid)
            if not pinfo:
                return
            disc = u.get("discount", 0)
            final_p = max(1, int(pinfo["price"] * (100 - disc) / 100))
            PENDING_INPUT[uid] = {"action": "pay_proof", "plan": pid, "amount": final_p}
            await safe_edit(query, f"💳 <b>{pinfo['label']} (₹{final_p})</b>\nUPI: <code>{html.escape(UPI_ID)}</code>\n\nPay karke <b>Screenshot / UTR</b> bhejein:", InlineKeyboardMarkup([[InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:pro")]]))
            return

        # --- OWNER PANEL ---
        if data == "hub:adm" and uid == OWNER_ID:
            tot_u = await eng.USERS_COLL.count_documents({}) if eng.USERS_COLL is not None else len(eng.USER_RAM_CACHE)
            tot_c = await eng.CACHE_COLL.count_documents({}) if eng.CACHE_COLL is not None else 0
            db_stat = "🟢 Connected" if eng.DB is not None else f"🔴 Disconnected ({eng.DB_LAST_ERROR[:30]})"
            await safe_edit(
                query,
                f"👑 <b>OWNER CONTROL CENTER</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• MongoDB: <b>{db_stat}</b>\n"
                f"• Total Users: <b>{tot_u}</b> | Cached Videos: <b>{tot_c}</b>\n"
                f"• YT Cookies: <b>{'🟢 Loaded' if os.path.exists(eng.COOKIES_PATH) else '🟡 Not Set'}</b>\n"
                f"• Stats: DL={eng.STATS['downloads']} (Cache: {eng.STATS['cache_hits']}) | AI={eng.STATS['ai_queries']}",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🩺 Live Test (AI + DB + DL)", callback_data="adm:test"), InlineKeyboardButton("🍪 Upload YT Cookies", callback_data="adm:cookies")],
                    [InlineKeyboardButton("📢 Broadcast All", callback_data="adm:bc"), InlineKeyboardButton("🎟️ Create Coupon", callback_data="adm:coup")],
                    [InlineKeyboardButton("👑 Grant Pro / Credits", callback_data="adm:grant"), InlineKeyboardButton("🏠 User Menu", callback_data="hub:main")],
                ]),
            )
            return

        if data == "adm:test" and uid == OWNER_ID:
            await ans("🩺 Testing...")
            await safe_edit(query, "🩺 <b>Testing MongoDB, AI & yt-dlp...</b>")
            db_ok = await eng.ensure_db()
            if db_ok and eng.CLIENT is not None:
                try:
                    await eng.CLIENT.admin.command("ping")
                except Exception as pe:
                    db_ok = False
                    eng.DB_LAST_ERROR = str(pe)
            ai_res, ai_ok, ai_prov = await eng.ask_ai("Reply in 3 words: System Working Great")
            yt_p = await asyncio.create_subprocess_exec("yt-dlp", "--version", stdout=asyncio.subprocess.PIPE)
            yt_o, _ = await yt_p.communicate()
            yt_v = yt_o.decode().strip() if yt_o else "Missing"
            await safe_edit(
                query,
                f"🩺 <b>OWNER SYSTEM DIAGNOSTIC</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>MongoDB:</b> {'🟢 Connected & Ping OK' if db_ok else '🔴 FAILED: ' + html.escape(eng.DB_LAST_ERROR[:100])}\n"
                f"• <b>AI Engine:</b> {'🟢 WORKING (' + ai_prov + ')' if ai_ok else '🔴 FAILED: ' + html.escape(ai_res[:120])}\n"
                f"• <b>yt-dlp:</b> <code>{html.escape(yt_v)}</code> | Cookies: {'🟢 Yes' if os.path.exists(eng.COOKIES_PATH) else '🟡 No'}",
                InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Owner Panel", callback_data="hub:adm")]]),
            )
            return

        if data == "adm:cookies" and uid == OWNER_ID:
            PENDING_INPUT[uid] = {"action": "adm:cookies"}
            await safe_edit(query, "🍪 Apni <code>cookies.txt</code> file bhejein (MongoDB me permanently save hogi):", InlineKeyboardMarkup([[InlineKeyboardButton("✖️ Cancel", callback_data="hub:adm")]]))
            return

        if data in ("adm:bc", "adm:coup", "adm:grant") and uid == OWNER_ID:
            PENDING_INPUT[uid] = {"action": data}
            msgs = {
                "adm:bc": "📢 Broadcast message bhejein (text/photo/video):",
                "adm:coup": "🎟️ Format: <code>CODE | DISCOUNT_PERCENT</code> (e.g. <code>SAVE50 | 50</code>):",
                "adm:grant": "👑 Format: <code>USER_ID</code> (30d Pro) ya <code>USER_ID | CREDITS</code>:",
            }
            await safe_edit(query, msgs[data], InlineKeyboardMarkup([[InlineKeyboardButton("✖️ Cancel", callback_data="hub:adm")]]))
            return

        if data.startswith("payok:") and uid == OWNER_ID:
            _, t_uid_s, pid = data.split(":")
            t_uid = int(t_uid_s)
            days = PLANS.get(pid, {}).get("days", 30)
            await eng.update_user_field(t_uid, {"pro_until": time.time() + days * 86400, "discount": 0})
            await safe_edit(query, f"✅ User <code>{t_uid}</code> Pro activated!")
            try:
                await context.bot.send_message(t_uid, f"🎉 <b>Aapka {PLANS.get(pid, {}).get('label', 'Pro')} Activate Ho Gaya Hai!</b> /start", parse_mode=ParseMode.HTML)
            except Exception:
                pass
            return

        if data.startswith("payno:") and uid == OWNER_ID:
            t_uid = int(data.split(":")[1])
            await safe_edit(query, f"❌ Payment rejected for <code>{t_uid}</code>.")
            try:
                await context.bot.send_message(t_uid, "❌ Payment verify nahi ho paya. Sahi proof bhejein.")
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

    if not await check_force_sub_fast(context.bot, uid):
        await cmd_start(update, context)
        return

    u, _ = await eng.get_or_create_user(uid, user.first_name or "", user.username or "")
    lang = u.get("lang") or "hinglish"
    state = PENDING_INPUT.get(uid)

    # --- 1. Support Message to Owner ---
    if state and state["action"] == "sup:send":
        PENDING_INPUT.pop(uid, None)
        if OWNER_ID:
            await msg.forward(OWNER_ID)
            await context.bot.send_message(
                OWNER_ID,
                f"🆘 <b>USER SUPPORT TICKET</b>\nFrom: {html.escape(user.first_name or '')} (<code>{uid}</code> | @{user.username or 'none'})",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💬 Reply to User", callback_data=f"sup:rep:{uid}")]]),
            )
        await msg.reply_text("✅ Aapka message Admin ko bhej diya gaya hai! Jald reply yahin milega.", reply_markup=user_footer_kb(lang))
        return

    if state and state["action"] == "adm:reply_user" and uid == OWNER_ID:
        t_uid = state["target_uid"]
        PENDING_INPUT.pop(uid, None)
        try:
            await context.bot.send_message(t_uid, f"💬 <b>Support Reply from Admin:</b>\n\n{html.escape(txt)}", parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang))
            await msg.reply_text(f"✅ Reply sent to <code>{t_uid}</code>!", parse_mode=ParseMode.HTML)
        except Exception as e:
            await msg.reply_text(f"❌ Failed: {e}")
        return

    # --- 2. Continuous ChatGPT-Style AI Chat ---
    if state and state["action"] == "ai:chat":
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), reply_markup=user_footer_kb(lang, "hub:pro"))
            return

        wm = await msg.reply_text("🤖 <b>Soch raha hoon...</b>", parse_mode=ParseMode.HTML)
        loader = SmoothLoader(wm)
        await context.bot.send_chat_action(uid, ChatAction.TYPING)

        img_bytes = None
        prompt_txt = txt
        if msg.photo:
            loader.set_stage("Photo padh raha hoon...", 35)
            tg_f = await msg.photo[-1].get_file()
            img_bytes = bytes(await tg_f.download_as_bytearray())
            prompt_txt = txt or "Analyze/solve this image clearly."
        elif msg.document and msg.document.file_name.lower().endswith(".pdf"):
            loader.set_stage("PDF padh raha hoon...", 35)
            tg_f = await msg.document.get_file()
            pdf_b = bytes(await tg_f.download_as_bytearray())
            pdf_txt = await asyncio.to_thread(eng._extract_pdf_text, pdf_b)
            prompt_txt = f"{txt or 'Summarize and explain key points of this PDF:'}\n\n{pdf_txt}"

        if not prompt_txt:
            loader.stop()
            await wm.edit_text("❌ Sawal, Photo ya PDF bhejein!")
            return

        hist = AI_HISTORY.setdefault(uid, [])
        loader.set_stage("Jawab likh raha hoon...", 65)
        ans_raw, ok_ai, _ = await eng.ask_ai(prompt_txt, image_bytes=img_bytes, history=hist, system_hint=i18n.ai_lang_instruction(lang))
        loader.stop()

        if not ok_ai:
            await notify_owner_error(context.bot, uid, "AI Chat", ans_raw)
            await safe_edit(wm, i18n.tr(lang, "err_friendly"), user_footer_kb(lang, "ai:chat"))
            return

        hist.append({"role": "user", "text": prompt_txt[:1000]})
        hist.append({"role": "model", "text": ans_raw[:1500]})
        if len(hist) > 10:
            AI_HISTORY[uid] = hist[-10:]

        LAST_AI_OUTPUT[uid] = (prompt_txt[:60], ans_raw)
        clean_html = i18n.format_ai_html(ans_raw)

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📄 Download Full PDF", callback_data="ai:pdf"), InlineKeyboardButton("🚪 Exit AI Chat", callback_data="hub:main")],
        ])
        if len(clean_html) > 3800:
            await safe_edit(wm, clean_html[:3800] + "\n\n<i>...Poora jawab niche PDF me download karein 👇</i>", kb)
        else:
            await safe_edit(wm, clean_html, kb)
        return

    # --- 3. Custom Quiz Step 1 ---
    if state and state["action"] == "qz:topic" and txt:
        PENDING_INPUT.pop(uid, None)
        QUIZ_STATE[uid] = {"topic": txt[:80]}
        await msg.reply_text(
            f"🎯 <b>Topic: {html.escape(txt[:60])}</b>\n\nKitne Questions chahiye? (Step 2/3):",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("5 Qs", callback_data="qz:cnt:5"), InlineKeyboardButton("10 Qs", callback_data="qz:cnt:10"),
                 InlineKeyboardButton("15 Qs", callback_data="qz:cnt:15"), InlineKeyboardButton("20 Qs", callback_data="qz:cnt:20")],
                [InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:car")],
            ]),
        )
        return

    # --- 4. Ad-Escrow Wizard ---
    if state and state["action"] == "esc:seller":
        if not txt.isdigit():
            await msg.reply_text("❌ Seller ki numeric User ID bhejein (jaise <code>123456789</code>):", parse_mode=ParseMode.HTML)
            return
        PENDING_INPUT[uid] = {"action": "esc:channel", "seller_id": int(txt)}
        await msg.reply_text("📡 <b>Step 2/3:</b> Kis Channel me Ad dalna hai? (e.g. <code>@TargetChannel</code>):", parse_mode=ParseMode.HTML)
        return

    if state and state["action"] == "esc:channel" and txt:
        PENDING_INPUT[uid] = {"action": "esc:amount", "seller_id": state["seller_id"], "channel": txt}
        await msg.reply_text("💰 <b>Step 3/3:</b> Deal Amount (₹ me) likhein (e.g. <code>500</code>):", parse_mode=ParseMode.HTML)
        return

    if state and state["action"] == "esc:amount":
        if not txt.isdigit():
            await msg.reply_text("❌ Amount number me likhein (e.g. <code>500</code>):", parse_mode=ParseMode.HTML)
            return
        if not await eng.ensure_db():
            await msg.reply_text(i18n.tr(lang, "err_friendly"), reply_markup=user_footer_kb(lang))
            return
        did = f"DEAL{secrets.token_hex(2).upper()}"
        deal_doc = {
            "deal_id": did, "buyer_id": uid, "seller_id": state["seller_id"],
            "channel": state["channel"], "amount": int(txt), "status": "PENDING_SELLER", "ts": time.time(),
        }
        await eng.ESCROW_COLL.insert_one(deal_doc)
        PENDING_INPUT.pop(uid, None)
        await msg.reply_text(f"✅ Deal <b>#{did}</b> ban gayi! Seller ko notification bhej diya gaya hai.", parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "esc:menu"))
        try:
            await context.bot.send_message(
                deal_doc["seller_id"],
                f"🤝 <b>NAYI AD-ESCROW DEAL #{did}!</b>\n• Buyer: <code>{uid}</code>\n• Channel: <code>{html.escape(deal_doc['channel'])}</code>\n• Amount: <b>₹{deal_doc['amount']}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Accept Deal", callback_data=f"esc:acc:{did}"), InlineKeyboardButton("❌ Decline", callback_data=f"esc:dec:{did}")]]),
            )
        except Exception:
            await msg.reply_text("⚠️ Seller ne abhi bot start nahi kiya hai — unhe bot par `/start` dabane ko bolein!")
        return

    if state and state["action"] == "esc:proof":
        did = state["deal_id"]
        PENDING_INPUT.pop(uid, None)
        if OWNER_ID:
            await msg.forward(OWNER_ID)
            await context.bot.send_message(
                OWNER_ID,
                f"🔒 <b>ESCROW PAYMENT PROOF (#{did})</b>\nBuyer: <code>{uid}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔒 Lock Funds in Escrow", callback_data=f"esc:lock:{did}")]]),
            )
        await msg.reply_text("✅ Payment proof Admin ko bhej diya! Verify hote hi Seller ko notification milega.", reply_markup=user_footer_kb(lang, "esc:list"))
        return

    # --- 5. Payment & Coupons & Owner Actions ---
    if state and state["action"] == "pay_proof":
        pid, amt = state["plan"], state["amount"]
        PENDING_INPUT.pop(uid, None)
        if OWNER_ID:
            await msg.forward(OWNER_ID)
            await context.bot.send_message(
                OWNER_ID,
                f"💳 <b>PRO REQUEST</b>\nUser: {html.escape(user.first_name or '')} (<code>{uid}</code>)\nPlan: <b>{pid}</b> (₹{amt})",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve Pro", callback_data=f"payok:{uid}:{pid}"), InlineKeyboardButton("❌ Reject", callback_data=f"payno:{uid}")]]),
            )
        await msg.reply_text("✅ Proof Admin ko bhej diya gaya hai!", reply_markup=user_footer_kb(lang))
        return

    if state and state["action"] == "apply_coupon" and txt:
        if not await eng.ensure_db():
            await msg.reply_text(i18n.tr(lang, "err_friendly"), reply_markup=user_footer_kb(lang))
            return
        c = await eng.COUPONS_COLL.find_one({"code": txt.upper().strip()})
        if not c:
            await msg.reply_text("❌ Invalid Coupon Code!", reply_markup=user_footer_kb(lang, "pro:coup"))
            return
        PENDING_INPUT.pop(uid, None)
        await eng.update_user_field(uid, {"discount": c["discount"]})
        u["discount"] = c["discount"]
        text, mk = build_pro_menu(u)
        await msg.reply_text(f"🎉 Coupon applied ({c['discount']}% OFF)!\n\n{text}", parse_mode=ParseMode.HTML, reply_markup=mk)
        return

    if state and uid == OWNER_ID:
        if state["action"] == "adm:cookies":
            if msg.document:
                tg_f = await msg.document.get_file()
                c_txt = (await tg_f.download_as_bytearray()).decode("utf-8", errors="ignore")
            elif "youtube.com" in txt or "Netscape" in txt:
                c_txt = txt
            else:
                await msg.reply_text("❌ Valid <code>cookies.txt</code> file bhejein!", parse_mode=ParseMode.HTML)
                return
            with open(eng.COOKIES_PATH, "w", encoding="utf-8") as f:
                f.write(c_txt)
            if await eng.ensure_db():
                await eng.SETTINGS_COLL.replace_one({"_id": "yt_cookies"}, {"_id": "yt_cookies", "content": c_txt}, upsert=True)
            PENDING_INPUT.pop(uid, None)
            await msg.reply_text("✅ YT Cookies permanently saved!", reply_markup=user_footer_kb(lang))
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
            await st.edit_text(f"✅ Broadcast Complete! Sent: {ok_c} | Failed: {fail_c}")
            return

        if state["action"] == "adm:coup" and "|" in txt:
            code, pct_s = txt.split("|", 1)
            if await eng.ensure_db() and pct_s.strip().isdigit():
                await eng.COUPONS_COLL.update_one({"code": code.strip().upper()}, {"$set": {"code": code.strip().upper(), "discount": int(pct_s.strip())}}, upsert=True)
                PENDING_INPUT.pop(uid, None)
                await msg.reply_text(f"✅ Coupon <code>{code.strip().upper()}</code> saved!", parse_mode=ParseMode.HTML)
            return

        if state["action"] == "adm:grant":
            if not await eng.ensure_db():
                return
            if "|" in txt:
                u_s, c_s = txt.split("|", 1)
                if u_s.strip().isdigit() and c_s.strip().isdigit():
                    await eng.update_user_field(int(u_s.strip()), {}, inc={"credits": int(c_s.strip())})
                    PENDING_INPUT.pop(uid, None)
                    await msg.reply_text(f"✅ Added +{c_s.strip()} credits to <code>{u_s.strip()}</code>!", parse_mode=ParseMode.HTML)
            elif txt.isdigit():
                await eng.update_user_field(int(txt), {"pro_until": time.time() + 30 * 86400})
                PENDING_INPUT.pop(uid, None)
                await msg.reply_text(f"✅ 30d Pro granted to <code>{txt}</code>!", parse_mode=ParseMode.HTML)
            return

    # --- 6. Download Sub-Actions ---
    if state and state["action"] == "dl:sng" and txt:
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text(f"🎵 <b>{html.escape(txt)}</b> search ho raha hai...", parse_mode=ParseMode.HTML)
        tracks = await eng.search_music_tracks(txt)
        if not tracks:
            await wm.edit_text("❌ Koi gana nahi mila.", reply_markup=user_footer_kb(lang, "dl:sng"))
            return
        kb = [[InlineKeyboardButton(f"🎵 {t['title']}", callback_data=f"dl:do:{eng.url_hash(t['url'])}:mp3")] for t in tracks]
        kb.append([InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")])
        await wm.edit_text("🎵 <b>Download karne ke liye tap karein:</b>", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))
        return

    if state and state["action"] == "dl:dir" and txt:
        m = re.search(r"(https?://[^\s]+)", txt)
        if not m:
            await msg.reply_text("❌ Sahi URL bhejein (https://...):")
            return
        PENDING_INPUT.pop(uid, None)
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), reply_markup=user_footer_kb(lang, "hub:pro"))
            return
        wm = await msg.reply_text("🔗 File fetch ho rahi hai...")
        try:
            async with ClientSession(timeout=ClientTimeout(total=45)) as sess:
                async with sess.get(m.group(1)) as r:
                    data = await r.read()
                    if r.status != 200 or len(data) > 46 * 1024 * 1024:
                        await wm.edit_text("❌ File unavailable ya 46MB se badi hai.", reply_markup=user_footer_kb(lang, "dl:dir"))
                        return
                    bio = BytesIO(data)
                    bio.name = os.path.basename(m.group(1).split("?")[0])[:45] or "file.bin"
                    await msg.reply_document(bio, caption=f"✅ Downloaded via @{BOT_USERNAME}", reply_markup=user_footer_kb(lang, "dl:dir"))
                    await wm.delete()
        except Exception as e:
            await notify_owner_error(context.bot, uid, "Direct URL", str(e))
            await wm.edit_text(i18n.tr(lang, "err_friendly"), reply_markup=user_footer_kb(lang, "dl:dir"))
        return

    if state and state["action"] in ("dl:vid", "dl:th") and txt:
        media_url = eng.is_supported_media_url(txt)
        if not media_url:
            await msg.reply_text("❌ Supported link bhejein (Insta/YT/FB/X/Pinterest):")
            return
        act = state["action"]
        PENDING_INPUT.pop(uid, None)
        if act == "dl:th":
            wm = await msg.reply_text("🖼️ Thumbnail nikal raha hoon...")
            asyncio.create_task(run_video_download(context.bot, uid, wm.message_id, media_url, "thumb", uid, lang))
        else:
            await send_quality_picker(msg, media_url, is_edit=False)
        return

    # --- 7. Writer, Scam, Schemes, ATS, Creator ---
    if state and state["action"] in ("ai:writer", "car:scheme", "cr:seo") and txt:
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"), reply_markup=user_footer_kb(lang, "hub:pro"))
            return
        act = state["action"]
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("✨ Taiyaar ho raha hai...")
        loader = SmoothLoader(wm)
        prompts = {
            "ai:writer": f"Write 3 viral hooks, 1 clean caption & 10 hashtags for: {txt}. {i18n.ai_lang_instruction(lang)}",
            "car:scheme": f"List eligible Indian Central/State Govt Schemes, Subsidies & Loans for: {txt}. {i18n.ai_lang_instruction(lang)}",
            "cr:seo": f"Optimize this Telegram channel for Telegram & Google Search (3 Titles, 1 Bio under 250 chars, 10 Keywords): {txt}. {i18n.ai_lang_instruction(lang)}",
        }
        ans_raw, ok_ai, _ = await eng.ask_ai(prompts[act])
        loader.stop()
        if not ok_ai:
            await notify_owner_error(context.bot, uid, act, ans_raw)
            await safe_edit(wm, i18n.tr(lang, "err_friendly"), user_footer_kb(lang, act))
            return
        LAST_AI_OUTPUT[uid] = (txt[:60], ans_raw)
        clean_html = i18n.format_ai_html(ans_raw)
        seo_url = await eng.publish_seo_page(txt[:80], ans_raw, "Guide") if act == "car:scheme" else None
        extra = f"\n\n🌐 <b>Web Link:</b> {seo_url}" if seo_url else ""
        await safe_edit(
            wm,
            clean_html[:3700] + extra,
            InlineKeyboardMarkup([
                [InlineKeyboardButton("📄 Download PDF", callback_data="ai:pdf"), InlineKeyboardButton("🔄 Do Another", callback_data=act)],
                [InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")],
            ]),
        )
        return

    if state and state["action"] == "ai:scam" and txt:
        m = re.search(r"(https?://[^\s]+)", txt)
        if not m:
            await msg.reply_text("❌ Sahi URL bhejein (https://...):")
            return
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("🛡️ Scanning...")
        rep = await eng.scan_scam_url(m.group(1))
        await safe_edit(wm, rep, user_footer_kb(lang, "ai:scam"))
        return

    if state and state["action"] == "car:ats":
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"))
            return
        wm = await msg.reply_text("📄 Resume scan ho raha hai...")
        res_txt = txt
        if msg.document and msg.document.file_name.lower().endswith(".pdf"):
            tg_f = await msg.document.get_file()
            res_txt = await asyncio.to_thread(eng._extract_pdf_text, bytes(await tg_f.download_as_bytearray()))
        if len(res_txt) < 30:
            await wm.edit_text("❌ Valid PDF ya Resume text bhejein.", reply_markup=user_footer_kb(lang, "car:ats"))
            return
        PENDING_INPUT.pop(uid, None)
        ans_raw, ok_ai, _ = await eng.ask_ai(
            f"Analyze this resume: give ATS score/100, 5 missing keywords/fixes, and improved summary. {i18n.ai_lang_instruction(lang)}\n\n{res_txt[:4500]}"
        )
        if not ok_ai:
            await notify_owner_error(context.bot, uid, "ATS", ans_raw)
            await safe_edit(wm, i18n.tr(lang, "err_friendly"), user_footer_kb(lang, "car:ats"))
            return
        LAST_AI_OUTPUT[uid] = ("ATS Resume Report", ans_raw)
        await safe_edit(wm, i18n.format_ai_html(ans_raw)[:3800], InlineKeyboardMarkup([[InlineKeyboardButton("📄 PDF Report", callback_data="ai:pdf"), InlineKeyboardButton(i18n.tr(lang, "back_main"), callback_data="hub:main")]]))
        return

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
            trust = "🏆 Verified Gold" if cnt >= 5000 else ("✅ Active" if cnt >= 500 else "🌱 Growing")
            if await eng.ensure_db():
                await eng.CHANNELS_COLL.update_one(
                    {"username": ch_u.lower()},
                    {"$set": {"username": ch_u.lower(), "display": ch_u, "title": chat.title or ch_u, "desc": chat.description or "", "subs": cnt, "category": cat, "trust": trust, "ts": time.time()}},
                    upsert=True,
                )
            PENDING_INPUT.pop(uid, None)
            await msg.reply_text(
                f"✅ <b>Channel Listed!</b>\n• Name: <b>{html.escape(chat.title or ch_u)}</b> ({cnt} subs)\n• SEO URL: {eng.SITE_URL}/c/{ch_u.lstrip('@').lower()}",
                parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "cr:add"),
            )
        except Exception as e:
            await msg.reply_text(f"❌ Verify fail: {e}", reply_markup=user_footer_kb(lang, "cr:add"))
        return

    if state and state["action"] == "cr:find" and txt:
        PENDING_INPUT.pop(uid, None)
        if not await eng.ensure_db():
            await msg.reply_text(i18n.tr(lang, "err_friendly"), reply_markup=user_footer_kb(lang))
            return
        regex = re.compile(re.escape(txt), re.IGNORECASE)
        res = [f"• <b>{html.escape(d['title'])}</b> ({d['display']}) — {d['subs']} subs | {d['trust']}" async for d in eng.CHANNELS_COLL.find({"$or": [{"title": regex}, {"category": regex}, {"desc": regex}]}).sort("subs", -1).limit(8)]
        await msg.reply_text("🔍 <b>Channels Found:</b>\n\n" + ("\n".join(res) or "Koi channel nahi mila."), parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "cr:find"))
        return

    # --- 8. Smart Utility Tools ---
    if state and state["action"] == "fl:kb_ask":
        if not txt.isdigit() or int(txt) < 5 or int(txt) > 5000:
            await msg.reply_text("❌ 5 se 5000 ke beech number likhein (jaise `35`):")
            return
        PENDING_INPUT[uid] = {"action": "fl:kb_img", "target_kb": int(txt)}
        await msg.reply_text(f"🗜️ Ab apni <b>Photo</b> bhejein — exact <b>{txt} KB</b> ke andar compress kar dunga:", parse_mode=ParseMode.HTML)
        return

    if state and state["action"] == "fl:merge_collect":
        buf = MERGE_BUF.setdefault(uid, [])
        if len(buf) >= 15:
            await msg.reply_text("⚠️ Max 15 files limit! Niche 'Create Merged PDF' dabao.")
            return
        if msg.photo:
            tg_f = await msg.photo[-1].get_file()
            buf.append(("img", bytes(await tg_f.download_as_bytearray())))
        elif msg.document and msg.document.file_name.lower().endswith(".pdf"):
            tg_f = await msg.document.get_file()
            buf.append(("pdf", bytes(await tg_f.download_as_bytearray())))
        elif msg.document and msg.document.mime_type and msg.document.mime_type.startswith("image/"):
            tg_f = await msg.document.get_file()
            buf.append(("img", bytes(await tg_f.download_as_bytearray())))
        else:
            await msg.reply_text("❌ Sirf Photo ya PDF bhejein!")
            return
        await msg.reply_text(
            f"✅ File #{len(buf)} added! Aur bhejein ya niche tap karein:",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"📑 Create Merged PDF ({len(buf)})", callback_data="fl:merge_go")], [InlineKeyboardButton(i18n.tr(lang, "cancel"), callback_data="hub:fl")]]),
        )
        return

    if state and state["action"] in ("fl:kb_img", "fl:pass", "fl:scan"):
        if not msg.photo and not (msg.document and msg.document.mime_type and msg.document.mime_type.startswith("image/")):
            await msg.reply_text("📸 Bhai sirf <b>Photo / Image</b> bhejein!", parse_mode=ParseMode.HTML)
            return
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"))
            return
        act, tkb = state["action"], state.get("target_kb", 50)
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("⚙️ Processing...")
        tg_f = await (msg.photo[-1].get_file() if msg.photo else msg.document.get_file())
        raw = bytes(await tg_f.download_as_bytearray())
        eng.STATS["files_done"] += 1

        if act == "fl:kb_img":
            out_b = await asyncio.to_thread(eng._compress_to_target_kb, raw, tkb)
            bio = BytesIO(out_b); bio.name = f"photo_{tkb}kb.jpg"
            await msg.reply_document(bio, caption=f"✅ Done! Size: <b>{len(out_b)/1024:.1f} KB</b>", parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "hub:fl"))
        elif act == "fl:pass":
            out_b = await asyncio.to_thread(eng._make_passport_a4_pdf, raw)
            bio = BytesIO(out_b); bio.name = "Passport_12_A4.pdf"
            await msg.reply_document(bio, caption="🪪 <b>12 Passport Photos A4 PDF Ready!</b>", parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "hub:fl"))
        elif act == "fl:scan":
            out_b = await asyncio.to_thread(eng._make_camscan_pdf, raw)
            bio = BytesIO(out_b); bio.name = "Clean_Scan.pdf"
            await msg.reply_document(bio, caption="📃 <b>CamScanner PDF Ready!</b>", parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "hub:fl"))
        await wm.delete()
        return

    if state and state["action"] in ("fl:qr", "fl:tts", "fl:tpdf") and txt:
        ok, _ = await eng.consume_credit(uid, OWNER_ID, 1)
        if not ok:
            await msg.reply_text(i18n.tr(lang, "no_credits"))
            return
        act = state["action"]
        PENDING_INPUT.pop(uid, None)
        wm = await msg.reply_text("⚡ Taiyaar ho raha hai...")
        eng.STATS["files_done"] += 1

        if act == "fl:qr":
            png_b = await asyncio.to_thread(eng._make_qr_png, txt)
            bio = BytesIO(png_b); bio.name = "qrcode.png"
            await msg.reply_photo(bio, caption="📲 <b>HD QR Code Ready!</b>", parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "fl:qr"))
        elif act == "fl:tts":
            mp3_b = await eng.make_tts_voice(txt, lang)
            bio = BytesIO(mp3_b); bio.name = "AI_Voice.mp3"
            await msg.reply_audio(bio, title="AI Voice", caption="🎙️ <b>Studio AI Voice Ready!</b>", parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "fl:tts"))
        elif act == "fl:tpdf":
            pdf_b = await asyncio.to_thread(eng._make_clean_text_pdf, "Document Notes", txt)
            bio = BytesIO(pdf_b); bio.name = "Notes.pdf"
            await msg.reply_document(bio, caption="📝 <b>Clean PDF Ready!</b>", parse_mode=ParseMode.HTML, reply_markup=user_footer_kb(lang, "fl:tpdf"))
        await wm.delete()
        return

    # --- 9. Direct Link Auto-Detect ---
    media_url = eng.is_supported_media_url(txt)
    if media_url:
        await send_quality_picker(msg, media_url, is_edit=False)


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
    <title>TG-SuperHub Pro — AI, Video Downloader, Govt Schemes & Directory</title>
    <style>body{{font-family:system-ui,sans-serif;max-width:800px;margin:30px auto;padding:0 16px;line-height:1.65;color:#111}}
    .btn{{display:inline-block;background:#0088cc;color:#fff;padding:12px 24px;border-radius:8px;text-decoration:none;font-weight:700}}
    .card{{background:#f5f7fa;padding:16px;border-radius:10px;margin:16px 0}}</style></head><body>
    <h1>🚀 TG-SuperHub Pro Portal</h1>
    <p><a class="btn" href="https://t.me/{BOT_USERNAME}">📲 Open Telegram Bot</a></p>
    <div class="card"><h2>📡 Verified Telegram Channels</h2><ul>{chans_html or '<li>Submit your channel via bot!</li>'}</ul></div>
    <div class="card"><h2>📚 Latest Guides & Govt Schemes</h2><ul>{posts_html or '<li>Updating daily...</li>'}</ul></div>
    </body></html>"""
    return web.Response(text=page, content_type="text/html")


async def web_seo_post(request):
    slug = request.match_info["slug"]
    doc = await eng.SEO_COLL.find_one({"slug": slug}) if eng.SEO_COLL is not None else None
    if not doc:
        return web.Response(text="Not Found", status=404)
    title = html.escape(doc["title"])
    body = html.escape(doc["body"]).replace("\n", "<br>")
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title></head>
    <body style="font-family:system-ui;max-width:780px;margin:30px auto;padding:0 16px;line-height:1.7">
    <h1>{title}</h1><p>{body}</p><hr><p><a href="https://t.me/{BOT_USERNAME}">🚀 Open on Telegram</a></p></body></html>"""
    return web.Response(text=page, content_type="text/html")


async def web_channel_page(request):
    uname = "@" + request.match_info["uname"].lower().lstrip("@")
    doc = await eng.CHANNELS_COLL.find_one({"username": uname}) if eng.CHANNELS_COLL is not None else None
    if not doc:
        return web.Response(text="Not Found", status=404)
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(doc['title'])}</title></head>
    <body style="font-family:system-ui;max-width:720px;margin:40px auto;padding:0 16px">
    <h1>📡 {html.escape(doc['title'])}</h1><p>{doc['subs']} subscribers</p>
    <p><a href="https://t.me/{uname.lstrip('@')}">📲 Join Channel</a></p></body></html>"""
    return web.Response(text=page, content_type="text/html")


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
            await BOT_REF.send_message(uid, "🎉 <b>+5 Free Credits</b> add ho gaye!", parse_mode=ParseMode.HTML)
        except Exception:
            pass
    return web.Response(text=f"<h2>✅ +5 Credits Added!</h2><a href='https://t.me/{BOT_USERNAME}'>Back to Bot</a>", content_type="text/html")


# ================= MAIN =================

async def main():
    global BOT_USERNAME, BOT_REF
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN zaroori hai!")

    await eng.init_db()

    req = HTTPXRequest(connection_pool_size=256, read_timeout=60.0, write_timeout=60.0, connect_timeout=20.0, pool_timeout=60.0)
    app = ApplicationBuilder().token(BOT_TOKEN).request(req).concurrent_updates(True).build()
    BOT_REF = app.bot

    me = await app.bot.get_me()
    BOT_USERNAME = me.username

    await app.bot.set_my_commands([
        BotCommand("start", "🏠 Main Studio Menu"),
        BotCommand("ai", "🤖 Continuous AI Chat"),
        BotCommand("dl", "🎬 Video & Song Downloader"),
        BotCommand("quiz", "🎯 Custom Quiz Builder"),
        BotCommand("tools", "🧰 Smart Utility Tools"),
        BotCommand("support", "🆘 Help & Report Issue"),
    ])

    app.add_handler(CommandHandler(["start", "menu", "help"], cmd_start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler(["ai", "dl", "quiz", "tools", "support"], cmd_shortcut, filters=filters.ChatType.PRIVATE))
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
