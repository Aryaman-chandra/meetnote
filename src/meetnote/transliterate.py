"""Conversational Devanagari -> Romanized Hinglish transliterator (100% offline, zero deps).

Turns Hindi Devanagari text (e.g. "ठीक है ये मैं देख लूंगा") into natural,
diacritic-free Romanized Hinglish ("thik hai ye mai dekh lunga"), while leaving
existing English words, numbers, and punctuation completely untouched.
"""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from meetnote.models import TranscriptSegment

_DEVANAGARI_TOKEN_RE = re.compile(r"[\u0900-\u097F]+")

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

# High-frequency conversational Hinglish words & common English loanwords that
# Whisper writes phonetically in Devanagari when language="hi".
_COMMON_HINGLISH_WORDS: dict[str, str] = {
    # Pronouns & core grammar
    "मैं": "mai",
    "मै": "mai",
    "में": "mein",
    "मे": "mein",
    "है": "hai",
    "हैं": "hain",
    "हूँ": "hu",
    "हूं": "hu",
    "हो": "ho",
    "था": "tha",
    "थी": "thi",
    "थे": "the",
    "थीं": "thi",
    "ये": "ye",
    "यह": "ye",
    "वो": "wo",
    "वह": "wo",
    "हम": "hum",
    "तुम": "tum",
    "आप": "aap",
    "तुम्हारे": "tumhare",
    "तुम्हारा": "tumhara",
    "तुम्हारी": "tumhari",
    "हमारे": "hamare",
    "हमारा": "hamara",
    "हमारी": "hamari",
    "मेरे": "mere",
    "मेरा": "mera",
    "मेरी": "meri",
    "मुझे": "mujhe",
    "मुझको": "mujhko",
    "उनका": "unka",
    "उनकी": "unki",
    "उनके": "unke",
    "उनको": "unko",
    "उसका": "uska",
    "उसकी": "uski",
    "उसके": "uske",
    "उसको": "usko",
    "इसका": "iska",
    "इसकी": "iski",
    "इसके": "iske",
    "इसको": "isko",
    "अपना": "apna",
    "अपनी": "apni",
    "अपने": "apne",
    "सब": "sab",
    "कुछ": "kuch",
    "कोई": "koi",
    "किसी": "kisi",
    # Negation, affirmations, conjunctions, question words
    "नहीं": "nahi",
    "नही": "nahi",
    "ना": "na",
    "हाँ": "haan",
    "हां": "haan",
    "हा": "ha",
    "जी": "ji",
    "ठीक": "thik",
    "अच्छा": "accha",
    "अच्छी": "acchi",
    "अच्छे": "acche",
    "क्या": "kya",
    "क्यों": "kyu",
    "क्यो": "kyu",
    "क्योंकि": "kyuki",
    "क्योकि": "kyuki",
    "कैसे": "kaise",
    "कैसा": "kaisa",
    "कैसी": "kaisi",
    "कब": "kab",
    "कहाँ": "kahan",
    "कहां": "kahan",
    "कहा": "kaha",
    "यहाँ": "yahan",
    "यहां": "yahan",
    "वहाँ": "wahan",
    "वहां": "wahan",
    "और": "aur",
    "या": "ya",
    "तो": "toh",
    "भी": "bhi",
    "ही": "hi",
    "कि": "ki",
    "की": "ki",
    "के": "ke",
    "का": "ka",
    "को": "ko",
    "से": "se",
    "पर": "par",
    "पे": "pe",
    "तक": "tak",
    "लेकिन": "lekin",
    "मगर": "magar",
    "अगर": "agar",
    "बल्कि": "balki",
    "ताकि": "taki",
    "जब": "jab",
    "तब": "tab",
    "अब": "ab",
    "अभी": "abhi",
    "फिर": "phir",
    "पिर": "phir",
    "सिर्फ": "sirf",
    "बस": "bas",
    "वैसे": "waise",
    "ऐसे": "aise",
    "ऐसा": "aisa",
    "ऐसी": "aisi",
    "जैसे": "jaise",
    "जैसा": "jaisa",
    "जैसी": "jaisi",
    "इसलिए": "isliye",
    "क्योंकी": "kyuki",
    # Common everyday verbs/adjectives/nouns
    "बहुत": "bahut",
    "ज़्यादा": "zyada",
    "ज्यादा": "zyada",
    "जादा": "zyada",
    "थोड़ा": "thoda",
    "थोड़ी": "thodi",
    "थोड़े": "thode",
    "बिल्कुल": "bilkul",
    "ज़रूरी": "zaroori",
    "जरूरी": "zaroori",
    "ज़रूर": "zaroor",
    "जरूर": "zaroor",
    "मतलब": "matlab",
    "बात": "baat",
    "बातें": "baatein",
    "काम": "kaam",
    "लोग": "log",
    "लोगों": "logon",
    "साथ": "sath",
    "पास": "paas",
    "बाद": "baad",
    "पहले": "pehle",
    "पहला": "pehla",
    "आज": "aaj",
    "कल": "kal",
    "सुबह": "subah",
    "शाम": "shaam",
    "रात": "raat",
    "दिन": "din",
    "साल": "saal",
    "महीने": "mahine",
    "हफ्ते": "hafte",
    "भाई": "bhai",
    "यार": "yaar",
    "दोस्त": "dost",
    "दीदी": "didi",
    "घर": "ghar",
    "बाहर": "bahar",
    "बहार": "bahar",
    "अंदर": "andar",
    "ऊपर": "upar",
    "नीचे": "neeche",
    "आगे": "aage",
    "पीछे": "peeche",
    "सही": "sahi",
    "गलत": "galat",
    "नया": "naya",
    "नई": "nayi",
    "नए": "naye",
    "पुराना": "purana",
    "बड़ा": "bada",
    "बड़ी": "badi",
    "बड़े": "bade",
    "छोटा": "chota",
    "छोटी": "choti",
    "छोटे": "chote",
    "पूरा": "poora",
    "पूरी": "poori",
    "पूरे": "poore",
    "वाला": "wala",
    "वाली": "wali",
    "वाले": "wale",
    "चीज़": "cheez",
    "चीज": "cheez",
    "चीज़ें": "cheezein",
    "चीजे": "cheezein",
    "तरीके": "tarike",
    "तरीका": "tarika",
    "हिसाब": "hisab",
    "वजह": "wajah",
    "जगह": "jagah",
    "पैसा": "paisa",
    "पैसे": "paise",
    "रुपये": "rupaye",
    "रुपए": "rupaye",
    "रूपय": "rupaye",
    "देख": "dekh",
    "देखो": "dekho",
    "लूंगा": "lunga",
    "लूँगा": "lunga",
    "लूंगी": "lungi",
    "लूँगी": "lungi",
    "दूंगा": "dunga",
    "दूँगा": "dunga",
    "करूंगा": "karunga",
    "करूँगा": "karunga",
    "करूंगी": "karungi",
    "करना": "karna",
    "करके": "karke",
    "करते": "karte",
    "करता": "karta",
    "करती": "karti",
    "रहा": "raha",
    "रही": "rahi",
    "रहे": "rahe",
    "गया": "gaya",
    "गयी": "gayi",
    "गई": "gayi",
    "गए": "gaye",
    "आया": "aaya",
    "आई": "aayi",
    "आए": "aaye",
    "लिया": "liya",
    "दिया": "diya",
    "किया": "kiya",
    "हुआ": "hua",
    "हुई": "hui",
    "हुए": "hue",
    "होता": "hota",
    "होती": "hoti",
    "होते": "hote",
    "होगा": "hoga",
    "होगी": "hogi",
    "होंगे": "honge",
    "सकता": "sakta",
    "सकती": "sakti",
    "सकते": "sakte",
    "चाहिए": "chahiye",
    "पड़ेगा": "padega",
    "पड़ता": "padta",
    "लगता": "lagta",
    "लगती": "lagti",
    "लगते": "lagte",
    "लगा": "laga",
    "बोल": "bol",
    "बोला": "bola",
    "बोलते": "bolte",
    "बोलता": "bolta",
    "सोच": "soch",
    "सोचा": "socha",
    "पता": "pata",
    "मालूम": "maloom",
    "समझ": "samajh",
    "शुरू": "shuru",
    "खत्म": "khatam",
    "चालू": "chalu",
    "बंद": "band",
    "बाकी": "baki",
    "आखिरी": "aakhiri",
    "वापस": "wapas",
    "एकदम": "ekdam",
    "शायद": "shayad",
    "सच": "sach",
    "वजन": "wajan",
    "कदम": "kadam",
    # Common workplace/tech English loanwords Whisper often writes in Devanagari
    "मीटिंग": "meeting",
    "ऑफिस": "office",
    "ऑफ़िस": "office",
    "बिजनेस": "business",
    "बिज़नेस": "business",
    "आइडिया": "idea",
    "आइडियाज": "ideas",
    "प्रॉडक्ट": "product",
    "प्रोडक्ट": "product",
    "कंपनी": "company",
    "टीम": "team",
    "टीम्स": "teams",
    "टाइम": "time",
    "प्रोजेक्ट": "project",
    "क्लाइंट": "client",
    "मार्केट": "market",
    "डिमांड": "demand",
    "स्टॉक": "stock",
    "स्केल": "scale",
    "मार्जिन": "margin",
    "वॉल्यूम": "volume",
    "वॉल्यूम्स": "volumes",
    "कमोडिटी": "commodity",
    "प्रॉफिट": "profit",
    "फिल्ड": "field",
    "फील्ड": "field",
    "प्रोफेशनली": "professionally",
    "एक्जिक्यूट": "execute",
    "एग्जीक्यूट": "execute",
    "डिरेक्शन": "direction",
    "डायरेक्शन": "direction",
    "अल्टिमेटली": "ultimately",
    "अल्टीमेटली": "ultimately",
    "जॉइन": "join",
    "जोइन": "join",
    "कैंडल": "candle",
    "ग्रुप": "group",
    "ग्रूप": "group",
    "सॉफ्टवेयर": "software",
    "क्रिदेंशल्स": "credentials",
    "क्रेडेंशियल्स": "credentials",
    "बेंच": "bench",
    "ट्रांस्पेरेंट": "transparent",
    "सोल्यूशन": "solution",
    "सॉल्यूशन": "solution",
    "सोप": "soap",
    "डिफरेंस": "difference",
    "डिफ्रेंसियेशन": "differentiation",
    "क्रेडिट": "credit",
    "इनोवेट": "innovate",
    "क्लासिकल": "classical",
    "फिफ्टी": "fifty",
    "इमोशनल": "emotional",
    "अटैचमेंट": "attachment",
    "क्वांटिटी": "quantity",
    "नॉर्मल": "normal",
    "सिस्टम": "system",
    "मॉडल": "model",
    "डिजाइन": "design",
    "टेस्ट": "test",
    "रिलीज": "release",
    "अपडेट": "update",
    "फीचर": "feature",
    "डेटा": "data",
    "इश्यू": "issue",
    "कॉल": "call",
    "मैसेज": "message",
    "ईमेल": "email",
    "मेल": "mail",
    "रिपोर्ट": "report",
    "बजट": "budget",
    "प्राइस": "price",
    "प्लान": "plan",
}

