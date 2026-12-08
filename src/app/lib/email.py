"""Outgoing email through Resend's HTTP API (https://resend.com/docs/api-reference/emails/send-email)."""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass

import httpx

from app.lib.exceptions import ApplicationError
from app.lib.settings import get_settings

logger = logging.getLogger(__name__)

RESEND_URL = "https://api.resend.com/emails"


class EmailError(ApplicationError):
    """Resend refused or couldn't be reached; nothing was sent."""

    status_code = 502
    detail = "The email could not be sent"


@dataclass
class Email:
    to: str
    subject: str
    text: str
    sender_name: str
    reply_to: str | None = None


outbox: list[Email] = []
"""Emails "sent" with `EMAIL_BACKEND=memory` (the tests)."""


def _html(text: str) -> str:
    return f'<div style="font-family:sans-serif;white-space:pre-wrap">{html.escape(text)}</div>'


async def send_email(email: Email) -> None:
    settings = get_settings().email
    if settings.BACKEND == "memory":
        outbox.append(email)
        return
    if not settings.RESEND_API_KEY:
        msg = "Email isn't set up on this server (RESEND_API_KEY is missing)"
        raise EmailError(msg)
    sender = (settings.FROM_NAME or email.sender_name).replace('"', "").replace("<", "").replace(">", "")
    payload = {
        "from": f"{sender} <{settings.FROM_ADDRESS}>",
        "to": [email.to],
        "subject": email.subject,
        "text": email.text,
        "html": _html(email.text),
    }
    if email.reply_to:
        payload["reply_to"] = email.reply_to
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                RESEND_URL, json=payload, headers={"Authorization": f"Bearer {settings.RESEND_API_KEY}"}
            )
    except httpx.HTTPError as exc:
        logger.warning("Resend unreachable: %s", exc)
        raise EmailError from exc
    if response.status_code >= 400:  # noqa: PLR2004
        logger.warning("Resend refused the email (%s): %s", response.status_code, response.text)
        detail = response.json().get("message") if "json" in response.headers.get("content-type", "") else None
        raise EmailError(f"The email could not be sent: {detail}" if detail else None)
