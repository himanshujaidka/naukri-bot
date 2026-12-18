"""Headful, locally authenticated Naukri application assistant."""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Iterator
from urllib.parse import urljoin, urlparse

from playwright.sync_api import Error as PlaywrightError, Page, Route, TimeoutError as PlaywrightTimeoutError, sync_playwright


ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("naukri")
SUCCESS = re.compile(
    r"you have successfully applied|successfully applied to|"
    r"application (?:has been )?submitted successfully|"
    r"application sent|applied successfully",
    re.I,
)
CHALLENGE = re.compile(
    r"verify (?:that )?you are human|unusual traffic|"
    r"complete the captcha|security verification|enter (?:the )?otp",
    re.I,
)
PROFILE_FIELDS = {
    "first_name": "First name",
    "last_name": "Last name",
    "email": "Email address",
    "phone": "Phone number (include country code if needed)",
    "current_ctc_lpa": "Current CTC in lakhs per annum (numeric, e.g. 6.5)",
    "expected_ctc_lpa": "Expected CTC in lakhs per annum (numeric, e.g. 10)",
    "notice_period_days": "Notice period in days (0 for immediate)",
    "skills": "Skills (comma-separated; only skills you actually have)",
    "current_location": "Current city",
    "preferred_location": "Preferred location",
    "last_working_date": "Last working date if serving notice (e.g. 24 December 2026)",
    "resume_path": "Full path to resume file for upload questions",
    "aadhaar_number": "Aadhaar number (12 digits)",
    "pan_number": "PAN number",
}
PROFILE_PATH = ROOT / "data" / "profile.json"
SKILL_ALIASES = {
    "java": ("java",),
    "spring boot": ("spring boot", "springboot", "spring-boot"),
    "angular": ("angular",),
    "rest apis": ("rest apis", "rest api", "restful apis", "restful api", "restful", "rest"),
    "graphql": ("graphql", "graph ql"),
    "mysql": ("mysql", "my sql"),
    "react": ("react", "react.js", "reactjs"),
    "ocp": ("ocp",),
    "aws": ("aws", "amazon web services"),
    "gcp": ("gcp", "google cloud platform", "google cloud"),
    "redis": ("redis", "reddis"),
    "java 21": ("java 21", "java21", "jdk 21", "jdk21"),
    "spring security": ("spring security",),
    "distributed systems": ("distributed systems", "distrbuted systems"),
    "docker": ("docker",),
    "kubernetes": ("kubernetes", "k8s"),
    "github": ("github", "git hub"),
    "git": ("git",),
    "bitbucket": ("bitbucket",),
    "unit testing": ("unit testing", "unit tests"),
}


def canonical_skill(text: str) -> str:
    text = normalize(text)
    return next((skill for skill, aliases in SKILL_ALIASES.items() if text in aliases), text)


def candidate_skills(profile: dict[str, str]) -> set[str]:
    return {canonical_skill(skill) for skill in profile.get("skills", "").split(",") if skill.strip()}


def mentions(text: str, phrase: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(phrase.strip())}(?!\w)", text, re.I))


def matching_skills(text: str, profile: dict[str, str]) -> set[str]:
    return {
        skill for skill in candidate_skills(profile)
        if any(mentions(text, alias) for alias in SKILL_ALIASES.get(skill, (skill,)))
    }


def skill_answer(question: str, profile: dict[str, str]) -> str | None:
    match = re.fullmatch(
        r"(?:do you have (?:experience (?:in|with)|knowledge of)|"
        r"are you (?:experienced in|familiar with|proficient in)|"
        r"have you worked (?:with|on))\s+(.+)",
        normalize(question),
    )
    if not match:
        return None
    requested = match[1]
    # Full-string parsing prevents a familiar keyword from approving extra qualifications.
    parts = re.split(r"\s+(and|or)\s+|,\s*", requested)
    conjunctions = {part for part in parts if part in {"and", "or"}}
    if len(conjunctions) > 1:
        return None
    skills = [canonical_skill(part) for part in parts if part and part not in {"and", "or"}]
    known = candidate_skills(profile)
    if not skills or any(skill not in known for skill in skills):
        # An absent skill is unknown, not necessarily a truthful "No".
        return None
    return "Yes"


def validate_profile(profile: object) -> dict[str, str]:
    if not isinstance(profile, dict) or any(
        key not in PROFILE_FIELDS or not isinstance(value, str) for key, value in profile.items()
    ):
        raise ValueError("Profile must map supported profile field names to strings.")
    for key in ("current_ctc_lpa", "expected_ctc_lpa"):
        if profile.get(key) and not re.fullmatch(r"\d+(?:\.\d+)?", profile[key]):
            raise ValueError(f"{key} must be a nonnegative number in LPA.")
    if profile.get("notice_period_days") and not re.fullmatch(r"\d+", profile["notice_period_days"]):
        raise ValueError("notice_period_days must be a nonnegative integer.")
    if profile.get("resume_path") and not Path(profile["resume_path"]).is_file():
        raise ValueError(f"resume_path does not exist: {profile['resume_path']}")
    if profile.get("aadhaar_number") and not re.fullmatch(r"\d{12}", profile["aadhaar_number"]):
        raise ValueError("aadhaar_number must contain 12 digits.")
    if profile.get("pan_number") and not re.fullmatch(r"[A-Z]{5}\d{4}[A-Z]", profile["pan_number"]):
        raise ValueError("pan_number must contain 5 uppercase letters, 4 digits and 1 uppercase letter.")
    return profile


