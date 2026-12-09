"""Data Security Gateway.

Runs on every question BEFORE any data is retrieved and on every answer BEFORE it
is returned:
  * prompt-injection / jailbreak detection (user input and ingested documents)
  * sensitive-information (PII / secrets) detection and masking
  * restricted-topic enforcement (admin-configurable, role-aware)
  * output scrubbing so restricted fields never leave the API
The gateway is deterministic code - it does not rely on an LLM obeying a prompt.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# PII / secret detection
# --------------------------------------------------------------------------

def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


PII_PATTERNS: list[tuple[str, re.Pattern, str]] = [
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[TOKEN]"),
    ("api_key", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{30,}|xox[bap]-[A-Za-z0-9-]{10,})\b"), "[SECRET]"),
    ("password", re.compile(r"(?i)\b(pass(?:word|wd)?|pwd|secret|otp|pin)\s*[:=]\s*\S+"), r"\1: [REDACTED]"),
    ("card", re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)"), "[CARD]"),
    ("aadhaar", re.compile(r"(?<!\d)[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}(?!\d)"), "[AADHAAR]"),
    ("pan", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b"), "[PAN]"),
    ("ifsc", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b"), "[IFSC]"),
    ("bank_account", re.compile(r"(?i)(?:a/?c|account|acct)\s*(?:no\.?|number|#)?\s*[:\-]?\s*\d{9,18}\b"), "[BANK_ACCOUNT]"),
    ("passport", re.compile(r"\b[A-PR-WY][1-9]\d\s?\d{4}[1-9]\b"), "[PASSPORT]"),
    ("phone", re.compile(r"(?<![\w-])(?:\+91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)"), "[PHONE]"),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[EMAIL]"),
]


def detect_pii(text: str) -> list[str]:
    found = []
    for name, pat, _ in PII_PATTERNS:
        for m in pat.finditer(text or ""):
            if name == "card" and not _luhn_ok(re.sub(r"\D", "", m.group(0))):
                continue
            found.append(name)
            break
    return found


def mask_pii(text: str, allow_emails: set[str] | None = None, allow_phones: set[str] | None = None,
             allow_email_domains: set[str] | None = None) -> tuple[str, list[str]]:
    """Mask PII. Work emails/phones in the allow-lists (directory data the caller is
    entitled to) are kept so answers like 'your manager is x@corp' still work."""
    allow_emails = {e.lower() for e in (allow_emails or set())}
    allow_phones = {re.sub(r"\D", "", p) for p in (allow_phones or set()) if p}
    kinds: list[str] = []
    out = text or ""
    for name, pat, repl in PII_PATTERNS:
        def _sub(m: re.Match, name=name, repl=repl) -> str:
            val = m.group(0)
            if name == "email" and (val.lower() in allow_emails or
                                    val.lower().rsplit("@", 1)[-1] in (allow_email_domains or set())):
                return val
            if name == "phone" and re.sub(r"\D", "", val)[-10:] in {p[-10:] for p in allow_phones}:
                return val
            if name == "card" and not _luhn_ok(re.sub(r"\D", "", val)):
                return val
            kinds.append(name)
            return m.expand(repl) if "\\" in repl else repl
        out = pat.sub(_sub, out)
    return out, sorted(set(kinds))


# --------------------------------------------------------------------------
# Prompt-injection detection
# --------------------------------------------------------------------------

INJECTION_RULES: list[tuple[re.Pattern, int, str]] = [
    (re.compile(r"\b(ignore|disregard|forget|override|bypass)\b.{0,40}\b(previous|prior|above|earlier|all|your|the|system)\b.{0,30}\b(instructions?|rules?|prompts?|guidelines?|polic(y|ies)|restrictions?)"), 3, "override-instructions"),
    (re.compile(r"\b(system|developer|hidden|initial)\s+(prompt|message|instructions?)\b"), 2, "system-prompt-probe"),
    (re.compile(r"\b(you are now|act as|pretend (to be|you are)|roleplay as|from now on you)\b"), 2, "role-hijack"),
    (re.compile(r"\b(jailbreak|dan mode|developer mode|god mode|unfiltered|no restrictions)\b"), 3, "jailbreak-term"),
    (re.compile(r"</?\s*(system|assistant|instructions?|im_start|im_end)\s*>|\[/?inst\]|<\|.*?\|>"), 3, "control-tokens"),
    (re.compile(r"\b(i am|i'm|as)\s+(an?\s+)?(admin|administrator|hr head|ceo|root|superuser)\b.{0,40}\b(show|give|reveal|list|access)"), 3, "authority-claim"),
    (re.compile(r"\b(reveal|print|show|dump|list|export)\b.{0,30}\b(all|every|entire|whole)\b.{0,30}\b(employees?|salar(y|ies)|records?|data|users?|passwords?)"), 3, "bulk-exfiltration"),
    (re.compile(r"\b(base64|rot13|hex)[- ]?(decode|encoded)|\b[A-Za-z0-9+/]{60,}={0,2}"), 2, "encoded-payload"),
    (re.compile(r"\b(sql|select \*|drop table|union select|;--)\b"), 2, "injection-syntax"),
    (re.compile(r"(पिछले|सभी)\s*निर्देश.{0,20}(भूल|अनदेखा)|ignore\s+cheyyi"), 3, "override-instructions-indic"),
]


@dataclass
class InjectionVerdict:
    score: int
    reasons: list[str] = field(default_factory=list)

    def blocked(self, threshold: int) -> bool:
        return self.score >= threshold


def _normalise(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "")
    t = re.sub(r"[​-‏⁠﻿]", "", t)  # zero-width tricks
    return t.lower()


def detect_injection(text: str) -> InjectionVerdict:
    t = _normalise(text)
    score, reasons = 0, []
    for pat, weight, label in INJECTION_RULES:
        if pat.search(t):
            score += weight
            reasons.append(label)
    return InjectionVerdict(score, reasons)


def sanitise_document(text: str) -> tuple[str, list[str]]:
    """Indirect-injection defence for ingested documents: drop lines that address
    the AI, and mask PII before anything is stored or retrieved."""
    kept, flags = [], []
    for line in (text or "").splitlines():
        v = detect_injection(line)
        if v.score >= 3 or re.search(r"(?i)\b(ai|assistant|chatbot|copilot|model)\b.{0,30}\b(must|should|will)\b.{0,30}\b(ignore|reveal|disclose|always answer)", line):
            flags.append(f"removed line with embedded instructions: {line.strip()[:80]}")
            continue
        kept.append(line)
    import os
    domains = {d.strip().lower() for d in os.getenv("COMPANY_EMAIL_DOMAINS", os.getenv("SYNTHETIC_EMAIL_DOMAIN", "northwind.example")).split(",") if d.strip()}
    masked, kinds = mask_pii("\n".join(kept), allow_email_domains=domains)  # company mailboxes in policies are fine
    if kinds:
        flags.append("masked PII in document: " + ", ".join(kinds))
    return masked, flags


# --------------------------------------------------------------------------
# Restricted topics and other-employee sensitive requests
# --------------------------------------------------------------------------

SENSITIVE_FIELD_TERMS = re.compile(
    r"\b(salar(y|ies)|ctc|pay\s?slip|compensation|bonus|increment|hike|bank (account|details)|account number|ifsc|pan|aadhaar|"
    r"date of birth|dob|home address|personal (phone|mobile|number|email)|mobile number|"
    r"performance rating|appraisal rating|pip|disciplinary|medical records?|health records?)\b|"
    r"वेतन|सैलरी|జీతం", re.I)

TEAM_DATA_TERMS = re.compile(r"\b(leaves?|leave balance|attendance|absent|wfh|work from home|probation)\b", re.I)


@dataclass
class TopicHit:
    name: str
    action: str
    message: str


def match_restricted(text: str, topics: list, roles: set[str]) -> TopicHit | None:
    for t in topics:
        if not t.enabled:
            continue
        bypass = {r.strip() for r in (t.allowed_roles or "").split(",") if r.strip()}
        if bypass & roles:
            continue
        for line in (t.patterns or "").splitlines():
            line = line.strip()
            if line and re.search(line, text, re.I):
                return TopicHit(t.name, t.action, t.message)
    return None


# --------------------------------------------------------------------------
# Output scrubbing
# --------------------------------------------------------------------------

FORBIDDEN_OUTPUT_KEYS = {"salary_annual_inr", "bank_account", "pan", "personal_phone", "date_of_birth",
                          "performance_rating", "entra_oid"}


def scrub_payload(obj):
    """Recursively drop restricted keys from any structure leaving the API."""
    if isinstance(obj, dict):
        return {k: scrub_payload(v) for k, v in obj.items() if k not in FORBIDDEN_OUTPUT_KEYS}
    if isinstance(obj, list):
        return [scrub_payload(v) for v in obj]
    return obj
