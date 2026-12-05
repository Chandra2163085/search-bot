import json
from dataclasses import dataclass
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from .config import utcnow
from .contracts import canonical_url
from .models import ApplicationAnswer, ApplicationEvent, ApplicationRun, JobListing, JobSearch, Resume
from .resumes import read_profile, resume_payload


@dataclass
class Context:
    listing: JobListing
    search: JobSearch
    resume: Resume
    submission_claimed: bool


class Applications:
    def __init__(self, db):
        self.db = db
        self.cipher = db.settings.cipher()

    def identity(self, listing_id):
        with self.db.session() as session:
            listing = session.get(JobListing, listing_id)
            if listing is None:
                raise ValueError("Unknown job listing.")
            search = session.get(JobSearch, listing.job_search_id)
        key = sha256(f"{search.user_id}:{canonical_url(listing.apply_url)}".encode()).hexdigest()
        return str(uuid5(NAMESPACE_URL, key)), key

    def create(self, thread, key, listing_id):
        with self.db.session.begin() as session:
            run = session.get(ApplicationRun, thread)
            if run is None:
                session.add(ApplicationRun(id=thread, submission_key=key, job_listing_id=listing_id))
            elif run.job_listing_id != listing_id:
                raise ValueError(f"This opening already has an application run for listing {run.job_listing_id}.")

    def context(self, thread):
        with self.db.session() as session:
            run = session.get(ApplicationRun, thread)
            if run is None:
                raise ValueError("Unknown application run.")
            listing = session.get(JobListing, run.job_listing_id)
            search = session.get(JobSearch, listing.job_search_id)
            resume = session.get(Resume, search.resume_id)
            return Context(listing, search, resume, run.submission_claimed_at is not None)

    def load(self, thread):
        context = self.context(thread)
        with self.db.session() as session:
            rows = session.scalars(select(ApplicationAnswer).where(
                ApplicationAnswer.user_id == context.search.user_id
            )).all()
        profile = read_profile(self.db, context.resume)
        return {k: v for k, v in profile.items() if k != "skills" and v not in ("", None)} | {
            row.question_key: self.decrypt(row.answer_value) for row in rows
        }

    def upload(self, resume):
        return resume_payload(self.db, resume)

    def encrypt(self, value):
        return self.cipher.encrypt(json.dumps(value, ensure_ascii=False).encode()).decode()

    def decrypt(self, value):
        return json.loads(self.cipher.decrypt(value))

    @staticmethod
    def append(session, listing_id, key, event_type, field=None, payload=None):
        prior = session.scalar(select(ApplicationEvent.id).where(
            ApplicationEvent.job_listing_id == listing_id, ApplicationEvent.event_key == key
        ))
        if prior is not None:
            return False
        session.add(ApplicationEvent(job_listing_id=listing_id, event_key=key,
                                     event_type=event_type, field_name=field, payload_json=payload or {}))
        return True

    def inspection(self, thread, round_number, review):
        context = self.context(thread)
        listing_id = context.listing.id
        target = "awaiting_user_input" if review["missing"] else "awaiting_approval"
        prefix = f"review:{round_number}"
        with self.db.session.begin() as session:
            session.get(JobListing, listing_id).status = target
            for index, field in enumerate(review["fields"]):
                if field["value"] in ("", None):
                    continue
                self.append(session, listing_id, f"{prefix}:field:{index}", "field_filled",
                            field["key"], {"encrypted": self.encrypt(field)})
            event = "missing_field_prompted" if review["missing"] else "paused_for_approval"
            self.append(session, listing_id, prefix, event, payload={"encrypted": self.encrypt(review)})

    def save(self, thread, round_number, answers, fields):
        context = self.context(thread)
        listing_id = context.listing.id
        user_id = context.search.user_id
        prompts = {field["key"]: field["prompt"] for field in fields}
        with self.db.lock(f"answer-memory:{user_id}"), self.db.session.begin() as session:
            for key, value in answers.items():
                encrypted = self.encrypt(value)
                if not self.append(session, listing_id, f"answer:{round_number}:{key}", "user_answer_saved",
                                   key, {"encrypted": encrypted}):
                    continue
                row = session.scalar(select(ApplicationAnswer).where(
                    ApplicationAnswer.user_id == user_id, ApplicationAnswer.question_key == key
                ))
                if row is None:
                    row = ApplicationAnswer(user_id=user_id, question_key=key)
                    session.add(row)
                row.question_prompt = prompts[key]
                row.source = "user_input"
                row.answer_value = encrypted
                row.updated_at = utcnow()
            session.get(JobListing, listing_id).status = "in_progress"

    def claim(self, thread, fingerprint):
        with self.db.session.begin() as session:
            run = session.get(ApplicationRun, thread)
            listing = session.get(JobListing, run.job_listing_id)
            if listing.status == "submitted":
                return "submitted"
            if run.submission_claimed_at:
                return "unknown"
            run.submission_claimed_at = utcnow()
            listing.status = "in_progress"
            self.append(session, listing.id, "submission-started", "submission_started",
                        payload={"fingerprint": fingerprint})
            return "claimed"

    def finish(self, thread, status, event_key, code=None, confirmation=None):
        with self.db.session.begin() as session:
            run = session.get(ApplicationRun, thread)
            listing = session.get(JobListing, run.job_listing_id)
            if listing.status == "submitted":
                return "submitted"
            listing.status = status
            event = "error" if status == "failed" else status
            payload = {"code": code} if code else {"confirmation": confirmation} if confirmation else {}
            self.append(session, listing.id, event_key, event, payload=payload)
            return status

