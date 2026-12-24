"""Utilities for local (email/password) user authentication.

Provides password hashing (bcrypt), secure token generation, and
synchronous SMTP email helpers for account verification and password
reset flows.  No external dependencies beyond bcrypt (already in
requirements.txt) and Python stdlib.
"""

import html
import logging
import re
import secrets
import smtplib
import socket
from datetime import datetime, timedelta, timezone
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import bcrypt

from app.config import settings
from app.utils.branding import BUILT_IN, Brand, brand_for_address, logo_bytes
from app.utils.product_name import rename

logger = logging.getLogger(__name__)

TOKEN_BYTES = 32  # 256 bits of entropy
TOKEN_EXPIRY_HOURS = 24  # verification + reset tokens expire after 24 h


def hash_password(plain: str) -> str:
    """Return a bcrypt hash of *plain*. Stores result as a UTF-8 string."""
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    """Return True when *plain* matches the stored bcrypt *hashed* string."""
    try:
        result = bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
        if not result:
            logger.debug("verify_password: mismatch password_provided=%s", bool(plain))
        return result
    except Exception as exc:
        logger.warning("verify_password: exception type=%s msg=%s", type(exc).__name__, exc)
        return False


def generate_token() -> str:
    """Return a 256-bit URL-safe random token string."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def is_token_expired(sent_at: datetime | None) -> bool:
    """Return True when *sent_at* is None or older than TOKEN_EXPIRY_HOURS."""
    if sent_at is None:
        return True
    return datetime.now(tz=timezone.utc) > sent_at.astimezone(timezone.utc) + timedelta(hours=TOKEN_EXPIRY_HOURS)


_MAIL_ART_DIR = Path(__file__).resolve().parents[2] / "frontend" / "static" / "images" / "art"


# Around the header picture, so that a mail in an own look can show its logo there.
_MAIL_TOP, _MAIL_TOP_END = "<!--top-->", "<!--/top-->"
_MAIL_TOP_PART = re.compile(f"{_MAIL_TOP}.*?{_MAIL_TOP_END}", re.DOTALL)


def _mail_html(*, heading: str, content: str, art: str, footer: str = "DocuElevate", lang: str = "en") -> str:
    """Return the HTML of an account mail: header picture, heading, content and footer.

    All arguments go into the page as they are, so the caller escapes user-supplied text.

    Args:
        heading: Headline (HTML).
        content: Everything below the headline (HTML).
        art: Name of the header picture, see :func:`_attach_art`.
        footer: Small line at the end (HTML).
        lang: Language of the text.
    """
    picture = _MAIL_TOP
    if (_MAIL_ART_DIR / f"mail-{art}.jpg").is_file():
        picture += (
            '<img src="cid:art" alt="" width="520" '
            'style="display:block;width:100%;max-width:520px;height:auto;border:0;border-radius:6px 6px 0 0;">'
        )
    picture += _MAIL_TOP_END
    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="font-family:'Source Sans 3',Arial,sans-serif;font-size:16px;line-height:1.5;background:#d8ecfe;margin:0;padding:32px 12px;">
  <div style="max-width:520px;margin:0 auto;background:#ffffff;border-radius:6px;box-shadow:0 3px 8px rgba(16,33,63,.18);">
    {picture}
    <div style="padding:28px 32px 32px;">
      <h1 style="color:#10213f;font-size:26px;line-height:1.2;margin:0 0 12px;">{heading}</h1>
      {content}
      <p style="color:#46566f;font-size:13px;margin:28px 0 0;">{footer}</p>
    </div>
  </div>
</body>
</html>"""


def _mail_button(url: str, label: str) -> str:
    """Return the main button of a mail. *url* and *label* are HTML-escaped by the caller."""
    return (
        '<p style="margin:28px 0;">'
        f'<a href="{url}" style="display:inline-block;background:#1e40af;color:#ffffff;text-decoration:none;'
        f'padding:14px 28px;border-radius:5px;font-weight:600;font-size:16px;">{label}</a></p>'
    )


