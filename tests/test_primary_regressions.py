"""Synthetic cases from the first-twenty source, repair and rendering audit."""

import json
import os
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from requests import HTTPError, Response

from resume_automation.core.cache import cached_resume
from resume_automation.core.cleaning import clean_text
from resume_automation.core.errors import BatchError
from resume_automation.core.extractor import request_json, request_repair
from resume_automation.core.gateway import GatewayQuotaError, configured_llm
from resume_automation.core.schema import Assignment, Project, Resume
from resume_automation.core.sources import strip_running_stories
from resume_automation.core.validation import (
    group_client_assignments,
    recover_role_fields,
    verify_resume,
)


def record(*projects, **fields):
    return Resume(**{
        "candidate_name": "Taylor Example", "skills": {}, "education": [], "summary": [],
        "certifications": [], "achievements": [], "projects": list(projects), **fields,
    })


class PrimaryTests(unittest.TestCase):
    @patch.dict(os.environ, RESUME_STRICT_PRIMARY="on", API_KEY="primary", FALLBACK_API_KEY="unused")
    @patch("resume_automation.core.gateway.requests.post")
    def test_01_18_string_images_and_no_downgrade(self, post):
        for status in (422, 401):
            post.reset_mock()
            post.return_value = Mock(status_code=status)
            post.return_value.raise_for_status.side_effect = HTTPError()
            with self.assertRaises(HTTPError):
                request_json(("Text", [b"abc"]))
            post.assert_called_once()
            part = post.call_args.kwargs["json"]["messages"][1]["content"][1]
            self.assertEqual(part["image_url"], "data:image/jpeg;base64,YWJj")

    @patch("resume_automation.core.extractor.configured_llm")
    def test_02_repair_wire_formats_and_oversized_title(self, gateway):
        source = SimpleNamespace(text="Taylor Example\nAtlas", page_images=[])
        data = record(Project(client="Orbit", description="Atlas"))
        issues = ["Review projects.0.title: missing project title."]
        for reply in ({"projects.0.title": "Atlas"}, {"targets": {"projects.0.title": {"value": "Atlas"}}}):
            gateway.return_value.invoke.return_value = json.dumps(reply)
            proposed = request_repair(data, issues, source)
            self.assertEqual(proposed.projects[0].title, "Atlas")
            with self.assertRaisesRegex(ValueError, "Invalid project title"):
                verify_resume(proposed, source.text, baseline=data, flags=issues)
        self.assertEqual(data.projects[0].title, "")
        edit = gateway.return_value.invoke.call_args.kwargs["output_schema"]["$defs"]["RepairEdit"]
        self.assertFalse(edit["additionalProperties"])
        self.assertEqual(edit["properties"]["target"]["enum"], ["projects.0.title"])
        values = edit["properties"]["values"]
        self.assertEqual((values["minItems"], values["maxItems"], values["items"]["maxLength"]), (1, 1, 120))

    @patch("resume_automation.core.cache.request_repair", side_effect=ValueError("bad patch"))
    @patch("resume_automation.core.cache.request_resume")
    def test_18_failed_repair_cannot_populate_strict_cache(self, extract, repair):
        extract.return_value = record(Project(client="Orbit", description="Tested systems."))
        with TemporaryDirectory() as directory, patch.dict(
            os.environ, RESUME_CACHE_DIR=directory, RESUME_STRICT_PRIMARY="on", RESUME_REPAIR_PASS="on"
        ):
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "bad patch"):
                    cached_resume(".txt", b"Taylor Example\nOrbit\nTested systems.")
        self.assertEqual(repair.call_count, 2)

    @patch("resume_automation.core.cache.request_repair")
    @patch("resume_automation.core.cache.request_resume")
    def test_studio_keeps_verified_resume_after_invalid_project_title(self, extract, repair):
        extract.return_value = record(Project(client="Orbit", description="Tested systems."))

        def invalid_title(resume, issues, source):
            resume.projects[0].title = "Unsupported project title. " * 6
            return resume

        repair.side_effect = invalid_title
        with TemporaryDirectory() as directory, patch.dict(
            os.environ, RESUME_CACHE_DIR=directory, RESUME_STRICT_PRIMARY="off", RESUME_REPAIR_PASS="on"
        ):
            for _ in range(2):
                resume, issues = cached_resume(".txt", b"Taylor Example\nOrbit\nTested systems.", require_primary=True)
                self.assertEqual(resume.projects[0].title, "")
                self.assertIn("Repair failed (ValueError).", issues)
        extract.assert_called_once()
        repair.assert_called_once()


