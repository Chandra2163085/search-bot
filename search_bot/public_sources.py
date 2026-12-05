import logging
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import urljoin
from xml.etree import ElementTree

import httpx
from pydantic import AwareDatetime, BaseModel, HttpUrl, ValidationError

from .contracts import DiscoveryError, canonical_url

logger = logging.getLogger(__name__)


class SourceItem(BaseModel):
    url: HttpUrl
    title: str
    content: str


class NewsSourceItem(SourceItem):
    published_at: AwareDatetime


class JobSourceItem(SourceItem):
    company: str
    location: str


def source_timestamp(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            return parsedate_to_datetime(value)
        except (ValueError, TypeError):
            return None


def plain_text(value):
    return " ".join(re.sub(r"<[^>]*>", " ", unescape(value)).split())


def element_name(element):
    return element.tag.rsplit("}", 1)[-1]


def parse_news_feed(response):
    root = ElementTree.fromstring(response.content)
    if element_name(root) not in {"rss", "feed", "RDF"}:
        raise ValueError("Expected an RSS or Atom feed.")
    for entry in root.iter():
        if element_name(entry) not in {"item", "entry"}:
            continue
        fields = {}
        url = None
        for child in entry:
            name = element_name(child)
            if name == "link" and child.get("rel", "alternate") == "alternate":
                url = child.get("href") or child.text
            fields.setdefault(name, "".join(child.itertext()).strip())
        stamp = next((fields[key] for key in ("pubDate", "published", "date") if fields.get(key)), "")
        title = fields.get("title")
        if not url or not title:
            continue
        try:
            yield NewsSourceItem(
                url=urljoin(str(response.url), url.strip()), title=plain_text(title),
                content=plain_text(fields.get("description") or fields.get("summary") or "")[:2500],
                published_at=source_timestamp(stamp),
            )
        except ValidationError:
            continue


def parse_job_board(response, company):
    rows = response.json()["jobs"]
    if not isinstance(rows, list):
        raise ValueError("Expected a Greenhouse jobs list.")
    for job in rows:
        if not isinstance(job, dict) or ("internal_job_id" in job and job["internal_job_id"] is None):
            continue
        location = job.get("location") or {}
        try:
            yield JobSourceItem(
                url=job.get("absolute_url"), title=job.get("title"), company=company,
                location=location.get("name", "") if isinstance(location, dict) else "",
                content=plain_text(str(job.get("content") or ""))[:2500],
            )
        except ValidationError:
            continue


def read_sources(entries, timeout, parser, params=None):
    hits, success = {}, False
    for url, args in entries:
        try:
            response = httpx.get(str(url), timeout=timeout, params=params, follow_redirects=True)
            response.raise_for_status()
            items = list(parser(response, *args))
        except (httpx.HTTPError, ValueError, ElementTree.ParseError, KeyError, TypeError) as exc:
            logger.warning("event=public_source_failed host=%s error_type=%s", url.host, type(exc).__name__)
            continue
        success = True
        for item in items:
            if not (item.url.username or item.url.password):
                hits.setdefault(canonical_url(str(item.url)), item)
    if not success:
        raise DiscoveryError("None of the configured public sources could be read.")
    return list(hits.values())


def news_sources(settings, start, end):
    settings.require("tech_news_feed_urls")
    hits = read_sources(((url, ()) for url in settings.tech_news_feed_urls),
                        settings.public_source_timeout, parse_news_feed)
    recent = [item for item in hits if start <= item.published_at <= end]
    return sorted(recent, key=lambda item: item.published_at, reverse=True)[:40]


def job_sources(settings, role, location):
    settings.require("greenhouse_job_boards")
    hits = read_sources(((url, (company,)) for company, url in settings.greenhouse_job_boards.items()),
                        settings.public_source_timeout, parse_job_board, params={"content": "true"})
    role_terms = set(re.findall(r"[\w+#]+", role.casefold()))
    location_terms = set(re.findall(r"\w+", location.casefold())) - {"or", "and", "in"}

    def score(item):
        title_matches = role_terms.intersection(re.findall(r"[\w+#]+", item.title.casefold()))
        location_matches = location_terms.intersection(re.findall(r"\w+", item.location.casefold()))
        return len(title_matches), len(location_matches)

    return sorted((hit for hit in hits if score(hit)[0]), key=score, reverse=True)[:40]

