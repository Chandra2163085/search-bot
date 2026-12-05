import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def canonical_url(url):
    parts = urlsplit(url)
    query = sorted(
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in {"gclid", "fbclid"}
    )
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/") or "/",
                       urlencode(query), ""))


def title_key(title):
    return " ".join(re.findall(r"\w+", title.casefold()))


class DiscoveryError(RuntimeError):
    pass


class DeliveryError(Exception):
    def __init__(self, code, retryable=False, rejected=False):
        self.code = code
        self.retryable = retryable
        self.rejected = rejected
        super().__init__(code)


