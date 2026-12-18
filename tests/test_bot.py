import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from bot import (
    Config, History, ROOT, RunProgress, apply_to_job, block_external_navigation, canonical_job, chatbot_step, collect_jobs, eligible,
    fill_questions, guard, load_profile, profile_answer, setup_profile, validate_profile,
    iter_job_batches, matching_skills, process_jobs,
    resolve_answer, option_matches,
)


PROFILE = {
    "first_name": "Test",
    "last_name": "Candidate",
    "current_ctc_lpa": "6.5",
    "expected_ctc_lpa": "10",
    "notice_period_days": "30",
    "skills": "Java, React",
}


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.config = Config.load(ROOT / "config.json")

    def test_default_experience_answers_and_choices(self):
        for question, expected in [
            ("How many years of Java experience do you have?", "3"),
            ("Total experience", "3"),
            ("Experience in Spring Boot", "3"),
            ("Relevant experience in months", "36"),
            ("Describe your Java experience", None),
            ("Do you have 5 years of Python experience?", None),
            ("Minimum experience required", None),
        ]:
            with self.subTest(question=question):
                self.assertEqual(resolve_answer(question, {}, {}, 3), expected)
        self.assertEqual(resolve_answer("Total experience", {"total experience": "2"}, {}, 3), "2")
        for option in ["3 years", "3 Yrs", "3-5 years", "2 to 4", "36 months"]:
            self.assertTrue(option_matches(option, "3", "Java experience in years"), option)
        self.assertFalse(option_matches("4-6 years", "3", "Java experience in years"))

    def test_experience_and_title_filters(self):
        for title, experience, expected in [
            ("Java Full Stack Developer", "3-5 Yrs", True),
            ("JAVA Fullstack Engineer", "3 to 6 years", True),
            ("Java full-stack developer", "3-3 Yrs", True),
            ("Java Full Stack", "2-5 Yrs", False),
            ("Java Full Stack", "4-6 Yrs", False),
            ("Java Full Stack", "Not disclosed", False),
            ("Java Full Stack", "3 ttt 5 Yrs", False),
            ("Javascript Full Stack", "3-5 Yrs", False),
            ("Java Backend Developer", "3-5 Yrs", False),
        ]:
            with self.subTest(title=title, experience=experience):
                self.assertEqual(eligible(title, experience, self.config), expected)

    def test_url_validation(self):
        self.assertEqual(
            canonical_job("https://www.naukri.com/job-listings-test-123?tracking=1"),
            "https://www.naukri.com/job-listings-test-123",
        )
        for url in [
            "https://www.naukri.com.evil.example/job-listings-test",
            "http://www.naukri.com/job-listings-test",
            "https://www.naukri.com/search",
        ]:
            self.assertIsNone(canonical_job(url))

    def test_history_persists_and_preserves_title(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.sqlite3"
            history = History(path)
            history.record("job", "Title", "started")
            history.record("job", "Title", "submitted")
            history.close()
            history = History(path)
            try:
                self.assertTrue(history.seen("job"))
                self.assertEqual(history.db.execute("SELECT status FROM applications").fetchone()[0], "submitted")
            finally:
                history.close()

    def test_profile_aliases_and_units(self):
        for question, expected in [
            ("Please enter your First Name", "Test"),
            ("What is your last name?", "Candidate"),
            ("Full Name", "Test Candidate"),
            ("CCTC", "6.5"),
            ("Current CTC (in LPA)", "6.5"),
            ("Expected CTC in INR", "1000000"),
            ("Current CTC (rupees per annum)", "650000"),
            ("Notice period (days)", "30"),
            ("Notice period (in days)", "30"),
            ("What are your key skills?", "Java, React"),
            ("Expected salary", None),
            ("Current salary in INR", None),
            ("Expected salary per month", None),
            ("Notice period in months", None),
            ("Last working day", None),
            ("Years of experience in Java", None),
            ("Do you have Java experience?", None),
            ("Current fixed CTC", None),
            ("Current CTC and expected CTC", None),
        ]:
            with self.subTest(question=question):
                self.assertEqual(profile_answer(question, PROFILE), expected)
        self.assertIsNone(profile_answer("First name", {}))
        self.assertIsNone(profile_answer("Full name", {"first_name": "Test"}))

    def test_backend_and_software_skill_matching(self):
        profile = {"skills": "Java, Spring Boot, React, Redis, Java 21, Git"}
        for title, skills, expected in [
            ("Java Backend Developer", "Springboot, MySQL", True),
            ("Backend Developer", "Java, Redis", True),
            ("Software Engineer", "Java, React.js", True),
            ("Software Developer", "Java, Spring Boot", True),
            ("Software Engineer", "Java, Python", False),
            ("Software Engineer", "Java 21", False),
            ("Software Engineer", "JavaScript, React", False),
            ("Software Engineer", "Python, React", False),
            ("QA Engineer", "Java, Spring Boot", False),
            ("Java Backend Developer", "", False),
        ]:
            with self.subTest(title=title, skills=skills):
                self.assertEqual(eligible(title, "3-5 Yrs", self.config, skills, profile), expected)
        self.assertFalse(eligible("Software Engineer", "4-6 Yrs", self.config, "Java React", profile))
        self.assertEqual(matching_skills("JavaScript, GitHub", profile), set())
        self.assertEqual(matching_skills("K8s, Amazon Web Services", {"skills": "Kubernetes, AWS"}), {"kubernetes", "aws"})

    def test_truthful_skill_screening_answers(self):
        profile = {"skills": "Java, Spring Boot, React, Redis, Distributed Systems, OCP"}
        for question in [
            "Do you have experience in Java?",
            "Do you have knowledge of Springboot?",
            "Are you familiar with React.js?",
            "Have you worked with Redis?",
            "Do you have experience with Java and Spring Boot?",
            "Are you experienced in distributed systems?",
        ]:
            with self.subTest(question=question):
                self.assertEqual(profile_answer(question, profile), "Yes")
        for question in [
            "How many years of Java experience do you have?",
            "Do you have experience in Java for 5 years?",
            "Do you have experience in Python?",
            "Do you have experience in Java and Python?",
            "Do you have experience in Java or Python?",
            "Are you OCP certified?",
            "Describe your Java projects",
            "Do you have experience in Java and Spring Boot or Python?",
        ]:
            with self.subTest(question=question):
                self.assertIsNone(profile_answer(question, profile))

    def test_profile_validation_and_setup_updates(self):
        for invalid in [
            {"current_ctc_lpa": "10 LPA"}, {"notice_period_days": "-1"}, {"skills": ["Java"]},
            {"aadhaar_number": "123"}, {"pan_number": "invalid"},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_profile(invalid)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "profile.json"
            with patch("builtins.input", side_effect=["Test", "Candidate", "", "", "6.5", "10", "30", "Java, React", "", "", "", "", "", ""]):
                setup_profile(path)
            self.assertEqual(load_profile(path), PROFILE)
            with patch("builtins.input", side_effect=["Updated"] + [""] * 13):
                setup_profile(path)
            self.assertEqual(load_profile(path)["first_name"], "Updated")
            self.assertEqual(load_profile(path)["expected_ctc_lpa"], "10")
            with patch("builtins.input", side_effect=["", "", "", "", "invalid"] + [""] * 9):
                with self.assertRaises(ValueError):
                    setup_profile(path)
            self.assertEqual(load_profile(path)["current_ctc_lpa"], "6.5")

    def test_identity_answers_are_explicit_and_specific(self):
        profile = {"aadhaar_number": "123456789012", "pan_number": "ABCDE1234F"}
        validate_profile(profile)
        for question, expected in [
            ("Please enter your Aadhaar number", profile["aadhaar_number"]),
            ("What is your Aadhar card number?", profile["aadhaar_number"]),
            ("PAN No.", profile["pan_number"]),
            ("Permanent account number", profile["pan_number"]),
            ("Please provide your PAN card number for candidate record verification and duplicate application checks.", profile["pan_number"]),
            ("PAN and DOB", None),
            ("Do you have a PAN number?", None),
            ("Upload Aadhaar card", None),
            ("Last four digits of Aadhaar number", None),
        ]:
            with self.subTest(question=question):
                self.assertEqual(profile_answer(question, profile), expected)

    def test_processing_continues_after_browser_error_without_attempt_cap(self):
        jobs = [(f"url-{index}", f"Job {index}") for index in range(8)]
        page = MagicMock()
        page.is_closed.return_value = False
        history = MagicMock()
        history.status.return_value = "started"
        with patch("bot.apply_to_job", side_effect=[True, PlaywrightError("temporary"), *([True] * 6)]) as apply:
            with patch("bot.time.sleep"):
                counts = process_jobs(page, jobs, self.config, history, {}, False)
        self.assertEqual(apply.call_count, 8)
        self.assertEqual(counts, {"started": 8})

    def test_processing_respects_limit_and_does_not_swallow_guard_failures(self):
        jobs = [(f"url-{index}", f"Job {index}") for index in range(3)]
        page, history = MagicMock(), MagicMock()
        history.status.return_value = "submitted"
        config = replace(self.config, max_applications_per_run=2)
        with patch("bot.apply_to_job", return_value=True) as apply, patch("bot.time.sleep"):
            self.assertEqual(process_jobs(page, jobs, config, history, {}, False), {"submitted": 2})
            self.assertEqual(apply.call_count, 2)
        with patch("bot.apply_to_job", side_effect=RuntimeError("Verification challenge")):
            with self.assertRaisesRegex(RuntimeError, "Verification challenge"):
                process_jobs(page, jobs, config, history, {}, False)

    def test_limit_is_shared_between_batches(self):
        config = replace(self.config, max_applications_per_run=2)
        progress = RunProgress()
        history = MagicMock()
        history.status.return_value = "submitted"
        with patch("bot.apply_to_job", return_value=True) as apply, patch("bot.time.sleep"):
            for index in range(3):
                process_jobs(MagicMock(), [(str(index), "Job")], config, history, {}, False, progress)
        self.assertEqual(apply.call_count, 2)
        self.assertEqual(progress.counts, {"submitted": 2})

    def test_available_now_only_matches_zero_notice(self):
        self.assertTrue(option_matches("Available now", "0", "Notice period"))
        self.assertFalse(option_matches("Available now", "30", "Notice period"))

    def test_closed_tab_reopens_and_retries_only_before_start(self):
        page = MagicMock()
        replacement = MagicMock()
        page.is_closed.return_value = True
        page.context.new_page.return_value = replacement
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder) / "history.sqlite3")
            try:
                progress = RunProgress()
                with patch("bot.apply_to_job", side_effect=[PlaywrightError("closed"), True, True]) as apply:
                    with patch("bot.time.sleep"):
                        process_jobs(page, [("one", "One")], self.config, history, {}, False, progress)
                        process_jobs(page, [("two", "Two")], self.config, history, {}, False, progress)
                self.assertEqual(apply.call_count, 3)
                self.assertIs(apply.call_args_list[1].args[0], replacement)
                self.assertIs(apply.call_args_list[2].args[0], replacement)
                self.assertEqual(progress.attempts, 2)
            finally:
                history.close()

    def test_closed_tab_after_start_does_not_retry(self):
        page = MagicMock()
        page.is_closed.return_value = True
        replacement = page.context.new_page.return_value
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder) / "history.sqlite3")
            def close_after_start(page, url, title, config, history, profile, retry):
                if url == "one":
                    history.record(url, title, "started")
                    raise PlaywrightError("closed")
                return True
            try:
                progress = RunProgress()
                with patch("bot.apply_to_job", side_effect=close_after_start) as apply, patch("bot.time.sleep"):
                    process_jobs(page, [("one", "One"), ("two", "Two")], self.config, history, {}, False, progress)
                self.assertEqual(apply.call_count, 2)
                self.assertIs(apply.call_args_list[1].args[0], replacement)
                self.assertEqual(history.status("one"), "started")
                self.assertEqual(progress.attempts, 2)
            finally:
                history.close()

    def test_closed_context_stops_with_clear_error(self):
        page = MagicMock()
        page.is_closed.return_value = True
        page.context.new_page.side_effect = PlaywrightError("context closed")
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder) / "history.sqlite3")
            try:
                with patch("bot.apply_to_job", side_effect=PlaywrightError("closed")):
                    with self.assertRaisesRegex(RuntimeError, "browser or browser context was closed"):
                        process_jobs(page, [("one", "One")], self.config, history, {}, False)
            finally:
                history.close()


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.config = Config.load(ROOT / "config.json")

    def tearDown(self):
        self.page.close()

    def test_real_closed_application_tab_replaced_between_batches(self):
        context = self.browser.new_context()
        application_page = context.new_page()
        progress = RunProgress()
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder) / "history.sqlite3")
            try:
                with patch("bot.apply_to_job", return_value=True) as apply, patch("bot.time.sleep"):
                    process_jobs(application_page, [("one", "One")], self.config, history, {}, False, progress)
                    application_page.close()
                    def check_page(page, *args):
                        if page.is_closed():
                            raise PlaywrightError("Target closed")
                        return True
                    apply.side_effect = check_page
                    process_jobs(application_page, [("two", "Two")], self.config, history, {}, False, progress)
                self.assertFalse(progress.application_page.is_closed())
                self.assertIsNot(progress.application_page, application_page)
                self.assertEqual(progress.attempts, 2)
            finally:
                history.close()
                context.close()

    def test_experience_controls_use_default(self):
        self.page.set_content("""
            <input aria-label="How many years of Java experience do you have?">
            <select aria-label="Relevant experience in years">
              <option>Select</option><option>3 years</option><option>4 years</option>
            </select>
            <fieldset><legend>Total experience</legend>
              <label><input type="radio" name="exp">0-2 years</label>
              <label><input type="radio" name="exp">3-5 years</label>
            </fieldset>
        """)
        self.assertEqual(fill_questions(self.page, {}, {}, 3), (True, ""))
        self.assertEqual(self.page.locator('input').first.input_value(), "3")
        self.assertEqual(self.page.locator("select").input_value(), "3 years")
        self.assertTrue(self.page.locator('input[type="radio"]').last.is_checked())

    def test_overlapping_experience_choices_require_review(self):
        self.page.set_content("""
            <select aria-label="Experience in years">
              <option>1-3 years</option><option>3-5 years</option>
            </select>
        """)
        self.assertFalse(fill_questions(self.page, {}, {}, 3)[0])
    def test_known_answers_and_unknown_question(self):
        self.page.set_content(
            '<label for="exp">How many years of experience do you have?</label><input id="exp">'
        )
        self.assertEqual(fill_questions(self.page, self.config.answers), (True, ""))
        self.assertEqual(self.page.locator("#exp").input_value(), "3")
        self.page.set_content('<label for="salary">Expected salary?</label><input id="salary">')
        safe, reason = fill_questions(self.page, self.config.answers)
        self.assertFalse(safe)
        self.assertIn("Expected salary", reason)
        self.assertEqual(self.page.locator("#salary").input_value(), "")

    def test_unlabelled_and_consent_controls_require_review(self):
        for html in ['<input>', '<input type="checkbox" aria-label="Agree">']:
            with self.subTest(html=html):
                self.page.set_content(html)
                self.assertFalse(fill_questions(self.page, self.config.answers)[0])

    def test_personal_profile_fields_and_placeholders(self):
        self.page.set_content("""
            <input id="first" placeholder="First Name">
            <label for="last">Last name</label><input id="last">
            <div class="form-group"><label>Current CTC (in LPA)</label><input id="current" type="number" step=".1"></div>
            <input id="expected" aria-label="Expected CTC in INR">
            <textarea id="skills" aria-label="Technical skills"></textarea>
        """)
        self.assertEqual(fill_questions(self.page, {}, PROFILE), (True, ""))
        for selector, value in [
            ("#first", "Test"), ("#last", "Candidate"), ("#current", "6.5"),
            ("#expected", "1000000"), ("#skills", "Java, React"),
        ]:
            self.assertEqual(self.page.locator(selector).input_value(), value)

    def test_explicit_answer_overrides_profile(self):
        self.page.set_content('<input aria-label="Expected CTC">')
        self.assertEqual(fill_questions(self.page, {"Expected CTC": "12"}, PROFILE), (True, ""))
        self.assertEqual(self.page.locator("input").input_value(), "12")

    def test_selects_and_radio_groups(self):
        self.page.set_content("""
            <select aria-label="Notice period">
              <option value="">Select</option><option value="30">30 days</option>
            </select>
            <fieldset><legend>Willing to relocate?</legend>
              <label><input type="radio" name="relocate" value="yes">Yes</label>
              <label><input type="radio" name="relocate" value="no">No</label>
            </fieldset>
        """)
        self.assertEqual(fill_questions(self.page, {"Willing to relocate?": "Yes"}, PROFILE), (True, ""))
        self.assertEqual(self.page.locator("select").input_value(), "30")
        self.assertTrue(self.page.locator('[value="yes"]').is_checked())

    def test_skills_multi_select(self):
        self.page.set_content("""
            <select multiple aria-label="Skills">
              <option>Java</option><option>React</option><option>Python</option>
            </select>
        """)
        self.assertEqual(fill_questions(self.page, {}, PROFILE), (True, ""))
        self.assertEqual(self.page.locator("option:checked").all_text_contents(), ["Java", "React"])

    def test_custom_dropdown(self):
        self.page.set_content("""
            <button role="combobox" aria-label="Notice period" aria-controls="choices"
              onclick="document.querySelector('#choices').hidden=false">Choose</button>
            <div id="choices" role="listbox" hidden>
              <div role="option" onclick="this.setAttribute('aria-selected', 'true')">30 days</div>
            </div>
        """)
        self.assertEqual(fill_questions(self.page, {}, PROFILE), (True, ""))
        self.assertEqual(self.page.get_by_role("option").get_attribute("aria-selected"), "true")

    def test_unknown_option_and_invalid_answer_require_review(self):
        for html in [
            '<select aria-label="Notice period"><option value="60">60 days</option></select>',
            '<input aria-label="Expected CTC" type="number" min="20">',
            '<fieldset><legend>Unconfigured question?</legend><label><input type="radio">Yes</label></fieldset>',
        ]:
            with self.subTest(html=html):
                self.page.set_content(html)
                self.assertFalse(fill_questions(self.page, {}, PROFILE)[0])

    def test_explicit_consent_only(self):
        self.page.set_content('<input type="checkbox" aria-label="Agree to terms">')
        self.assertFalse(fill_questions(self.page, {}, PROFILE)[0])
        self.assertEqual(fill_questions(self.page, {"Agree to terms": "Yes"}, PROFILE), (True, ""))
        self.assertTrue(self.page.locator("input").is_checked())

    def test_optional_follow_is_unchecked_not_consent(self):
        self.page.set_content('<input type="checkbox" checked aria-label="Follow Acme as you apply to stay updated">')
        self.assertEqual(fill_questions(self.page, {}, PROFILE), (True, ""))
        self.assertFalse(self.page.locator("input").is_checked())
        self.page.set_content('<input type="checkbox" required aria-label="Follow Acme as you apply to stay updated">')
        self.assertFalse(fill_questions(self.page, {}, PROFILE)[0])

    def test_collection_filters_and_deduplicates(self):
        html = """
        <div class="srp-jobtuple-wrapper"><div class="cust-job-tuple">
          <a class="title" href="https://www.naukri.com/job-listings-java-123?tracking=1">
            Java Full Stack Developer
          </a><span class="expwdth">3-5 Yrs</span>
        </div></div>
        <div class="cust-job-tuple">
          <a class="title" href="https://www.naukri.com/job-listings-senior-456">Java Full Stack</a>
          <span class="expwdth">4-6 Yrs</span>
        </div>
        """
        self.page.route(
            "https://www.naukri.com/**",
            lambda route: route.fulfill(body=html, content_type="text/html"),
        )
        self.page.goto(self.config.search_url)
        self.assertEqual(
            collect_jobs(self.page, self.config),
            [("https://www.naukri.com/job-listings-java-123", "Java Full Stack Developer")],
        )

    def test_verification_stops_without_interaction(self):
        self.page.route(
            "https://www.naukri.com/**",
            lambda route: route.fulfill(body="<p>Verify you are human</p>", content_type="text/html"),
        )
        self.page.goto(self.config.search_url)
        with self.assertRaisesRegex(RuntimeError, "Verification challenge"):
            guard(self.page)

    def test_excluded_companies_are_not_collected(self):
        html = "".join(
            f'<div class="cust-job-tuple">'
            f'<a class="title" href="https://www.naukri.com/job-listings-test-{index}">Java Full Stack</a>'
            f'<a class="comp-name">{company}</a><span class="expwdth">3-5 Yrs</span></div>'
            for index, company in enumerate(["Infosys", "INFOSYS Limited", "Another Company"])
        )
        self.page.route(
            "https://www.naukri.com/**",
            lambda route: route.fulfill(body=html, content_type="text/html"),
        )
        self.page.goto(self.config.search_url)
        self.assertEqual(
            collect_jobs(self.page, self.config),
            [("https://www.naukri.com/job-listings-test-2", "Java Full Stack")],
        )

    def test_backend_collection_uses_job_tags_and_excludes_infosys(self):
        html = "".join(
            f'<div class="cust-job-tuple">'
            f'<a class="title" href="https://www.naukri.com/job-listings-backend-{index}">Software Engineer</a>'
            f'<a class="comp-name">{company}</a><span class="expwdth">3-5 Yrs</span>'
            f'<ul class="tags-gt"><li>{skills}</li></ul></div>'
            for index, (company, skills) in enumerate([
                ("Example", "Java, React"),
                ("Infosys Limited", "Java, React"),
                ("Another", "JavaScript, React"),
                ("Other", "Java, Python"),
            ])
        )
        self.page.route(
            "https://www.naukri.com/**",
            lambda route: route.fulfill(body=html, content_type="text/html"),
        )
        self.page.goto(self.config.search_url)
        self.assertEqual(
            collect_jobs(self.page, self.config, PROFILE),
            [("https://www.naukri.com/job-listings-backend-0", "Software Engineer")],
        )

    def test_skill_radio_screening(self):
        self.page.set_content("""
            <fieldset><legend>Do you have experience with React?</legend>
              <label><input type="radio" name="skill">Yes</label>
              <label><input type="radio" name="skill">No</label>
            </fieldset>
        """)
        self.assertEqual(fill_questions(self.page, {}, PROFILE), (True, ""))
        self.assertTrue(self.page.locator('input').first.is_checked())

    def test_relative_pagination(self):
        first = """
        <div class="cust-job-tuple">
          <a class="title" href="https://www.naukri.com/job-listings-first-123">Java Full Stack</a>
          <span class="expwdth">4-6 Yrs</span>
        </div><a href="/fixture-page-2">Next</a>
        """
        second = """
        <div class="cust-job-tuple">
          <a class="title" href="https://www.naukri.com/job-listings-second-456">Java Full Stack</a>
          <span class="expwdth">3-5 Yrs</span>
        </div>
        """
        self.page.route(
            "https://www.naukri.com/**",
            lambda route: route.fulfill(
                body=second if route.request.url.endswith("/fixture-page-2") else first,
                content_type="text/html",
            ),
        )
        self.page.goto(self.config.search_url)
        self.assertEqual(
            collect_jobs(self.page, self.config),
            [("https://www.naukri.com/job-listings-second-456", "Java Full Stack")],
        )

    def test_unlimited_pagination_stops_on_cycle(self):
        html = """
        <div class="cust-job-tuple">
          <a class="title" href="https://www.naukri.com/job-listings-first">Java Full Stack</a>
          <span class="expwdth">3-5 Yrs</span>
        </div><a href="/cycle">Next</a>
        """
        self.page.route("https://www.naukri.com/**", lambda route: route.fulfill(body=html, content_type="text/html"))
        self.page.goto("https://www.naukri.com/cycle")
        self.assertEqual(len(collect_jobs(self.page, self.config)), 1)

    def test_batches_are_yielded_before_next_page_and_deduplicated(self):
        calls = []
        card = lambda number: (
            f'<div class="cust-job-tuple"><a class="title" '
            f'href="https://www.naukri.com/job-listings-{number}">Java Full Stack</a>'
            f'<span class="expwdth">3-5 Yrs</span></div>'
        )
        def route_request(route):
            calls.append(route.request.url)
            body = card(2) + card(3) if route.request.url.endswith("/next") else (
                card(1) + card(2) + '<a href="/next">Next</a>'
            )
            route.fulfill(body=body, content_type="text/html")
        self.page.route("https://www.naukri.com/**", route_request)
        self.page.goto(self.config.search_url)
        batches = iter_job_batches(self.page, replace(self.config, batch_size=1, delay_seconds=0))
        self.assertEqual(next(batches)[0][0], "https://www.naukri.com/job-listings-1")
        self.assertEqual(next(batches)[0][0], "https://www.naukri.com/job-listings-2")
        self.assertEqual(len(calls), 1)
        self.assertEqual(next(batches)[0][0], "https://www.naukri.com/job-listings-3")
        self.assertEqual(len(calls), 2)
        self.assertEqual(list(batches), [])

    def test_external_navigation_and_api_are_blocked(self):
        context = self.browser.new_context(service_workers="block")
        seen = []

        def route_request(route):
            seen.append(route.request.url)
            if route.request.url == "https://www.naukri.com/test":
                route.fulfill(body="<p>fixture</p>", content_type="text/html")
            else:
                block_external_navigation(route)

        context.route("**/*", route_request)
        page = context.new_page()
        try:
            page.goto("https://www.naukri.com/test")
            self.assertEqual(
                page.evaluate("fetch('https://external.example/apply').then(() => 'allowed', () => 'blocked')"),
                "blocked",
            )
            with self.assertRaises(PlaywrightError):
                page.goto("https://external.example/apply")
            self.assertIn("https://external.example/apply", seen)
        finally:
            context.close()

    def test_chatbot_does_not_override_unmatched_explicit_choice(self):
        self.page.set_content("""
          <div class="chatbot_Drawer"><div class="botMsg">Willing to relocate?</div>
          <div class="singleselect-radiobutton">
            <input type="radio" id="yes" value="Yes"><label for="yes">Yes</label>
            <input type="radio" id="no" value="No"><label for="no">No</label>
          </div><div class="sendMsg">Save</div></div>
        """)
        config = replace(self.config, answers={"Willing to relocate?": "Maybe"})
        safe, _ = chatbot_step(self.page, self.page.locator(".chatbot_Drawer"), config, PROFILE)
        self.assertFalse(safe)
        self.assertFalse(self.page.locator("#yes").is_checked())

    def test_chatbot_known_skill_choice(self):
        self.page.set_content("""
          <div class="chatbot_Drawer"><div class="botMsg">Do you have experience with React?</div>
          <div class="singleselect-radiobutton">
            <input type="radio" id="yes" value="Yes"><label for="yes">Yes</label>
            <input type="radio" id="no" value="No"><label for="no">No</label>
          </div><div class="sendMsg">Save</div></div>
        """)
        safe, _ = chatbot_step(self.page, self.page.locator(".chatbot_Drawer"), self.config, PROFILE)
        self.assertTrue(safe)
        self.assertTrue(self.page.locator("#yes").is_checked())

    def test_access_denied_stops_without_retrying(self):
        self.page.route(
            "https://www.naukri.com/**",
            lambda route: route.fulfill(
                status=403, body="<h1>Access Denied</h1>", content_type="text/html"
            ),
        )
        self.page.goto(self.config.search_url)
        with self.assertRaisesRegex(RuntimeError, "denied access"):
            guard(self.page)

    def run_application(self, html, profile=None):
        url = "https://www.naukri.com/job-listings-fixture-123"
        self.page.route("https://www.naukri.com/**", lambda route: route.fulfill(body=html, content_type="text/html"))
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder) / "history.sqlite3")
            try:
                apply_to_job(self.page, url, "Java Full Stack", self.config, history, profile)
                status = history.db.execute("SELECT status FROM applications").fetchone()[0]
                # A recorded job must not be revisited or submitted twice.
                self.page.set_content("<p>Do not navigate</p>")
                apply_to_job(self.page, url, "Java Full Stack", self.config, history)
                self.assertIn("Do not navigate", self.page.content())
                return status
            finally:
                history.close()

    def test_one_click_submission(self):
        status = self.run_application(
            """<button onclick="document.body.innerHTML='<p>You have successfully applied</p>'">Apply</button>"""
        )
        self.assertEqual(status, "submitted")

    def test_external_only_is_skipped(self):
        self.assertEqual(self.run_application('<button>Apply on company site</button>'), "skipped")

    def test_terminal_chat_requires_confirmation(self):
        status = self.run_application("""
          <button onclick="this.remove();document.querySelector('.chatbot_Drawer').style.display='block'">Apply</button>
          <div class="chatbot_Drawer" style="display:none">
            <div class="chatbot_ListItem"><div class="botMsg">Thank you for your responses.</div></div>
          </div>
        """)
        self.assertEqual(status, "needs_review")

    def test_unknown_question_is_not_submitted(self):
        status = self.run_application(
            """<button onclick="this.remove()">Apply</button>
            <label for="salary">Expected salary?</label><input id="salary">
            <button onclick="document.body.innerHTML='Application sent'">Submit</button>"""
        )
        self.assertEqual(status, "needs_review")

    def test_configured_question_is_submitted(self):
        status = self.run_application(
            """<button onclick="this.remove()">Apply</button>
            <label for="exp">How many years of experience do you have?</label><input id="exp">
            <button onclick="if(document.querySelector('#exp').value==='3')
            document.body.innerHTML='Application sent'">Submit</button>"""
        )
        self.assertEqual(status, "submitted")

    def test_profile_answers_complete_application(self):
        status = self.run_application(
            """<button onclick="this.remove()">Apply</button>
            <input aria-label="First name" id="first">
            <input aria-label="Last name" id="last">
            <input aria-label="CCTC" id="current">
            <input aria-label="ECTC" id="expected">
            <input aria-label="Notice period" id="notice">
            <input aria-label="Key skills" id="skills">
            <button onclick="if(document.querySelector('#first').value==='Test'
              && document.querySelector('#last').value==='Candidate'
              && document.querySelector('#current').value==='6.5'
              && document.querySelector('#expected').value==='10'
              && document.querySelector('#notice').value==='30'
              && document.querySelector('#skills').value==='Java, React')
              document.body.innerHTML='Application sent'">Submit</button>""",
            PROFILE,
        )
        self.assertEqual(status, "submitted")
    def test_naukri_chatbot_flow(self):
        # Mirrors Naukri's chat drawer: text question, then Yes/No radio, then close + Applied.
        html = """
        <button id="apply-button" onclick="openChat()">Apply</button>
        <div id="drawer" class="chatbot_Drawer" style="display:none">
          <ul class="list" id="list"></ul>
          <div id="radios"></div>
          <div class="textArea" contenteditable="true"></div>
          <div class="sendMsg" onclick="send()">Save</div>
        </div>
        <script>
          const qs = ["How many years of experience do you have in React.Js & Javascript ?",
                      "Available for In Person client round on Friday ( 9 Oct 26 )"];
          let step = 0; const answers = [];
          function ask() {
            document.getElementById('list').insertAdjacentHTML('beforeend',
              '<li class="botItem chatbot_ListItem"><div class="botMsg">' + qs[step] + '</div></li>');
            document.getElementById('radios').innerHTML = step === 1 ?
              '<div class="singleselect-radiobutton"><input type="radio" id="Yes" class="ssrc__radio" name="r" value="Yes">' +
              '<label for="Yes">Yes</label><input type="radio" id="No" class="ssrc__radio" name="r" value="No">' +
              '<label for="No">No</label></div>' : '';
          }
          function openChat() { document.getElementById('drawer').style.display = 'block'; ask(); }
          function send() {
            const box = document.querySelector('.textArea');
            const radio = document.querySelector('input[type=radio]:checked');
            answers.push(radio ? radio.value : box.innerText.trim()); box.innerText = '';
            document.getElementById('list').insertAdjacentHTML('beforeend',
              '<li class="userItem chatbot_ListItem">' + answers.at(-1) + '</li>');
            step++;
            if (step < qs.length) { ask(); return; }
            document.getElementById('drawer').style.display = 'none';
            const ok = answers[0] === '3' && answers[1] === 'Yes';
            document.getElementById('apply-button').innerText = ok ? 'Applied' : 'Apply';
          }
        </script>
        """
        self.assertEqual(self.run_application(html, PROFILE), "submitted")

    def test_unchanged_screen_does_not_repeat_submit(self):
        status = self.run_application(
            """<button onclick="this.remove()">Apply</button>
            <button onclick="if(this.dataset.clicked) document.body.innerHTML='Application sent';
            this.dataset.clicked='true'">Submit</button>"""
        )
        self.assertEqual(status, "needs_review")


if __name__ == "__main__":
    unittest.main()