class ProjectTests(unittest.TestCase):
    def test_03_history_does_not_own_later_clients(self):
        projects = [Project(employer="Orbit", role="Engineer", client="Beacon")]
        group_client_assignments(projects, "Employment History\nOrbit - Engineer (Jan 2019 - Jan 2020)\n"
                                 "Work Experience\n- Other duties\nClient: Beacon\n")
        self.assertEqual(len(projects), 1)
        self.assertFalse(projects[0].sub_projects)
        self.assertFalse(projects[0].responsibilities)

    def test_04_title_disambiguates_client(self):
        child = Assignment(client="Orbit", title="North")
        parent = Project(title="Global", client="Orbit", sub_projects=[child])
        recover_role_fields([parent], "Client: Orbit\nTitle: Global\nResponsibilities:\n- Managed launch.\n"
                            "Client: Orbit\nTitle: North\nResponsibilities:\n- Ran checks.")
        self.assertEqual(parent.responsibilities, ["Managed launch."])
        self.assertEqual(child.responsibilities, ["Ran checks."])

    def test_08_superscripts_and_wraps(self):
        text = clean_text("Taylor Example\nClient: Orbit\nApril 5\nth\n, 2021 - 8\nth April 2022\n"
                          "Responsibilities:\n- Tested multiple\nsystems.\nSkills and Knowledge\n- Python")
        data = record(Project(client="Orbit", duration="April 5th, 2021 - 8th April 2022",
                              responsibilities=["Tested multiple systems."]))
        verify_resume(data, text)
        self.assertEqual(data.projects[0].duration, "Apr 2021 \u2013 Apr 2022")
        self.assertEqual(data.projects[0].responsibilities, ["Tested multiple systems."])

    def test_11_domain_and_labeled_client(self):
        data = record(Project(employer="orbit.com.au", role="Engineer"),
                      Project(title="Beacon-Ledger", responsibilities=["Tested reports."]))
        verify_resume(data, "Taylor Example\norbit.com.au\nEngineer\nName of the Project: Beacon-Ledger\nTested reports.")
        self.assertEqual(data.projects[0].employer, "orbit.com.au")
        self.assertEqual(data.projects[1].client, "Beacon")

    def test_12_city_does_not_duplicate_employer(self):
        data = record(Project(employer="Orbit", role="Test Analyst", duration="Jan 2020 - Dec 2021"))
        verify_resume(data, "Taylor Example\nPrevious Experiences\nTest Analyst - Orbit City, India Jan 2020 - Dec 2021")
        self.assertEqual(len(data.projects), 1)
        self.assertEqual(data.projects[0].employer, "Orbit")

    def test_16_empty_wrapper_and_distinct_assignments(self):
        data = record(Project(sub_projects=[
            Assignment(client="Orbit", description="Atlas is a ledger."),
            Assignment(client="Beacon", description="Compass is a portal."),
        ]))
        verify_resume(data, "Taylor Example\nOrbit\nAtlas is a ledger.\nBeacon\nCompass is a portal.")
        self.assertEqual([p.title for p in data.projects], ["Atlas", "Compass"])


