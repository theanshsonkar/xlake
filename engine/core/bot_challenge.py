"""Bot-challenge pages: a read answered with a challenge instead of the page (pure, no I/O).

Some bot protections answer HTTP 200 with an interstitial (Akamai "bm-verify", Cloudflare
"Just a moment...", Anubis "Making sure you're not a bot!", DDoS-Guard, Sucuri, Imperva,
DataDome, PerimeterX, AWS WAF, Vercel). Such a read saw no page at all: it is a refused read
(``read_state`` blocked), never a good read with no dates. ``detect`` is strict, so a real
page that merely mentions a captcha or loads a vendor script stays a good read: it needs
BOTH a tiny visible body (``MAX_TEXT`` characters) AND a structural vendor marker (a
challenge script, a challenge element id, a meta refresh to a verify URL). Words alone
("captcha", "are you a robot") never decide.

``guard(fetch)`` / ``guard_status(fetch)`` wrap a programme read fetch so every read path
(seed page, deadline follow-up, info hops, PDFs, listing pages, hand-verification rechecks)
sees a challenge as a refused read. Never bypass a challenge: a blocked source is retried
politely on its normal schedule.
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from core import pagetext

# Reason (and fetch-failure bucket) of a challenge read; read_state lists it as blocked.
REASON = "bot_challenge"
# A challenge page shows almost nothing; a real programme page shows more than this.
MAX_TEXT = 2000

# Vendor -> structural markers (scripts, element ids, verify endpoints), case-insensitive.
# Cloudflare's page script (/cdn-cgi/challenge-platform/scripts/jsd/...) is injected into
# ordinary pages, so only the challenge page's own orchestration markers count.
MARKERS = {
    "akamai": (r"[?&]bm-verify=", r"/_sec/verify\?provider=interstitial", r"\btriggerInterstitialChallenge\b"),
    "cloudflare": (r"\bwindow\._cf_chl_opt\b", r"/cdn-cgi/challenge-platform/h/[^\"'\s]*/(?:orchestrate|chl_page)",
                   r"\b__cf_chl_(?:tk|rt_tk|f_tk|captcha_tk|jschl_tk)__?=", r"id=[\"']challenge-(?:form|running|stage)[\"']"),
    "anubis": (r"id=[\"']anubis_challenge[\"']", r"/\.within\.website/x/cmd/anubis/"),
    "ddos_guard": (r"check\.ddos-guard\.net", r"/\.well-known/ddos-guard/"),
    "sucuri": (r"\bsucuri_cloudproxy_js\b", r"Sucuri WebSite Firewall"),
    "imperva": (r"_Incapsula_Resource", r"Incapsula incident ID"),
    "datadome": (r"(?:geo|ct)\.captcha-delivery\.com",),
    "perimeterx": (r"id=[\"']px-captcha[\"']",),
    "aws_waf": (r"\bwindow\.gokuProps\b", r"\bAwsWafIntegration\b"),
    "vercel": (r"Vercel Security Checkpoint",),
}
_COMPILED = {vendor: tuple(re.compile(p, re.I) for p in patterns) for vendor, patterns in MARKERS.items()}
# <meta http-equiv="refresh" content="5; url=/x?verify=..."> to a verify / challenge URL.
_META_REFRESH = re.compile(r"<meta\b[^>]*http-equiv=[\"']?refresh[\"']?[^>]*>", re.I)
_VERIFY_URL = re.compile(r"url\s*=\s*['\"]?[^'\">]*(?:verify|challenge|captcha)", re.I)


class BotChallenge(RuntimeError):
    """A read answered with a bot challenge. ``str(exc)`` is ``bot_challenge:<vendor>``."""

    def __init__(self, vendor: str):
        super().__init__("{}:{}".format(REASON, vendor))
        self.vendor = vendor


def detect(html: Optional[str]) -> Optional[str]:
    """The vendor of a bot-challenge page (``akamai``, ``cloudflare``, ``anubis``, ...,
    ``verify_redirect`` for a meta refresh to a verify URL), else None."""
    if not html or len(pagetext.to_text(html)) > MAX_TEXT:
        return None
    for vendor, patterns in _COMPILED.items():
        if any(p.search(html) for p in patterns):
            return vendor
    if any(_VERIFY_URL.search(tag) for tag in _META_REFRESH.findall(html)):
        return "verify_redirect"
    return None


def guard(fetch: Callable) -> Callable:
    """``fetch(url) -> html | (html, final_url)`` that raises ``BotChallenge`` for a challenge."""
    def guarded(url):
        fetched = fetch(url)
        vendor = detect(fetched[0] if isinstance(fetched, tuple) else fetched)
        if vendor:
            raise BotChallenge(vendor)
        return fetched
    guarded.__wrapped__ = fetch
    return guarded


def guard_status(fetch: Callable) -> Callable:
    """``fetch(url) -> (status, final, html, err)`` that returns an empty page and the error
    ``bot_challenge:<vendor>`` for a challenge (a failed read: it confirms and flags nothing)."""
    def guarded(url):
        status, final, html, err = fetch(url)
        vendor = detect(html)
        if vendor:
            return status, final, "", "{}:{}".format(REASON, vendor)
        return status, final, html, err
    guarded.__wrapped__ = fetch
    return guarded
