import smtplib
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml
from alembic import command
from sqlalchemy import select, text

from search_bot import messaging, scheduler
from search_bot.contracts import DeliveryError
from search_bot.digests import deliver_digest, digest_status
from search_bot.models import TechDigest, TechDigestItem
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



@pytest.mark.parametrize("late_search", [False, True])
def test_scheduler_search_and_delivery_send_exactly_once(db, monkeypatch, late_search):
    day = date(2026, 12, 3)
    zone = db.settings.zone
    search_time = datetime.combine(day, db.settings.digest_search_at, zone)
    delivery_time = datetime.combine(day, db.settings.digest_delivery_at, zone)
    item = SimpleNamespace(
        title="New AI model", category="Model", summary="Model released.",
        source_url="https://example.test/model", relevance_score=0.9,
        published_at=search_time - timedelta(hours=1),
    )
    messages = []
    service = scheduler.build_scheduler(
        db, SimpleNamespace(news=lambda start, end: [item]),
        SimpleNamespace(send=lambda *args, **kwargs: messages.append(args)),
    )
    search = service.get_job("search")
    delivery = service.get_job("delivery")
    assert search.trigger.get_next_fire_time(None, search_time) == search_time
    assert delivery.trigger.get_next_fire_time(None, search_time) == delivery_time

    if late_search:
        monkeypatch.setattr(scheduler, "utcnow", lambda: delivery_time)
        delivery.func()
        monkeypatch.setattr(scheduler, "utcnow", lambda: delivery_time + timedelta(minutes=10))
        search.func()
    else:
        monkeypatch.setattr(scheduler, "utcnow", lambda: search_time)
        search.func()
        monkeypatch.setattr(scheduler, "utcnow", lambda: delivery_time)
    delivery.func()
    delivery.func()

    assert len(messages) == 1
    expected = "unavailable at delivery time" if late_search else "New AI model"
    assert expected in messages[0][2]
    with db.session() as session:
        assert session.scalar(select(TechDigest.search_completed_at)) is not None
        assert session.scalar(select(TechDigestItem.title)) == "New AI model"


def test_github_digest_schedule():
    workflow_dir = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    workflow = yaml.safe_load((workflow_dir / "daily-digest.yml").read_text(encoding="utf-8"))
    shared = yaml.safe_load((workflow_dir / "digest-operation.yml").read_text(encoding="utf-8"))
    triggers = workflow[True]  # PyYAML interprets the YAML 1.1 key "on" as true.
    crons = [entry["cron"] for entry in triggers["schedule"]]
    for operation, clock, cron in zip(("search", "deliver"), ("08:00", "09:00"), crons, strict=True):
        minute, hour, *days = cron.split()
        assert days == ["*", "*", "*"]
        utc = datetime(2026, 12, 3, int(hour), int(minute), tzinfo=ZoneInfo("UTC"))
        assert utc.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%H:%M") == clock
        job = workflow["jobs"][operation]
        assert cron in job["if"]
        assert "refs/heads/Production" in job["if"]
        assert job["with"]["operation"] == operation
    assert triggers["workflow_dispatch"]["inputs"]["operation"]["options"] == ["search", "deliver"]
    assert shared["concurrency"]["cancel-in-progress"] is False
    assert "inputs.operation" in shared["concurrency"]["group"]
