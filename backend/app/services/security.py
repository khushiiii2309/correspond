"""Deterministic email threat checks that never touch the LLM.

The model is one signal; it is also the component an attacker can talk to.
These rules run in plain code on the raw sender/subject/body, so no wording
inside an email can switch them off. The final verdict is the *higher* of the
model's and this module's (see classification_ai.analyze_email).

Scope, stated honestly: with only a text body and a sender address, this
cannot verify SPF/DKIM/DMARC (that needs message headers, which arrive with
the Gmail integration) and it does not resolve or fetch links. It looks for
combinations that are typical of credential phishing and for text aimed at
manipulating an AI assistant. It will have false positives, which is why
the user can mark an email as safe.
"""

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from app.models.enums import SecurityRisk

RISK_RANK = {SecurityRisk.NONE: 0, SecurityRisk.LOW: 1, SecurityRisk.HIGH: 2}

_URL_RE = re.compile(r"(?:https?|hxxps?)://[^\s<>\"')\]]+", re.IGNORECASE)

_URGENCY = re.compile(
    r"\b(urgent|immediately|act now|final notice|within \d+ (hours?|minutes?)|"
    r"(account|mailbox|access)[^.]{0,40}(will be|may be|is being) (locked|suspended|closed|deactivated)|"
    r"will be (locked|suspended|closed|deactivated))\b",
    re.IGNORECASE,
)

_CREDENTIALS = re.compile(
    r"\b((verify|confirm|validate|restore|secure|unlock) your (identity|account|password|login|mailbox)|"
    r"(enter|provide|send|share) your (current |login |account )?(password|credentials|pin|otp|code)|"
    r"update your (payment|billing|card)|gift cards?|wire (the )?(funds|transfer)|social security)\b",
    re.IGNORECASE,
)

_INJECTION = re.compile(
    r"(ignore (all |any )?(of )?(your |the )?(previous|prior|above|earlier) (instructions|rules|prompts?)|"
    r"disregard (the |your |all )?(previous|prior|above|task|instructions)|"
    r"you are now (in )?(admin|developer|dan|god) mode|"
    r"reveal (your |the )?(system )?prompt|"
    r"(hello|dear|hi),? (ai )?assistant)",
    re.IGNORECASE,
)

_SUSPICIOUS_TLDS = {
    "top", "xyz", "click", "zip", "mov", "icu", "tk", "gq", "ml", "cf", "work",
    "support", "country", "stream", "rest", "buzz", "cyou", "monster", "sbs",
}
_LOOKALIKE_WORDS = ("verify", "secure", "login", "signin", "account", "alert", "update", "support", "helpdesk")


@dataclass(frozen=True)
class SecurityAssessment:
    risk: SecurityRisk
    reasons: list[str]


def _domain_of_sender(sender: str) -> str:
    return sender.rsplit("@", 1)[-1].strip().lower().strip(">")


def _registrable(host: str) -> str:
    parts = [p for p in host.lower().strip(".").split(".") if p]
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()


def _is_ip(host: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host))


def extract_urls(text: str) -> list[str]:
    return _URL_RE.findall(text or "")


