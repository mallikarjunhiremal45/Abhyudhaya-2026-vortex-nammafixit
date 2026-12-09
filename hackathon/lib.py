"""Transactional status-change email through Emergent's managed Resend proxy.
Playbook-faithful: per-app key in the X-Email-Key header, the platform owns the
From address (we set only the display name), the guardrail gate runs on every
send, and sends are non-blocking (httpx.AsyncClient)."""

import ipaddress
import logging
import os
import re
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

from models.issues import STATUS_LABELS

load_dotenv(Path(__file__).parent.parent / ".env")
logger = logging.getLogger(__name__)

# Emergent managed email proxy. This is a CONSTANT — never read it from os.environ,
# so it survives deployment.
EMAIL_BASE_URL = "https://integrations.emergentagent.com"
EMAIL_KEY = os.environ.get("EMERGENT_EMAIL_KEY", "")
EMAIL_FROM_NAME = os.environ.get("EMAIL_FROM_NAME", "Namma Fixit")
EMAIL_REPLY_TO = os.environ.get("EMAIL_REPLY_TO")
APP_URL = os.environ.get("APP_URL", "").rstrip("/")

_SHORTENERS = ("bit.ly", "tinyurl.com", "t.co", "is.gd", "cutt.ly", "goo.gl", "rebrand.ly")
_CRED_ASK = ("reply with your password", "reply with the code", "send your password", "cvv",
             "send us your password", "enter your password below", "confirm your card number",
             "your full card number", "seed phrase", "recovery phrase", "verify your card",
             "social security number", "confirm your bank details")  # G2 ask-back phrasing
_HOSTISH = re.compile(r"\b(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})", re.I)   # host-looking text


def _host_ok(host: str) -> bool:
    """Reject empty, punycode, IP-literal (v4 AND v6), and shortener hosts."""
    if not host or "xn--" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    return not any(host == s or host.endswith("." + s) for s in _SHORTENERS)


def _same_site(shown: str, real: str) -> bool:
    """Share a registrable domain by label-boundary suffix."""
    return shown == real or real.endswith("." + shown) or shown.endswith("." + real)


class _EmailScan(HTMLParser):
    """Real parsing, not regex: catches unquoted attrs and collects each anchor's
    DECODED visible text so misleading anchor text can't hide behind entities."""

    def __init__(self):
        super().__init__()
        self.tags, self.urls, self.anchors = set(), [], []
        self._href, self._text = None, []

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag.lower())
        self.urls += [v for k, v in attrs if k.lower() in ("href", "src") and v]
        if tag.lower() == "a":
            self._href = dict((k.lower(), v) for k, v in attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            self.anchors.append((self._href, "".join(self._text)))
            self._href, self._text = None, []


def _assert_safe_email(subject: str, html: str) -> None:
    """Best-effort structural check for G2 + G3 (defense in depth, NOT G1)."""
    scan = _EmailScan()
    scan.feed(html)
    if scan.tags & {"form", "input", "textarea", "select"}:
        raise ValueError("No forms or input fields in email (G2)")
    body = f"{subject}\n{html}".lower()
    for p in _CRED_ASK:
        if p in body:
            raise ValueError(f"Email asks the recipient for credentials: {p!r} (G2)")
    for url in scan.urls:  # every href AND src
        low = url.strip().lower()
        if low.startswith(("mailto:", "tel:", "cid:", "#")):
            continue
        if not low.startswith("https://"):
            raise ValueError(f"Email links/assets must be absolute https: {url!r} (G3)")
        host = urlparse(low).hostname or ""
        if not _host_ok(host) or urlparse(low).username is not None:
            raise ValueError(f"Shortened, numeric-host or credential-bearing URL: {url!r} (G3)")
    for href, text in scan.anchors:
        real = urlparse(href.strip().lower()).hostname or ""
        if not real:
            continue
        for m in _HOSTISH.finditer(text):
            if not _same_site(m.group(1).lower(), real):
                raise ValueError(f"Anchor text {m.group(1)!r} \u2260 real link host {real!r} (G3)")


async def send_email(*, to: str, subject: str, html: str, reply_to: str | None = None) -> str | None:
    """One managed send. Background sends log failures — they never break the API response."""
    if not EMAIL_KEY:
        logger.warning("Email skipped: EMERGENT_EMAIL_KEY is not configured")
        return None
    _assert_safe_email(subject, html)  # G2-G3 gate — never skip
    payload = {"to": [to], "subject": subject, "html": html, "from_name": EMAIL_FROM_NAME}
    if reply_to or EMAIL_REPLY_TO:
        payload["contact_email"] = reply_to or EMAIL_REPLY_TO
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{EMAIL_BASE_URL}/api/v1/email/send",
                headers={"X-Email-Key": EMAIL_KEY},
                json=payload,
            )
        resp.raise_for_status()
        return resp.json().get("id")
    except httpx.HTTPStatusError as e:
        try:
            code = e.response.json().get("code", "")
        except ValueError:
            code = ""
        if code in ("insufficient_credits", "integration_disabled", "daily_limit_reached"):
            # Billing state on the owner's account — logged for the owner, never retried in a loop.
            logger.warning("Email paused: %s (%s)", code, e.response.status_code)
        else:
            logger.error("Email send failed: %s %s", e.response.status_code, e.response.text[:300])
        return None
    except Exception as e:  # noqa: BLE001 — a notification must never surface as a 500
        logger.error("Email send error: %s", e)
        return None


