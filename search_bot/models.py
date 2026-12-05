from datetime import UTC, date, datetime

from sqlalchemy import DateTime, Enum, ForeignKey, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from .config import utcnow


class UTCDateTime(TypeDecorator):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.utcoffset() is None:
            raise ValueError("A timezone-aware datetime is required.")
        return value.astimezone(UTC) if value is not None else None

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def choices(name, *values):
    return Enum(*values, name=name, native_enum=False, create_constraint=True, validate_strings=True)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    full_name: Mapped[str] = mapped_column(String(250))
    email: Mapped[str] = mapped_column(String(320), unique=True)
    timezone: Mapped[str] = mapped_column(String(64), server_default="Asia/Kolkata")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class Resume(Base):
    __tablename__ = "resumes"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    file_name: Mapped[str] = mapped_column(String(255))
    storage_path: Mapped[str] = mapped_column(Text)
    raw_text: Mapped[str] = mapped_column(Text)
    parsed_profile_json: Mapped[dict] = mapped_column(JSON)
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class TechDigest(Base):
    __tablename__ = "tech_digests"
    __table_args__ = (UniqueConstraint("user_id", "digest_date"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    digest_date: Mapped[date]
    search_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    search_completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    delivery_status: Mapped[str] = mapped_column(choices("delivery_status", "pending", "sent", "failed"), default="pending")
    email_message_id: Mapped[str | None] = mapped_column(Text)
    delivery_channel: Mapped[str] = mapped_column(String(16), server_default="email")
    delivery_claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    error_log: Mapped[str | None] = mapped_column(Text)


class TechDigestItem(Base):
    __tablename__ = "tech_digest_items"
    __table_args__ = (UniqueConstraint("digest_id", "dedup_hash"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    digest_id: Mapped[int] = mapped_column(ForeignKey("tech_digests.id"))
    title: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(80))
    summary: Mapped[str] = mapped_column(Text)
    source_url: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime] = mapped_column(UTCDateTime)
    relevance_score: Mapped[float]
    dedup_hash: Mapped[str] = mapped_column(String(64))


class JobSearch(Base):
    __tablename__ = "job_searches"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    resume_id: Mapped[int] = mapped_column(ForeignKey("resumes.id"))
    job_role: Mapped[str] = mapped_column(String(250))
    years_experience: Mapped[float]
    location_pref: Mapped[str] = mapped_column(Text)
    email_claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    email_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class JobListing(Base):
    __tablename__ = "job_listings"
    __table_args__ = (UniqueConstraint("job_search_id", "apply_url"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    job_search_id: Mapped[int] = mapped_column(ForeignKey("job_searches.id"))
    title: Mapped[str] = mapped_column(Text)
    company: Mapped[str] = mapped_column(Text)
    location: Mapped[str] = mapped_column(Text)
    work_mode: Mapped[str] = mapped_column(String(40))
    apply_url: Mapped[str] = mapped_column(Text)
    match_score: Mapped[float]
    match_summary: Mapped[str] = mapped_column(Text)
    notes: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(choices(
        "listing_status", "found", "emailed", "in_progress", "awaiting_user_input",
        "awaiting_approval", "submitted", "failed", "cancelled"
    ), default="found")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ApplicationAnswer(Base):
    __tablename__ = "application_answers"
    __table_args__ = (UniqueConstraint("user_id", "question_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    question_key: Mapped[str] = mapped_column(String(128))
    question_prompt: Mapped[str] = mapped_column(Text)
    answer_value: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(choices("answer_source", "resume", "user_input"))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class ApplicationEvent(Base):
    __tablename__ = "application_events"
    __table_args__ = (UniqueConstraint("job_listing_id", "event_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    job_listing_id: Mapped[int] = mapped_column(ForeignKey("job_listings.id"))
    event_key: Mapped[str] = mapped_column(String(180))
    event_type: Mapped[str] = mapped_column(choices(
        "application_event_type", "field_filled", "missing_field_prompted", "user_answer_saved",
        "paused_for_approval", "submission_started", "submitted", "error", "cancelled"
    ))
    field_name: Mapped[str | None] = mapped_column(Text)
    payload_json: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ApplicationRun(Base):
    __tablename__ = "application_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_listing_id: Mapped[int] = mapped_column(ForeignKey("job_listings.id"), unique=True)
    submission_key: Mapped[str] = mapped_column(String(64), unique=True)
    submission_claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

