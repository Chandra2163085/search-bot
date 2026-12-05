from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import DatabaseError

from search_bot.application_store import Applications
from search_bot.config import utcnow
from search_bot.digests import deliver_digest
from search_bot.models import ApplicationEvent, TechDigest


def test_audit_events_reject_mutation(db, make_listing):
    listing = make_listing("https://example.test/position")
    store = Applications(db)
    thread, key = store.identity(listing)
    store.create(thread, key, listing)
    assert store.claim(thread, "review-fingerprint") == "claimed"
    assert store.claim(thread, "review-fingerprint") == "unknown"
    for statement in (delete(ApplicationEvent), update(ApplicationEvent).values(field_name="changed")):
        with pytest.raises(DatabaseError, match="append-only"), db.session.begin() as session:
            session.execute(statement)
    with db.session() as session:
        assert session.scalar(select(ApplicationEvent)).event_type == "submission_started"


def test_ambiguous_digest_email_is_not_retried(db, caplog):
    attempts = []

    def send(*_, **kwargs):
        attempts.append(kwargs["message_id"])
        raise TimeoutError("a full phone number or provider payload must never reach logs")

    now = utcnow().astimezone(db.settings.zone)
    deliver_digest(db, SimpleNamespace(send=send), now.date())
    deliver_digest(db, SimpleNamespace(send=send), now.date())
    assert len(attempts) == 1
    assert "payload" not in caplog.text
    with db.session() as session:
        digest = session.scalar(select(TechDigest))
        assert digest.delivery_status == "failed"
        assert digest.error_log == "delivery:TimeoutError"
        assert digest.email_message_id == attempts[0]

