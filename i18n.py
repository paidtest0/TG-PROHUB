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
        "welcome_title": "✨ <b>TG-SUPERHUB PRO STUDIO</b> ✨",
        "choose_lang": "🌐 <b>Apni Pasandida Language Chunein:</b>\n<i>Poora bot aur AI isi bhasha me baat karega!</i>",
        "home_hint": "👇 <i>Koi bhi Video Link seedha bhejein, ya niche se feature chunein:</i>",
        "btn_dl": "🎬 Download Studio",
        "btn_ai": "🤖 AI Chat (ChatGPT)",
        "btn_car": "🎓 Study, Quiz & Jobs",
        "btn_cr": "📡 Creator & Escrow",
        "btn_fl": "🧰 Smart Utility Tools",
        "btn_seo": "🌐 Live SEO Portal",
        "btn_pro": "💎 Pro VIP Pass",
        "btn_ref": "🎁 Refer & Earn",
        "btn_prof": "👤 Profile",
        "btn_lang": "🌐 Language",
        "btn_sup": "🆘 Support / Issue",
        "btn_own": "👑 OWNER CONTROL CENTER",
        "back_main": "🏠 Main Menu",
        "cancel": "✖️ Cancel",
        "no_credits": "⚠️ Aapke Free Credits khatam ho gaye hain!\n🎁 Dost ko Refer karke +10 Credits lein ya 💎 Pro Pass activate karein.",
        "err_friendly": "😔 Maaf kijiye! Is task me thodi dikkat aayi.\nAap dobara try karein ya niche button se seedha Support ko report bhej dein:",
    },
    "hindi": {
        "welcome_title": "✨ <b>टीजी-सुपरहब प्रो स्टूडियो</b> ✨",
        "choose_lang": "🌐 <b>अपनी पसंदीदा भाषा चुनें:</b>\n<i>पूरा बॉट और AI इसी भाषा में काम करेगा!</i>",
        "home_hint": "👇 <i>कोई भी वीडियो लिंक सीधे भेजें, या नीचे से विकल्प चुनें:</i>",
        "btn_dl": "🎬 डाउनलोड स्टूडियो",
        "btn_ai": "🤖 AI चैट (ChatGPT जैसा)",
        "btn_car": "🎓 पढ़ाई, क्विज़ और योजनाएं",
        "btn_cr": "📡 क्रिएटर और एस्क्रो",
        "btn_fl": "🧰 स्मार्ट फाइल टूल्स",
        "btn_seo": "🌐 गूगल SEO पोर्टल",
        "btn_pro": "💎 प्रो VIP पास",
        "btn_ref": "🎁 रेफर और कमाएं",
        "btn_prof": "👤 मेरी प्रोफाइल",
        "btn_lang": "🌐 भाषा बदलें",
        "btn_sup": "🆘 मदद / शिकायत",
        "btn_own": "👑 ओनर कंट्रोल पैनल",
        "back_main": "🏠 मुख्य मेनू",
        "cancel": "✖️ रद्द करें",
        "no_credits": "⚠️ आपके मुफ्त क्रेडिट समाप्त हो गए हैं!\n🎁 दोस्त को रेफर करें या 💎 प्रो पास लें।",
        "err_friendly": "😔 क्षमा करें! इस कार्य में कुछ तकनीकी समस्या आई।\nकृपया पुनः प्रयास करें या नीचे से सीधे सहायता टीम को भेजें:",
    },
    "english": {
        "welcome_title": "✨ <b>TG-SUPERHUB PRO STUDIO</b> ✨",
        "choose_lang": "🌐 <b>Choose Your Preferred Language:</b>\n<i>The entire bot and AI will adapt to your language!</i>",
        "home_hint": "👇 <i>Paste any video link directly, or pick a studio below:</i>",
        "btn_dl": "🎬 Download Studio",
        "btn_ai": "🤖 AI Chat (ChatGPT)",
        "btn_car": "🎓 Study, Quiz & Govt",
        "btn_cr": "📡 Creator & Escrow",
        "btn_fl": "🧰 Smart File Tools",
        "btn_seo": "🌐 Google SEO Site",
        "btn_pro": "💎 Pro VIP Pass",
        "btn_ref": "🎁 Refer & Earn",
        "btn_prof": "👤 Profile",
        "btn_lang": "🌐 Language",
        "btn_sup": "🆘 Support / Issue",
        "btn_own": "👑 OWNER CONTROL CENTER",
        "back_main": "🏠 Main Menu",
        "cancel": "✖️ Cancel",
        "no_credits": "⚠️ You have used all your free credits!\n🎁 Refer a friend for +10 credits or upgrade to 💎 Pro Pass.",
        "err_friendly": "😔 Sorry! Something went wrong while processing this.\nPlease try again or tap below to report directly to Support:",
    },
}


def tr(lang: str, key: str) -> str:
    pack = STRINGS.get(lang) or STRINGS["hinglish"]
    return pack.get(key) or STRINGS["hinglish"].get(key, key)


def ai_lang_instruction(lang: str) -> str:
    mapping = {
        "hinglish": "Reply in natural, friendly Hinglish (Hindi written in English script, easy Indian tone).",
        "hindi": "Reply in clean, natural Hindi (Devanagari script).",
        "english": "Reply in crisp, clear, professional English.",
        "marathi": "Reply in clear, natural Marathi (Devanagari script).",
        "gujarati": "Reply in clear, natural Gujarati.",
        "tamil": "Reply in clear, natural Tamil.",
        "bengali": "Reply in clear, natural Bengali.",
    }
    return mapping.get(lang, mapping["hinglish"])


def format_ai_html(raw_md: str) -> str:
    """
    Converts AI Markdown (**bold**, ### heading, ```code```, `inline`, * bullets)
    into clean Telegram HTML with ZERO ugly raw symbols!
    """
    if not raw_md:
        return ""

    # Extract fenced code blocks first so their contents stay intact
    code_blocks = []

    def _stash_code(match):
        code_txt = html.escape(match.group(2).strip())
        code_blocks.append(f"<pre><code>{code_txt}</code></pre>")
        return f"@@CODEBLOCK_{len(code_blocks)-1}@@"

    text = re.sub(r"```([a-zA-Z0-9_-]*)\n?(.*?)```", _stash_code, raw_md, flags=re.DOTALL)

    # Escape HTML safely
    text = html.escape(text)

    # Inline code `...`
    text = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)

    # Headings ### Title -> 📌 Title (Bold)
    text = re.sub(r"^#{1,6}\s+(.+)$", r"\n📌 <b>\1</b>", text, flags=re.MULTILINE)

    # Bold **text** or __text__
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)

    # Italic *text* (only single asterisk not bullet)
    text = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<i>\1</i>", text)

    # Bullet points * item or - item -> • item
    text = re.sub(r"^\s*[-*]\s+", "• ", text, flags=re.MULTILINE)

    # Clean excessive blank lines
    text = re.sub(r"\n{3,}", "\n\n", text).strip()

    # Restore code blocks
    for i, blk in enumerate(code_blocks):
        text = text.replace(f"@@CODEBLOCK_{i}@@", blk)

    return text