def load_profile(path: Path) -> dict[str, str]:
    if not path.exists():
        LOG.warning("No local profile found. Run --setup-profile to configure automatic personal answers.")
        return {}
    return validate_profile(json.loads(path.read_text(encoding="utf-8")))


def setup_profile(path: Path) -> None:
    profile = load_profile(path) if path.exists() else {}
    print("Stored locally only. Enter keeps the existing value; '-' clears it. Blank values are not guessed.")
    for key, prompt in PROFILE_FIELDS.items():
        value = input(f"{prompt} [{'configured' if profile.get(key) else 'not configured'}]: ").strip()
        if value == "-":
            profile.pop(key, None)
        elif value:
            profile[key] = value
    # Validate before replacing a previously working profile.
    validate_profile(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    LOG.info("Local profile saved to %s", path)


def profile_answer(question: str, profile: dict[str, str]) -> str | None:
    answer = skill_answer(question, profile)
    if answer is not None:
        return answer
    if re.search(r"\blast working (?:date|day)\b|\blwd\b", normalize(question)):
        return profile.get("last_working_date") or None
    question = normalize(question)
    question = re.sub(r"\s*\((?:required|optional)\)\s*$", "", question)
    question = re.sub(
        r"^(?:(?:please\s+)?(?:enter|provide|specify|mention|select|share)\s+"
        r"(?:your\s+)?|what (?:is|are) your\s+|your\s+)", "", question
    )
    aliases = {
        "first_name": {"first name", "firstname", "given name"},
        "last_name": {"last name", "lastname", "surname", "family name"},
        "email": {"email", "email address", "email id", "e-mail", "e-mail address"},
        "phone": {"phone", "phone number", "mobile", "mobile number", "contact number"},
        "skills": {"skills", "key skills", "technical skills", "primary skills", "skill set", "skillset"},
        "current_location": {"current location", "current city", "present location"},
        "preferred_location": {"preferred location", "preferred job location", "preferred work location"},
        "aadhaar_number": {
            "aadhaar", "aadhaar number", "aadhaar no", "aadhaar no.", "aadhaar card number",
            "aadhar", "aadhar number", "aadhar no", "aadhar no.", "aadhar card number",
            "adhar number", "uidai number",
        },
        "pan_number": {"pan", "pan number", "pan no", "pan no.", "pan card number", "permanent account number"},
    }
    if question in {"full name", "name", "candidate name"}:
        if profile.get("first_name") and profile.get("last_name"):
            return f"{profile['first_name']} {profile['last_name']}"
        return None
    for key, variants in aliases.items():
        if question in variants:
            return profile.get(key) or None
    if question == "pan card number for candidate record verification and duplicate application checks.":
        return profile.get("pan_number") or None
    salary = re.fullmatch(
        r"(current ctc|cctc|current annual ctc|current salary|"
        r"expected ctc|ectc|expected annual ctc|expected salary)"
        r"(?:\s*(?:\(\s*)?(?:in\s+)?(lpa|(?:lakhs?|lacs?)(?: per annum)?|inr|rupees|"
        r"inr per annum|rupees per annum)\s*\)?)?",
        question,
    )
    if salary:
        key = "current_ctc_lpa" if salary[1].startswith(("current", "cctc")) else "expected_ctc_lpa"
        value = profile.get(key)
        if not value:
            return None
        # Unitless CTC is conventionally LPA; unitless "salary" is ambiguous.
        if salary[2] is None and "salary" in salary[1]:
            return None
        if "salary" in salary[1] and salary[2] in {"inr", "rupees"}:
            return None
        if salary[2] and salary[2].startswith(("inr", "rupees")):
            return format((Decimal(value) * 100000).normalize(), "f")
        return value
    if re.fullmatch(r"(?:notice period|np)(?:\s*(?:\(\s*)?(?:in\s+)?days\s*\)?)?", question):
        return profile.get("notice_period_days") or None
    return None


def normalize(text: str) -> str:
    return " ".join(text.lower().split()).rstrip(" ?*:").strip()


def naukri_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname in {"www.naukri.com", "naukri.com"}


def block_external_navigation(route: Route) -> None:
    request = route.request
    if not naukri_url(request.url) and (
        request.is_navigation_request() or request.resource_type in {"fetch", "xhr"}
        or request.method not in {"GET", "HEAD", "OPTIONS"}
    ):
        LOG.warning("Blocked external navigation or write request: %s", urlparse(request.url).hostname)
        route.abort()
    else:
        route.continue_()


@dataclass(frozen=True)
class Config:
    search_url: str
    candidate_experience_years: float
    minimum_job_experience_years: float
    required_title_groups: list[list[str]]
    max_applications_per_run: int | None
    max_search_pages: int | None
    delay_seconds: float
    answers: dict[str, str]
    excluded_companies: list[str] = field(default_factory=list)
    additional_search_urls: list[str] = field(default_factory=list)
    additional_role_titles: list[str] = field(default_factory=list)
    default_experience_years: float | None = None
    default_yes_no_answer: str | None = None
    batch_size: int = 10

    @classmethod
    def load(cls, path: Path) -> Config:
        raw = json.loads(path.read_text(encoding="utf-8"))
        config = cls(**raw)
        if config.default_yes_no_answer is not None and (
            not isinstance(config.default_yes_no_answer, str) or not config.default_yes_no_answer.strip()
        ):
            raise ValueError("default_yes_no_answer must be a nonempty string or null.")
        if config.default_experience_years is not None and (
            type(config.default_experience_years) not in (int, float)
            or not 0 <= config.default_experience_years < float("inf")
        ):
            raise ValueError("default_experience_years must be a finite nonnegative number.")
        if not isinstance(config.additional_search_urls, list) or any(
            not isinstance(url, str) or not naukri_url(url) for url in config.additional_search_urls
        ):
            raise ValueError("additional_search_urls must contain HTTPS Naukri URLs.")
        if not isinstance(config.additional_role_titles, list) or any(
            not isinstance(title, str) or not title.strip() for title in config.additional_role_titles
        ):
            raise ValueError("additional_role_titles must contain nonempty title phrases.")
        if not isinstance(config.excluded_companies, list) or any(
            not isinstance(company, str) or not company.strip()
            for company in config.excluded_companies
        ):
            raise ValueError("excluded_companies must be a list of nonempty company names.")
        if not naukri_url(config.search_url):
            raise ValueError("search_url must be an HTTPS Naukri URL.")
        for field in ("candidate_experience_years", "minimum_job_experience_years", "delay_seconds"):
            value = getattr(config, field)
            if type(value) not in (int, float) or not 0 <= value < float("inf"):
                raise ValueError(f"{field} must be a finite nonnegative number.")
        if config.minimum_job_experience_years > config.candidate_experience_years:
            raise ValueError("Minimum job experience exceeds candidate experience.")
        for field in ("max_applications_per_run", "max_search_pages"):
            value = getattr(config, field)
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f"{field} must be a positive integer or null.")
        if type(config.batch_size) is not int or config.batch_size < 1:
            raise ValueError("batch_size must be a positive integer.")
        if not isinstance(config.required_title_groups, list) or not config.required_title_groups:
            raise ValueError("At least one required title group is required.")
        if any(
            not isinstance(group, list) or not group
            or any(not isinstance(word, str) or not word.strip() for word in group)
            for group in config.required_title_groups
        ):
            raise ValueError("Title groups must be nonempty lists of nonempty strings.")
        if not isinstance(config.answers, dict) or any(
            not isinstance(key, str) or not key.strip()
            or not isinstance(value, str) or not value.strip()
            for key, value in config.answers.items()
        ):
            raise ValueError("answers must map nonempty question strings to nonempty answer strings.")
        normalized = [normalize(key) for key in config.answers]
        if len(set(normalized)) != len(normalized):
            raise ValueError("Duplicate normalized questions in answers.")
        return config


