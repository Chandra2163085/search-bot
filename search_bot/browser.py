import hashlib
import json
import re
from contextlib import suppress
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

from .questions import normalize, question_key, requires_verification

NATIVE = "input, textarea, select"
SUBMIT = 'button[type=submit], input[type=submit], button:not([type])'
CUSTOM = '[role=combobox]:not(select), [role=listbox]:not(select), [contenteditable=true]'
CAPTCHA = 'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="challenges.cloudflare.com"]'
CAPTCHA_RESPONSE = '[name="g-recaptcha-response"], [name="h-captcha-response"], [name="cf-turnstile-response"]'


@dataclass
class BrowserSession:
    context: object
    page: object
    touched: float
    nonce: str
    manually_verified: bool = False


class BrowserPool:
    """A bounded, synchronous pool. Use and close it from its owning thread."""

    def __init__(self, settings):
        settings.require("application_allowed_hosts")
        self.settings = settings
        self.sessions = {}
        self.playwright = None
        self.browser = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for thread in list(self.sessions):
            self.drop(thread)
        if self.browser:
            self.browser.close()
        if self.playwright:
            self.playwright.stop()

    def drop(self, thread):
        entry = self.sessions.pop(thread, None)
        if entry:
            with suppress(Exception):
                entry.context.close()

    def allowed(self, url):
        parts = urlsplit(url)
        return (
            parts.scheme in {"http", "https"} and not parts.username and not parts.password
            and parts.hostname in self.settings.application_allowed_hosts
        )

    def get(self, thread, url):
        self.expire()
        if not self.allowed(url):
            raise ValueError("Application host is outside the configured allowlist.")
        if thread not in self.sessions:
            if self.browser is None:
                self.playwright = sync_playwright().start()
                self.browser = self.playwright.chromium.launch(headless=self.settings.browser_headless)
            if len(self.sessions) >= self.settings.browser_session_limit:
                self.drop(min(self.sessions, key=lambda key: self.sessions[key].touched))
            context = self.browser.new_context(accept_downloads=False, service_workers="block")
            page = context.new_page()

            def restrict_navigation(route):
                if route.request.is_navigation_request() and route.request.frame == page.main_frame:
                    if not self.allowed(route.request.url):
                        route.abort()
                        return
                route.continue_()

            try:
                context.route("**/*", restrict_navigation)
                page.set_default_timeout(self.settings.browser_timeout_ms)
                page.goto(url, wait_until="domcontentloaded")
            except Exception:
                context.close()
                raise
            self.sessions[thread] = BrowserSession(context, page, monotonic(), uuid4().hex)
        entry = self.sessions[thread]
        if not self.allowed(entry.page.url):
            self.drop(thread)
            raise ValueError("Application page left the configured allowlist.")
        entry.touched = monotonic()
        return entry

    def expire(self):
        now = monotonic()
        for key, entry in list(self.sessions.items()):
            if now - entry.touched >= self.settings.browser_session_ttl or entry.page.is_closed():
                self.drop(key)

    def verify_manual(self, thread, url):
        entry = self.get(thread, url)
        if self.settings.browser_headless:
            return False
        entry.manually_verified = True
        return True

    def inspect(self, thread, url, answers, upload):
        entry = self.get(thread, url)
        page = entry.page
        forms = page.locator("form").filter(has=page.locator(SUBMIT)).filter(visible=True)
        try:
            forms.first.wait_for(state="visible")
        except PlaywrightTimeout:
            return unavailable("A supported application form was not found.")
        if forms.count() != 1:
            return unavailable("Select the application page with a single visible form.")
        form = forms.first
        submits = form.locator(SUBMIT).filter(visible=True)
        if submits.count() != 1:
            return unavailable("The final submit control needs manual identification.")
        button = submits.first
        caption = button.get_attribute("value") or button.inner_text()
        if not any(word in normalize(caption).split() for word in ("submit", "apply", "send")):
            return unavailable("The form requires manual navigation to a final submission page.")
        target = button.evaluate("""el => ({
            url: el.hasAttribute('formaction') ? el.formAction : el.form.action,
            method: el.getAttribute('formmethod') || el.form.method
        })""")
        if not self.allowed(target["url"]):
            return unavailable("The form submits outside the configured allowlist.")

        if target["method"].lower() != "post":
            return unavailable("The final application form must use POST.")

        controls = form.locator(NATIVE)
        previous = None
        for _ in range(2):
            fields = controls.evaluate_all(FIELD_METADATA)
            if fields == previous:
                break
            previous = fields
            for field in fields:
                value = answers.get(question_key(field["prompt"]))
                if value is not None or field["type"] == "file":
                    fill(controls.nth(field["index"]), field, value, upload)
        fields = controls.evaluate_all(FIELD_METADATA)
        report, missing = collect_fields(fields)
        custom = form.locator(CUSTOM).filter(visible=True).evaluate_all(
            "nodes => nodes.map(el => ({title: el.getAttribute('aria-label') || el.id, "
            "value: el.value || el.innerText, expanded: el.getAttribute('aria-expanded')}))"
        )
        captcha = page.locator(CAPTCHA).count() > 0
        solved = captcha and any(page.locator(CAPTCHA_RESPONSE).evaluate_all(
            "nodes => nodes.map(el => Boolean(el.value))"
        ))
        manual = bool(custom or captcha)
        review = {
            "fields": report, "missing": missing, "custom": custom, "captcha": captcha,
            "manual_required": (manual and not entry.manually_verified) or (captcha and not solved),
            "unsupported": None,
            "verification": [field["prompt"] for field in report if requires_verification(field["prompt"])],
        }
        signature = [page.url, target, caption, report, missing, custom,
                     entry.nonce if manual else None, review["manual_required"]]
        review["fingerprint"] = hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()
        return review, button

    def click_and_confirm(self, button):
        page = button.page
        confirmation = page.get_by_text(re.compile(
            r"application (?:has been |was )?(?:received|submitted)|thank you for applying", re.I
        )).filter(visible=True)
        if confirmation.count():
            return None
        button.click()
        try:
            confirmation.first.wait_for(state="visible")
        except PlaywrightTimeout:
            return None
        return {"confirmation_detected": True, "portal_host": urlsplit(page.url).hostname}


