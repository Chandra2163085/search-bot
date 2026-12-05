import smtplib
from datetime import date
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import text

from search_bot import messaging
from search_bot.contracts import DeliveryError
from search_bot.digests import deliver_digest, digest_status
from search_bot.messaging import EmailClient


def test_smtp_digest_message_and_retry_classification(db, monkeypatch):
    settings = db.settings.model_copy(update={"smtp_host": "smtp.example.test",
                                               "smtp_from": "digest@example.test"})
    messages = []
    failures = []

    class SMTP:
        def __init__(self, *args, **kwargs):
            pass

        def starttls(self, *, context):
            pass

        def send_message(self, message):
            messages.append(message)
            if failures:
                raise failures.pop(0)

        def close(self):
            pass

    monkeypatch.setattr(messaging.smtplib, "SMTP", SMTP)
    mailer = EmailClient(settings)
    day = date(2026, 12, 3)
    failures.append(smtplib.SMTPDataError(451, b"temporary SMTP rejection"))
    deliver_digest(db, mailer, day)
    assert len(messages) == 2
    latest = messages[-1]
    assert latest["To"] == "person@example.test"
    assert latest["Subject"].startswith("Daily tech digest")
    assert latest["Message-ID"] == messages[0]["Message-ID"]
    assert latest.get_body(preferencelist=("plain",)).get_content().strip() == (
        "Today's tech digest was unavailable at delivery time."
    )
    assert latest.get_body(preferencelist=("html",)) is not None
    assert digest_status(db, day)[0]["status"] == "sent"

    failures.append(smtplib.SMTPServerDisconnected("ambiguous connection loss"))
    with pytest.raises(DeliveryError) as error:
        mailer.send("person@example.test", "Test", "plain", "<p>HTML</p>")
    assert not error.value.retryable and not error.value.rejected


def test_existing_delivery_history_survives_upgrade(db):
    day = date(2026, 12, 3)
    with db.engine.begin() as conn:
        command.downgrade(db.migration_config(conn), "0002")
        conn.execute(text(
            "INSERT INTO tech_digests (user_id, digest_date, delivery_status, whatsapp_message_id) "
            "VALUES (:id, :day, :status, :message_id)"
        ), {"id": 1, "day": day, "status": "sent", "message_id": "legacy-receipt"})
    db.migrate()

    calls = []
    deliver_digest(db, SimpleNamespace(send=lambda *args, **kwargs: calls.append(args)), day)
    assert not calls
    assert digest_status(db, day)[0]["status"] == "sent"
    with db.engine.connect() as conn:
        assert conn.scalar(text("SELECT whatsapp_message_id FROM tech_digests")) == "legacy-receipt"