def eligible(
    title: str, experience: str, config: Config,
    skills_text: str = "", profile: dict[str, str] | None = None,
) -> bool:
    full_stack = all(
        any(re.search(rf"(?<!\w){re.escape(word.lower())}(?!\w)", title.lower()) for word in group)
        for group in config.required_title_groups
    )
    additional_role = any(mentions(title, role) for role in config.additional_role_titles)
    if not full_stack and additional_role:
        matches = matching_skills(f"{title} {skills_text}", profile or {})
        additional_role = "java" in matches and bool(matches - {"java", "java 21"})
    if not full_stack and not additional_role:
        return False
    match = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*(?:[-\u2013\u2014]|to)\s*(\d+(?:\.\d+)?)\s*(?:yrs?|years?)\s*",
        experience,
        re.I,
    )
    if not match:
        return False
    low, high = map(float, match.groups())
    return config.minimum_job_experience_years <= low <= config.candidate_experience_years <= high


def canonical_job(url: str) -> str | None:
    if not naukri_url(url):
        return None
    path = urlparse(url).path
    if not path.startswith("/job-listings-"):
        return None
    return f"https://www.naukri.com{path}"


class History:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.started_count = 0
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS applications "
            "(url TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL, "
            "detail TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)"
        )
        self.db.commit()

    def seen(self, url: str) -> bool:
        return self.db.execute("SELECT 1 FROM applications WHERE url = ?", (url,)).fetchone() is not None

    def status(self, url: str) -> str | None:
        row = self.db.execute("SELECT status FROM applications WHERE url = ?", (url,)).fetchone()
        return row[0] if row else None

    def incomplete(self, url: str) -> bool:
        row = self.db.execute("SELECT status FROM applications WHERE url = ?", (url,)).fetchone()
        return row is not None and row[0] in {"needs_review", "started"}

    def record(self, url: str, title: str, status: str, detail: str = "") -> None:
        self.db.execute(
            "INSERT INTO applications(url, title, status, detail) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(url) DO UPDATE SET status=excluded.status, detail=excluded.detail, "
            "updated_at=CURRENT_TIMESTAMP",
            (url, title, status, detail),
        )
        self.db.commit()
        if status == "started":
            self.started_count += 1
        LOG.info("%s: %s (%s) %s", status, title, url, detail)

    def close(self) -> None:
        self.db.close()