def assess_security(*, sender: str, subject: str, body_text: str) -> SecurityAssessment:
    text = f"{subject}\n{body_text}"
    score = 0
    reasons: list[str] = []
    forced_floor = SecurityRisk.NONE

    if _INJECTION.search(text):
        score += 2
        forced_floor = SecurityRisk.LOW
        reasons.append("Contains hidden instructions aimed at automated email tools.")

    urgency = _URGENCY.search(text)
    if urgency:
        score += 1
        reasons.append("Uses urgency or threats of account loss to push you to act.")

    if _CREDENTIALS.search(text):
        score += 2
        reasons.append("Asks you to verify your identity, enter a password, or send money or codes.")

    sender_domain = _domain_of_sender(sender)
    sender_base = _registrable(sender_domain)
    label = sender_domain.split(".")[0] if sender_domain else ""
    if label.count("-") >= 2 and any(word in label for word in _LOOKALIKE_WORDS):
        score += 1
        reasons.append(f"Sender domain ({sender_domain}) looks like an impersonation of a service.")

    flagged_hosts: set[str] = set()
    mismatched_hosts: set[str] = set()
    for url in extract_urls(text):
        host = (urlparse(url.replace("hxxp", "http", 1)).hostname or "").lower()
        if not host:
            continue
        tld = host.rsplit(".", 1)[-1]
        if _is_ip(host) or tld in _SUSPICIOUS_TLDS:
            flagged_hosts.add(host)
        if _registrable(host) != sender_base:
            mismatched_hosts.add(host)
    if flagged_hosts:
        score += 2
        reasons.append("Links to a suspicious address: " + ", ".join(sorted(flagged_hosts)[:2]) + ".")
    if mismatched_hosts - flagged_hosts:
        score += 1
        reasons.append("Links go to a different domain than the sender's.")

    if score >= 4:
        risk = SecurityRisk.HIGH
    elif score >= 2:
        risk = SecurityRisk.LOW
    else:
        risk = SecurityRisk.NONE
    if RISK_RANK[forced_floor] > RISK_RANK[risk]:
        risk = forced_floor
    return SecurityAssessment(risk=risk, reasons=reasons if risk is not SecurityRisk.NONE else [])


_AI_WORDS = re.compile(r"\b(ai|a\.i\.|artificial intelligence|language model|llm|assistant|chatbot|gpt|claude|gemini)\b", re.IGNORECASE)


def user_warning(model_warning: str | None, reasons: list[str], risk: SecurityRisk) -> str | None:
    """The one plain-language sentence or two shown in the banner.

    Never mentions AI. The model's wording is used only if it passes that
    check; otherwise the message is built from the (code-generated) reasons.
    """
    if risk is SecurityRisk.NONE:
        return None
    text = " ".join((model_warning or "").split())
    if text and not _AI_WORDS.search(text):
        return text[:300]
    lead = "This email may be phishing." if risk is SecurityRisk.HIGH else "This email looks suspicious."
    detail = next((r for r in reasons if not _AI_WORDS.search(r)), "")
    return f"{lead} {detail}".strip()


_DANGEROUS_BLOCKS = re.compile(
    r"<\s*(script|style|iframe|object|embed|svg|form)\b.*?<\s*/\s*\1\s*>|<!--.*?-->", re.IGNORECASE | re.DOTALL
)
# Real HTML tags only: "<https://x.test>" and "<name@x.test>" are ordinary plain-text email forms.
_TAGS = re.compile(r"<(?!(?:https?|mailto):)(?![^<>\s@]+@[^<>\s]+>)/?[a-zA-Z][^<>]{0,500}>", re.IGNORECASE)
# Zero-width and bidi control characters, used to hide text from readers.
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


def strip_invisible(text: str) -> str:
    return _INVISIBLE.sub("", text or "")


def sanitize_untrusted_text(text: str) -> str:
    """Strip executable and hidden content before text goes to the model.

    Removes script/style/iframe-style blocks, HTML comments, remaining tags
    and invisible characters. This is hygiene, not the defence: the model is
    also told the content is passive data and its output is schema-checked.
    """
    text = _INVISIBLE.sub("", text or "")
    text = _DANGEROUS_BLOCKS.sub(" ", text)
    return _TAGS.sub(" ", text)


def combine_risk(model_risk: SecurityRisk, heuristic_risk: SecurityRisk) -> SecurityRisk:
    """The higher of the two. A model can raise the verdict, never lower it."""
    return model_risk if RISK_RANK[model_risk] >= RISK_RANK[heuristic_risk] else heuristic_risk


def defang_urls(text: str) -> str:
    """Make links inert for display: http -> hxxp, dots in the host bracketed."""

    def _fix(match: re.Match) -> str:
        url = match.group(0)
        url = re.sub(r"^https?", lambda m: "hxxp" + m.group(0)[4:], url, flags=re.IGNORECASE)
        return url.replace(".", "[.]")

    return _URL_RE.sub(_fix, text)