def unavailable(message):
    return {
        "fields": [], "missing": [], "custom": [], "captcha": False, "manual_required": False,
        "unsupported": message, "verification": [], "fingerprint": "",
    }, None


FIELD_METADATA = """nodes => nodes.flatMap((el, index) => {
    if (!el.getClientRects().length || el.matches(':disabled')) return [];
    const type = el.type;
    if (['hidden','submit','button','reset','image','password'].includes(type)) return [];
    const labels = [...(el.labels || [])].map(label => label.innerText.trim()).filter(Boolean);
    const group = el.closest('fieldset')?.querySelector('legend')?.innerText.trim();
    const aria = (el.getAttribute('aria-labelledby') || '').split(/\\s+/)
        .map(id => document.getElementById(id)?.innerText).filter(Boolean).join(' ');
    const prompt = (type === 'radio' && group) || el.getAttribute('aria-label') || aria
        || labels.join(' ') || el.placeholder || el.name || el.id || ('Field ' + (index + 1));
    const options = el.tagName === 'SELECT' ? [...el.options].filter(o => !o.disabled && o.value)
        .map(o => o.label) : [];
    const value = type === 'file' ? [...el.files].map(file => file.name).join(', ')
        : type === 'checkbox' || type === 'radio' ? el.checked
        : type === 'select-multiple' ? [...el.selectedOptions].map(o => o.label)
        : type === 'select-one' ? (el.value ? el.selectedOptions[0]?.label || '' : '')
        : el.value;
    return [{index, prompt, type, name: el.name, id: el.id, value, options,
        option: labels.join(' ') || el.value, valid: el.validity.valid, readOnly: el.readOnly,
        required: el.required || el.getAttribute('aria-required') === 'true'}];
})"""


def fill(locator, field, value, upload):
    if field["readOnly"]:
        return
    kind = field["type"]
    try:
        if kind == "file":
            if not field["value"] and normalize(field["prompt"]) in {
                "resume", "cv", "resume cv", "upload resume", "upload cv", "upload your resume",
            }:
                locator.set_input_files(upload())
        elif kind == "radio":
            if normalize(str(value)) == normalize(field["option"]) and not field["value"]:
                locator.check()
        elif kind == "checkbox":
            if isinstance(value, bool) and field["value"] != value:
                locator.set_checked(value)
        elif kind == "select-one":
            options = [option for option in field["options"] if normalize(option) == normalize(str(value))]
            if len(options) == 1 and options[0] != field["value"]:
                locator.select_option(label=options[0])
        elif kind == "select-multiple":
            if isinstance(value, list) and set(value) <= set(field["options"]) and value != field["value"]:
                locator.select_option(label=value)
        elif str(value) != field["value"] and isinstance(value, (str, int, float)):
            locator.fill(str(value))
    except PlaywrightTimeout:
        return


def collect_fields(fields):
    report = []
    missing = []
    groups = {}
    for item in fields:
        key = question_key(item["prompt"])
        row = {"key": key, **{k: item[k] for k in (
            "prompt", "type", "value", "options", "name", "id", "required", "valid"
        )}}
        if item["type"] == "radio":
            group = groups.setdefault((key, item["name"]), {**row, "value": "", "options": []})
            group["options"].append(item["option"])
            group["required"] |= item["required"]
            group["valid"] &= item["valid"]
            if item["value"]:
                group["value"] = item["option"]
        else:
            report.append(row)
    report.extend(groups.values())
    for row in report:
        value = row["value"]
        if (row["required"] or not row["valid"]) and (not row["valid"] or value is False or value == "" or value == []):
            missing.append({k: row[k] for k in ("key", "prompt", "type", "options")})
    return report, missing