def guard(page: Page) -> None:
    if not naukri_url(page.url):
        raise RuntimeError(f"Left Naukri; manual review required: {page.url}")
    text = page.locator("body").inner_text(timeout=10000)
    if re.search(r"^\s*Access Denied\b", text, re.I):
        raise RuntimeError("Naukri denied access. Stop and review site/account permissions manually; no bypass is attempted.")
    if CHALLENGE.search(text) or page.locator(
        'iframe[src*="recaptcha"]:visible, iframe[src*="hcaptcha"]:visible, '
        'input[autocomplete="one-time-code"]:visible'
    ).count():
        raise RuntimeError("Verification challenge detected. Complete it manually; no bypass is attempted.")
    if re.search(r"/(?:nlogin|login)(?:[/?#]|$)", page.url):
        raise RuntimeError("Login required. Run with --login first.")


def first_text(scope, selector: str) -> str:
    elements = scope.locator(selector)
    return elements.first.inner_text().strip() if elements.count() else ""


def iter_job_batches(
    page: Page, config: Config, profile: dict[str, str] | None = None,
    skip=None, seen: set[str] | None = None,
) -> Iterator[list[tuple[str, str]]]:
    """Yield batches without leaving the search page or losing the remaining cards."""
    seen = seen if seen is not None else set()
    visited_pages: set[str] = set()
    index = 0
    while config.max_search_pages is None or index < config.max_search_pages:
        guard(page)
        if page.url in visited_pages:
            LOG.warning("Search pagination returned to a previously visited page; stopping this search.")
            break
        visited_pages.add(page.url)
        cards = page.locator(".srp-jobtuple-wrapper, .cust-job-tuple, article.jobTuple")
        try:
            cards.first.wait_for(state="visible", timeout=20000)
        except PlaywrightTimeoutError:
            LOG.warning("No readable job cards on search page %s; keeping results collected so far.", index + 1)
            break
        jobs: list[tuple[str, str]] = []
        for card in cards.all():
            link = card.locator("a.title").first
            if not link.count():
                continue
            title = link.inner_text().strip()
            url = canonical_job(link.get_attribute("href") or "")
            experience = first_text(card, ".expwdth, .experience, .exp-wrap")
            company = first_text(card, ".comp-name, .companyInfo .subTitle")
            if any(
                re.search(rf"(?<!\w){re.escape(excluded.strip())}(?!\w)", company, re.I)
                for excluded in config.excluded_companies
            ):
                LOG.debug("Skipping excluded company: %s", company)
                continue
            if url and (url in seen or (skip is not None and skip(url))):
                continue
            skills_text = " ".join(card.locator(".tags-gt, .job-desc, .job-description").all_text_contents())
            if url and eligible(title, experience, config, skills_text, profile):
                seen.add(url)
                jobs.append((url, title))
        LOG.info("Search page %s: %s new eligible job(s).", index + 1, len(jobs))
        for offset in range(0, len(jobs), config.batch_size):
            yield jobs[offset:offset + config.batch_size]
        index += 1
        if config.max_search_pages is not None and index >= config.max_search_pages:
            break
        next_page = page.get_by_role("link", name=re.compile(r"^Next$", re.I))
        if not next_page.count() or not next_page.first.is_visible():
            break
        href = urljoin(page.url, next_page.first.get_attribute("href") or "")
        if not naukri_url(href):
            LOG.warning("No safe Naukri next-page URL found; stopping pagination.")
            break
        try:
            page.goto(href, wait_until="domcontentloaded")
        except PlaywrightError as error:
            if page.is_closed():
                raise
            LOG.error("Could not load the next search page; keeping collected jobs: %s", error)
            break
        page.wait_for_timeout(config.delay_seconds * 1000)


def collect_jobs(
    page: Page, config: Config, profile: dict[str, str] | None = None,
    skip=None, wanted: int | None = None,
) -> list[tuple[str, str]]:
    jobs = []
    for batch in iter_job_batches(page, config, profile, skip):
        jobs.extend(batch)
        if wanted is not None and len(jobs) >= wanted:
            break
    return jobs


def field_label(field) -> str:
    return field.evaluate(r"""el => {
        const ids = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
        const accessible = el.getAttribute('aria-label') ||
            ids.map(id => document.getElementById(id)?.textContent || '').join(' ') ||
            Array.from(el.labels || []).map(x => x.textContent).join(' ');
        if (accessible.trim()) return accessible.trim();
        const container = el.closest('.form-group, .form-field, [data-question]');
        if (container && container.querySelectorAll('input, textarea, select, [role="combobox"]').length === 1) {
            const label = container.querySelector('label, legend, .question, [data-question-label]');
            if (label) return label.textContent.trim();
        }
        return el.getAttribute('placeholder') || '';
    }""")


