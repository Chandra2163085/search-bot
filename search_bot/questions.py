import re
import unicodedata
from hashlib import sha256

ALIASES = {
    "full_name": {"full name", "name", "your name", "legal name"},
    "first_name": {"first name", "given name", "first"},
    "last_name": {"last name", "surname", "family name", "last"},
    "email": {"email", "e mail", "email address", "your email"},
    "phone": {"phone", "phone number", "mobile", "mobile number", "contact number"},
    "linkedin": {"linkedin", "linkedin url", "linkedin profile", "linkedin profile url"},
    "github": {"github", "github url", "github profile", "github profile url"},
}


def normalize(prompt):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", prompt).casefold()))


def question_key(prompt):
    label = normalize(prompt)
    for key, values in ALIASES.items():
        if label in values:
            return key
    if "notice period" in label and (
        "day" in label or label in {"notice period", "what is your notice period"}
    ) and not re.search(r"\b(?:months?|weeks?)\b", label):
        return "notice_period_days"
    if re.search(r"\b(?:expected|desired)\b.*\bctc\b|\bctc\b.*\b(?:expected|desired)\b", label):
        qualifiers = re.findall(r"\b(?:lpa|lakhs?|inr|usd|monthly|annual|yearly)\b", label)
        return "expected_ctc" + ("_" + "_".join(sorted(set(qualifiers))) if qualifiers else "")
    if re.search(r"\b(?:willing|open|prepared)\b.*\brelocat", label):
        if label in {"willing to relocate", "are you willing to relocate", "are you open to relocating",
                     "open to relocation", "would you be willing to relocate"}:
            return "willing_to_relocate"
    if re.search(r"authori[sz]|right to work|legally eligible to work", label):
        country = re.search(r"\b(?:in|within) (?:the )?([\w ]+?)(?: without | at present| currently| now|$)", label)
        if country and "without" not in label and "sponsor" not in label:
            country_name = {"us": "united states", "usa": "united states", "u s": "united states",
                            "uk": "united kingdom", "u k": "united kingdom"}.get(country[1], country[1])
            return "work_authorization_country_" + sha256(country_name.encode()).hexdigest()[:24]
    label = re.sub(r"^(?:please (?:enter|provide|specify)(?: your)?|what is your|your) ", "", label)
    return "custom_" + sha256(label.encode()).hexdigest()[:32]


def requires_verification(prompt):
    return bool(re.search(r"authori[sz]|sponsor|right to work|eligib.*work|citizen", normalize(prompt)))