def _attach_art(related: MIMEMultipart, art: str) -> None:
    """Embed the header picture *art* as ``cid:art``, so it shows without loading anything from the web."""
    path = _MAIL_ART_DIR / f"mail-{art}.jpg"
    if not path.is_file():
        return
    image = MIMEImage(path.read_bytes(), "jpeg")
    image.add_header("Content-ID", "<art>")
    image.add_header("Content-Disposition", "inline", filename=path.name)
    related.attach(image)


def _dress(html_body: str, brand: Brand) -> tuple[str, bytes | None]:
    """Return an account mail in the look of *brand* and the logo it shows as ``cid:brand``, if it has one."""
    if brand == BUILT_IN:
        return html_body, None
    logo = logo_bytes(brand)
    top = ""
    if logo:
        top = (
            f'<div style="padding:28px 32px 0;"><img src="cid:brand" alt="{html.escape(brand.name, quote=True)}" '
            'style="display:block;max-width:220px;max-height:64px;width:auto;height:auto;border:0;"></div>'
        )
    if logo or brand.themed:
        html_body = _MAIL_TOP_PART.sub(lambda _match: top, html_body)
    if brand.themed:
        html_body = html_body.replace("#1e40af", brand.accent).replace(
            "background:#d8ecfe", f"background:{brand.ground}"
        )
    return rename(html_body, html.escape(brand.name) if brand.named else None), logo


def _smtp_send(
    subject: str,
    html_body: str,
    plain_body: str,
    recipient: str,
    art: str | None = None,
    reply_to: str | None = None,
) -> None:
    """Send an HTML email via the configured SMTP server, in the look that belongs to the recipient (#1442).

    Args:
        subject: Email subject line.
        html_body: HTML version of the email body.
        plain_body: Plain-text version of the email body.
        recipient: Recipient email address.
        art: Name of the header picture that *html_body* shows as ``cid:art``.
        reply_to: Address for answers, when it is not the sender.

    Raises:
        RuntimeError: When SMTP is not configured or sending fails.
    """
    if not settings.email_host:
        raise RuntimeError("SMTP is not configured (EMAIL_HOST missing). Cannot send email.")

    sender = settings.email_sender or settings.email_username or "noreply@docuelevate.local"
    brand = brand_for_address(recipient)
    name = brand.name if brand.named else None
    subject, plain_body = rename(subject, name), rename(plain_body, name)
    html_body, logo = _dress(html_body, brand)
    if "cid:art" not in html_body:
        art = None

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    if art or logo:
        related = MIMEMultipart("related")
        related.attach(MIMEText(html_body, "html", "utf-8"))
        if art:
            _attach_art(related, art)
        if logo:
            picture = MIMEImage(logo, "png")
            picture.add_header("Content-ID", "<brand>")
            picture.add_header("Content-Disposition", "inline", filename="logo.png")
            related.attach(picture)
        msg.attach(related)
    else:
        msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        socket.gethostbyname(settings.email_host)
    except socket.gaierror as exc:
        raise RuntimeError(f"Cannot resolve SMTP host {settings.email_host!r}: {exc}") from exc

    with smtplib.SMTP(settings.email_host, settings.email_port or 587, timeout=30) as server:
        if settings.email_use_tls:
            server.starttls()
        if settings.email_username and settings.email_password:
            server.login(settings.email_username, settings.email_password)
        server.send_message(msg)

    logger.info("Sent %r to %s", subject, recipient)


