import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import HttpUrl

from search_bot import discovery, public_sources
from search_bot.config import Settings
from search_bot.contracts import DiscoveryError
from search_bot.discovery import WebDiscovery
from search_bot.public_sources import job_sources


@pytest.fixture
def settings():
    env = Path(__file__).resolve().parents[1] / ".env.example"
    return Settings(
        _env_file=env,
        gemini_api_key="test-gemini",
        tech_news_feed_urls=["https://example.test/feed"],
    ).model_copy(update={
        "greenhouse_job_boards": {"Employer": HttpUrl("https://example.test/jobs")},
        "lever_job_boards": {},
        "ashby_job_boards": {},
    })


def gemini_response(*items):
    return {"candidates": [{"finishReason": "STOP",
                           "content": {"parts": [{"text": json.dumps({"items": items})}]}}]}


def test_news_uses_public_feed_timestamp_and_link(settings, monkeypatch):
    feed = """<rss version="2.0"><channel>
    <item><title>Fresh AI framework</title><link>https://example.test/fresh</link>
    <pubDate>Wed, 02 Dec 2026 20:00:00 GMT</pubDate></item>
    <item><title>Old AI framework</title><link>https://example.test/old</link>
    <pubDate>Tue, 01 Dec 2026 00:00:00 GMT</pubDate></item>
    <item><title>Future AI framework</title><link>https://example.test/future</link>
    <pubDate>Thu, 03 Dec 2026 03:00:00 GMT</pubDate></item>
    <item><title>Retail gaming console</title><link>https://example.test/gaming</link>
    <pubDate>Wed, 02 Dec 2026 20:00:00 GMT</pubDate></item>
    <item><title>Undated AI release</title><link>https://example.test/undated</link></item>
    </channel></rss>"""
    ranked = {"title": "New tool", "category": "release", "summary": "A release.",
              "relevance_score": 0.8}

    def get(url, **kwargs):
        assert "headers" not in kwargs
        return httpx.Response(200, text=feed, request=httpx.Request("GET", url))

    def post(url, *, headers, **kwargs):
        assert url.endswith("/models/gemini-3.5-flash-lite:generateContent")
        assert headers == {"x-goog-api-key": "test-gemini"}
        body = kwargs["json"]
        assert "tools" not in body
        evidence = json.loads(body["contents"][0]["parts"][0]["text"])["sources"]
        assert [source["url"] for source in evidence] == ["https://example.test/fresh"]
        return httpx.Response(200, json=gemini_response(
            {**ranked, "source_id": 99}, {**ranked, "source_id": 1}
        ))

    monkeypatch.setattr(discovery.httpx, "get", get)
    monkeypatch.setattr(discovery.httpx, "post", post)
    results = WebDiscovery(settings).news(
        datetime(2026, 12, 2, 2, 30, tzinfo=UTC), datetime(2026, 12, 3, 2, 30, tzinfo=UTC)
    )
    assert len(results) == 1
    assert str(results[0].source_url) == "https://example.test/fresh"
    assert results[0].published_at == datetime(2026, 12, 2, 20, tzinfo=UTC)


