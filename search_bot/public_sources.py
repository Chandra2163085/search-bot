import logging
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import urljoin
from functools import lru_cache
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
    work_mode: str = ""


def source_timestamp(value):
    if not isinstance(value, str):
        return None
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


def parse_lever(response, company):
    rows = response.json()
    if not isinstance(rows, list):
        raise ValueError("Expected a Lever jobs list.")
    for job in rows:
        if not isinstance(job, dict):
            continue
        categories = job.get("categories") or {}
        if not isinstance(categories, dict):
            continue
        locations = categories.get("allLocations")
        location = categories.get("location") or ""
        if isinstance(locations, list):
            location = ", ".join(value for value in locations if isinstance(value, str)) or location
        if job.get("country") == "IN":
            location = f"{location}, India"
        try:
            yield JobSourceItem(
                url=job.get("hostedUrl"), title=job.get("text"), company=company,
                location=location, work_mode=job.get("workplaceType") or "",
                content=plain_text(str(job.get("descriptionPlain") or ""))[:2500],
            )
        except ValidationError:
            continue


def parse_ashby(response, company):
    rows = response.json()["jobs"]
    if not isinstance(rows, list):
        raise ValueError("Expected an Ashby jobs list.")
    for job in rows:
        if not isinstance(job, dict) or job.get("isListed") is False:
            continue
        try:
            yield JobSourceItem(
                url=job.get("jobUrl"), title=job.get("title"), company=company,
                location=job.get("location") or "", work_mode=job.get("workplaceType") or "",
                content=plain_text(str(job.get("descriptionPlain") or ""))[:2500],
            )
        except ValidationError:
            continue


def public_https(url):
    return url.scheme == "https" and not (url.username or url.password)


def get_public(url, timeout, params):
    for _ in range(6):
        if not public_https(url):
            raise ValueError("Expected an HTTPS URL without credentials.")
        response = httpx.get(str(url), timeout=timeout, params=params, follow_redirects=False)
        if not response.is_redirect:
            response.raise_for_status()
            return response
        url = HttpUrl(urljoin(str(response.url), response.headers["location"]))
        params = None
    raise ValueError("Too many public-source redirects.")


def read_sources(entries, timeout, parser, params=None):
    hits, success = [], False
    for url, args in entries:
        try:
            response = get_public(url, timeout, params)
            items = list(parser(response, *args))
        except (httpx.HTTPError, ValueError, ElementTree.ParseError, KeyError, TypeError) as exc:
            logger.warning("event=public_source_failed host=%s error_type=%s", url.host, type(exc).__name__)
            continue
        success = True
        hits.extend(items)
    return hits, success


@lru_cache(maxsize=8)
def warn_missing_key(provider):
    logger.warning("event=search_provider_key_missing provider=%s", provider)


def brave_results(key, query, timeout, window):
    kind = "news" if window else "web"
    params = {"q": query[:400], "count": 20}
    if window:
        start, end = window
        params["freshness"] = f"{start.date()}to{end.date()}"
    response = httpx.get(
        f"https://api.search.brave.com/res/v1/{kind}/search",
        headers={"X-Subscription-Token": key}, params=params, timeout=timeout,
        follow_redirects=False,
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload["results"] if window else (payload.get("web") or {}).get("results", [])
    if not isinstance(rows, list):
        raise ValueError("Expected a search results list.")
    return rows


SEARCH_PROVIDERS = {"brave": brave_results}


def search_sources(settings, query, window=None):
    provider = settings.search_provider
    if provider == "none":
        return [], False
    key = settings.search_api_key.get_secret_value()
    if not key.strip():
        warn_missing_key(provider)
        return [], False
    try:
        rows = SEARCH_PROVIDERS[provider](key, query, settings.public_source_timeout, window)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("event=search_provider_failed provider=%s error_type=%s", provider, type(exc).__name__)
        return [], False

    hits = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("title"), str):
            continue
        title = plain_text(row["title"])
        content = plain_text(str(row.get("description") or ""))[:2500]
        try:
            url = HttpUrl(row.get("url"))
            if window:
                item = NewsSourceItem(url=url, title=title, content=content,
                                      published_at=source_timestamp(row.get("page_age")))
            else:
                profile = row.get("profile")
                company = profile.get("name") if isinstance(profile, dict) else None
                item = JobSourceItem(url=url, title=title, content=content, company=company or url.host,
                                     location="")
        except ValidationError:
            continue
        hits.append(item)
    return hits, True


def merge_sources(*sources):
    hits = {}
    if not any(success for _, success in sources):
        raise DiscoveryError("None of the configured public sources could be read.")
    for items, _ in sources:
        for item in items:
            if public_https(item.url):
                hits.setdefault(canonical_url(str(item.url)), item)
    return list(hits.values())


def news_sources(settings, start, end):
    feeds = read_sources(((url, ()) for url in settings.tech_news_feed_urls),
                         settings.public_source_timeout, parse_news_feed)
    web = search_sources(settings, "AI model releases artificial intelligence research tools policy", (start, end))
    keywords = [re.escape(term.strip()) for term in settings.ai_news_keywords if term.strip()]
    if not keywords:
        raise DiscoveryError("Configure at least one AI news keyword.")
    ai_topic = re.compile(r"(?<!\w)(?:" + "|".join(keywords) + r")(?!\w)", re.IGNORECASE)
    recent = [
        item for item in merge_sources(feeds, web)
        if start <= item.published_at <= end and ai_topic.search(f"{item.title} {item.content}")
    ]
    return sorted(recent, key=lambda item: item.published_at, reverse=True)[:40]


def job_sources(settings, role, location):
    timeout = settings.public_source_timeout
    greenhouse = read_sources(((url, (name,)) for name, url in settings.greenhouse_job_boards.items()),
                              timeout, parse_job_board, params={"content": "true"})
    lever = read_sources(((url, (name,)) for name, url in settings.lever_job_boards.items()),
                         timeout, parse_lever, params={"mode": "json"})
    ashby = read_sources(((url, (name,)) for name, url in settings.ashby_job_boards.items()),
                         timeout, parse_ashby)
    web = search_sources(settings, f"{role} jobs {location} individual opening careers apply")
    hits = merge_sources(greenhouse, lever, ashby, web)
    role_terms = set(re.findall(r"[\w+#]+", role.casefold()))
    location_terms = set(re.findall(r"\w+", location.casefold())) - {"or", "and", "in"}

    def score(item):
        title_matches = role_terms.intersection(re.findall(r"[\w+#]+", item.title.casefold()))
        location_matches = location_terms.intersection(re.findall(r"\w+", item.location.casefold()))
        return len(title_matches), len(location_matches)

    return sorted((hit for hit in hits if score(hit)[0]), key=score, reverse=True)[:40]