def experience_unit(question: str) -> str | None:
    question = normalize(question)
    if not re.search(r"\bexperience\b", question):
        return None
    if re.match(r"^(?:do|have|are|can|describe|explain|tell|share)\b", question):
        return None
    if re.search(r"\b(?:minimum|maximum|at least|more than|less than|required)\b", question):
        return None
    if re.search(r"\b(?:years?|yrs?|months?|how much|how many|total|relevant)\b", question) or re.fullmatch(
        r"(?:work |professional |overall )?experience(?: in [\w .+#/-]+)?", question
    ):
        return "months" if re.search(r"\bmonths?\b", question) else "years"
    return None


def resolve_answer(
    label: str, known: dict[str, str], profile: dict[str, str],
    experience_years: float | None = None,
) -> str | None:
    explicit = known.get(normalize(label))
    if explicit is not None:
        return explicit
    unit = experience_unit(label)
    if experience_years is not None and unit:
        value = Decimal(str(experience_years)) * (12 if unit == "months" else 1)
        return format(value.normalize(), "f")
    return profile_answer(label, profile)


def option_matches(text: str, answer: str, question: str) -> bool:
    if normalize(text) == normalize(answer):
        return True
    if not re.fullmatch(r"\d+(?:\.\d+)?", answer):
        return False
    unit = experience_unit(question)
    if unit:
        number = r"(\d+(?:\.\d+)?)"
        suffix = r"(years?|yrs?|months?)"
        exact = re.fullmatch(rf"{number}\s*{suffix}", normalize(text))
        value = Decimal(answer)

        def converted(amount: str, label: str) -> Decimal:
            result = Decimal(amount)
            option_months = label.startswith("month")
            return result / 12 if option_months and unit == "years" else (
                result * 12 if not option_months and unit == "months" else result
            )

        if exact:
            return converted(exact[1], exact[2]) == value
        interval = re.fullmatch(
            rf"{number}\s*(?:-|to|\u2013|\u2014)\s*{number}(?:\s*{suffix})?",
            normalize(text),
        )
        if interval:
            label = interval[3] or unit
            return converted(interval[1], label) <= value <= converted(interval[2], label)
    if profile_answer(question, {"notice_period_days": "0"}) == "0":
        days = re.fullmatch(r"(\d+)\s*days?", normalize(text))
        if days:
            return Decimal(days[1]) == Decimal(answer)
        return normalize(text) in {"immediate", "immediately", "immediate joiner", "available now"} and Decimal(answer) == 0
    if profile_answer(question, {"current_ctc_lpa": "1", "expected_ctc_lpa": "1"}) == "1":
        salary = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:lpa|(?:lakhs?|lacs?)(?: per annum)?)", normalize(text))
        return bool(salary and Decimal(salary[1]) == Decimal(answer))
    return False


def choose_option(control, answer: str, question: str) -> tuple[bool, str]:
    options = control.locator("option").all()
    answers = answer.split(",") if control.get_attribute("multiple") is not None else [answer]
    indices = []
    for item in answers:
        matches = [
            index for index, option in enumerate(options)
            if option_matches(option.inner_text(), item.strip(), question)
        ]
        if len(matches) != 1 or options[matches[0]].is_disabled():
            return False, "No unique matching enabled option"
        indices.append(matches[0])
    control.select_option(index=indices)
    return True, ""