_INDEPENDENT_VOWELS: dict[str, str] = {
    "अ": "a",
    "आ": "aa",
    "इ": "i",
    "ई": "ee",
    "उ": "u",
    "ऊ": "oo",
    "ऋ": "ri",
    "ए": "e",
    "ऐ": "ai",
    "ओ": "o",
    "औ": "au",
    "ऑ": "o",
    "ॲ": "a",
    "ऍ": "a",
    "ऎ": "e",
    "ऒ": "o",
}

_MATRAS: dict[str, str] = {
    "ा": "a",
    "ि": "i",
    "ी": "i",
    "ु": "u",
    "ू": "u",
    "ृ": "ri",
    "ॄ": "ri",
    "े": "e",
    "ै": "ai",
    "ो": "o",
    "ौ": "au",
    "ॉ": "o",
    "ॅ": "e",
    "ॆ": "e",
    "ॊ": "o",
}

_CONSONANTS: dict[str, str] = {
    "क": "k",
    "ख": "kh",
    "ग": "g",
    "घ": "gh",
    "ङ": "ng",
    "च": "ch",
    "छ": "chh",
    "ज": "j",
    "झ": "jh",
    "ञ": "ny",
    "ट": "t",
    "ठ": "th",
    "ड": "d",
    "ढ": "dh",
    "ण": "n",
    "त": "t",
    "थ": "th",
    "द": "d",
    "ध": "dh",
    "न": "n",
    "प": "p",
    "फ": "ph",
    "ब": "b",
    "भ": "bh",
    "म": "m",
    "य": "y",
    "र": "r",
    "ल": "l",
    "ळ": "l",
    "व": "v",
    "श": "sh",
    "ष": "sh",
    "स": "s",
    "ह": "h",
    # Precomposed nukta consonants
    "क़": "q",
    "ख़": "kh",
    "ग़": "gh",
    "ज़": "z",
    "ड़": "d",
    "ढ़": "dh",
    "फ़": "f",
    "य़": "y",
    "ऩ": "n",
    "ऱ": "r",
}

