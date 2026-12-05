from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from search_bot.application_store import Applications
from search_bot.checkpoints import checkpointer
from search_bot.config import Settings
from search_bot.digests import deliver_digest, digest_status, search_digest
from search_bot.discovery import NewsItem, Opening
from search_bot.jobs import email_results, search_jobs
from search_bot.contracts import DeliveryError
from search_bot.models import ApplicationAnswer, ApplicationEvent, JobListing, Resume, TechDigest, TechDigestItem
from search_bot.questions import question_key
from search_bot.scheduler import build_scheduler
from search_bot.workflow import ApplicationGraph, Reply


class FakeBrowser:
    def __init__(self, revision="original", click_count=None):
        self.revision = revision
        self.clicks = click_count if click_count is not None else []

    def inspect(self, thread, url, answers, upload):
        key = question_key("What is your notice period in days?")
        value = answers.get(key, "")
        field = {"key": key, "prompt": "What is your notice period in days?", "type": "number",
                 "value": value, "options": []}
        return {
            "fields": [field], "missing": [] if value != "" else [field], "unsupported": None,
            "manual_required": False, "fingerprint": f"{self.revision}:{value}",
        }, object()

    def click_and_confirm(self, button):
        self.clicks.append(button)
        return {"confirmation_detected": True}

    def drop(self, thread):
        pass


@contextmanager
def workflow(db, browser):
    with checkpointer(db) as saver:
        yield ApplicationGraph(Applications(db), browser, saver, 10)


def reply(graph, state, action, answers=None):
    return graph.continue_run(
        state["thread_id"], state["pending"][0]["id"], Reply(action=action, answers=answers or {})
    )


def test_human_review_restart_memory_and_no_duplicate(db, make_listing):
    listing = make_listing("https://example.test/jobs/1")
    browser = FakeBrowser()
    with workflow(db, browser) as graph:
        state = graph.start(listing)
        assert state["pending"][0]["kind"] == "missing_fields"
        with pytest.raises(ValueError):
            reply(graph, state, "approve")
        old = state
        state = reply(graph, state, "answer", {"notice_period_days": 27})
        with pytest.raises(ValueError):
            reply(graph, old, "answer", {"notice_period_days": 40})
    assert browser.clicks == []
    with workflow(db, FakeBrowser(revision="changed", click_count=browser.clicks)) as graph:
        state = reply(graph, state, "approve")
        assert state["pending"][0]["kind"] == "submission_review"
        assert browser.clicks == []
        state = reply(graph, state, "approve")
        assert state["result"] == "submitted"
        assert graph.start(listing)["result"] == "submitted"
    assert len(browser.clicks) == 1
    with workflow(db, browser) as graph:
        state = graph.start(make_listing("https://example.test/jobs/2"))
        assert state["pending"][0]["fields"][0]["value"] == 27
        assert reply(graph, state, "cancel")["result"] == "cancelled"
        with pytest.raises(ValueError):
            graph.start(make_listing("https://example.test/jobs/1?utm_source=another"))
    with db.session() as session:
        answer = session.scalar(select(ApplicationAnswer))
        assert answer.answer_value != "27"
        assert Applications(db).decrypt(answer.answer_value) == 27
        kinds = list(session.scalars(select(ApplicationEvent.event_type).order_by(ApplicationEvent.id)))
        assert kinds.count("submission_started") == kinds.count("submitted") == 1
        assert "missing_field_prompted" in kinds
    checkpoint = db.settings.checkpoint_path.read_bytes()
    assert b"What is your notice period in days?" not in checkpoint


def test_question_normalization():
    assert question_key("Notice period (days)") == question_key("What is your notice period in days?")
    assert question_key("Are you authorized to work in the US?") == question_key(
        "Are you authorised to work in the United States?"
    )
    assert question_key("Authorized to work in Canada?") != question_key("Authorized to work in India?")
    assert question_key("Expected CTC in LPA") != question_key("Expected CTC in USD")
    assert question_key("Please provide your portfolio URL") == question_key("Portfolio URL")


class DigestMailer:
    def __init__(self, temporary_failure=False):
        self.temporary_failure = temporary_failure
        self.calls = []

    def send(self, to, subject, text, html, *, message_id):
        self.calls.append((to, subject, text, html, message_id))
        if self.temporary_failure and len(self.calls) == 1:
            raise DeliveryError("smtp_451", retryable=True, rejected=True)


