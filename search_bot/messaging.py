import smtplib
import ssl
from contextlib import suppress
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .contracts import DeliveryError


class EmailClient:
    def __init__(self, settings):
        settings.require("smtp_host", "smtp_from")
        if settings.smtp_username:
            settings.require("smtp_password")
        self.settings = settings

    def send(self, to, subject, text, html, *, message_id=None):
        settings = self.settings
        message = EmailMessage()
        message["From"] = settings.smtp_from
        message["To"] = to
        message["Subject"] = subject
        message["Date"] = formatdate(usegmt=True)
        message["Message-ID"] = message_id or make_msgid()
        message.set_content(text)
        message.add_alternative(html, subtype="html")

        smtp = None
        sending = False
        try:
            smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.message_timeout)
            if settings.smtp_starttls:
                smtp.starttls(context=ssl.create_default_context())
            if settings.smtp_username:
                smtp.login(settings.smtp_username, settings.smtp_password.get_secret_value())
            sending = True
            smtp.send_message(message)
        except smtplib.SMTPRecipientsRefused as exc:
            retryable = bool(exc.recipients) and all(
                400 <= code < 500 for code, _ in exc.recipients.values()
            )
            raise DeliveryError("smtp_recipient_refused", retryable=retryable, rejected=True) from None
        except smtplib.SMTPResponseException as exc:
            rejected = not sending or isinstance(exc, (smtplib.SMTPSenderRefused, smtplib.SMTPDataError))
            raise DeliveryError(f"smtp_{exc.smtp_code}",
                                retryable=rejected and 400 <= exc.smtp_code < 500,
                                rejected=rejected) from None
        except (OSError, smtplib.SMTPException) as exc:
            raise DeliveryError(type(exc).__name__, retryable=not sending and isinstance(exc, OSError),
                                rejected=not sending) from None
        finally:
            if smtp is not None:
                with suppress(OSError):
                    smtp.close()

