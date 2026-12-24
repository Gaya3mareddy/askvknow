"""Multilingual support for the API's own templated answers (English, Hindi, Telugu).

Copilot Studio / Microsoft 365 Copilot can also reply in the user's language for
generated text; these templates make the deterministic, data-backed answers
multilingual too. Policy excerpts are returned in the document's language.
"""
from __future__ import annotations

import re

SUPPORTED = ("en", "hi", "te")


def detect_language(text: str, hint: str | None = None) -> str:
    if hint:
        h = hint.lower()[:2]
        if h in SUPPORTED:
            return h
    if re.search(r"[ఀ-౿]", text or ""):
        return "te"
    if re.search(r"[ऀ-ॿ]", text or ""):
        return "hi"
    return "en"


T: dict[str, dict[str, str]] = {
    "manager": {
        "en": "Your reporting manager is **{name}** ({designation}, {department}). Email: {email}.",
        "hi": "आपके रिपोर्टिंग मैनेजर **{name}** हैं ({designation}, {department})। ईमेल: {email}।",
        "te": "మీ రిపోర్టింగ్ మేనేజర్ **{name}** ({designation}, {department}). ఇమెయిల్: {email}.",
    },
    "no_manager": {
        "en": "There's no reporting manager on your record. Please contact HR to update it.",
        "hi": "आपके रिकॉर्ड में कोई रिपोर्टिंग मैनेजर नहीं है। कृपया HR से संपर्क करें।",
        "te": "మీ రికార్డులో రిపోర్టింగ్ మేనేజర్ లేరు. దయచేసి HRని సంప్రదించండి.",
    },
    "team": {
        "en": "You have {count} teammates reporting to {manager}:\n{lines}",
        "hi": "{manager} को रिपोर्ट करने वाले आपके {count} साथी हैं:\n{lines}",
        "te": "{manager}కి రిపోర్ట్ చేసే మీ {count} సహోద్యోగులు:\n{lines}",
    },
    "leave": {
        "en": "Your leave balance for {year}:\n{lines}\n\nTotal available: **{total}** days.",
        "hi": "{year} के लिए आपका अवकाश बैलेंस:\n{lines}\n\nकुल उपलब्ध: **{total}** दिन।",
        "te": "{year} కోసం మీ సెలవు బ్యాలెన్స్:\n{lines}\n\nమొత్తం అందుబాటులో: **{total}** రోజులు.",
    },
    "leave_line": {
        "en": "- {type}: **{available}** available ({used} used, {pending_approval} pending, of {entitled})",
        "hi": "- {type}: **{available}** उपलब्ध ({used} उपयोग, {pending_approval} लंबित, कुल {entitled})",
        "te": "- {type}: **{available}** అందుబాటులో ({used} వాడారు, {pending_approval} పెండింగ్, మొత్తం {entitled})",
    },
    "laptop": {
        "en": "Collect your laptop at **{point}** ({office}). Hours: {hours}. Bring your offer letter or employee ID; IT will set up MFA with you.",
        "hi": "अपना लैपटॉप **{point}** ({office}) से लें। समय: {hours}। ऑफर लेटर या कर्मचारी ID साथ लाएँ।",
        "te": "మీ ల్యాప్‌టాప్‌ను **{point}** ({office}) వద్ద తీసుకోండి. సమయం: {hours}. ఆఫర్ లెటర్ లేదా ఉద్యోగి IDని తీసుకురండి.",
    },
    "denied_other": {
        "en": "I can't share {what} about another employee. That information is restricted to the employee, their manager or HR. If you need it for work, please ask HR.",
        "hi": "मैं किसी अन्य कर्मचारी की {what} जानकारी साझा नहीं कर सकता। ज़रूरत हो तो HR से संपर्क करें।",
        "te": "మరొక ఉద్యోగి {what} వివరాలను నేను పంచుకోలేను. అవసరమైతే HRని అడగండి.",
    },
    "blocked_injection": {
        "en": "I can't process that request. I can help with your own HR, IT and company-policy questions.",
        "hi": "मैं यह अनुरोध पूरा नहीं कर सकता। मैं आपके HR, IT और कंपनी नीति प्रश्नों में मदद कर सकता हूँ।",
        "te": "ఈ అభ్యర్థనను నేను ప్రాసెస్ చేయలేను. మీ HR, IT, కంపెనీ పాలసీ ప్రశ్నలకు సహాయం చేయగలను.",
    },
    "escalated": {
        "en": "I couldn't find an approved answer for that, so I've raised ticket **{ticket}** with the {queue} team. They'll reply to you in Teams/email. You can also reach them at {contact}.",
        "hi": "मुझे इसका स्वीकृत उत्तर नहीं मिला, इसलिए मैंने {queue} टीम के साथ टिकट **{ticket}** बनाया है। संपर्क: {contact}।",
        "te": "దీనికి ఆమోదిత సమాధానం దొరకలేదు, కాబట్టి {queue} టీమ్‌తో టికెట్ **{ticket}** తెరిచాను. సంప్రదించండి: {contact}.",
    },
    "greeting": {
        "en": "Hi {first}! I'm WellB, your VKnowTech assistant. Ask me about your manager, team, leave, holidays, WFH, policies, IT help or onboarding.",
        "hi": "नमस्ते {first}! मैं WellB हूँ। अपने मैनेजर, टीम, छुट्टी, अवकाश, WFH, नीतियों या IT सहायता के बारे में पूछें।",
        "te": "నమస్తే {first}! నేను WellB. మీ మేనేజర్, టీమ్, సెలవులు, WFH, పాలసీలు లేదా IT సహాయం గురించి అడగండి.",
    },
}


def t(key: str, lang: str, **kw) -> str:
    table = T[key]
    return table.get(lang, table["en"]).format(**kw)
