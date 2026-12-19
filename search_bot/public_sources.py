import logging
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache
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
                content=plain_text(str(job.get("content") or "")),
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
                content=plain_text(" ".join([str(job.get("descriptionPlain") or ""),
                    *[str(section.get("content") or "") for section in (job.get("lists") or [])
                      if isinstance(section, dict)]])),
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


def brave_timestamp(value, *, assume_utc=False):
    # fromisoformat also accepts date-only strings and supplies midnight.
    if not isinstance(value, str) or len(value) <= 10:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=UTC) if assume_utc else None
    return stamp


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
    skipped_timestamps = 0
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("title"), str):
            continue
        title = plain_text(row["title"])
        content = plain_text(str(row.get("description") or ""))[:2500]
        try:
            url = HttpUrl(row.get("url"))
            if window:
                start, end = window
                published_at = brave_timestamp(row.get("page_age"), assume_utc=True)
                used_fallback = published_at is None
                if used_fallback:
                    published_at = brave_timestamp(row.get("page_fetched"))
                if published_at is None or not start <= published_at <= end:
                    if used_fallback:
                        skipped_timestamps += 1
                    continue
                item = NewsSourceItem(url=url, title=title, content=content,
                                      published_at=published_at.astimezone(UTC))
            else:
                profile = row.get("profile")
                company = profile.get("name") if isinstance(profile, dict) else None
                location = re.search(r"\b(?:location\s*[:?-]\s*|based in\s+)([^.;|]{1,100})",
                                     content, re.IGNORECASE)
                item = JobSourceItem(url=url, title=title, content=content, company=company or url.host,
                                     location=location[1].strip() if location else "")
        except ValidationError:
            continue
        hits.append(item)
    if skipped_timestamps:
        logger.warning("event=search_provider_rows_skipped count=%d", skipped_timestamps)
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
    keywords = [
        "(?-i:AI)" if term.casefold() == "ai" else re.escape(term)
        for keyword in settings.ai_news_keywords if (term := keyword.strip())
    ]
    if not keywords:
        raise DiscoveryError("Configure at least one AI news keyword.")
    whole_term = r"(?<!\w)(?:{})(?!\w)"
    ai_topic = re.compile(whole_term.format("|".join(keywords)), re.IGNORECASE)
    exclusions = [re.escape(term.strip()) for term in settings.ai_news_exclude_keywords if term.strip()]
    excluded_topic = re.compile(whole_term.format("|".join(exclusions)), re.IGNORECASE) if exclusions else None
    recent = []
    for item in merge_sources(feeds, web):
        text = f"{item.title} {item.content}"
        if (start <= item.published_at <= end and ai_topic.search(text)
                and not (excluded_topic and excluded_topic.search(text))):
            recent.append(item)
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
    candidates = [
        (len(role_terms.intersection(re.findall(r"[\w+#]+", hit.title.casefold()))), hit)
        for hit in hits if job_location_matches(hit, location)
    ]
    return [hit for score, hit in sorted(candidates, key=lambda row: row[0], reverse=True) if score][:40]


INDIA_LOCATIONS = ("india", "bengaluru", "bangalore", "hyderabad", "pune", "mumbai",
                   "chennai", "delhi", "gurugram", "gurgaon", "noida", "kolkata", "ahmedabad")
LOCATION_ALIASES = {
    "bengaluru": ("bengaluru", "bangalore"),
    "bangalore": ("bengaluru", "bangalore"),
    "india": INDIA_LOCATIONS,
}
REMOTE = re.compile(r"\b(?:remote|work from home)\b", re.IGNORECASE)
GLOBAL_REMOTE = re.compile(r"\b(?:worldwide|globally|work from anywhere)\b", re.IGNORECASE)
MODE = re.compile(r"\b(?:remote|work from home|hybrid|on[ -]?site|in[ -]office)\b", re.IGNORECASE)


def location_phrase_matches(place, evidence):
    return any(re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", evidence, re.IGNORECASE)
               for alias in LOCATION_ALIASES.get(place, (place,)))


def job_location_matches(item, preference):
    evidence = item.location
    designation = f"{item.work_mode} {item.location} {item.title}"
    remote = bool(REMOTE.search(designation))
    hybrid = bool(re.search(r"\bhybrid\b", designation, re.IGNORECASE))

    for option in re.split(r"\bor\b|[;/]", preference.casefold()):
        option = option.strip()
        wants_remote = bool(REMOTE.search(option))
        wants_hybrid = bool(re.search(r"\bhybrid\b", option))
        wants_onsite = bool(re.search(r"\b(?:on[ -]?site|in[ -]office)\b", option))
        place = MODE.sub("", option).strip(" ,()-")
        place = re.sub(r"^(?:in|within|from|for)\s+", "", place).strip(" ,()-")
        if not option:
            continue
        if wants_remote:
            if hybrid or (item.work_mode and not remote):
                continue
            eligibility = re.search(
                r"\bremote\s*(?:[:?-]|\(|in\b|within\b|from\b|for\b)\s*([^.;|)]{1,100})",
                f"{item.title}. {item.content}", re.IGNORECASE,
            )
            if eligibility:
                if not place or location_phrase_matches(place, eligibility[1]) or GLOBAL_REMOTE.search(eligibility[1]):
                    return True
                continue
            if remote and (not place or location_phrase_matches(place, evidence) or GLOBAL_REMOTE.search(evidence)):
                return True
        elif (not wants_hybrid or hybrid) and (not wants_onsite or not (remote or hybrid)):
            if place and location_phrase_matches(place, evidence):
                return True
            if not place and (wants_hybrid or (wants_onsite and item.work_mode.casefold() in {"on-site", "onsite"})):
                return True
    return False
