"""Deterministic rules around task extraction.

The model proposes tasks; this module decides what is allowed to become one.
Three jobs, all plain code so no email wording can switch them off:

* is_noise_email   -- marketing, abandoned carts, newsletters and social
                      profile nudges never produce tasks;
* safe_cta_url     -- a task's one-click link must be a real link from the
                      email body that passes basic link checks;
* confirms_completion / entities_overlap -- detect "thank you for submitting"
                      mail so the matching pending task can close itself.

"Verified" for a link means: it appears verbatim in the message, is https,
and is not an IP address, a suspicious TLD, or a shortener-style redirect.
It is not fetched or reputation-checked; that needs network access this
service deliberately does not have.
"""

import re
from urllib.parse import urlparse

from app.services.security import _SUSPICIOUS_TLDS, _is_ip, _registrable, extract_urls

_PROMO = re.compile(
    r"(\b\d{1,3}\s?% off\b|\bfree shipping\b|\buse code\b|\blimited[- ]time\b|\bflash sale\b|"
    r"\bshop now\b|\bbuy now\b|\bdeal of the (day|week)\b|\bsale ends\b|\bexclusive offer\b|"
    r"(left|still) in your (cart|basket)|\bforgot something\b|\bitems? (is|are) waiting\b|"
    r"\bview (this email )?in (your )?browser\b|\bweekly digest\b|\bnewsletter\b)",
    re.IGNORECASE,
)
_PROFILE_NUDGE = re.compile(
    r"(complete your (profile|bio)|add a (profile )?photo|people you may know|"
    r"you appeared in \d+ searches|your profile (is|was) viewed|grow your network|"
    r"\d+ people viewed your profile)",
    re.IGNORECASE,
)
_SOCIAL_SENDERS = re.compile(
    r"@([\w.-]*\.)?(linkedin|facebookmail|facebook|instagram|twitter|x|pinterest|tiktok|snapchat|reddit|quora)\.com$",
    re.IGNORECASE,
)
_UNSUBSCRIBE = re.compile(r"\bunsubscribe\b", re.IGNORECASE)
_BULK_SENDER = re.compile(r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|newsletter|news|promo|offers|marketing|deals)@", re.IGNORECASE)


def is_noise_email(*, sender: str, subject: str, body_text: str) -> bool:
    """True for mail that must never create a task."""
    text = f"{subject}\n{body_text}"
    sender = sender.strip().lower().rstrip(">")
    if _PROFILE_NUDGE.search(text) or _SOCIAL_SENDERS.search(sender):
        return True
    promo_hits = len(_PROMO.findall(text))
    if promo_hits >= 2:
        return True
    # One promo marker plus an unsubscribe footer is bulk marketing.
    if promo_hits >= 1 and _UNSUBSCRIBE.search(text):
        return True
    return False


def is_bulk_sender(sender: str) -> bool:
    return bool(_BULK_SENDER.search(sender.strip().lower().rstrip(">")))


_SHORTENERS = {"bit.ly", "t.co", "tinyurl.com", "goo.gl", "ow.ly", "is.gd", "buff.ly", "rebrand.ly", "cutt.ly"}


def safe_cta_url(candidate: str | None, body_text: str) -> str | None:
    """Return the URL only if it is a genuine, safe-looking link from the email."""
    if not candidate:
        return None
    candidate = candidate.strip().rstrip(".,;)")
    if len(candidate) > 2000:
        return None
    # It must be a link that is actually in the message; the model cannot invent one.
    in_body = {u.rstrip(".,;)") for u in extract_urls(body_text)}
    if candidate not in in_body:
        return None
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        return None
    if _is_ip(host) or host.rsplit(".", 1)[-1] in _SUSPICIOUS_TLDS or host in _SHORTENERS:
        return None
    return candidate


_CONFIRMATION = re.compile(
    r"(thank you for (submitting|applying|completing|your (application|submission|payment))|"
    r"(your )?(application|submission|form|payment|document|signature)s? "
    r"(has been |was |is )?(received|submitted|complete|completed|confirmed|processed|signed)|"
    r"we(?:'ve| have) received your (application|payment|submission|form|document)|"
    r"you(?:'re| are) all set|successfully (submitted|signed|paid|completed)|"
    r"payment (received|confirmation)|receipt for your payment)",
    re.IGNORECASE,
)
_TOPIC_WORDS = {
    "application": ("application", "apply", "applying", "job", "role", "position"),
    "payment": ("payment", "invoice", "bill", "pay", "paid"),
    "signature": ("sign", "signature", "contract", "agreement", "document"),
    "form": ("form", "submit", "submission"),
}


def confirms_completion(subject: str, body_text: str) -> bool:
    """Does this email say something was received/submitted/completed?"""
    return bool(_CONFIRMATION.search(f"{subject}\n{body_text[:1500]}"))


def _topics(text: str) -> set[str]:
    lowered = text.lower()
    return {topic for topic, words in _TOPIC_WORDS.items() if any(re.search(rf"\b{w}", lowered) for w in words)}


def sender_domain(sender: str) -> str:
    return _registrable(sender.rsplit("@", 1)[-1].strip().lower().rstrip(">"))


def task_matches_confirmation(
    *, task_title: str, task_entity: str | None, task_sender: str, conf_sender: str, conf_subject: str, conf_body: str
) -> bool:
    """A confirmation closes a task only if it is about the same thing and from the same place.

    Same registrable sender domain (or the task's named entity appears in the
    confirmation) AND at least one shared topic word (application, payment,
    signature, form).
    """
    conf_text = f"{conf_subject}\n{conf_body[:1500]}"
    same_origin = sender_domain(task_sender) == sender_domain(conf_sender)
    if not same_origin and task_entity:
        parts = [p.strip().lower() for p in re.split(r"[/,&]| via ", task_entity) if len(p.strip()) >= 4]
        same_origin = any(p in conf_text.lower() for p in parts)
    if not same_origin:
        return False
    return bool(_topics(task_title) & _topics(conf_text))