class SectionTests(unittest.TestCase):
    def test_05_06_07_columns_fragments_numbers_and_awards(self):
        data = record(certifications=["Orbit Certified", "April"])
        verify_resume(data, "Taylor Example\nQualification and Certifications\n"
                      "BSc | Orbit Certified\nISTQB Certification | Cloud Certificate\n"
                      "Certifications\n1. Orbit Certified\nApril\nAccolades:\n- Won team award.")
        self.assertCountEqual(data.certifications, ["Orbit Certified", "ISTQB Certification", "Cloud Certificate"])
        self.assertEqual(data.education, ["BSc"])
        self.assertEqual(data.achievements, ["Won team award."])

    def test_09_17_private_block_and_contact_metadata(self):
        data = record(additional_info=["Taylor Reviewer", "Example - 0412345678", "Australian PR", "LinkedIn"],
                      summary=["Taylor Reviewer"])
        verify_resume(data, "Taylor Example\nAustralian PR\nLinkedIn\nReferences\nTaylor Reviewer\n"
                      "Example - 0412345678\nEducation\nBSc")
        self.assertFalse(data.summary)
        self.assertFalse(data.additional_info)
        self.assertEqual(data.education, ["BSc"])
        self.assertNotIn("0412345678", data.model_dump_json())

    def test_10_repeating_edges_keep_real_bullets(self):
        pages = ["RUNNING HEADER\nText\n\u2022 Tested systems.\nINTERNAL ONLY",
                 "RUNNING HEADER\nOther\n\u2022 Tested systems.\nINTERNAL ONLY"]
        strip_running_stories(pages)
        self.assertEqual(pages, ["Text\n\u2022 Tested systems.", "Other\n\u2022 Tested systems."])
        self.assertEqual(clean_text("BSc\nBanner Page 2 of 2"), "BSc")

    def test_13_14_section_boundaries(self):
        data = record(summary=["Designed tools."])
        verify_resume(data, "Taylor Example\nProfile Summary\nDesigned tools.\nCAREER SUMMARY\n"
                      "Senior Analyst\nEducation\nDegree University Year\nSSC\nBSc\nTraining & Certifications\n"
                      "Cloud Certificate")
        self.assertEqual(data.education, ["BSc"])
        self.assertEqual(data.summary, ["Designed tools."])
        self.assertEqual(data.certifications, ["Cloud Certificate"])

    def test_15_quoted_versions_and_wrapped_product(self):
        data = record(skills={"Tools": ["Widget 7.4", "8.2", "8.3.3", "JIRA", "Azure DevOps"]})
        verify_resume(data, "Taylor Example\nTechnical Skills\nTools: Widget 7.4, 8.2, 8.3.3, JIRA, Azure\nDevOps")
        self.assertCountEqual(data.skills["Tools"], ["Widget 7.4", "8.2", "8.3.3", "JIRA", "Azure DevOps"])

    def test_06_textbox_year_and_version(self):
        source = ("[Textbox] CERTIFICATIONS\n[Textbox] April\n[Textbox] 20\n[Textbox] 19\n"
                  "[Textbox] Example Certified\n[Textbox] 7\n[Textbox] .\n[Textbox] 4\n[Textbox] v")
        data = record(certifications=["April 2019 Example Certified 7.4v"])
        verify_resume(data, clean_text(source))
        self.assertEqual(data.certifications, ["April 2019 Example Certified 7.4v"])


class AttributionTests(unittest.TestCase):
    def test_shared_role_list_belongs_to_last_heading(self):
        data = record(*(Project(employer="Orbit", role=role, responsibilities=["Tested reports."])
                        for role in ("Lead", "Analyst")))
        verify_resume(data, "Taylor Example\nLead\nAnalyst\nOrbit\nTested reports.")
        self.assertEqual([p.responsibilities for p in data.projects], [[], ["Tested reports."]])

    def test_10_dated_employer_with_column_major_clients(self):
        from resume_automation.core.validation import verify_periods

        projects = [Project(employer="Orbit", client=client, duration=period) for client, period in (
            ("Beacon", "Jan 2024 - Present"), ("Orbit", "Jan 2022 - Dec 2023"),
        )]
        text = "\n".join(
            f"{p.duration}: Orbit\nClient:\nRole:\nKey Result Areas:\n{p.client}\nAnalyst\nReviewed plans."
            for p in projects
        )
        self.assertFalse(verify_periods(projects, text))
        self.assertEqual([p.duration for p in projects], ["Jan 2024 \u2013 Present", "Jan 2022 \u2013 Dec 2023"])

    def test_16_duplicate_role_captions_are_not_project_identities(self):
        data = record(Project(title="Testing Experience: (City)", role="Engineer", sub_projects=[
            Assignment(title="Engineer - City", description=f"Testing for {subject} in Retail for ABC.")
            for subject in ("Example Billing (EB)", "Example Ledger (EL)")
        ]))
        verify_resume(data, "Taylor Example\nTesting Experience: (City)\n- Engineer for 1 year on payments.\n"
                      "- Tested systems.\nProjects\nEngineer - City\nTesting for Example Billing (EB) in Retail for ABC.\n"
                      "Engineer - City\nTesting for Example Ledger (EL) in Retail for ABC.")
        project = data.projects[0]
        self.assertEqual(project.client, "ABC")
        self.assertEqual([c.title for c in project.sub_projects], ["Example Billing (EB)", "Example Ledger (EL)"])
        self.assertIn("Tested systems.", project.responsibilities)


