# Naukri browser application bot

A Python/Playwright bot configured for **Java full-stack, Java backend, and
software-engineer/developer roles across India**,
with **3 years of candidate experience** and a **minimum advertised requirement
of 3 years**. For example, 3-5 years qualifies; 2-5 and 4-6 do not. Unknown
experience formats and jobs outside the configured role/skill rules are skipped.

Full-stack roles retain the Java + full-stack title rule. Backend and
software-engineer/developer roles instead require **Java plus at least one other
listed skill** in the title, displayed skill tags or job-card description.
Java 21 alone does not count as that additional skill. This is a screening filter,
not a guarantee that every job requirement is met; review dry-run matches.

## Setup (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe bot.py --login
```

If browser installation reports a certificate issuer error on a managed Windows
network, set `$env:NODE_USE_SYSTEM_CA = '1'` and repeat the browser installation.
This uses Windows certificate trust without disabling TLS verification.

Sign in yourself in the opened browser, complete any verification, and review
your Naukri resume/profile. Return to the terminal and press Enter. No password
is requested by the bot; browser cookies remain in `.naukri-profile`.
Do not share this folder.

```powershell
.\.venv\Scripts\python.exe bot.py --dry-run
.\.venv\Scripts\python.exe bot.py
```

The second command submits applications without per-job confirmation. By default
it processes all available search pages and all new eligible jobs found. It
starts applying after the first page is read, in batches of up to `batch_size`
jobs, using a separate search tab to keep its place.
It runs once and exits; there is no scheduler or background service.
Review the dry-run results and your saved profile before enabling submissions.
Use only if permitted by Naukri's current terms and your account permissions.
This tool does not bypass access restrictions, CAPTCHA, OTP, or anti-bot controls.

## Configuration and limits

Edit `config.json` to adjust the search URL, title keywords, experience, limits,
and delay. Location filtering comes from the Naukri search URL; review its India
filter in the browser, including how it treats remote jobs. Each required title
group must match at least one of its alternatives.

`additional_search_urls` adds backend and software-engineer searches.
`additional_role_titles` defines the additional allowed title phrases.
The bot deduplicates jobs across searches. `max_search_pages` is a per-search
limit and `max_applications_per_run` is shared across searches; `null` removes
the corresponding limit. `batch_size` controls jobs processed at a time (default
10). A repeated pagination URL stops that search.
All search modes retain the experience and company exclusions.

`excluded_companies` currently contains `Infosys`. Matching company names
(including names such as Infosys Limited) are skipped before application attempts.
Remove `Infosys` from that list when you want to include those jobs again.

### Automatic personal answers

Run this once to enter your details, or again to update them:

```powershell
.\.venv\Scripts\python.exe bot.py --setup-profile
```

Your provided skills are already saved in `data\profile.json`: Java, Spring Boot,
Angular, REST APIs, GraphQL, MySQL, React, OCP, AWS, GCP, Redis, Java 21, Spring
Security, Distributed Systems, Docker, Kubernetes, GitHub, Git, Bitbucket and Unit
Testing. Redis and Distributed Systems spellings are normalized; OCP is kept as
provided, without assuming a particular platform or certification.

The local wizard asks for first/last name, email, phone, current CTC, expected CTC,
notice period, skills, current/preferred location, Aadhaar and PAN. Enter keeps existing
values; `-` clears a value. These details are saved in `data\profile.json`,
which is ignored by Git. Protect this file: it contains highly sensitive personal
information and is not encrypted. Aadhaar and PAN are filled only for recognized
number questions; they are sent to the recruiter when the application is submitted.
Nothing is sent to an AI service.

Enter **CCTC and ECTC as numeric LPA** (for example `6.5`, not `650000`);
enter **notice period in days** (`0` for immediate); enter skills separated by
commas. Unitless CTC questions use LPA; unitless notice-period questions use days.
Explicit annual INR/rupee CTC questions are converted from LPA. Monthly salaries,
fixed/variable splits, ambiguous salary units, dates and notice periods in months
are not inferred. An exact answer can be configured for any such question.

The bot recognizes common question variants such as "First name", "Given name",
"What is your current CTC (in LPA)?", "ECTC", "Notice period", and "Key skills".
It uses accessible labels, single-field form-group labels, or placeholders.
It fills text fields, native single/multiple selects, labelled radio groups,
and custom comboboxes with an identifiable option list. Options must match
exactly, with limited unit-aware matching such as `30` days to `30 days`.
It does not choose approximate salary ranges or closest notice-period options.
For straightforward questions such as "Do you have experience with Java?" or
"Are you familiar with React?", listed skills can supply `Yes`. Compound questions
are answered only when every named skill is recognized and listed. Skill aliases
such as Springboot, React.js and K8s are recognized. An unlisted skill is unknown,
not automatically `No`. Skills alone do not imply skill-specific years, proficiency
levels, certifications, project narratives or experience-duration requirements.
Numeric experience can use the explicit default below; other details still need
exact configured answers. Consent checkboxes are not inferred.

`default_experience_years` is explicitly set to **3**, as requested. Numeric
experience questions, including skill-specific experience, now use 3 years
(or 36 when the question explicitly asks for months). Keep this setting only if
it is accurate for the questions you are answering; exact `answers` overrides
still take precedence. It does not answer project narratives or minimum-experience
yes/no questions. Experience choices support `3`, `3 years`, and ranges such as
`3-5 years`. If multiple ranges include 3, the bot requires review rather than
choosing ambiguously.

`answers` in `config.json` provides **exact question overrides** (case/spacing
and trailing question punctuation ignored), taking precedence over the profile:

```json
{
  "How many years of experience do you have in Java?": "YOUR_TRUTHFUL_NUMBER",
  "Are you willing to relocate?": "Yes"
}
```

Merge your real answers into the existing `answers` object; do not copy placeholder
values. Checkbox consent requires an explicit exact-question `Yes`/`No` answer;
the profile never grants consent automatically, except the optional "Follow ... as you apply to stay updated"
checkbox, which is unchecked. Unknown questions, missing profile
values, unsupported controls and ambiguous choices still require manual review.
This cannot truthfully answer every possible recruiter question without your input.
Do not put credentials in either file. Prefilled application fields also require
a configured answer; the bot does not silently trust them. Naukri can submit a
one-click application using your existing profile. This wizard updates only the
bot's local answers, not your Naukri account profile.

Use `--profile C:\path\profile.json` to select another local profile file.
`--check-config` validates the configuration and the selected profile, if present.

Application history is stored locally in `data\applications.sqlite3`. Only an
explicit success message is recorded as `submitted`; `started` means the outcome
is uncertain, and `needs_review` means the flow was not completed automatically.
All recorded URLs are skipped on subsequent runs to avoid duplicate submissions.
After manually checking an application on Naukri, you can remove its individual
database row if a retry is genuinely needed. Do not delete the whole history to retry.
Run only one instance at a time.

Browser markup varies and may change. The bot uses Naukri job-card selectors and
accessible button/field labels; unsupported flows stop rather than inventing answers.
This implementation has local fixture coverage, not a verified live-account
submission. A public search initially returned HTTP 403 Access Denied; a subsequent
visible-browser check loaded job cards successfully. Authenticated application
submission remains unverified and may be blocked by Naukri. A CAPTCHA or site
restriction stops the run, rather than retrying.
Ctrl+C stops the bot; previously submitted applications cannot be undone.

## Naukri chatbot questionnaire

Most Naukri applications open a chat drawer that asks one question at a time.
The bot answers each question (typed text, Yes/No radio buttons, checkbox lists,
resume upload) and clicks **Save**, then reloads the job page to confirm the
"Applied" badge. `default_yes_no_answer: "Yes"` answers availability, relocation,
and similar yes/no questions with Yes; set it to `null` to send those to review.
The profile's `last_working_date` answers last-working-day questions and
`resume_path` is used when the chat asks for a resume upload.

Jobs left as `needs_review` (an unanswerable question) can be retried after adding
an answer: `.\.venv\Scripts\python.exe bot.py --retry-incomplete`. Jobs already
showing "Applied" on Naukri are detected and never re-submitted. Jobs that only
offer "Apply on company site" are skipped and no longer use up the per-run limit.
The browser blocks external navigations, external fetch/XHR requests, and external
write requests, including redirects and popups; this may prevent some Naukri
features that depend on third-party services. Individual browser errors are
logged and the bot continues to the next job, but verification challenges,
access denial and login requirements still stop the run. Unconfirmed attempts
are kept in history instead of being submitted again automatically.
If the application tab closes, the bot opens a replacement while the browser
context remains available. It retries the current job only if no submission
attempt was started; otherwise, check its outcome on Naukri. If the browser or
context closes, the run stops and must be restarted.

## Local checks

```powershell
.\.venv\Scripts\python.exe bot.py --check-config
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Tests use local browser fixtures; they never submit real applications.