def send_verification_email(
    email: str, username: str, token: str, base_url: str, *, locale: str = "en", invitation: str | None = None
) -> None:
    """Send a double opt-in verification email to *email*.

    Args:
        email: Recipient email address.
        username: The user's chosen username (used in greeting).
        token: The verification token to embed in the link.
        base_url: The base URL of the application (e.g. https://app.example.com).
        locale: Language of the mail.
        invitation: Token of the Tribe invitation the person came with, so that it also works in another browser.
    """
    from app.utils.i18n import translate

    def text(key: str, **values: str) -> str:
        return translate(f"mail_verify.{key}", locale, **values)

    query = {"token": token, **({"invite": invitation} if invitation else {})}
    verify_url = f"{base_url}/verify-email?{urlencode(query)}"
    html_body = _mail_html(
        art="arrive",
        heading=html.escape(text("heading", name=username)),
        content=(
            _paragraph(html.escape(text("text")))
            + _mail_button(html.escape(verify_url, quote=True), html.escape(text("button")))
            + _small(html.escape(text("expiry")))
        ),
        lang=locale,
    )
    plain_body = f"{text('heading', name=username)}\n\n{text('text')}\n{verify_url}\n\n{text('expiry')}"
    _smtp_send(text("subject"), html_body, plain_body, email, art="arrive")


def send_password_reset_email(email: str, username: str, token: str, base_url: str) -> None:
    """Send a password reset email to *email*.

    Args:
        email: Recipient email address.
        username: The user's username (used in greeting).
        token: The password reset token to embed in the link.
        base_url: The base URL of the application.
    """
    reset_url = f"{base_url}/reset-password?token={token}"
    subject = "Reset your DocuElevate password"
    html_body = _mail_html(
        art="space",
        heading="Password reset",
        content=(
            f'<p style="color:#33425c;margin:0 0 12px;">Hi {html.escape(username)}, '
            "you requested a password reset for your DocuElevate account.</p>"
            + _mail_button(html.escape(reset_url, quote=True), "Reset my password")
            + '<p style="color:#46566f;font-size:14px;margin:0;">'
            "This link expires in 24 hours. If you did not request a password reset, "
            "you can safely ignore this email.</p>"
        ),
    )
    plain_body = (
        f"Hi {username},\n\n"
        f"You requested a password reset. Visit the link below:\n{reset_url}\n\n"
        "This link expires in 24 hours. If you did not request this, ignore this email."
    )
    _smtp_send(subject, html_body, plain_body, email, art="space")


def _paragraph(text: str) -> str:
    """Return a paragraph of a mail. *text* is HTML-escaped by the caller."""
    return f'<p style="color:#33425c;margin:0 0 12px;">{text}</p>'


def _small(text: str) -> str:
    """Return a small paragraph of a mail. *text* is HTML-escaped by the caller."""
    return f'<p style="color:#46566f;font-size:14px;margin:0 0 8px;">{text}</p>'


def send_plan_mail(email: str, title: str, body: str, button: str, locale: str) -> None:
    """Send a mail about the plan of a Tribe, with a button to the plan page (#1504)."""
    base = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
    url = f"{base}/account/plan"
    content = f"<p>{html.escape(body)}</p>{_mail_button(html.escape(url), html.escape(button))}"
    _smtp_send(
        title, _mail_html(heading=html.escape(title), content=content, art="", lang=locale), f"{body}\n\n{url}", email
    )


