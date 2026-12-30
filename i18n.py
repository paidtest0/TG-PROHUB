import re
import html

LANGUAGES = {
    "hinglish": "🇮🇳 Hinglish",
    "hindi": "🇮🇳 हिंदी",
    "english": "🇬🇧 English",
    "marathi": "🇮🇳 मराठी",
    "gujarati": "🇮🇳 ગુજરાતી",
    "tamil": "🇮🇳 தமிழ்",
    "bengali": "🇮🇳 বাংলা",
}

STRINGS = {
    "hinglish": {
        "welcome_title": "💎 <b>SUPERHUB PRO — DIGITAL STUDIO</b>",
        "choose_lang": "🌐 <b>Select Your Preferred Language</b>\n<i>Poora bot aur AI aapki chuni hui language me kaam karega.</i>",
        "home_hint": "<i>Kisi bhi video ka link seedha bhejein, ya niche se service select karein:</i>",
        "btn_dl": "🎬 Media Downloader",
        "btn_ai": "🤖 AI Assistant",
        "btn_car": "🎓 Study & Career",
        "btn_cr": "📡 Creator & Escrow",
        "btn_fl": "🧰 Utility Tools",
        "btn_seo": "🌐 Web Portal",
        "btn_pro": "💎 Upgrade Pro",
        "btn_ref": "🎁 Refer & Earn",
        "btn_prof": "👤 Profile",
        "btn_lang": "🌐 Language",
        "btn_sup": "🆘 Support",
        "btn_own": "⚙️ Admin Control Panel",
        "back": "◀️ Back",
        "back_main": "🏠 Home",
        "cancel": "✖️ Cancel",
        "no_credits": "⚠️ <b>Daily Free Credits Exhausted</b>\n\nExtra credits ke liye dost ko refer karein ya <b>Pro Pass</b> upgrade karein.",
        "err_friendly": "⚠️ <b>Request Complete Nahi Ho Payi</b>\n\nKripya kuch der baad dobara prayas karein ya Support team ko report karein.",
    },
    "hindi": {
        "welcome_title": "💎 <b>सुपरहब प्रो — डिजिटल स्टूडियो</b>",
        "choose_lang": "🌐 <b>अपनी पसंदीदा भाषा चुनें</b>\n<i>पूरा बॉट और AI आपकी चुनी हुई भाषा में काम करेगा।</i>",
        "home_hint": "<i>कोई भी वीडियो लिंक सीधे भेजें, या नीचे से सेवा चुनें:</i>",
        "btn_dl": "🎬 मीडिया डाउनलोडर",
        "btn_ai": "🤖 AI असिस्टेंट",
        "btn_car": "🎓 पढ़ाई और करियर",
        "btn_cr": "📡 क्रिएटर और एस्क्रो",
        "btn_fl": "🧰 फाइल टूल्स",
        "btn_seo": "🌐 वेब पोर्टल",
        "btn_pro": "💎 प्रो अपग्रेड",
        "btn_ref": "🎁 रेफर और कमाएं",
        "btn_prof": "👤 प्रोफाइल",
        "btn_lang": "🌐 भाषा",
        "btn_sup": "🆘 सहायता",
        "btn_own": "⚙️ एडमिन कंट्रोल पैनल",
        "back": "◀️ पीछे",
        "back_main": "🏠 होम",
        "cancel": "✖️ रद्द करें",
        "no_credits": "⚠️ <b>दैनिक मुफ्त क्रेडिट समाप्त हो गए हैं</b>\n\nअधिक क्रेडिट के लिए मित्र को आमंत्रित करें या <b>प्रो पास</b> लें।",
        "err_friendly": "⚠️ <b>अनुरोध पूरा नहीं हो सका</b>\n\nकृपया पुनः प्रयास करें या सहायता टीम को सूचित करें।",
    },
    "english": {
        "welcome_title": "💎 <b>SUPERHUB PRO — DIGITAL STUDIO</b>",
        "choose_lang": "🌐 <b>Select Your Preferred Language</b>\n<i>The entire bot and AI will operate in your chosen language.</i>",
        "home_hint": "<i>Paste any media link directly, or choose a service below:</i>",
        "btn_dl": "🎬 Media Downloader",
        "btn_ai": "🤖 AI Assistant",
        "btn_car": "🎓 Study & Career",
        "btn_cr": "📡 Creator & Escrow",
        "btn_fl": "🧰 Utility Tools",
        "btn_seo": "🌐 Web Portal",
        "btn_pro": "💎 Upgrade Pro",
        "btn_ref": "🎁 Refer & Earn",
        "btn_prof": "👤 Profile",
        "btn_lang": "🌐 Language",
        "btn_sup": "🆘 Support",
        "btn_own": "⚙️ Admin Control Panel",
        "back": "◀️ Back",
        "back_main": "🏠 Home",
        "cancel": "✖️ Cancel",
        "no_credits": "⚠️ <b>Daily Free Credits Exhausted</b>\n\nInvite a friend for bonus credits or upgrade to <b>Pro Pass</b>.",
        "err_friendly": "⚠️ <b>Unable to Process Request</b>\n\nPlease try again shortly or report this issue to Support.",
    },
}


def tr(lang: str, key: str) -> str:
    pack = STRINGS.get(lang) or STRINGS["hinglish"]
    return pack.get(key) or STRINGS["hinglish"].get(key, key)


def ai_lang_instruction(lang: str) -> str:
    mapping = {
        "hinglish": "Respond professionally in clean, polite Hinglish (Hindi in English script).",
        "hindi": "Respond professionally in clean, formal Hindi (Devanagari script).",
        "english": "Respond in crisp, structured, professional English.",
        "marathi": "Respond professionally in clear Marathi (Devanagari script).",
        "gujarati": "Respond professionally in clear Gujarati.",
        "tamil": "Respond professionally in clear Tamil.",
        "bengali": "Respond professionally in clear Bengali.",
    }
    return mapping.get(lang, mapping["hinglish"])


def format_ai_html(raw_md: str) -> str:
    if not raw_md:
        return ""
    code_blocks = []

    def _stash_code(match):
        code_txt = html.escape(match.group(2).strip())
        code_blocks.append(f"<pre><code>{code_txt}</code></pre>")
        return f"@@CODEBLOCK_{len(code_blocks)-1}@@"

    text = re.sub(r"```([a-zA-Z0-9_-]*)\n?(.*?)```", _stash_code, raw_md, flags=re.DOTALL)
    text = html.escape(text)
    text = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)
    text = re.sub(r"^#{1,6}\s+(.+)$", r"\n▸ <b>\1</b>", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"^\s*[-*]\s+", "• ", text, flags=re.MULTILINE)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()

    for i, blk in enumerate(code_blocks):
        text = text.replace(f"@@CODEBLOCK_{i}@@", blk)
    return text
