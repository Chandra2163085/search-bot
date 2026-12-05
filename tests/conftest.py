import shutil
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from search_bot.config import Settings
from search_bot.db import Database
from search_bot.models import JobListing, JobSearch, User
from search_bot.resumes import import_resume


@pytest.fixture
def db(tmp_path):
    settings = Settings(
        _env_file=Path(__file__).resolve().parents[1] / ".env.example",
        database_url=f"sqlite:///{(tmp_path / 'main.db').as_posix()}",
        data_dir=tmp_path,
        checkpoint_path=tmp_path / "checkpoints.db",
        checkpoint_dsn="",
        fernet_key=Fernet.generate_key().decode(),
        application_allowed_hosts=["127.0.0.1", "example.test"],
        browser_timeout_ms=2000,
        delivery_retry_seconds=0.001,
    )
    database = Database(settings)
    database.migrate()
    with database.session.begin() as session:
        session.add(User(id=1, full_name="Test Person", email="person@example.test"))
    yield database
    database.engine.dispose()


@pytest.fixture
def make_listing(db, tmp_path):
    file = tmp_path / "resume.txt"
    file.write_text("Test Person\nTechnical Skills: Python, SQL", encoding="utf-8")
    resume_id = import_resume(db, 1, file)

    def create(url):
        with db.session.begin() as session:
            search = JobSearch(user_id=1, resume_id=resume_id, job_role="Engineer",
                               years_experience=3, location_pref="Remote")
            session.add(search)
            session.flush()
            listing = JobListing(
                job_search_id=search.id, title="Engineer", company="Test Company",
                location="India", work_mode="remote", apply_url=url, match_score=0.9,
                match_summary="Matches Python",
            )
            session.add(listing)
            session.flush()
            return listing.id

    return create

