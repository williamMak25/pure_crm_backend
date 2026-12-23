"""Sign-in emails: a new account's details, a reset password, or access to another company.

Sent while the request runs, so the admin sees at once whether it went out; the temporary password is still shown
on screen as a fallback. Accounts with a placeholder email (name-only members) are skipped.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from app.domain.accounts.members import has_placeholder_email
from app.lib.email import Email, EmailError, send_email
from app.lib.settings import get_settings

if TYPE_CHECKING:
    from app.db import models as m

logger = logging.getLogger(__name__)

Reason = Literal["new", "reset", "added"]
"""A new account, a new temporary password, or an existing account added to this company."""


@dataclass(frozen=True)
class Sender:
    """Who the email is from, read before the account is saved (saving expires the loaded rows)."""

    company: str
    name: str
    reply_to: str | None

    @classmethod
    def of(cls, actor: m.User, company: m.Business) -> Sender:
        return cls(company.name, actor.name, None if has_placeholder_email(actor) else actor.email)


@dataclass
class EmailResult:
    emailed: bool
    problem: str | None = None
    """Why it wasn't sent, for the admin (e.g. Resend refused it)."""


def _text(user: m.User, sender: Sender, reason: Reason, password: str | None) -> tuple[str, str]:
    sign_in = get_settings().storage.PUBLIC_URL.rstrip("/") + "/login"
    change = "Please change it after you sign in (My Profile → Change password)."
    if reason == "new":
        subject = f"Your PURE ERP account for {sender.company}"
        body = (
            f"{sender.name} created a PURE ERP account for you at {sender.company}.\n\n"
            f"Sign in: {sign_in}\nEmail: {user.email}\nTemporary password: {password}\n\n{change}"
        )
    elif reason == "reset":
        subject = "Your PURE ERP password was reset"
        body = (
            f"{sender.name} reset your PURE ERP password. You have been signed out everywhere.\n\n"
            f"Sign in: {sign_in}\nEmail: {user.email}\nNew temporary password: {password}\n\n{change}"
        )
    else:
        subject = f"You now have access to {sender.company} on PURE ERP"
        body = (
            f"{sender.name} added you to {sender.company} on PURE ERP.\n\n"
            f"Sign in with your existing email and password: {sign_in}\nEmail: {user.email}"
        )
    return subject, f"Hi {user.name},\n\n{body}\n"


async def email_sign_in(user: m.User, sender: Sender, reason: Reason, password: str | None = None) -> EmailResult:
    """Email the person how to sign in. Never raises: the account change has already been made."""
    if has_placeholder_email(user):
        return EmailResult(False, "This person has no real email address")
    subject, text = _text(user, sender, reason, password)
    try:
        await send_email(
            Email(
                to=user.email,
                subject=subject,
                text=text,
                sender_name=sender.company,
                reply_to=sender.reply_to,
            )
        )
    except EmailError as exc:
        logger.warning("Sign-in email to %s was not sent: %s", user.email, exc.detail)
        return EmailResult(False, str(exc.detail or "The email could not be sent"))
    return EmailResult(True)