def fill_questions(
    page: Page, answers: dict[str, str], profile: dict[str, str] | None = None,
    experience_years: float | None = None,
) -> tuple[bool, str]:
    """Use explicit answers first, then conservative profile aliases; never invent facts."""
    known = {normalize(question): answer for question, answer in answers.items()}
    profile = profile or {}
    processed_radio_groups: set[int] = set()
    fields = page.locator(
        'input:not([type]), input[type="text"], input[type="email"], input[type="tel"], '
        'input[type="number"], input[type="url"], input[type="date"], '
        'textarea, select, [role="textbox"], input[type="file"], '
        'input[type="password"], input[type="checkbox"], input[type="radio"], '
        '[role="radio"], [role="checkbox"], [role="combobox"]'
    )
    for field in fields.all():
        if not field.is_visible() or not field.is_enabled():
            continue
        label = field_label(field)
        # A site-wide search field is not an application question.
        if field.evaluate("el => Boolean(el.closest('header, nav, [role=\"search\"]'))"):
            continue
        tag = field.evaluate("el => el.tagName.toLowerCase()")
        kind = field.get_attribute("type") or field.get_attribute("role") or ""
        if kind in {"file", "password"}:
            return False, f"Manual input required for unsupported field: {label or kind}"
        if kind == "radio":
            group = field.locator("xpath=ancestor::*[self::fieldset or @role='radiogroup'][1]")
            if not group.count():
                return False, f"No labelled radio group for: {label}"
            legend = group.locator("legend")
            question = group.get_attribute("aria-label") or (
                legend.first.inner_text() if legend.count() else field_label(group)
            )
            group_id = group.evaluate(
                """el => Array.from(document.querySelectorAll('fieldset, [role="radiogroup"]')).indexOf(el)"""
            )
            if group_id in processed_radio_groups:
                continue
            answer = resolve_answer(question, known, profile, experience_years)
            if not answer:
                return False, f"No configured answer for: {question or 'unlabelled radio group'}"
            candidates = [
                radio for radio in group.locator('input[type="radio"], [role="radio"]').all()
                if radio.is_visible() and radio.is_enabled()
                and option_matches(field_label(radio), answer, question)
            ]
            if len(candidates) != 1:
                return False, f"No unique matching radio option for: {question}"
            candidates[0].check()
            processed_radio_groups.add(group_id)
            continue
        # Consent checkboxes require an explicit question/answer, never a profile inference.
        if kind == "checkbox":
            answer = known.get(normalize(label))
            if answer is None and re.fullmatch(
                r"follow .+ as you apply to stay updated", normalize(label)
            ) and not field.evaluate("el => el.required || el.getAttribute('aria-required') === 'true'"):
                field.set_checked(False)
                continue
            if answer is None or normalize(answer) not in {"yes", "no", "true", "false"}:
                return False, f"Explicit yes/no answer required for checkbox: {label}"
            field.set_checked(normalize(answer) in {"yes", "true"})
            if not field.evaluate("el => typeof el.checkValidity !== 'function' || el.checkValidity()"):
                return False, f"Configured checkbox answer fails field validation: {label}"
            continue
        answer = resolve_answer(label, known, profile, experience_years)
        if answer is None:
            return False, f"No configured answer for: {label or 'unlabelled question'}"
        if tag == "select":
            safe, reason = choose_option(field, answer, label)
            if not safe:
                return False, f"{reason} for: {label}"
        elif kind == "combobox" or field.get_attribute("role") == "combobox":
            if tag in {"input", "textarea"}:
                field.fill(answer)
            else:
                field.click()
            popup_id = field.get_attribute("aria-controls") or field.get_attribute("aria-owns")
            if popup_id:
                popup = page.locator(f'[id={json.dumps(popup_id)}]')
            else:
                popup = page.get_by_role("listbox").filter(visible=True)
            if popup.count() != 1:
                return False, f"No unique associated dropdown for: {label}"
            options = popup.get_by_role("option")
            try:
                options.filter(visible=True).first.wait_for(state="visible", timeout=3000)
            except PlaywrightTimeoutError:
                return False, f"No dropdown options appeared for: {label}"
            matches = [
                option for option in options.all()
                if option.is_visible() and option.is_enabled()
                and option_matches(option.inner_text(), answer, label)
            ]
            if len(matches) != 1:
                return False, f"No unique matching dropdown option for: {label}"
            matches[0].click()
        else:
            field.fill(answer)
        if not field.evaluate("el => typeof el.checkValidity !== 'function' || el.checkValidity()"):
            return False, f"Configured answer fails field validation: {label}"
    return True, ""


YES_NO_QUESTION = re.compile(
    r"^(?:are|do|does|did|have|has|can|could|will|would|is|shall|should)\b|"
    r"\b(?:available|availability|willing|comfortable|ready|okay|ok with|open to|agree|interested)\b",
    re.I,
)


def chatbot_answer(
    question: str, known: dict[str, str], profile: dict[str, str], config: Config,
) -> str | None:
    answer = resolve_answer(question, known, profile, config.default_experience_years)
    if answer is None and config.default_yes_no_answer and YES_NO_QUESTION.search(normalize(question)):
        return config.default_yes_no_answer
    return answer


def chatbot_step(
    page: Page, drawer, config: Config, profile: dict[str, str],
) -> tuple[bool, str]:
    """Answer the latest question in Naukri's chat-style application drawer."""
    known = {normalize(question): answer for question, answer in config.answers.items()}
    question = drawer.locator(".botMsg").last.inner_text().strip()
    radios = drawer.locator(".singleselect-radiobutton input[type=radio], .ssrc__radio")
    checks = drawer.locator("input[type=checkbox]")
    if radios.count() or checks.count():
        controls = radios if radios.count() else checks
        options = []
        for control in controls.all():
            control_id = control.get_attribute("id")
            label = drawer.locator(f'label[for={json.dumps(control_id)}]') if control_id else None
            text = label.first.inner_text().strip() if label is not None and label.count() else (
                control.get_attribute("value") or ""
            )
            options.append((control, label.first if label is not None and label.count() else control, text))
        answer = (
            chatbot_answer(question, known, profile, config) if controls is radios
            else resolve_answer(question, known, profile, config.default_experience_years)
        )
        wanted = [part.strip() for part in answer.split(",")] if answer and controls is checks else [answer]
        chosen = [
            target for _, target, text in options
            if answer and any(option_matches(text, item, question) for item in wanted)
        ]
        if controls is checks and not chosen and answer is None:
            # Multi-select skill lists: tick every option that is a listed skill.
            chosen = [target for _, target, text in options if matching_skills(text, profile)]
        if not chosen or (controls is radios and len(chosen) != 1):
            return False, f"No configured choice for: {question} (options: {[text for *_, text in options]})"
        for target in chosen:
            target.click()
    else:
        box = drawer.locator("[contenteditable=true]").filter(visible=True)
        uploader = drawer.locator("input.chatbot_Uploader, input[type=file]")
        if not box.count() and re.search(r"\b(?:resume|cv)\b", question, re.I) and uploader.count():
            if not profile.get("resume_path"):
                return False, f"Resume upload requested but resume_path is not configured: {question}"
            uploader.first.set_input_files(profile["resume_path"])
            LOG.info("Uploaded resume for: %s", question)
            page.wait_for_timeout(3000)
            save = drawer.locator(".sendMsg").filter(visible=True)
            if save.count() and "disabled" not in (
                save.first.locator("xpath=..").get_attribute("class") or ""
            ):
                save.first.click()
            return True, ""
        if not box.count():
            return False, f"Unsupported chatbot input for: {question}"
        answer = chatbot_answer(question, known, profile, config)
        if answer is None:
            return False, f"No configured answer for: {question}"
        box.first.click()
        box.first.fill("")
        page.keyboard.type(answer)
    page.wait_for_timeout(400)
    save = drawer.locator(".sendMsg").filter(visible=True)
    if not save.count():
        return False, f"No Save control for: {question}"
    save.first.click()
    LOG.info("Answered chatbot question: %s", question)
    return True, ""