# Server-side template (G4): recipients come from app records, the body from this
# function — no caller supplies recipient, subject or body. G1: from_name is the
# app's own brand. G3: the only link points back at this app over https.
async def send_status_change_email(*, to_email: str, issue_id: str, issue_title: str,
                                   old_status: str, new_status: str, note: str,
                                   officer_name: str) -> str | None:
    if not to_email:
        return None
    new_label = STATUS_LABELS.get(new_status, new_status)
    old_label = STATUS_LABELS.get(old_status, old_status)
    subject = f"Update on your Namma Fixit report: {issue_title}"
    track = f"{APP_URL}/issues/{issue_id}" if APP_URL.startswith("https://") else ""
    note_html = (
        f'<tr><td style="padding:0 24px 8px;font-size:14px;color:#475569">'
        f'Officer note: \u201c{escape(note)}\u201d</td></tr>' if note else ""
    )
    link_html = (
        f'<tr><td style="padding:16px 24px 8px">'
        f'<a href="{track}" style="display:inline-block;background:#F59E0B;color:#000;'
        f'font-weight:bold;font-size:14px;padding:12px 24px;border-radius:8px;'
        f'text-decoration:none">Track the full timeline</a>'
        f'<p style="font-size:12px;color:#64748B;margin:10px 0 0;word-break:break-all">{track}</p>'
        f"</td></tr>" if track else ""
    )
    html = f"""<table role="presentation" width="100%" style="background:#F1F5F9;padding:24px 0"><tr><td align="center">
<table role="presentation" width="560" style="background:#FFFFFF;border-radius:12px;overflow:hidden;border:1px solid #E2E8F0">
<tr><td style="background:#0B111E;padding:20px 24px"><span style="color:#F59E0B;font-weight:bold;font-size:16px">\u26a1 NAMMA FIXIT</span></td></tr>
<tr><td style="padding:24px 24px 0">
<p style="margin:0 0 12px;font-size:14px;color:#64748B">Your report moved forward:</p>
<p style="margin:0;font-size:18px;font-weight:bold;color:#0F172A">{escape(issue_title)}</p>
<p style="margin:14px 0 0;font-size:14px;color:#334155">
<span style="background:#F1F5F9;border-radius:6px;padding:4px 10px">{escape(old_label)}</span>
<span style="color:#94A3B8;font-weight:bold">&nbsp;\u2192&nbsp;</span>
<span style="background:#ECFDF5;border:1px solid #A7F3D0;border-radius:6px;padding:4px 10px;color:#065F46;font-weight:bold">{escape(new_label)}</span></p>
</td></tr>
{note_html}
{link_html}
<tr><td style="padding:12px 24px 0"><p style="margin:0;font-size:13px;color:#64748B">Updated by {escape(officer_name)} on behalf of the ward team.</p></td></tr>
<tr><td style="padding:20px 24px 24px"><p style="margin:0;font-size:12px;color:#94A3B8;border-top:1px solid #E2E8F0;padding-top:14px">
Sent by {escape(EMAIL_FROM_NAME)} to the citizen who reported this issue. We never ask for your password or card details by email.</p></td></tr>
</table></td></tr></table>"""
    return await send_email(to=to_email, subject=subject, html=html)