def send_tribe_invitation_email(
    email: str,
    tribe_name: str,
    inviter: str,
    invite_url: str,
    locale: str,
    *,
    member: dict[str, Any] | None = None,
    app_url: str | None = None,
    reply_to: str | None = None,
) -> None:
    """Send a Tribe invitation with its one-time link to *email*.

    Args:
        email: Recipient email address (the invited identity).
        tribe_name: Display name of the Tribe.
        inviter: Who sent the invitation (shown in the text).
        invite_url: The one-time invitation link.
        locale: Language of the mail.
        member: Set when the person has a profile without a login: ``waiting`` (number of documents) and
            ``providers`` (names of the sign-ins that can be connected). They get a text of their own.
        app_url: Link to the app, when it is offered.
        reply_to: Address of the inviter, so that questions reach a person.
    """
    from app.utils.i18n import translate

    waiting = int((member or {}).get("waiting") or 0)
    providers = (member or {}).get("providers") or []
    either = translate("tribe_invite_mail.or", locale)
    values = {
        "tribe": tribe_name,
        "inviter": inviter,
        "count": str(waiting),
        "providers": f" {either} ".join(providers),
    }
    escaped = {key: html.escape(value) for key, value in values.items()}
    if member:
        prefix = "member_"
        text = ["member_body"]
        if waiting:
            text.append("member_waiting_one" if waiting == 1 else "member_waiting")
        text.append("member_easy" if providers else "member_easy_no_provider")
        small = ["member_footer"]
    else:
        prefix = ""
        text = ["body", "what"]
        small = ["footer_signup" if settings.multi_user_enabled and settings.allow_local_signup else "footer"]
    if reply_to:
        small.append("reply")

    def t(key: str, params: dict[str, str] = values) -> str:
        return translate(f"tribe_invite_mail.{key}", locale, **params)

    app_html, app_plain = "", []
    if app_url:
        link = f'<a href="{html.escape(app_url, quote=True)}" style="color:#1e40af;">{t("app_link")}</a>'
        app_html = _paragraph(f"{t('app')} {link}")
        app_plain = [f"{t('app')} {t('app_link')}: {app_url}"]
    html_body = _mail_html(
        art="invite",
        lang=locale,
        heading=t(f"{prefix}heading", escaped),
        content="".join(_paragraph(t(key, escaped)) for key in text)
        + _mail_button(html.escape(invite_url, quote=True), t(f"{prefix}button", escaped))
        + app_html
        + "".join(_small(t(key, escaped)) for key in small),
    )
    plain_body = "\n\n".join(
        [*(t(key) for key in text), f"{t(f'{prefix}button')}: {invite_url}", *app_plain, *(t(key) for key in small)]
    )
    _smtp_send(t(f"{prefix}subject"), html_body, plain_body, email, art="invite", reply_to=reply_to)


def send_app_code_email(email: str, code: str, app_url: str, server: str | None, locale: str) -> None:
    """Send the one-time code that signs the app in (#1595).

    Args:
        email: The invited address.
        code: The code as the member types it.
        app_url: Where to get the app.
        server: Address to type into the app, or ``None`` when it is the app's default.
        locale: Language of the mail.
    """
    from app.utils.i18n import translate

    def t(key: str, **params: str) -> str:
        return translate(f"app_code_mail.{key}", locale, **params)

    steps = ["step_open", *(["step_server"] if server else []), "step_sign_in", "step_code"]
    link = f'<a href="{html.escape(app_url, quote=True)}" style="color:#1e40af;">{t("get_app")}</a>'
    html_body = _mail_html(
        art="invite",
        lang=locale,
        heading=t("heading"),
        content=_paragraph(t("body"))
        + '<p style="background:#eaf4fe;border-radius:6px;color:#10213f;font-size:32px;font-weight:700;'
        f'letter-spacing:3px;margin:20px 0;padding:16px;text-align:center;">{html.escape(code)}</p>'
        + '<ol style="color:#33425c;margin:0 0 16px;padding-left:22px;">'
        + "".join(f"<li>{t(step, server=html.escape(server or ''))}</li>" for step in steps)
        + "</ol>"
        + _paragraph(f"{t('no_app')} {link}")
        + _small(t("valid"))
        + _small(t("ignore")),
    )
    numbered = "\n".join(f"{number}. {t(step, server=server or '')}" for number, step in enumerate(steps, 1))
    plain_body = "\n\n".join([t("body"), code, numbered, f"{t('no_app')} {app_url}", t("valid"), t("ignore")])
    _smtp_send(t("subject"), html_body, plain_body, email, art="invite")