def applied_confirmed(page: Page) -> bool:
    if any(message.is_visible() for message in page.get_by_text(SUCCESS).all()):
        return True
    for button in page.locator("#apply-button, #already-applied").all():
        if button.is_visible() and normalize(button.inner_text()) in {"applied", "already applied"}:
            return True
    return False


def confirmed_after_reload(page: Page, url: str) -> bool:
    if applied_confirmed(page):
        return True
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(3000)
    guard(page)
    return applied_confirmed(page)


def apply_to_job(
    page: Page, url: str, title: str, config: Config, history: History,
    profile: dict[str, str] | None = None, retry_incomplete: bool = False,
) -> bool:
    """Returns True when an application was actually attempted."""
    profile = profile or {}
    if history.seen(url) and not (retry_incomplete and history.incomplete(url)):
        LOG.info("Skipping previously visited application: %s", url)
        return False
    page.goto(url, wait_until="domcontentloaded")
    guard(page)
    if any(item.is_visible() for item in page.get_by_text(re.compile(r"^(?:Already applied|Applied)$", re.I)).all()) or applied_confirmed(page):
        history.record(url, title, "already_applied")
        return False
    button = page.get_by_role("button", name=re.compile(r"^(?:Apply|Apply now)$", re.I)).filter(visible=True)
    external = page.get_by_role(
        "button", name=re.compile(r"apply (?:on|at|via) (?:company|external)", re.I)
    ).filter(visible=True)
    try:
        button.or_(external).first.wait_for(state="visible", timeout=10000)
    except PlaywrightTimeoutError:
        guard(page)
        history.record(url, title, "needs_review", "No supported Apply button appeared; inspect manually.")
        return False
    if not button.count():
        history.record(url, title, "skipped", "External application only; external applications are not supported.")
        return False
    if not button.first.is_enabled():
        history.record(url, title, "skipped", "Apply button is disabled.")
        return False
    # Persist before the first potentially submitting click; uncertain attempts are never retried.
    history.record(url, title, "started", "Application outcome not yet confirmed.")
    button.first.click()
    last_chat_state = ""
    visited_steps: set[str] = set()
    for _ in range(100):
        page.wait_for_timeout(2500)
        guard(page)
        if applied_confirmed(page):
            history.record(url, title, "submitted")
            return True
        drawer = page.locator(".chatbot_Drawer").filter(visible=True)
        if drawer.count():
            state = drawer.first.locator(".chatbot_ListItem").count()
            messages = drawer.first.locator(".botMsg")
            question = messages.last.inner_text().strip() if messages.count() else ""
            chat_state = f"{state}:{question}"
            if re.fullmatch(r"thank you for your responses[.!]?", question, re.I):
                status = "submitted" if confirmed_after_reload(page, url) else "needs_review"
                history.record(url, title, status, "" if status == "submitted" else "Chatbot completed without confirmation.")
                return True
            if chat_state == last_chat_state:
                history.record(url, title, "needs_review", "Chatbot did not accept the last answer.")
                return True
            last_chat_state = chat_state
            safe, reason = chatbot_step(page, drawer.first, config, profile)
            if not safe:
                history.record(url, title, "needs_review", reason)
                return True
            continue
        if last_chat_state:
            # Drawer closed after the final answer; Naukri only shows "Applied" reliably after a reload.
            page.wait_for_timeout(3000)
            status = "submitted" if confirmed_after_reload(page, url) else "needs_review"
            history.record(url, title, status, "" if status == "submitted" else "Chatbot closed without confirmation.")
            return True
        screen = page.locator("body").inner_text()
        if screen in visited_steps:
            if confirmed_after_reload(page, url):
                history.record(url, title, "submitted")
            else:
                history.record(url, title, "needs_review", "No visible progress after clicking; will not click twice.")
            return True
        visited_steps.add(screen)
        safe, reason = fill_questions(page, config.answers, profile, config.default_experience_years)
        if not safe:
            history.record(url, title, "needs_review", reason)
            return True
        action = page.get_by_role(
            "button", name=re.compile(r"^(?:Submit|Submit application|Next|Continue|Save and continue)$", re.I)
        )
        visible = [item for item in action.all() if item.is_visible() and item.is_enabled()]
        if len(visible) != 1:
            # One-click applies show no form or confirmation until the page is reloaded.
            if confirmed_after_reload(page, url):
                history.record(url, title, "submitted")
                return True
            history.record(url, title, "needs_review", "No unique supported next/submit button; inspect manually.")
            return True
        visible[0].click()
    history.record(url, title, "needs_review", "Application exceeded the step limit; inspect manually.")
    return True


