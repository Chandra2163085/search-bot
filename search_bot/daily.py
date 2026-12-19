"""Additional scheduled sources and a separate early-career email."""
import re
from concurrent.futures import ThreadPoolExecutor
from html import escape
from urllib.parse import urlencode

from pydantic import HttpUrl

from .contracts import canonical_url
from .public_sources import (job_location_matches, parse_job_board, parse_lever,
                             public_https, read_sources)


def expanded(settings):
    extra = [
        "https://openai.com/news/rss.xml",
        "https://deepmind.google/blog/rss.xml",
        "https://blog.google/technology/ai/rss/",
        "https://blogs.nvidia.com/feed/",
        "https://www.technologyreview.com/topic/artificial-intelligence/feed/",
        "https://www.bing.com/search?" + urlencode({"format": "rss", "q": "artificial intelligence released research models"}),
    ]
    for query in ("artificial intelligence new models OR research",
                  "Anthropic OR Meta AI OR Microsoft AI OR site:arxiv.org"):
        extra.append("https://news.google.com/rss/search?" + urlencode(
            {"q": query + " when:1d", "hl": "en-IN", "gl": "IN", "ceid": "IN:en"}))
    feeds = list(dict.fromkeys([*settings.tech_news_feed_urls, *map(HttpUrl, extra)]))
    return settings.model_copy(update={"tech_news_feed_urls": feeds})


ROLE = re.compile(r"\b(data (?:scien\w+|analy\w+|engineer\w+)|machine learning|ml engineer|"
                  r"ai engineer|business intelligence|analytics (?:intern|analyst|trainee))\b", re.I)
SENIOR = re.compile(r"\b(senior|sr|staff|lead|principal|manager|director|head|ii|iii|iv|architect)\b", re.I)
ENTRY = re.compile(r"\b(freshers?|entry[ -]level|new grad(?:uate)?s?|intern(?:ship)?|trainee|"
                   r"recent graduates?|no (?:prior )?experience required)\b", re.I)
YEARS = re.compile(r"\b(\d{1,2})(?:\s*\+)?(?:\s*(?:-|–|—|to)\s*\d+\+?)?\s*(?:years?|yrs?)\b", re.I)


def eligibility(job):
    if not public_https(job.url) or not ROLE.search(job.title) or SENIOR.search(job.title):
        return None
    if not job_location_matches(job, "India or Remote India"):
        return None
    text = f"{job.title} {job.content}"
    text = re.sub(r"\b(one|two|three|four|five)\b(?=[ -]+years?)",
                  lambda m: str("zero one two three four five".split().index(m[0].lower())), text, flags=re.I)
    text = re.sub(r"(\d)-year", r"\1 year", text, flags=re.I)
    evidence = ENTRY.search(text)
    for match in YEARS.finditer(text):
        context = text[max(0, match.start()-45):match.end()+55]
        if not re.search(r"experience|working|professional|hands.on|years?\s+(?:in|of|with)|minimum|required", context, re.I):
            continue
        if int(match[1]) > 1:
            return None
        evidence = match
    if not evidence:
        return None
    return text[max(0, evidence.start()-34):evidence.end()+65].strip()


def parse_remote(response, _name):
    from time import time
    from pydantic import ValidationError
    from .public_sources import JobSourceItem, plain_text

    for row in response.json()["jobs"]:
        places = row.get("locationRestrictions") or []
        if "India" not in places or (row.get("expiryDate") or 0) <= time():
            continue
        levels = row.get("seniority") or []
        if set(levels).intersection({"Senior", "Director", "Executive"}):
            continue
        try:
            yield JobSourceItem(title=row["title"], company=row["companyName"],
                                location="Remote, India", work_mode="remote",
                                url=row["applicationLink"],
                                content=" ".join(levels) + " " + plain_text(row.get("description") or ""))
        except ValidationError:
            continue


def openings(settings):
    boards = dict(settings.greenhouse_job_boards)
    for name in "Groww Okta InMobi Twilio Reddit Zscaler Deliveroo Dataiku HackerRank".split():
        boards[name] = HttpUrl(f"https://boards-api.greenhouse.io/v1/boards/{name.lower()}/jobs")
    sources = [(url, name, parse_job_board, {"content": "true"}) for name, url in boards.items()]
    for name in "Meesho Paytm CRED FamPay Coupa Porter ParallelWireless".split():
        sources.append((HttpUrl(f"https://api.lever.co/v0/postings/{name.lower()}"),
                        name, parse_lever, {"mode": "json"}))

    for query in ("data analyst", "data scientist", "machine learning", "data engineer"):
        sources.append((HttpUrl("https://himalayas.app/jobs/api/search"), "Himalayas",
                        parse_remote, {"q": query, "country": "IN", "seniority": "Entry-level"}))

    def fetch(source):
        url, name, parser, params = source
        return read_sources([(url, (name,))], settings.public_source_timeout, parser, params)

    matches = {}
    descriptions = set()
    successes = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for jobs, ok in pool.map(fetch, sources):
            successes += int(ok)
            for job in jobs:
                reason = eligibility(job)
                fingerprint = (job.title.casefold(), " ".join(job.content.casefold().split()))
                if reason and fingerprint not in descriptions:
                    if len(fingerprint[1]) > 150:
                        descriptions.add(fingerprint)
                    matches.setdefault(canonical_url(str(job.url)), (job, reason))
    return list(matches.values()), successes, len(sources)


def jobs_email(settings, mailer, recipient, day):
    matches, count, total = openings(settings)
    print(f"Job sources read: {count}/{total}. Eligible listings: {len(matches)}")
    subject = f"Data science jobs | India & remote | 0–1 year | {day}"
    lines = [f"Checked {count} of {total} job sources. Open roles may repeat while listed."]
    if not count:
        lines.append("The job search was unavailable today. No listings could be checked.")
    elif not matches:
        lines.append("No openings with clear entry-level or 0–1 year eligibility were found today.")
    html = [f"<p>{escape(line)}</p>" for line in lines]
    for job, reason in matches:
        title = f"{job.title} | {job.company} | {job.location}"
        url = str(job.url)
        lines.append(f"{title}\n…{reason}…\n{url}")
        html.append(f'<p><a href="{escape(url)}">{escape(title)}</a><br>…{escape(reason)}…</p>')
    mailer.send(recipient, subject, "\n\n".join(lines), "".join(html))
    if not count:
        raise RuntimeError("All job boards failed")