def send_app_connected_email(
    email: str,
    admin: str,
    tribe_name: str,
    device_name: str,
    locale: str,
    *,
    stop_url: str | None = None,
    by_code: bool = False,
) -> None:
    """Tell a member that a phone was connected to their documents (#1626, #1595).

    Args:
        email: Address from the member's profile.
        admin: Name of the Tribe admin.
        tribe_name: Display name of the Tribe.
        device_name: Name the phone gave itself; it is untrusted text.
        locale: Language of the mail.
        stop_url: Link that disconnects the phone.
        by_code: The phone was connected with the code from the mail, not by the admin.
    """
    from app.utils.i18n import translate

    values = {"admin": admin, "tribe": tribe_name, "device": device_name}
    escaped = {key: html.escape(value) for key, value in values.items()}
    lines = ["body_code" if by_code else "body", "rights", "wrong_link" if stop_url else "wrong"]

    def t(key: str, params: dict[str, str]) -> str:
        return translate(f"app_connected_mail.{key}", locale, **params)

    button = _mail_button(html.escape(stop_url, quote=True), t("stop", escaped)) if stop_url else ""
    html_body = _mail_html(
        art="invite",
        lang=locale,
        heading=t("heading", escaped),
        content="".join(_paragraph(t(key, escaped)) for key in lines) + button,
    )
    plain_body = "\n\n".join([*(t(key, values) for key in lines), *([stop_url] if stop_url else [])])
    _smtp_send(t("subject", values), html_body, plain_body, email, art="invite")


def send_login_changed_email(email: str, provider_name: str, page_url: str, locale: str, *, connected: bool) -> None:
    """Tell a person that a sign-in was connected to their account or disconnected from it.

    Args:
        email: Address of the account, never the one of the new sign-in.
        provider_name: For example ``Google``.
        page_url: The page that lists the connected sign-ins.
        locale: Language of the mail.
        connected: ``True`` for connected, ``False`` for disconnected.
    """
    from app.utils.i18n import translate

    def t(key: str) -> str:
        return translate(f"login_mail.{key}", locale, provider=provider_name)

    kind = "connected" if connected else "disconnected"
    lines = [t(f"{kind}_body"), t(f"{kind}_wrong")]
    html_body = _mail_html(
        art="invite",
        lang=locale,
        heading=t(f"{kind}_subject"),
        content="".join(_paragraph(line) for line in lines)
        + _mail_button(html.escape(page_url, quote=True), t("open")),
    )
    _smtp_send(t(f"{kind}_subject"), html_body, "\n\n".join([*lines, page_url]), email, art="invite")


def send_forgot_username_email(email: str, username: str) -> None:
    """Send an email reminding the user of their username.

    Args:
        email: Recipient email address.
        username: The user's username to include in the message.
    """
    subject = "Your DocuElevate username"
    html_body = _mail_html(
        art="space",
        heading="Your username",
        content=(
            '<p style="color:#33425c;margin:0 0 12px;">You requested a reminder of your DocuElevate username.</p>'
            '<p style="color:#46566f;font-size:14px;margin:24px 0 4px;">Your username is:</p>'
            f'<p style="color:#10213f;font-size:22px;font-weight:700;font-family:monospace;margin:0 0 24px;">'
            f"{html.escape(username)}</p>"
            '<p style="color:#33425c;margin:0 0 12px;">You can sign in using your username <strong>or</strong> your email address.</p>'
            '<p style="color:#46566f;font-size:14px;margin:0;">'
            "If you did not request this reminder, you can safely ignore this email.</p>"
        ),
    )
    plain_body = (
        f"You requested a reminder of your DocuElevate username.\n\n"
        f"Your username is: {username}\n\n"
        "You can sign in using your username or your email address.\n\n"
        "If you did not request this, please ignore this email."
    )
    _smtp_send(subject, html_body, plain_body, email, art="space")


def build_session_user(user: object) -> dict:
    """Build the session user dict for a LocalUser, matching the OAuth session format.

    Args:
        user: A ``LocalUser`` ORM instance.

    Returns:
        Dict suitable for storing in ``request.session["user"]``.
    """
    from app.auth import get_gravatar_url

    return {
        "sub": user.email,  # type: ignore[attr-defined]
        "id": user.email,  # type: ignore[attr-defined]
        "email": user.email,  # type: ignore[attr-defined]
        "preferred_username": user.username,  # type: ignore[attr-defined]
        "name": user.display_name or user.username,  # type: ignore[attr-defined]
        "picture": get_gravatar_url(user.email),  # type: ignore[attr-defined]
        "is_admin": bool(user.is_admin),  # type: ignore[attr-defined]
        "auth_method": "local",
    }
