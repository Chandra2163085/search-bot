import logging
from datetime import UTC, datetime, timedelta
from email.utils import make_msgid
from hashlib import sha256
from html import escape
from time import sleep

from sqlalchemy import select

from .config import utcnow
from .contracts import DeliveryError, canonical_url, title_key
from .models import TechDigest, TechDigestItem, User

logger = logging.getLogger(__name__)


def digest_row(session, user_id, day):
    return session.scalar(select(TechDigest).where(
        TechDigest.user_id == user_id, TechDigest.digest_date == day,
    ))


def ensure_rows(db, day):
    with db.lock(f"digest-init:{day}"), db.session.begin() as session:
        users = session.scalars(select(User).order_by(User.id)).all()
        for user in users:
            if digest_row(session, user.id, day) is None:
                session.add(TechDigest(user_id=user.id, digest_date=day))
        return users


def collect_news(discovery, start, end):
    selected = []
    titles, urls = set(), set()
    for item in sorted(discovery.news(start, end), key=lambda item: -item.relevance_score):
        if item.published_at.utcoffset() is None or not start <= item.published_at <= end:
            continue
        url = canonical_url(str(item.source_url))
        title = title_key(item.title)
        if not title or title in titles or url in urls:
            continue
        titles.add(title)
        urls.add(url)
        selected.append(TechDigestItem(
            title=item.title, category=item.category[:80], summary=item.summary, source_url=str(item.source_url),
            published_at=item.published_at, relevance_score=item.relevance_score,
            dedup_hash=sha256(f"{title}\n{url}".encode()).hexdigest(),
        ))
    return selected


def search_digest(db, discovery, day):
    with db.lock(f"digest-search:{day}"):
        users = ensure_rows(db, day)
        with db.session.begin() as session:
            pending = [digest_row(session, user.id, day) for user in users]
            pending = [digest for digest in pending if digest.search_completed_at is None]
            for digest in pending:
                digest.search_started_at = utcnow()
        if not pending:
            return True
        end = datetime.combine(day, db.settings.digest_search_at, db.settings.zone).astimezone(UTC)
        try:
            items = collect_news(discovery, end - timedelta(days=1), end)
        except Exception as exc:
            with db.session.begin() as session:
                for digest in pending:
                    current = session.get(TechDigest, digest.id)
                    entry = f"search:{type(exc).__name__}"
                    current.error_log = "; ".join(filter(None, (current.error_log, entry)))
            logger.warning("event=digest_search_failed error_type=%s", type(exc).__name__)
            return False
        with db.session.begin() as session:
            for digest in pending:
                current = session.get(TechDigest, digest.id)
                for item in items:
                    session.add(TechDigestItem(
                        digest_id=digest.id, title=item.title, category=item.category, summary=item.summary,
                        source_url=item.source_url, published_at=item.published_at,
                        relevance_score=item.relevance_score, dedup_hash=item.dedup_hash,
                    ))
                current.search_completed_at = utcnow()
        return True


def format_digest(day, items, complete):
    subject = f"Daily tech digest · {day.isoformat()}"
    if not complete or not items:
        note = ("Today's tech digest was unavailable at delivery time." if not complete
                else "No announcements met today's verification criteria.")
        return subject, note, f"<h1>{escape(subject)}</h1><p>{escape(note)}</p>"

    text = [subject]
    html = [f"<h1>{escape(subject)}</h1>"]
    for item in items:
        text.append(f"{item.title} ({item.category})\n{item.summary}\n{item.source_url}")
        html.append(
            f"<h2>{escape(item.title)}</h2><p>{escape(item.category)}</p>"
            f"<p>{escape(item.summary)}</p>"
            f'<p><a href="{escape(item.source_url, quote=True)}">Read the source</a></p>'
        )
    return subject, "\n\n".join(text), "\n".join(html)


def send_with_retry(mailer, address, message, message_id, settings):
    for attempt in range(settings.delivery_attempts):
        try:
            mailer.send(address, *message, message_id=message_id)
            return
        except DeliveryError as exc:
            if not (exc.retryable and exc.rejected) or attempt + 1 >= settings.delivery_attempts:
                raise
            sleep(settings.delivery_retry_seconds * 2 ** attempt)


def deliver_user(db, mailer, user, day):
    with db.lock(f"digest-deliver:{day}:{user.id}"):
        with db.session.begin() as session:
            digest = digest_row(session, user.id, day)
            if digest.delivery_channel != "email" or digest.delivery_status == "sent":
                return
            if digest.delivery_claimed_at:
                if digest.delivery_status == "pending":
                    digest.delivery_status = "failed"
                    digest.error_log = "; ".join(filter(None, (digest.error_log, "delivery:attempt_uncertain")))
                return
            items = session.scalars(select(TechDigestItem).where(
                TechDigestItem.digest_id == digest.id
            ).order_by(TechDigestItem.relevance_score.desc(), TechDigestItem.id)).all()
            message = format_digest(day, items, digest.search_completed_at is not None)
            digest.delivery_claimed_at = utcnow()
            digest.delivery_status = "pending"
            digest.email_message_id = digest.email_message_id or make_msgid()
            digest_id, message_id = digest.id, digest.email_message_id
        try:
            send_with_retry(mailer, user.email, message, message_id, db.settings)
        except Exception as exc:
            code = exc.code if isinstance(exc, DeliveryError) else type(exc).__name__
            with db.session.begin() as session:
                digest = session.get(TechDigest, digest_id)
                digest.delivery_status = "failed"
                digest.error_log = "; ".join(filter(None, (digest.error_log, f"delivery:{code}")))
                if isinstance(exc, DeliveryError) and exc.rejected:
                    digest.delivery_claimed_at = None
            logger.warning("event=digest_delivery_failed digest_id=%s error_type=%s", digest_id, code)
            return
        with db.session.begin() as session:
            digest = session.get(TechDigest, digest_id)
            digest.delivery_status = "sent"
            digest.sent_at = utcnow()


def deliver_digest(db, mailer, day):
    for user in ensure_rows(db, day):
        deliver_user(db, mailer, user, day)


def digest_status(db, day):
    with db.session() as session:
        rows = session.scalars(select(TechDigest).where(
            TechDigest.digest_date == day
        ).order_by(TechDigest.user_id))
        return [{
            "user_id": row.user_id,
            "date": row.digest_date.isoformat(),
            "channel": row.delivery_channel,
            "status": row.delivery_status,
            "message_id": row.email_message_id,
            "sent_at": row.sent_at.isoformat() if row.sent_at else None,
            "error": row.error_log,
        } for row in rows]