_NUKTA_OVERRIDES: dict[str, str] = {
    "क": "q",
    "ख": "kh",
    "ग": "gh",
    "ज": "z",
    "ड": "d",
    "ढ": "dh",
    "फ": "f",
}

_LABIALS = {"प", "फ", "ब", "भ", "म", "फ़"}
_CLUSTER_FINAL_KEEP_SCHWA = {"य", "र", "व", "ल", "न", "म"}
_HALANT = "्"
_NUKTA = "़"
_NASALS = {"ं", "ँ"}


def _transliterate_devanagari_word(word: str) -> str:
    """Transliterate a single Devanagari token into natural conversational Hinglish."""
    norm = unicodedata.normalize("NFC", word)
    if norm in _COMMON_HINGLISH_WORDS:
        return _COMMON_HINGLISH_WORDS[norm]

    # Fast path for Devanagari punctuation / digits
    if all(ch in "०१२३४५६७८९।॥" for ch in norm):
        return norm.translate(_DEVANAGARI_DIGITS).replace("॥", ".").replace("।", ".")

    # Tokenize into structured syllable units:
    # ("V", roman) | ("C", base_char, roman, has_halant, matra_roman, has_nasal) | ("RAW", text)
    units: list[dict] = []
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch in "।॥":
            units.append({"kind": "RAW", "text": "."})
            i += 1
            continue
        if ch in "०१२३४५६७८९":
            units.append({"kind": "RAW", "text": ch.translate(_DEVANAGARI_DIGITS)})
            i += 1
            continue
        if ch in _INDEPENDENT_VOWELS:
            rom = _INDEPENDENT_VOWELS[ch]
            nasal = False
            i += 1
            if i < n and norm[i] in _NASALS:
                nasal = True
                i += 1
            units.append({"kind": "V", "roman": rom, "nasal": nasal})
            continue
        if ch in _CONSONANTS:
            base = ch
            rom = _CONSONANTS[ch]
            i += 1
            if i < n and norm[i] == _NUKTA:
                rom = _NUKTA_OVERRIDES.get(base, rom)
                i += 1
            has_halant = False
            matra = ""
            nasal = False
            if i < n and norm[i] == _HALANT:
                has_halant = True
                i += 1
            elif i < n and norm[i] in _MATRAS:
                matra = _MATRAS[norm[i]]
                i += 1
            if i < n and norm[i] in _NASALS:
                nasal = True
                i += 1
            if i < n and norm[i] == "ः":
                matra = (matra or "a") + "h"
                i += 1
            units.append(
                {
                    "kind": "C",
                    "base": base,
                    "roman": rom,
                    "halant": has_halant,
                    "matra": matra,
                    "nasal": nasal,
                }
            )
            continue
        if ch in _NASALS:
            units.append({"kind": "RAW", "text": "n"})
            i += 1
            continue
        if ch == "ः":
            units.append({"kind": "RAW", "text": "h"})
            i += 1
            continue
        i += 1

    # Assemble with Hindi schwa deletion
    out: list[str] = []
    total = len(units)
    for idx, u in enumerate(units):
        kind = u["kind"]
        if kind == "RAW":
            out.append(u["text"])
            continue
        if kind == "V":
            out.append(u["roman"])
            if u["nasal"]:
                nxt = units[idx + 1] if idx + 1 < total else None
                out.append("m" if (nxt and nxt.get("base") in _LABIALS) else "n")
            continue

        # Consonant unit
        out.append(u["roman"])
        if u["halant"]:
            continue

        if u["matra"]:
            out.append(u["matra"])
        else:
            # Decide whether to keep or delete inherent schwa 'a'
            prev = units[idx - 1] if idx > 0 else None
            nxt = units[idx + 1] if idx + 1 < total else None
            prev_halant = bool(prev and prev["kind"] == "C" and prev["halant"])
            is_last = idx == total - 1
            keep_schwa = True

            if is_last:
                # Delete word-final schwa on multi-unit words unless closing a cluster like 'satya'
                if total >= 2 and not (prev_halant and u["base"] in _CLUSTER_FINAL_KEEP_SCHWA):
                    keep_schwa = False
            elif idx > 0 and not prev_halant and not u["nasal"]:
                # Medial schwa syncope: drop inherent 'a' before a vowel-bearing next consonant
                # (e.g., करना -> karna, सकते -> sakte, मिलता -> milta, बोलता -> bolta)
                if nxt and nxt["kind"] == "C" and not nxt["halant"]:
                    nxt_has_explicit_vowel = bool(nxt["matra"])
                    nxt_is_last = (idx + 1) == (total - 1)
                    if nxt_has_explicit_vowel and not nxt_is_last:
                        keep_schwa = False
                    elif nxt_has_explicit_vowel and nxt_is_last:
                        keep_schwa = False
                    elif not nxt_has_explicit_vowel and not nxt_is_last:
                        # e.g. समझना (sa-ma-jha-na -> samajhna: keep on 2nd, drop on 3rd)
                        keep_schwa = True

            if keep_schwa:
                out.append("a")

        if u["nasal"]:
            nxt = units[idx + 1] if idx + 1 < total else None
            out.append("m" if (nxt and nxt.get("base") in _LABIALS) else "n")

    return "".join(out)


def has_devanagari(text: str) -> bool:
    """Return True if the string contains any Devanagari characters."""
    return bool(_DEVANAGARI_TOKEN_RE.search(text or ""))


def devanagari_to_hinglish(text: str) -> str:
    """Convert any Devanagari spans in `text` to natural Romanized Hinglish."""
    if not text or not has_devanagari(text):
        return text
    converted = _DEVANAGARI_TOKEN_RE.sub(
        lambda m: _transliterate_devanagari_word(m.group(0)),
        text,
    )
    # Clean up spacing around Devanagari danda -> period
    converted = re.sub(r"\s+\.", ".", converted)
    return converted


def romanize_segments(segments: list[TranscriptSegment]) -> list[TranscriptSegment]:
    """Convert all Devanagari text and word timestamps in segments to Romanized Hinglish."""
    for seg in segments:
        if seg.text:
            seg.text = devanagari_to_hinglish(seg.text)
        for w in seg.words:
            if w.word:
                w.word = devanagari_to_hinglish(w.word)
    return segments