@pytest.mark.parametrize("score", [0.49, 0.5])
def test_ranked_jobs_keep_employer_metadata_and_do_not_send_preferences_to_boards(settings, monkeypatch, score):
    result = {"title": "Backend Engineer", "absolute_url": "https://example.test/job",
              "location": {"name": "Remote, India"}, "content": "Requires &lt;b&gt;Python&lt;/b&gt;."}

    def get(url, **kwargs):
        assert kwargs["params"] == {"content": "true"}
        wrong_city = {**result, "absolute_url": "https://example.test/new-york",
                      "location": {"name": "New York"}}
        wrong_remote = {**result, "absolute_url": "https://example.test/us",
                        "location": {"name": "Remote, United States"}}
        return httpx.Response(200, json={"jobs": [result, wrong_city, wrong_remote,
                                                  {**result, "internal_job_id": None}]},
                              request=httpx.Request("GET", url))

    def post(url, headers, **kwargs):
        request = kwargs["json"]
        evidence = json.loads(request["contents"][0]["parts"][0]["text"])
        assert len(evidence["sources"]) == 1
        assert evidence["sources"][0]["excerpt"] == "Requires Python ."
        assert "Python" in evidence["task"]
        return httpx.Response(200, json=gemini_response({
            "source_id": 1, "title": "Invented title", "company": "Invented employer",
            "work_mode": "remote", "match_score": score, "match_summary": "Python is required.",
            "notes": "Remote within India.",
        }))

    monkeypatch.setattr(discovery.httpx, "get", get)
    monkeypatch.setattr(discovery.httpx, "post", post)
    postings = WebDiscovery(settings).jobs("Engineer", 4, "Bengaluru or remote in India", ["Python"])
    expected = [("Backend Engineer", "Employer", "Remote, India", "https://example.test/job")]
    assert [(job.title, job.company, job.location, str(job.apply_url)) for job in postings] == (
        expected if score >= 0.5 else []
    )


def test_private_provider_error_body_is_not_exposed(settings, monkeypatch):
    url = "https://example.test/job"
    monkeypatch.setattr(discovery.httpx, "get", lambda *args, **kwargs: httpx.Response(
        200, json={"jobs": [{"absolute_url": url, "title": "Engineer", "location": {"name": "India"}}]},
        request=httpx.Request("GET", "https://example.test/jobs"),
    ))
    monkeypatch.setattr(discovery.httpx, "post", lambda *args, **kwargs:
                        httpx.Response(429, json={"error": "private provider response"}))
    with pytest.raises(DiscoveryError, match=r"^Gemini returned HTTP 429\.$"):
        WebDiscovery(settings).jobs("Engineer", 4, "India", [])


def test_unavailable_public_sources_report_failure(settings, monkeypatch):
    monkeypatch.setattr(discovery.httpx, "get", lambda url, **options: httpx.Response(
        503, request=httpx.Request("GET", url),
    ))
    with pytest.raises(DiscoveryError, match="None of the configured public sources"):
        job_sources(settings, "Engineer", "India")



@pytest.mark.parametrize("provider_fails", [False, True])
def test_search_provider_merges_with_feeds_and_falls_back(settings, monkeypatch, provider_fails):
    settings = Settings(
        _env_file=None, **settings.model_dump(exclude={"search_provider", "search_api_key"}),
        search_provider="brave", search_api_key="fake-search-key",
    )
    feed = """<rss><channel><item><title>New AI model</title>
    <link>https://example.test/release</link>
    <pubDate>Wed, 02 Dec 2026 20:00:00 GMT</pubDate></item></channel></rss>"""

    def get(url, **options):
        request = httpx.Request("GET", url)
        if url.endswith("/feed"):
            return httpx.Response(200, text=feed, request=request)
        assert options["headers"] == {"X-Subscription-Token": "fake-search-key"}
        rows = [
            {"url": "https://example.test/release?utm_source=search", "title": "AI model duplicate",
             "page_age": "2026-12-02T20:00:00Z"},
            {"url": "https://example.test/research", "title": "AI research paper",
             "page_age": "2026-12-02T21:00:00Z"},
            {"url": "https://example.test/undated", "title": "AI tools", "page_age": "2026-12-02"},
        ]
        return httpx.Response(503 if provider_fails else 200, json={"results": rows}, request=request)

    monkeypatch.setattr(public_sources.httpx, "get", get)
    hits = public_sources.news_sources(
        settings, datetime(2026, 12, 2, 2, 30, tzinfo=UTC), datetime(2026, 12, 3, 2, 30, tzinfo=UTC)
    )
    assert [hit.title for hit in hits] == (
        ["New AI model"] if provider_fails else ["AI research paper", "New AI model"]
    )