@patch.dict(os.environ, API_KEY="primary", FALLBACK_API_KEY="backup", RESUME_STRICT_PRIMARY="off")
class GatewayRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.post = self.enterContext(patch("resume_automation.core.gateway.requests.post"))
        self.enterContext(patch("resume_automation.core.gateway.time.sleep"))

    @staticmethod
    def response(status, code=""):
        response = Response()
        response.status_code = status
        body = {"detail": {"error": code}} if status != 200 else {"choices": [{"message": {"content": "ok"}}]}
        response._content = json.dumps(body).encode()
        return response

    def test_primary_recovery(self):
        for failures, keys in [
            ([401], ["primary", "primary"]),
            ([401, 401], ["primary", "primary", "backup"]),
            ([429, 401], ["primary", "backup", "primary"]),
            ([401, 401, 401], ["primary", "primary", "backup", "primary"]),
        ]:
            with self.subTest(failures=failures):
                self.post.reset_mock()
                self.post.side_effect = [self.response(status) for status in [*failures, 200]]
                self.assertEqual(configured_llm().invoke("test"), "ok")
                self.assertEqual([call.kwargs["headers"]["X-API-KEY"] for call in self.post.call_args_list], keys)

    def test_backup_rejection_preserves_quota(self):
        self.post.side_effect = [self.response(429, "quota_exceeded"), self.response(401)]
        with self.assertRaises(GatewayQuotaError) as caught:
            configured_llm().invoke("test")
        self.assertEqual(caught.exception.response.status_code, 429)

    def test_expiration_requires_confirmation(self):
        self.post.return_value = self.response(401)
        with self.assertRaises(HTTPError):
            configured_llm().invoke("test")
        self.assertEqual(self.post.call_count, 4)
        self.post.reset_mock()
        self.post.return_value = self.response(401, "api_key_expired")
        with self.assertRaisesRegex(BatchError, "expiration"):
            configured_llm().invoke("test")
        self.assertEqual(self.post.call_count, 2)


class GatewayRegressionTests(unittest.TestCase):
    @patch.dict(os.environ, RESUME_STRICT_PRIMARY="on", API_KEY="primary")
    @patch("resume_automation.core.gateway.requests.post")
    def test_18_quota_rejection_terminates_without_retry(self, post):
        post.return_value.status_code = 429
        post.return_value.json.return_value = {"detail": {"error": "quota_exceeded"}}
        post.return_value.raise_for_status.side_effect = HTTPError()
        with self.assertRaises(HTTPError):
            request_json(("Text", [b"image"]))
        post.assert_called_once()

    @patch("resume_automation.core.extractor.configured_llm")
    def test_02_multiple_removals_are_checked_as_one_set(self, gateway):
        values = ["Teamwork", "Stakeholder communication"]
        data = record(skills={"Tools": ["Excel", *values]})
        source = SimpleNamespace(text="Taylor Example", page_images=[])
        issues = ["Review skills: possible cross-section content."]
        gateway.return_value.invoke.return_value = json.dumps(
            {"edits": [{"target": "skills", "values": [v]} for v in values]}
        )
        updated = request_repair(data, issues, source)
        self.assertEqual(updated.skills, {"Tools": ["Excel"]})
        self.assertEqual(len(data.skills["Tools"]), 3)

    def test_10_pdf_spacing_uses_positioned_characters(self):
        from resume_automation.core.sources import restore_pdf_spaces

        page = Mock()
        native = page.get_textpage.return_value
        text = "EXAMPLESYNTHETICNAME"
        native.count_chars.return_value = len(text)
        native.get_text_range.return_value = text
        boxes = []
        left = 0
        for i in range(len(text)):
            if i in (7, 16):
                left += 2
            boxes.append((left, 0, left + 7, 16))
            left += 7
        native.get_charbox.side_effect = boxes
        self.assertEqual(restore_pdf_spaces(page, text), "EXAMPLE SYNTHETIC NAME")
        native.close.assert_called_once()

    def test_06_implicit_certificates_are_not_version_fragments(self):
        data = record()
        verify_resume(data, "Taylor Example\nSummary\nCertified in Example Cloud, Orbit and Beacon.")
        self.assertEqual(data.certifications, ["Example Cloud", "Orbit", "Beacon"])
