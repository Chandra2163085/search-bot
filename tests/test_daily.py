import pytest
from search_bot.daily import eligibility, jobs_email
from search_bot.public_sources import JobSourceItem


@pytest.mark.parametrize("title,place,description,expected", [
    ("Data Scientist", "Bengaluru", "0–1 years of experience", True),
    ("Data Analyst", "Remote, India", "1+ year experience", True),
    ("Machine Learning Intern", "Remote worldwide", "", True),
    ("Data Analyst", "Remote, US", "Entry level", False),
    ("Senior Data Scientist", "India", "1 year of experience", False),
    ("Data Science Intern", "Delhi", "Minimum 2+ years of experience", False),
    ("Data Engineer", "Mumbai", "Requires three years of experience", False),
    ("Data Analyst", "India", "Great opportunity", False),
    ("Product Manager", "India", "Freshers", False),
])
def test_eligibility(title, place, description, expected):
    job = JobSourceItem(title=title, location=place, company="Test", content=description,
                        url="https://example.org/apply")
    assert bool(eligibility(job)) is expected


def test_empty_email(monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setattr("search_bot.daily.openings", lambda _: ([], 3, 4))
    mailer = Mock()
    jobs_email(None, mailer, "user@example.org", "2026-12-20")
    assert "No openings" in mailer.send.call_args.args[2]