def test_config_and_cron(db):
    source = Path(__file__).resolve().parents[1] / ".env.example"
    with pytest.raises(ValidationError):
        Settings(_env_file=source, digest_search_at="11:00")
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        db.settings.model_copy(update={"gemini_api_key": ""}).require("gemini_api_key")
    jobs = {job.id: job for job in build_scheduler(db, object(), object()).get_jobs()}
    now = datetime(2026, 12, 3, tzinfo=UTC)
    search = jobs["search"].trigger.get_next_fire_time(None, now).astimezone(UTC)
    delivery = jobs["delivery"].trigger.get_next_fire_time(None, now).astimezone(UTC)
    assert (search.hour, search.minute) == (2, 30)
    assert (delivery.hour, delivery.minute) == (3, 30)
    assert jobs["search"].executor != jobs["delivery"].executor


def test_digest_email_rank_retry_and_status(db):
    def news(start, end):
        def item(title, url, published, score):
            return NewsItem(title=title, category="release", summary="Summary", source_url=url,
                            published_at=published, relevance_score=score)

        return [
            item("Old", "https://example.test/old", start - timedelta(seconds=1), 1),
            item("Release A", "https://example.test/a", end, 0.9),
            item("Release A!", "https://example.test/copy", end, 0.7),
            item("Release B", "https://example.test/b", end, 0.4),
        ]

    day = date(2026, 12, 3)
    assert search_digest(db, SimpleNamespace(news=news), day)
    assert search_digest(db, SimpleNamespace(news=news), day)
    provider = DigestMailer(temporary_failure=True)
    deliver_digest(db, provider, day)
    deliver_digest(db, provider, day)
    assert len(provider.calls) == 2
    to, subject, text, html, message_id = provider.calls[-1]
    assert to == "person@example.test" and "2026-12-03" in subject
    assert text.index("Release A") < text.index("Release B")
    assert '<a href="https://example.test/a">' in html
    assert provider.calls[0][-1] == message_id
    assert digest_status(db, day)[0]["message_id"] == message_id
    with db.session() as session:
        digest = session.scalar(select(TechDigest))
        assert digest.delivery_status == "sent"
        assert digest.delivery_channel == "email" and digest.sent_at is not None
        assert len(session.scalars(select(TechDigestItem)).all()) == 2


def test_failed_search_reports_failure_and_delivery_sends_unavailable_email(db):
    def news(*_):
        raise RuntimeError("private search failure")

    day = date(2026, 12, 3)
    assert search_digest(db, SimpleNamespace(news=news), day) is False
    assert digest_status(db, day)[0]["error"] == "search:RuntimeError"

    provider = DigestMailer()
    deliver_digest(db, provider, day)
    assert [call[2] for call in provider.calls] == ["Today's tech digest was unavailable at delivery time."]


def test_slow_search_does_not_block_delivery(db):
    entered, complete = Event(), Event()

    def news(*_):
        entered.set()
        assert complete.wait(timeout=5)
        return []

    day = date(2026, 12, 3)
    worker = Thread(target=search_digest, args=(db, SimpleNamespace(news=news), day))
    worker.start()
    try:
        assert entered.wait(timeout=5)
        provider = DigestMailer()
        deliver_digest(db, provider, day)
        assert [call[2] for call in provider.calls] == ["Today's tech digest was unavailable at delivery time."]
    finally:
        complete.set()
        worker.join(timeout=5)
    assert not worker.is_alive()


def test_job_lookup_email_and_resume_protection(db, make_listing):
    make_listing("https://example.test/jobs/seed")
    with db.session() as session:
        resume = session.scalar(select(Resume))
        assert "Test Person" not in resume.raw_text
        assert Path(resume.storage_path).read_bytes() != b"Test Person"
        resume_id = resume.id
    opening = Opening(title="Engineer", company="Test & Company", location="India",
                      work_mode="remote", apply_url="https://example.test/jobs/discovered",
                      match_score=0.9, match_summary="Python experience", notes="Remote within India")
    discovery = SimpleNamespace(jobs=lambda *_: [opening, opening])
    emails = []
    mailer = SimpleNamespace(send=lambda *message: emails.append(message))
    search_id = search_jobs(db, discovery, 1, resume_id, "Engineer", 3, "Remote India")
    email_results(db, mailer, search_id)
    email_results(db, mailer, search_id)
    assert len(emails) == 1 and "Test &amp; Company" in emails[0][3]
    with db.session() as session:
        listings = session.scalars(select(JobListing).where(JobListing.job_search_id == search_id)).all()
        assert len(listings) == 1 and listings[0].status == "emailed"

