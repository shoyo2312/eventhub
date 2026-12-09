import logging
import smtplib
from collections.abc import Sequence
from email.message import EmailMessage

from app.config import settings

log = logging.getLogger(__name__)


def send_email(
    to: str, subject: str, body: str, png_attachments: Sequence[tuple[str, bytes]] = ()
) -> None:
    """Blocking SMTP send. Run it in a worker thread (BackgroundTasks or asyncio.to_thread)."""
    if not settings.smtp_host:
        log.info("Email to %s: %s (%d attachments)\n%s", to, subject, len(png_attachments), body)
        return
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = settings.mail_from, to, subject
    msg.set_content(body)
    for filename, data in png_attachments:
        msg.add_attachment(data, maintype="image", subtype="png", filename=filename)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
        if settings.smtp_user:
            smtp.starttls()
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)