@dataclass
class RunProgress:
    attempts: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    application_page: Page | None = None


def process_jobs(
    page: Page, jobs: list[tuple[str, str]], config: Config, history: History,
    profile: dict[str, str], retry_incomplete: bool, progress: RunProgress | None = None,
) -> dict[str, int]:
    progress = progress if progress is not None else RunProgress()
    if progress.application_page is None:
        progress.application_page = page
    for url, title in jobs:
        if config.max_applications_per_run is not None and progress.attempts >= config.max_applications_per_run:
            break
        previous_status = history.status(url)
        for attempt in range(2):
            page = progress.application_page
            started_count = history.started_count
            try:
                if apply_to_job(page, url, title, config, history, profile, retry_incomplete):
                    progress.attempts += 1
                break
            except PlaywrightError as error:
                status = history.status(url)
                started_now = history.started_count != started_count
                if started_now:
                    progress.attempts += 1
                if not page.is_closed():
                    LOG.error("Browser error for %s; continuing with the next job: %s", url, error)
                    break
                LOG.warning("Application tab closed while processing %s: %s", url, error)
                try:
                    progress.application_page = page.context.new_page()
                except PlaywrightError as reopen_error:
                    raise RuntimeError(
                        "The browser or browser context was closed. Restart the bot; "
                        "check uncertain applications before retrying them."
                    ) from reopen_error
                LOG.info("Opened a replacement application tab.")
                if attempt == 0 and not started_now and previous_status != "started" and status == previous_status:
                    LOG.info("Retrying job because no application was started: %s", url)
                    continue
                if status == "started":
                    LOG.warning("Application outcome is uncertain; check it on Naukri before retrying: %s", url)
                break
        status = history.status(url) or "unknown"
        progress.counts[status] = progress.counts.get(status, 0) + 1
        time.sleep(config.delay_seconds)
    return progress.counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--login", action="store_true", help="Open browser for manual sign-in and profile review.")
    parser.add_argument("--dry-run", action="store_true", help="List eligible jobs without clicking Apply.")
    parser.add_argument("--check-config", action="store_true", help="Validate configuration without opening browser.")
    parser.add_argument("--setup-profile", action="store_true", help="Enter or update local automatic application answers.")
    parser.add_argument("--profile", type=Path, default=PROFILE_PATH, help="Local profile JSON file.")
    parser.add_argument(
        "--retry-incomplete", action="store_true",
        help="Retry jobs left as needs_review/started (already-applied jobs are detected and skipped).",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = Config.load(args.config)
    if args.setup_profile:
        setup_profile(args.profile)
        return
    profile = load_profile(args.profile)
    if args.check_config:
        LOG.info("Configuration valid.")
        return
    history = History(ROOT / "data" / "applications.sqlite3")
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(ROOT / ".naukri-profile"), headless=False, accept_downloads=False,
                service_workers="block",
            )
            try:
                context.route("**/*", block_external_navigation)
                page = context.pages[0] if context.pages else context.new_page()
                if args.login:
                    page.goto("https://www.naukri.com/nlogin/login", wait_until="domcontentloaded")
                    input("Sign in manually, complete verification and review your profile. Press Enter here when done: ")
                    guard(page)
                    LOG.info("Browser profile saved locally.")
                    return
                def processed(url: str) -> bool:
                    return history.seen(url) and not (args.retry_incomplete and history.incomplete(url))

                seen: set[str] = set()
                progress = RunProgress()
                application_page = context.new_page() if not args.dry_run else None
                found = 0
                for search_url in dict.fromkeys([config.search_url, *config.additional_search_urls]):
                    LOG.info("Searching: %s", search_url)
                    try:
                        page.goto(search_url, wait_until="domcontentloaded")
                    except PlaywrightError as error:
                        if page.is_closed():
                            raise
                        LOG.error("Could not load search; continuing with the next search: %s", error)
                        continue
                    for batch in iter_job_batches(page, config, profile, skip=processed, seen=seen):
                        found += len(batch)
                        LOG.info("Processing batch of %s eligible job(s).", len(batch))
                        if args.dry_run:
                            for url, title in batch:
                                LOG.info("MATCH: %s %s", title, url)
                        else:
                            process_jobs(application_page, batch, config, history, profile, args.retry_incomplete, progress)
                            if config.max_applications_per_run is not None and progress.attempts >= config.max_applications_per_run:
                                break
                    if not args.dry_run and config.max_applications_per_run is not None and progress.attempts >= config.max_applications_per_run:
                        break
                LOG.info("Found %s new eligible jobs (previously processed jobs are skipped).", found)
                if not found:
                    LOG.info("Nothing new to apply to. Try again later, raise max_search_pages, or use --retry-incomplete.")
                if not args.dry_run:
                    LOG.info("Run summary: %s", progress.counts or "no applications attempted")
            finally:
                context.close()
    finally:
        history.close()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TypeError, OSError, sqlite3.Error, RuntimeError, PlaywrightError) as error:
        LOG.error("%s", error)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        LOG.warning("Stopped by user; check application history before retrying.")
        raise SystemExit(130)
