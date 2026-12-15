import json
import os
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

import pypdfium2 as pdfium
from docx import Document
from langgraph.types import Command
from PIL import Image

from resume_automation.pipeline import build_graph
from resume_automation.studio.app import create_app
from resume_automation.studio.config import Settings
from resume_automation.studio.conversion import render_document
from resume_automation.studio.worker import process_slot
from resume_automation.template2.extraction import SourceDocument, extract_source
from resume_automation.template2.gateway import configured_llm
from resume_automation.template2.mapping import (
    AWARDS,
    CERTS,
    EDUCATION,
    JOBS,
    PROJECTS,
    SKILLS,
    SUMMARY,
    filename,
    map_resume,
    mask,
)
from resume_automation.template2.render import write_document
from resume_automation.template2.schema import CoforgeResumeSchema
from resume_automation.template2.source import read_evidence
from resume_automation.template2.sources import load_source
from resume_automation.template_registry import TEMPLATE_REGISTRY, get_template
from resume_automation_template1 import extraction as original_extraction
from resume_automation_template1.studio import conversion as original_conversion

from .test_pipeline import payload, router_json


def mapped(text):
    return map_resume(read_evidence(".txt", text.encode()))


class MappingTests(unittest.TestCase):
    def test_fresher_optional_sections_extras_privacy_and_grades(self):
        data = mapped(
            "Morgan Example\nSoftware Engineer\nPersonal email: me@example.org | +91 98765 43210\n"
            "Professional Summary\nCompleted a degree with distinction.\n"
            "Certifications\nTechnical Skills\nTools: Python, GitHub Actions\n"
            "Projects\nProject: Student Survey\nRole:\nCollected 10000000 records.\n"
            "Awards\nDean's List\nPublications\nArticle on sampling.\n"
            "Education\nBSc, 2020-2023, 9.1/10\nHigh school, 2019\nContact Information\n"
            "https://linkedin.com/in/private"
        )
        self.assertFalse(data.issues)
        self.assertEqual(list(data.sections), [SUMMARY, SKILLS, PROJECTS, AWARDS, "Publications", EDUCATION])
        self.assertEqual(filename(data), "Morgan Example - Software Engineer.docx")
        text = " ".join(i.text for items in data.sections.values() for i in items)
        for s in ("BSc", "High school", "10000000", "9.1/10", "GitHub Actions", "Student Survey"):
            self.assertIn(s, text)
        for s in ("98765", "example.org", "linkedin", "Role:"):
            self.assertNotIn(s, text)

    def test_independent_jobs_projects_chronology_and_partial_dates(self):
        data = mapped(
            "Jamie Smith\nEmployment\nAnalyst | Systems Ltd | May 2020 - Jun 2021\n"
            "Senior Analyst | Cloud Ltd | April 2022 - current\nProjects\n"
            "Project: Retail migration\nDuration: 5 years\n- Tested source counts.\n"
            "Project: Separate migration\nDuration: 2014–2017\n- Verified source counts.\n"
            "Project: Current migration\nDuration: 03/2025 - 03/2026\n- Audited load counts."
        )
        self.assertFalse(data.issues)
        self.assertEqual(
            [i.text for i in data.sections[JOBS] if i.kind == "title"], ["Senior Analyst", "Analyst"]
        )
        self.assertEqual(
            [i.text for i in data.sections[PROJECTS] if i.kind == "title"],
            ["Current migration", "Retail migration", "Separate migration"],
        )
        self.assertEqual(
            [(i.label, i.text) for i in data.sections[PROJECTS] if i.kind == "field"],
            [
                ("Duration", "Mar 2025 to Mar 2026"),
                ("Duration as supplied", "5 years"),
                ("Period as supplied", "2014 to 2017"),
            ],
        )
        self.assertEqual(filename(data), "Jamie Smith - Senior Analyst.docx")

    def test_review_ambiguous_dates_conflicting_periods_and_missing_identity(self):
        for raw in (
            "03/04/2020 - 05/06/2021",
            "Mar 2026 to Mar 2025",
            "2025-2019",
            "Jan 2020 to Mar 2021\nDuration: Jan 2020 to Apr 2021",
        ):
            with self.subTest(raw=raw):
                self.assertTrue(
                    mapped("Morgan Example\nProjects\nProject: Migration\nDuration: " + raw).issues
                )
        self.assertTrue(mapped("Education\nUniversity of Anywhere").issues)
        good = mapped("Morgan Example\nProjects\nProject: Migration\nDuration: 12/31/2020 to 15/04/2021")
        self.assertEqual(good.sections[PROJECTS][-1].text, "Dec 2020 to Apr 2021")

    def test_study_status_and_numbered_role(self):
        data = mapped(
            "Morgan Example\nL2 Support Engineer\nCertifications\n"
            "Cloud Fundamentals\nPursuing Cloud Professional\nEducation\nBSc"
        )
        self.assertEqual(data.sections[CERTS][0].text, "Cloud Fundamentals")
        self.assertEqual(data.sections["Training"][0].text, "Pursuing Cloud Professional")
        self.assertEqual(filename(data), "Morgan Example.docx")
        self.assertEqual(mask("T-MOBILE"), "T-MOBILE")
        self.assertEqual(mask("SQL, GitHub Actions"), "SQL, GitHub Actions")

    def test_searchable_pdf_with_blank_last_page_does_not_start_ocr(self):
        original = (Path(__file__).parent / "fixtures" / "layered-profile.pdf").read_bytes()
        extended = BytesIO()
        with pdfium.PdfDocument(original) as pdf:
            pdf.new_page(612, 792)
            pdf.save(extended)
        with patch("resume_automation.template2.sources.ocr") as recognize:
            source = load_source(".pdf", extended.getvalue())
            recognize.assert_not_called()
        self.assertEqual(source.text.strip(), load_source(".pdf", original).text.strip())
        self.assertEqual(source.warnings, [])

    def test_scan_routes_ocr_through_mapper(self):
        scan = BytesIO()
        sheet = Image.new("RGB", (100, 100), "white")
        sheet.paste("black", (5, 10, 80, 16))
        sheet.save(scan, format="PDF", save_all=True, append_images=[sheet])
        with patch("resume_automation.studio.sources.ocr", side_effect=[
            "Morgan Example\nProjects\nProject: One\n- Tested releases.",
            "Project: Two\n- Tested releases.",
        ]):
            scanned = map_resume(read_evidence(".pdf", scan.getvalue()))
        self.assertFalse(scanned.issues)
        self.assertEqual(sum(i.text == "Tested releases." for i in scanned.sections[PROJECTS]), 2)
        image = BytesIO()
        Image.new("RGB", (100, 100), "white").save(image, format="PNG")
        with patch("resume_automation.studio.sources.ocr", return_value="Morgan Example\nEducation\nBSc"):
            data = map_resume(read_evidence(".png", image.getvalue()))
        self.assertEqual(list(data.sections), [EDUCATION])
        self.assertEqual(filename(data), "Morgan Example.docx")

    def test_word_tables_cells_and_source_provenance(self):
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "Morgan Example"
        doc.add_heading("Experience", level=1)
        table = doc.add_table(rows=0, cols=3)
        for row in [
            ("Role", "Company", "Period"),
            ("Analyst", "First Ltd", "Jan 2020 – Feb 2021"),
            ("Senior Analyst", "Second Ltd", "Mar 2021 - Present"),
        ]:
            for cell, text in zip(table.add_row().cells, row):
                cell.text = text
        doc.add_heading("Presentations", level=1)
        table = doc.add_table(rows=0, cols=3)
        for row in [("Talk", "Venue", "Year"), ("Sampling", "", "2021")]:
            for cell, text in zip(table.add_row().cells, row):
                cell.text = text
        payload = BytesIO()
        doc.save(payload)
        records = read_evidence(".docx", payload.getvalue())
        data = map_resume(records)
        self.assertFalse(data.issues)
        self.assertEqual(set(data.ledger), {r.ref for r in records})
        self.assertEqual(
            [i.text for i in data.sections[JOBS] if i.kind == "title"], ["Senior Analyst", "Analyst"]
        )
        self.assertEqual(data.sections["Presentations"][0].rows[1], ["Sampling", "", "2021"])


class PublicationTests(unittest.TestCase):
    @patch.dict(os.environ, {"API_KEY": "shared", "FALLBACK_API_KEY": "shared-backup",
                             "TEMPLATE2_API_KEY": "old", "TEMPLATE2_FALLBACK_API_KEY": "old-backup"})
    def test_gateway_uses_shared_credentials(self):
        llm = configured_llm()
        self.assertEqual(llm.api_key.get_secret_value(), "shared")
        self.assertEqual(llm.fallback_api_key.get_secret_value(), "shared-backup")

    def assert_studio_extraction_matches_template_one(self, suffix, content, gateway):
        common_projects = original_extraction.schema["$defs"]["ProjectBlock"]["properties"]
        response = gateway.return_value
        if not isinstance(response, str):
            self.fail("Supply a structured gateway response before comparing the templates.")

        original = json.loads(response)
        original["projects"] = [
            {field: project[field] for field in common_projects if field in project}
            for project in original["projects"]
        ]
        with (
            TemporaryDirectory() as tmp,
            patch.object(original_extraction, "call_coforge_ai_studio", return_value=json.dumps(original)) as ai,
            patch.object(original_extraction, "request_captions", return_value=[]),
            patch("resume_automation.template2.extraction.request_captions", return_value=[]),
            patch.object(original_conversion, "populate_coforge_document",
                         wraps=original_conversion.populate_coforge_document) as original_writer,
            patch("resume_automation.template2.render.write_document", wraps=write_document) as writer,
        ):
            original_document, original_warnings = original_conversion.render_document(
                suffix, content, Path(tmp) / "original", get_template("template1").master,
            )
            document, warnings = render_document(suffix, content, Path(tmp) / "universal", template_id="template2")
            self.assertTrue(original_document.is_file())
            self.assertTrue(document.is_file())
            self.assertEqual(gateway.call_args_list, ai.call_args_list)
            self.assertEqual(warnings, original_warnings)
            expected = original_writer.call_args.args[0].model_dump()
            actual = writer.call_args.args[0].model_dump(exclude={"employment_history"})
            actual["projects"] = [
                {field: project[field] for field in common_projects}
                for project in actual["projects"]
            ]
            self.assertEqual(actual, expected)
            self.assertEqual(writer.call_args.kwargs["additional_details"],
                             original_writer.call_args.kwargs["additional_details"])

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_studio_matches_template_one_across_all_resume_sections(self, gateway):
        source = (
            "Test Candidate\ncandidate@example.org\n555-0102\nTotal Experience: 8 years\n"
            "Profile Summary\n- Builds tools.\n- Maintains services.\n"
            "Technical Skills\nLanguages: Python, SQL\n"
            "Certifications\n- Certificate A\n- Certificate B\n"
            "Education\n- Bachelor of Science\n- High School\n"
            "Achievements\n- Won the delivery award.\n"
            "Project: Warehouse Migration\nClient: Org 3\nRole: Engineer\n"
            "Duration: January 2023 to March 2023\nProject Overview: Reviewed data.\n"
            "Responsibilities\n- Checked records.\n- Fixed defects."
        )
        data = payload()
        data["projects"] = [dict(data["projects"][0], project_title="Warehouse Migration")]
        data.update(total_experience=["8 years"], education=["High School"])
        gateway.return_value = router_json(data)
        self.assert_studio_extraction_matches_template_one(".txt", source.encode(), gateway)

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_project_keeps_its_dated_role_header_above_the_title(self, gateway):
        source = (
            "Test Candidate\nProfessional Experience\n"
            "Senior Engineer, Example Systems | Remote | Jan 2023 - Present\n"
            "Project: Claims Portal\nResponsibilities:\n- Validated claims.\n"
            "Analyst, Example Bank | Remote | Jan 2020 - Dec 2022\n"
            "Project: Billing Portal\nResponsibilities:\n- Reviewed bills.\n"
        )
        projects = [
            dict(project_title=title, organization_name=organization, role=role, duration="",
                 description="", descriptive_title=False, responsibilities=[duty])
            for title, organization, role, duty in (
                ("Claims Portal", "Example Systems", "Senior Engineer", "Validated claims."),
                ("Billing Portal", "Example Bank", "Analyst", "Reviewed bills."),
            )
        ]
        gateway.return_value = router_json(dict(
            payload(), projects=projects, email=None, phone=None, technical_skills={},
            profile_summary=[], certifications=[],
        ))
        with TemporaryDirectory() as tmp:
            word, _ = render_document(".txt", source.encode(), Path(tmp), template_id="template2")
            lines = [p.text for p in Document(word).paragraphs]
        self.assertEqual(gateway.call_count, 1)
        for number, project in enumerate(projects, 1):
            start = lines.index(f"Project {number}: {project['project_title']}")
            self.assertIn(f"Client: {project['organization_name']}", lines[start:start + 7])
            self.assertIn(f"Role: {project['role']}", lines[start:start + 7])
            self.assertIn(project["responsibilities"][0], lines[start:start + 10])

    def test_studio_uses_template_one_education_recovery_for_table_rows(self):
        doc = Document()
        doc.add_paragraph("Taylor Example")
        doc.add_heading("Academic Qualifications")
        table = doc.add_table(rows=0, cols=3)
        rows = [("Qualification", "Institution", "Year"), ("BSc", "First University", "2019"),
                ("MSc", "Second University", "2022")]
        for row in rows:
            for cell, value in zip(table.add_row().cells, row):
                cell.text = value
        expected = [" | ".join(row) for row in rows[1:]]
        source = BytesIO()
        doc.save(source)
        model = dict(payload(), full_name="Taylor Example", projects=[], email=None, phone=None,
                     certifications=[], technical_skills={}, profile_summary=[], education=[" | ".join(expected)])
        with patch("resume_automation.template2.extraction.call_coforge_ai_studio",
                   return_value=router_json(model)) as gateway:
            self.assert_studio_extraction_matches_template_one(".docx", source.getvalue(), gateway)

    def test_source_only_education_keeps_continuations_with_each_qualification(self):
        first = "B.Tech – Electronics & Communication Engineering (ECE): Example College, Ongole"
        second = "Master of Science in Computing"
        rows = [first + " |", "2017–2021 | 8.583 CGPA", second, "Example University",
                "2021–2023", "GPA: 3.8/4", "Class XII", "2015–2017 | 92%"]
        doc = Document()
        for line in ["Taylor Example", "Education", *rows]:
            doc.add_paragraph(line)
        source = BytesIO()
        doc.save(source)
        expected = [first + " | 2017–2021 | 8.583 CGPA",
                    second + " | Example University | 2021–2023 | GPA: 3.8/4"]
        with TemporaryDirectory() as tmp:
            path, _ = render_document(".docx", source.getvalue(), Path(tmp), template_id="template2", source_only=True)
            paragraphs = Document(path).paragraphs
            self.assertEqual([p.text for p in paragraphs], ["Education:", *expected])
            self.assertEqual([p.style.name for p in paragraphs[1:]], ["Coforge Bullet"] * 2)

    def test_numbered_clients_keep_modules_with_their_engagement_and_in_skills(self):
        source = ("Taylor Example\nTechnical Skills\nERP Modules: MM\nProject Experience\n"
                  "Test Manager | Example Systems\n#1 Client – First Ltd | Module – SAP MM, SAP SD\n"
                  "Jan 2022 to Mar 2023\n- Reviewed inventory.\n"
                  "Test Lead | Another Company\n#2 Client – {Second Ltd} I Module – SAP S4 Hana MM\n"
                  "Apr 2023 to May 2024\n- Verified reports using HP Quality Center (ALM) and logged defects.")
        with TemporaryDirectory() as tmp:
            path, _ = render_document(".txt", source.encode(), Path(tmp), template_id="template2", source_only=True)
            paragraphs = [p.text for p in Document(path).paragraphs]
            start = paragraphs.index("TECHNICAL SKILLS") + 1
            end = paragraphs.index("Project Details:", start)
            self.assertCountEqual(paragraphs[start:end], [
                "Modules & Products: SAP S4 Hana MM, SAP SD", "Tools & Technologies: HP Quality Center (ALM)",
            ])
            self.assertEqual([p for p in paragraphs if p.startswith("Client:")],
                             ["Client: Second Ltd", "Client: First Ltd"])

    def test_source_only_recovers_each_numbered_client_project(self):
        doc = Document()
        doc.add_paragraph("Test Candidate")
        doc.add_heading("Project Experience", level=1)
        for number, qualifier, period, duty in (
            (1, "SAP Upgrade Testing", "May 2025 to Aug 2025", "Verified upgrade compatibility."),
            (2, "Retail and Manufacturing", "Apr 2024 to Nov 2024", "Tested order processing."),
            (3, "Retail and Manufacturing", "Jun 2021 to Dec 2022", "Reviewed warehouse inventory."),
        ):
            doc.add_heading("Test Manager | Example Systems", level=5)
            doc.add_paragraph(f"#{number} Client – {{Example Client/{qualifier}}} | Module – SAP SD")
            doc.add_paragraph(period)
            doc.add_paragraph(duty, style="List Bullet")
        doc.add_paragraph("Project: Standalone Audit")
        doc.add_paragraph("Client: Independent Client")
        doc.add_paragraph("Responsibilities:")
        doc.add_paragraph("Reviewed warehouse inventory.", style="List Bullet")
        source = BytesIO()
        doc.save(source)
        with TemporaryDirectory() as tmp:
            word, _ = render_document(".docx", source.getvalue(), Path(tmp), template_id="template2", source_only=True)
            lines = [p.text for p in Document(word).paragraphs]
        self.assertEqual(lines.count("Client: Example Client"), 3)
        self.assertIn("Project 1: SAP Upgrade Testing", lines)
        self.assertIn("Project 4: Standalone Audit", lines)
        for number, (period, duty) in enumerate((
            ("May 2025 – Aug 2025", "Verified upgrade compatibility."),
            ("Apr 2024 – Nov 2024", "Tested order processing."),
            ("Jun 2021 – Dec 2022", "Reviewed warehouse inventory."),
        ), 1):
            start = next(i for i, line in enumerate(lines) if line.startswith(f"Project {number}:"))
            self.assertIn("Duration: " + period, lines[start:start + 10])
            self.assertIn(duty, lines[start:start + 10])
        self.assertEqual(lines.count("Reviewed warehouse inventory."), 2)

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_structured_conversion_formats_template_one_project_fields(self, gateway):
        source = (
            "Test Candidate\nProject Experience\nProject: Inventory Audit\n"
            "Client: Northwind\nRole: Analyst\nDuration: January 2021 to March 2022\n"
            "Overview: Reconciled monthly inventory.\nMy Responsibilities:\n- Checked reconciliation reports.\n"
            "Client: Contoso\nEmployer: Delivery Systems\nRole: Test Manager\n"
            "Duration: April 2024 to Present\nProject Description: An upgrade to the retail platform.\n"
            "My Responsibilities:\n- Verified upgrade compatibility.\n- Tested order processing.\n"
            "Education\n- Bachelor of Science"
        )
        model = dict(payload(), projects=[
            dict(organization_name="Northwind", project_title="Inventory Audit", descriptive_title=False,
                 role="Analyst", duration="", description="", responsibilities=[]),
            dict(organization_name="Contoso", project_title="Retail Upgrade Testing", descriptive_title=True,
                 role="Test Manager", duration="", description="", responsibilities=["Verified upgrade compatibility."]),
        ])
        gateway.return_value = router_json(model)
        self.assert_studio_extraction_matches_template_one(".txt", source.encode(), gateway)

        with TemporaryDirectory() as tmp:
            word, _ = render_document(".txt", source.encode(), Path(tmp), template_id="template2")
            lines = [p.text for p in Document(word).paragraphs]
        self.assertEqual(lines[lines.index("Project Details:"):lines.index("Education:")], [
            "Project Details:", "Project 1: Retail Upgrade Testing", "Client: Contoso",
            "Duration: Apr 2024 – Present", "Role: Test Manager",
            "Project Description: An upgrade to the retail platform.", "Key Contributions:",
            "Verified upgrade compatibility.", "Tested order processing.",
            "Project 2: Inventory Audit", "Client: Northwind", "Duration: Jan 2021 – Mar 2022",
            "Role: Analyst", "Project Description: Reconciled monthly inventory.", "Key Contributions:",
            "Checked reconciliation reports.",
        ])

    def test_skills_from_separate_lists_project_fields_tables_and_prose(self):
        source = ("Taylor Example\nProfile Summary\nAutomated imports using DuckDB and Polars.\n"
                  "Key Responsibilities\nTest Management Tools | Zephyr, Jira.\n"
                  "Key Skills & Tools\n- Playwright, JIRA.\n- ERP Modules knowledge: Billing, Inventory.\n"
                  "- Experience with Public Cloud (Service A) or Private Cloud (Service B).\n"
                  "- Understanding of iterative delivery methodology.\n- Strong analytical, coordination, and communication skills.\n"
                  "Technical Skills\nProgramming Languages | Databases\nGo | PostgreSQL\n"
                  "Project Experience\nClient: Example Company | Module – Treasury, Billing.\n"
                  "Client | Second Company | Build Tools | Gradle\n"
                  "- Executed user acceptance testing (UAT).\n- Maintained the Arrow connector.\n"
                  "Interpersonal Skills\nPublic speaking")
        with TemporaryDirectory() as tmp:
            document, _ = render_document(".txt", source.encode(), Path(tmp), template_id="template2",
                                          source_only=True)
            lines = [p.text for p in Document(document).paragraphs]
            start = lines.index("TECHNICAL SKILLS") + 1
            end = lines.index("Project Details:", start)
            self.assertCountEqual(lines[start:end], [
                "Test Management Tools: Zephyr, Jira", "Tools & Technologies: Playwright, DuckDB, Polars",
                "Modules & Products: Billing, Inventory, Treasury",
                "Platforms: Public Cloud (Service A), Private Cloud (Service B)",
                "Methodologies & Frameworks: iterative delivery methodology",
                "Programming Languages: Go", "Databases: PostgreSQL", "Build Tools: Gradle",
                "Testing Methods: user acceptance testing (UAT)",
            ])

    def test_plain_text_summary_joins_wraps_and_preserves_sentence_boundaries(self):
        source = ("Morgan Blake\nProfile Summary\nBuilds integrations for\nBanking Operations"
                  "\n\nSupports releases\n- Reviews changes across\nmultiple teams"
                  "\nCertifications\nSystems Certificate")
        with TemporaryDirectory() as tmp:
            path, _ = render_document(".txt", source.encode(), Path(tmp), template_id="template2", source_only=True)
            lines = [p.text for p in Document(path).paragraphs]
        self.assertEqual(lines, ["Professional Summary:", "Builds integrations for Banking Operations",
                                 "Supports releases", "Reviews changes across multiple teams",
                                 "CERTIFICATIONS", "Systems Certificate"])

    def test_summary_list_formats_and_sentences_render_as_word_bullets(self):
        data = dict(payload(), profile_summary=[
            "Career Objective", "Professional Summary: Builds tools. Tests APIs.", "Sr.",
            "Worked as a Sr.", "Performance Lead.",
            "1) Builds Connect-REST\nintegrations\n2. Reviews releases.", "• Supports Pega 8.3 • Mentors developers",
        ], total_experience="5 years")
        layout = get_template("template2")
        with TemporaryDirectory() as tmp:
            doc = Document(layout.write(CoforgeResumeSchema.model_validate(data), Path(tmp)))
        lines = [p.text for p in doc.paragraphs]
        end = lines.index("CERTIFICATIONS")
        self.assertEqual(lines[:end], ["Professional Summary:", "Builds tools.", "Tests APIs.",
                                      "Worked as a Sr. Performance Lead.", "Builds Connect-REST integrations",
                                      "Reviews releases.", "Supports Pega 8.3", "Mentors developers"])
        for paragraph in doc.paragraphs[1:end]:
            self.assertTrue(paragraph._p.xpath("./w:pPr/w:numPr/w:numId"))
            self.assertFalse(paragraph._p.xpath(".//w:br"))

    def test_unheaded_intro_and_unpunctuated_word_paragraphs(self):
        from resume_automation.template2.preparation import prepare_resume

        intro = ("Morgan Blake\nTechnical Lead\nBuilds integrations for\nbanking teams. Tests releases.\n"
                 "- Maintains APIs\n- Reviews changes\nSkills\nTools: Jira")
        resume, _, _ = prepare_resume(load_source(".txt", intro.encode(), preserve_layout=True), None)
        self.assertEqual(resume.profile_summary, ["Builds integrations for banking teams.", "Tests releases.",
                                                  "Maintains APIs", "Reviews changes"])

        doc = Document()
        for line in ("Morgan Blake", "Career Objective", "Builds tools for\nbanking teams", "Reviews releases",
                     "Tools: Jira, Rally"):
            doc.add_paragraph(line)
        upload = BytesIO()
        doc.save(upload)
        source = load_source(".docx", upload.getvalue(), preserve_layout=True)
        # Source-only extraction follows the Word paragraph order.
        extracted = dict(payload(), full_name="Morgan Blake", profile_summary=["Reviews releases", "Builds tools for banking teams"],
                         projects=[], technical_skills={}, email=None, phone=None, certifications=[])
        resume, _, _ = prepare_resume(source, None)
        self.assertEqual(resume.profile_summary, ["Builds tools for banking teams", "Reviews releases"])
        resume, _, _ = prepare_resume(source, lambda _: extracted)
        self.assertEqual(resume.profile_summary, extracted["profile_summary"])

    def test_layered_pdf_keeps_identity_profile_and_other_sections_in_reading_order(self):
        # This PDF paints its name and role last, with tracked capitals and a wrapped introduction.
        source = (Path(__file__).parent / "fixtures/layered-profile.pdf").read_bytes()
        summary = ["Focused on building accessible applications and improving services for banking teams.",
                   "Designed reusable workflows for finance teams.", "Maintained Connect-REST integrations."]
        certs = ["Systems Certificate", "Platform Certificate"]
        projects = [dict(organization_name=employer, employer=employer, role=role, duration=period,
                         project_title="", description="", descriptive_title=False, responsibilities=[])
                    for employer, role, period in [("Example Bank", "Associate Consultant", "Jan 2023 - Present"),
                                                   ("Example Systems", "Developer", "Jan 2021 - Dec 2022")]]
        data = dict(payload(), full_name="Morgan Blake", projects=projects, email=None, phone=None,
                    profile_summary=summary, certifications=certs, technical_skills={"Integrations": ["Connect-REST"]},
                    achievements=["Won the delivery award."], education=["Bachelor of Science"])
        wrong = dict(data, full_name="banking teams.", profile_summary=[*summary, "Tools: Jira, SQL"],
                     education=[*certs, "Bachelor of Science"], achievements=["Systems Certificate"])
        with TemporaryDirectory() as tmp:
            path, _ = render_document(".pdf", source, Path(tmp), template_id="template2", source_only=True)
            doc = Document(path)
            self.assertEqual(doc.core_properties.title.casefold(), "morgan blake")
            lines = [p.text for p in doc.paragraphs]
            self.assertEqual(lines[:lines.index("TECHNICAL SKILLS")],
                             ["Professional Summary:", *summary, "CERTIFICATIONS", *certs])
            for paragraph in doc.paragraphs[1:1 + len(summary)]:
                self.assertTrue(paragraph._p.xpath("./w:pPr/w:numPr/w:numId"))
            self.assertIn("Core Competencies: Case management, Workflow automation", lines)
            self.assertEqual(lines[lines.index("Project Details:"):], [
                "Project Details:", "Project 1: ", "Client: Example Bank", "Duration: Jan 2023 – Present",
                "Role: Associate Consultant", "Project Description: ", "Key Contributions:",
                "Reviewed the release checklist.",
                "Project 2: ", "Client: Example Systems", "Duration: Jan 2021 – Dec 2022",
                "Role: Developer", "Project Description: ", "Key Contributions:", "Built the integration.",
                "KEY ACHIEVEMENTS", "Won the delivery award.",
                "Education:", "Bachelor of Science"])
        with patch("resume_automation.template2.extraction.call_coforge_ai_studio",
                   return_value=router_json(wrong)) as gateway:
            self.assert_studio_extraction_matches_template_one(".pdf", source, gateway)

    def test_word_section_boundaries_in_gateway_and_source_recovery(self):
        doc = Document()
        doc.add_paragraph("Morgan Example")
        doc.add_paragraph("Technical Lead | Developer")
        doc.add_paragraph("Contact: +91 9876543210")
        doc.add_paragraph("Profile Summary")
        doc.add_paragraph("Develops reliable applications.")
        doc.add_paragraph("Skills")
        skills = doc.add_table(rows=1, cols=2)
        skills.cell(0, 0).text = "Requirement Management Tools\n"
        skills.cell(0, 1).text = "Jira, Rally"
        doc.add_paragraph("Certifications")
        certs = doc.add_table(rows=0, cols=2)
        for date, credential in (("Jan 2022", "Certificate A"), ("Apr 2023", "Certificate B")):
            left, right = certs.add_row().cells
            left.text, right.text = date, credential

        projects = doc.add_table(rows=0, cols=4)
        project_data = []
        for title, role, period in (("Billing", "Senior Developer", "May 2023 - Present"),
                                    ("Claims", "Developer", "Jan 2022 - Apr 2023")):
            heading = projects.add_row().cells
            heading[0].merge(heading[-1]).text = "Name of the Project: " + title
            for values in (("Duration", period, "Role", role), ("Project Type", "Upgrade", "Technology", "SQL")):
                for cell, value in zip(projects.add_row().cells, values):
                    cell.text = value
            for label, value in (("Project Overview\n", title + " overview."),
                                 ("My Responsibilities", "Built " + title + ".\nTested " + title + ".")):
                left, middle, right, end = projects.add_row().cells
                left.merge(middle).text = label
                right.merge(end).text = value
            project_data.append(dict(project_title=title, role=role, duration=period, organization_name="",
                                     description="", descriptive_title=False, responsibilities=[]))
        doc.add_paragraph("Education")
        doc.add_paragraph("Bachelor of Science")
        upload = BytesIO()
        doc.save(upload)
        data = dict(payload(), full_name="Morgan Example", email=None, phone=None, projects=project_data,
                    technical_skills={"Databases": ["SQL"]},
                    certifications=["Jan 2022 | Certificate A", "Apr 2023 | Certificate B"],
                    profile_summary=["Develops reliable applications."], education=["Bachelor of Science"])
        wrong = dict(data, profile_summary=["Technical Lead | Developer", *data["profile_summary"]],
                     certifications=[data["certifications"][0], "Name of the Project: Billing"],
                     projects=[dict(project, organization_name="Duration") for project in project_data])
        with TemporaryDirectory() as tmp:
            path, _ = render_document(".docx", upload.getvalue(), Path(tmp),
                                      template_id="template2", source_only=True)
            lines = [p.text for p in Document(path).paragraphs]
            self.assertEqual(lines[:lines.index("TECHNICAL SKILLS")],
                             ["Professional Summary:", *data["profile_summary"], "CERTIFICATIONS",
                              *data["certifications"]])
            self.assertIn("Requirement Management Tools: Jira, Rally", lines)
            self.assertEqual(lines[-2:], ["Education:", "Bachelor of Science"])
            for number, project in enumerate(project_data, 1):
                title = project["project_title"]
                start = lines.index(f"Project {number}: {title}")
                end = next(i for i in range(start + 1, len(lines))
                           if lines[i].startswith("Project 2:") or lines[i] == "Education:")
                block = lines[start:end]
                period = project["duration"].replace(" - ", " – ")
                self.assertEqual(block, [
                    f"Project {number}: {title}", "Client: ", f"Duration: {period}", f"Role: {project['role']}",
                    f"Project Description: {title} overview.", "Key Contributions:", f"Built {title}.", f"Tested {title}.",
                ])
        with patch("resume_automation.template2.extraction.call_coforge_ai_studio",
                   return_value=router_json(wrong)) as gateway:
            self.assert_studio_extraction_matches_template_one(".docx", upload.getvalue(), gateway)

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_studio_matches_template_one_warning_policy_for_unverified_summary(self, gateway):
        source = b"Test Candidate\nProfessional Summary\nBuilds tools.\n"
        data = dict(payload(), email=None, phone=None, certifications=[], technical_skills={}, projects=[])
        gateway.return_value = router_json(dict(data, profile_summary=["Invented claim."]))
        self.assert_studio_extraction_matches_template_one(".txt", source, gateway)

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_combined_domain_never_blocks_or_contaminates_template_two(self, gateway):
        description = "Bank Data Services exchanged Anti Money Laundering (AML) reports."
        duty = "Checked AML/CTF obligations and AUSTRAC/Regulatory requirements."
        composite = "Bank Data Services; Anti Money Laundering (AML); AML/CTF; AUSTRAC/Regulatory"
        source = (f"Test Candidate\nProject 1: Bank Reports\nRole: Analyst\n"
                  f"Project Description: {description}\nResponsibilities:\n- {duty}\n"
                  "Project 2: Claims Review\nRole: Engineer\nDomain: Insurance")
        projects = [
            dict(project_title="Bank Reports", organization_name="", role="Analyst", description="",
                 duration="", descriptive_title=False, domain=composite, responsibilities=[duty]),
            dict(project_title="Claims Review", organization_name="", role="Engineer", description="",
                 duration="", descriptive_title=False, domain="Insurance", responsibilities=[]),
        ]
        gateway.return_value = router_json(dict(payload(), projects=projects, email=None, phone=None,
                                               profile_summary=[], certifications=[], technical_skills={}))
        with TemporaryDirectory() as tmp:
            path, _ = render_document(".txt", source.encode(), Path(tmp), template_id="template2")
            text = "\n".join(Document(path).element.body.xpath(".//w:t/text()"))
            self.assertIn(description, text)
            self.assertIn(duty, text)
            self.assertNotIn(composite, text)
            self.assertNotIn("Domain:", text)
        self.assertEqual(gateway.call_count, 1)

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_studio_matches_template_one_for_dated_roles_and_skills(self, gateway):
        doc = Document()
        for line in ("Taylor Example", "Load, performance, and scalability testing.", "REST and SOAP API testing.",
                     "Functional, system, integration, regression, sanity, and UAT testing.",
                     "Experience", "Example Company | Kochi", "Promoted to Principal Engineer.",
                     "Principal Engineer | Mar 2026 – Sep 2026", "Led quality engineering.",
                     "Senior Engineer | May 2023 – Feb 2026", "Reviewed automation",
                     "code with the team."):
            doc.add_paragraph(line, style="List Bullet" if line.startswith(("Led ", "Reviewed ", "code ")) else None)
        source = BytesIO()
        doc.save(source)
        projects = [dict(organization_name="Example Company", employer="Example Company", location="Kochi",
                         project_title="", role=role, duration="", description="", descriptive_title=False,
                         responsibilities=[duty]) for role, duty in (
                             ("Senior Engineer", "Reviewed automation code with the team."),
                             ("Principal Engineer", "Led quality engineering."),
                         )]
        data = dict(payload(), full_name="Taylor Example", projects=projects, email=None, phone=None,
                    profile_summary=[], certifications=[], technical_skills={
                        "QA": ["Load testing", "system testing", "sanity testing", "REST API testing", "InventedTool"]})
        gateway.return_value = router_json(data)
        self.assert_studio_extraction_matches_template_one(".docx", source.getvalue(), gateway)

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_studio_matches_template_one_for_projects_under_a_dated_role(self, gateway):
        source = ("Taylor Example\nEngineer | Provider | Jan 2020 – Dec 2022\n- Client: Shop Ltd\n"
                  "Projects:\n- Billing – Replace the ledger\n- Claims – Migrate old records\n"
                  "Responsibilities:\n- Tested billing and claims.\nAnalyst | Provider | Jan 2019 – Dec 2019\n"
                  "- Client: Shop Ltd\nProjects:\n- Retail – Analyse invoices\nResponsibilities:\n"
                  "- Analysed retail invoices.")
        projects = [dict(organization_name="Shop Ltd", client="Shop Ltd", employer="Provider",
                         project_title=name, role=role, duration="Jan 2020 – Dec 2022", description="",
                         descriptive_title=False, responsibilities=[])
                    for name, role in (("Billing", "Engineer"), ("Claims", "Engineer"), ("Retail", "Analyst"))]
        gateway.return_value = router_json(dict(payload(), full_name="Taylor Example", projects=projects,
                                                email=None, phone=None, certifications=[], profile_summary=[],
                                                technical_skills={}))
        self.assert_studio_extraction_matches_template_one(".txt", source.encode(), gateway)

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_studio_matches_template_one_for_repeated_client_and_year_only_dates(self, gateway):
        source = ("Taylor Example\nExample Bank\nProject: First | Role: Test Lead\nDuration: Year 2019-2020\n"
                  "Project Responsibilities:\n- Built the first suite.\nExample Bank\n"
                  "Project: Second | Role: Test Lead\nDuration: Year 2023- 2026\n"
                  "Project Responsibilities:\n- Built the second suite.")
        projects = [dict(organization_name="Example Bank", client="Example Bank", project_title=name,
                         role="Test Lead", duration="", description="", descriptive_title=False,
                         responsibilities=[]) for name in ("First", "Second")]
        gateway.return_value = router_json(dict(payload(), full_name="Taylor Example", projects=projects,
                                                email=None, phone=None, certifications=[], profile_summary=[],
                                                technical_skills={}))
        self.assert_studio_extraction_matches_template_one(".txt", source.encode(), gateway)

    def test_project_summary_prefers_detail_and_keeps_distinct_assignments(self):
        from resume_automation.template2.preparation import prepare_resume

        text = """Test Candidate
Project Summary
Project 1: Claims Portal (Jan 2024 - Present)
Project Details
Project: Claims Portal
Duration: January 2024 to Till Date
Client: Example Bank
Project Description: Processes claims.
Responsibilities:
- Tested claims.
Additional Projects
Project: Claims Portal Jan 2020 - Sep 2020
Project: Billing Jan 2020 - Sep 2020"""
        summary = dict(project_title="Claims Portal", duration="Jan 2024 - Present",
                       organization_name="", role="", responsibilities=[])
        detail = dict(summary, organization_name="Example Bank", description="Processes claims.",
                      responsibilities=["Tested claims."])
        for extractor in (None, lambda _: dict(payload(), projects=[summary, detail]),
                          lambda _: dict(payload(), projects=[detail, summary])):
            with self.subTest(extractor=extractor):
                resume, _, _ = prepare_resume(SourceDocument(text, [], text), extractor)
                self.assertEqual([p.project_title for p in resume.projects],
                                 ["Claims Portal", "Claims Portal", "Billing"])
                self.assertEqual(resume.projects[0].description, "Processes claims.")
                self.assertEqual(resume.projects[0].responsibilities, ["Tested claims."])
                self.assertEqual(resume.projects[1].duration, "Jan 2020 - Sep 2020")

    def test_source_only_employment_summary_keeps_unrelated_work(self):
        from resume_automation.template2.preparation import prepare_source_only

        text = """Test Candidate
Employment Summary
Test Analyst Jan 2022 - Jun 2023
Example Bank (via Provider), Sydney
Engineer Jan 2019 - Dec 2020
Example Bank, Sydney
Consultant Jan 2022 - Jun 2023
Other Company, London
Projects Undertaken:
Project 1: Audit Jan 2023 - Jun 2023
Organisation: Example Bank
- Assisted the lead developer.
Project 2: Reports Jan 2022 - Dec 2022
Organisation: Example Bank
- Tested reporting."""
        resume, _, _ = prepare_source_only(SourceDocument(text, []))
        self.assertEqual([(p.project_title, p.role) for p in resume.projects], [
            ("", "Engineer"), ("", "Consultant"), ("Audit", "Test Analyst"), ("Reports", "Test Analyst"),
        ])
        self.assertEqual(resume.projects[2].responsibilities, ["Assisted the lead developer."])

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_studio_matches_template_one_for_numbered_projects(self, gateway):
        from resume_automation.template2.extraction import _repair_pdf_bullet_wraps

        raw = ("Taylor Example\nEmployment History\nProvider | Jan 2020 - Present\n"
               "PROJECT 1 – Older\nOrganization: Provider\nRole: Engineer\nDuration: Jan 2021 - Dec 2021\n"
               "Roles & Responsibilities\n• Tested older releases.\n"
               "PROJECT 2 – Newer\nOrganization: Provider\nRole: Engineer\nDuration: Mar 2024 - Present\n"
               "Roles & Responsibilities\n• Checked current\nreleases.\n"
               "PROJECT 3 – Parallel\nOrganization: Provider\nDuration: Mar 2024 - Present\n"
               "PROJECT 4 – Undated\nOrganization: Provider\n"
               "ADDITIONAL AUTOMATION EXPERIENCE\n• Mentored trainees.")
        projects = [dict(organization_name="Provider", role="", project_title=f"PROJECT {n} – {title}",
                         duration="Jan 2021 - Dec 2021", responsibilities=[], descriptive_title=False,
                         description="Provider", client="Provider")
                    for n, title in [(3, "Parallel"), (1, "Older"), (4, "Undated"), (2, "Newer")]]
        projects[1]["responsibilities"] = ["Tested older releases. PROJECT 2 – Newer", "Mentored trainees."]
        data = dict(payload(), full_name="Taylor Example", projects=projects, technical_skills={},
                    email=None, phone=None, certifications=[], profile_summary=[])
        gateway.return_value = router_json(data)
        source = _repair_pdf_bullet_wraps(raw)
        self.assert_studio_extraction_matches_template_one(".txt", source.encode(), gateway)

    def test_studio_warns_and_manual_workflow_requests_review_for_unsupported_facts(self):
        source = "Test Candidate\nProject 1: Migration\nRole: Engineer\nDuration: Jan 2021 - Dec 2021"
        project = dict(project_title="Migration", organization_name="", role="Engineer",
                       duration="Jan 2021 - Dec 2021", responsibilities=["Invented achievement."])
        data = dict(payload(), email=None, phone=None, profile_summary=[], certifications=[],
                    technical_skills={}, projects=[project])
        with TemporaryDirectory() as tmp, patch("resume_automation.template2.conversion.extract_source",
                                                return_value=data):
            root = Path(tmp)
            document, warnings = render_document(".txt", source.encode(), root, template_id="template2")
            paragraphs = [p.text for p in Document(document).paragraphs]
            self.assertIn("Project 1: Migration", paragraphs)
            self.assertIn("Invented achievement.", paragraphs)
            self.assertGreater(warnings, 0)
            path = root / "source.txt"
            path.write_text(source, encoding="utf8")
            graph = build_graph(output_dir=root, extractor=lambda _: data)
            config = {"configurable": {"thread_id": "unsupported"}}
            self.assertTrue(graph.invoke({"file_path": str(path), "template_id": "template2"}, config)["__interrupt__"])
            with patch("resume_automation.template2.preview.optional_preview", return_value=None):
                approved = graph.invoke(Command(resume={"approved": True}), config)
            self.assertTrue(Path(approved["output_docx_path"]).is_file())

    def test_studio_writes_pdf_control_characters_as_safe_word_text(self):
        bullet = "Re\x02issued invoices and verified café orders."
        source = f"Taylor Example\nProject 1: Billing\nRole: Engineer\nResponsibilities\n- {bullet}"
        data = payload()
        data.update(full_name="Taylor\x00 Example", projects=[dict(
            project_title="Billing", organization_name="", role="Engineer", responsibilities=[bullet],
        )])
        with (
            TemporaryDirectory() as tmp,
            patch("resume_automation.template2.sources.read_pdf", return_value=SourceDocument(source, [])),
            patch("resume_automation.template2.conversion.extract_source", return_value=data),
        ):
            path, _ = render_document(".pdf", b"%PDF-1.7", Path(tmp), template_id="template2")
            document = Document(path)

        self.assertIn("Re-issued invoices and verified café orders.", [p.text for p in document.paragraphs])
        self.assertEqual(document.core_properties.title, "Taylor Example")

    def test_only_sections_with_displayable_details_are_rendered(self):
        data = payload()
        data.update(profile_summary=["https://example.com"], certifications=[" "],
                    technical_skills={}, education=["Bachelor of Science"], achievements=[],
                    projects=[dict(project_title="", organization_name="", role="", location="Pune",
                                   responsibilities=[])])
        with TemporaryDirectory() as tmp:
            layout = get_template("template2")
            resume = CoforgeResumeSchema.model_validate(data)
            doc = Document(layout.write(resume, Path(tmp)))
            self.assertEqual([p.text for p in doc.paragraphs], ["Education:", "Bachelor of Science"])
            doc = Document(layout.write(resume, Path(tmp), additional_details=["Reviewed the migration."]))
            self.assertEqual([p.text for p in doc.paragraphs],
                             ["Project Details:", "Reviewed the migration.", "Education:", "Bachelor of Science"])

    def test_review_resume_and_multi_page_artifacts(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "resume.txt"
            data = payload()
            project = data["projects"][0]
            project.update(role="Senior Analyst", project_title="Migration", employer="Example Ltd",
                           client="Retail Client", domain="Retail", location="Pune", environment="Python",
                           responsibilities=[f"Verified the source reconciliation for delivery number {i}."
                                             for i in range(150)])
            project["contribution_groups"] = [{"heading": "Quality Checks", "items": project["responsibilities"][-2:]}]
            data.update(full_name="Morgan Example", projects=[project])
            data["confidence_score"] = 0.85
            path.write_text("Morgan Example\ncandidate@example.org\n555-0102\nBuilds tools.\nPython\nCertificate A\n"
                            "Project: Migration\nOrg 3\nEmployer: Example Ltd\nClient: Retail Client\n"
                            "Senior Analyst\nRetail\nPune\nPython\nJanuary 2023 to March 2023\nReviewed data.\nQuality Checks\n" +
                            "\n".join("- " + text for text in project["responsibilities"]), encoding="utf8")
            graph = build_graph(output_dir=root, extractor=lambda _: data)
            config = {"configurable": {"thread_id": "review-test"}}
            result = graph.invoke({"file_path": str(path), "template_id": "template2"}, config)
            self.assertTrue(result["__interrupt__"])
            self.assertFalse(list(root.rglob("*.docx")))
            done = graph.invoke(Command(resume={"approved": True, "corrected_payload": data}), config)
            word = Path(done["output_docx_path"])
            self.assertEqual(word.name, "Morgan Example - Senior Analyst.docx")
            self.assertEqual(word.with_suffix(".pdf"), Path(done["output_pdf_path"]))
            doc = Document(word)
            self.assertEqual(sum(p.text == "Project Details:" for p in doc.paragraphs), 1)
            self.assertEqual(sum(p.text == "Key Contributions:" for p in doc.paragraphs), 1)
            self.assertTrue(any(p.text.endswith("number 149.") for p in doc.paragraphs))
            self.assertEqual([p.text for p in doc.paragraphs if p.style.name == "Coforge Section"],
                             ["Professional Summary:", "CERTIFICATIONS", "TECHNICAL SKILLS", "Project Details:"])
            self.assertEqual([p.text for p in doc.paragraphs if p.style.name == "Coforge Metadata"],
                             ["Client: Org 3", "Duration: Jan 2023 – Mar 2023", "Role: Senior Analyst"])
            self.assertEqual(sum(p.text == project["responsibilities"][-1] for p in doc.paragraphs), 1)
            self.assertNotIn("Quality Checks", [p.text for p in doc.paragraphs])
            self.assertFalse(doc.tables)
            starts = doc.element.xpath(".//w:bookmarkStart/@w:id")
            self.assertEqual(len(starts), len(set(starts)))
            self.assertEqual(starts, doc.element.xpath(".//w:bookmarkEnd/@w:id"))
            with ZipFile(word) as z, ZipFile(get_template("template2").master) as reference:
                for part in ("word/styles.xml", "word/numbering.xml", "word/footer1.xml", "word/media/image1.png"):
                    self.assertEqual(z.read(part), reference.read(part))
                self.assertNotIn(b"[Client Name]", z.read("word/document.xml"))
            with pdfium.PdfDocument(word.with_suffix(".pdf")) as pdf:
                pages = [p.get_textpage().get_text_bounded() for p in pdf]
                self.assertGreater(len(pages), 1)
                self.assertIn("Morgan Example", pages[0])
                self.assertTrue(all("Morgan Example" not in p for p in pages[1:]))
                self.assertTrue(all("2024 Coforge" in p and "Location:" not in p for p in pages))
                self.assertEqual(sum("Key Contributions:" in p for p in pages), 1)
                self.assertTrue(all(len(p.split()) > 20 for p in pages))

    def test_each_project_has_one_ordered_contribution_list(self):
        data = payload()
        first, second, third = data["projects"]
        first.update(responsibilities=["Roles & Responsibilities:", "Reviewed releases.", "Ran tests."],
                     contribution_groups=[
                         {"heading": "Automation", "items": ["• ran   tests", "Built a test suite."]},
                         {"heading": "Project Responsibilities", "items": ["Reviewed releases.", "Tracked defects."]},
                     ])
        second.update(responsibilities=[], contribution_groups=[
            {"heading": "Release duties", "items": ["Reviewed releases."]}])
        third.update(responsibilities=[], contribution_groups=[])
        with TemporaryDirectory() as tmp:
            path = get_template("template2").write(CoforgeResumeSchema.model_validate(data), Path(tmp))
            actual = [(p.style.name, p.text) for p in Document(path).paragraphs
                      if p.style.name in ("Coforge Project", "Coforge Subheading", "Coforge Bullet")]
        projects = actual[next(i for i, (style, _) in enumerate(actual) if style == "Coforge Project"):]
        self.assertEqual(projects, [
            ("Coforge Project", "Project 1: Project 3"), ("Coforge Subheading", "Key Contributions:"),
            ("Coforge Bullet", "Reviewed releases."), ("Coforge Bullet", "Ran tests."),
            ("Coforge Bullet", "Built a test suite."), ("Coforge Bullet", "Tracked defects."),
            ("Coforge Project", "Project 2: Project 2"), ("Coforge Subheading", "Key Contributions:"),
            ("Coforge Bullet", "Reviewed releases."), ("Coforge Project", "Project 3: Project 1"),
            ("Coforge Subheading", "Key Contributions:"),
        ])

    def test_studio_matches_template_one_for_separate_work_item_headings(self):
        data = payload()
        project = data["projects"][0]
        project.update(project_title="Warehouse Migration", responsibilities=["Built the staging tables."])
        data["projects"] = [project]
        source = ("Test Candidate\ncandidate@example.org\n555-0102\nBuilds tools.\nPython\nCertificate A\n"
                  "Project: Warehouse Migration\nClient: Org 3\nEngineer\nJanuary 2023 to March 2023\nReviewed data.\n"
                  "Roles & Responsibilities:\n- Built the staging tables.\n"
                  "Project Deliverables:\n- Delivered the release checklist.\n"
                  "Key Contributions:\n- Validated the migration.")
        with patch("resume_automation.template2.extraction.call_coforge_ai_studio",
                   return_value=router_json(data)) as gateway:
            self.assert_studio_extraction_matches_template_one(".txt", source.encode(), gateway)

    def test_one_through_five_deliver_word_files_even_without_pdf(self):
        with TemporaryDirectory() as tmp, patch("resume_automation.template2.conversion.extract_source",
                                               return_value=dict(payload(), projects=[], email=None, phone=None, profile_summary=[], certifications=[])), patch(
                "resume_automation.template2.preview.render_preview", side_effect=RuntimeError):
            app = create_app(replace(Settings.load(), directory=Path(tmp)))
            client = app.test_client()
            card = next(t for t in client.get("/api/session").json["templates"] if t["id"] == "template2")
            self.assertEqual((card["minBatchSize"], card["maxBatchSize"]), (1, 5))
            store = app.extensions["batch_store"]
            for count in range(1, 6):
                with self.subTest(count=count):
                    response = client.post("/api/batches", headers={"Idempotency-Key": str(uuid4())},
                                           data={"template_id": "template2", "files": [
                                               (BytesIO(b"Test Candidate\nPython"), "resume.txt") for _ in range(count)]})
                    self.assertEqual(response.status_code, 202)
                    batch, lease = store.claim()
                    for slot in store.pending(batch):
                        store.renew(batch, lease, slot)
                        process_slot(store, batch, lease, slot, Path(tmp) / batch)
                    status = client.get(response.headers["Location"]).json
                    self.assertEqual(status["completed"], count)
                    for item in status["files"]:
                        word = Document(BytesIO(client.get(item["download_url"]).data))
                        self.assertIn("TECHNICAL SKILLS", [p.text for p in word.paragraphs])

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_distributed_skills_and_project_metadata(self, gateway):
        data = payload()
        data["projects"] = [dict(data["projects"][0], project_title="Warehouse Migration")]
        data["technical_skills"] = {"Streaming": ["Kafka"]}
        gateway.return_value = router_json(data)
        source = SourceDocument("Built event streams with Kafka.\nCore Competencies\n"
                                "| Category | Tools |\n| Programming Languages | Python, SQL |\n"
                                "Education\nBachelor of Science\nProject: Warehouse Migration\n"
                                "Client: Shop Ltd\nOrganization: Delivery Ltd\nLocation: Pune\n"
                                "Environment: AWS (EC2, S3), python\nDatabaseS\nSnowflake\n"
                                "KEY ACHIEVEMENTS\nWon a prize.", [],
                                "Testing tools: Playwright, SQL | Tech Stack: Redis\n"
                                "Key Skills & Tools\nDocker\nInterpersonal Skills\nPublic speaking")
        with patch.object(original_extraction, "call_coforge_ai_studio", return_value=router_json(data)):
            expected = original_extraction.extract_source(
                original_extraction.SourceDocument(source.text, [], source.pdf_text))
        self.assertEqual(extract_source(source)["technical_skills"], expected["technical_skills"])

    def test_registry_exposes_another_layout_and_worker_progress(self):
        with TemporaryDirectory() as tmp:
            settings = replace(Settings.load(), directory=Path(tmp))
            layout = get_template("template2")
            card = replace(layout.studio, public_id="template3", title="Template 3", min_files=2)
            with patch.dict(TEMPLATE_REGISTRY, template_3=replace(layout, studio=card)):
                app = create_app(settings)
                client = app.test_client()
                catalog = client.get("/api/session").json
                self.assertEqual(catalog["defaultTemplateId"], "template1")
                self.assertEqual(catalog["templates"][-1]["id"], "template3")
                self.assertEqual(catalog["templates"][-1]["minBatchSize"], 2)
                with client.get(catalog["templates"][-1]["thumbnail"]) as image:
                    self.assertEqual(image.status_code, 200)
                data = b"Example Candidate\nEducation\nBachelor of Science"
                batch = client.post("/api/batches", data={
                    "template_id": "template3",
                    "files": [(BytesIO(data), "one.txt"), (BytesIO(data), "two.txt")]
                }, headers={"Idempotency-Key": str(uuid4())}).json["id"]
                url = "/api/batches/" + batch
                store = app.extensions["batch_store"]
                self.assertEqual([r["status"] for r in client.get(url).json["progress"]], ["queued", "queued"])
                _, lease = store.claim()
                self.assertTrue(store.renew(batch, lease, 1))
                self.assertEqual(client.get(url).json["progress"][0]["status"], "processing")
                store.fail_slot(batch, lease, 1, "Could not read the source")
                store.renew(batch, lease, 2)
                self.assertEqual([r["status"] for r in client.get(url).json["progress"]],
                                 ["failed", "processing"])
                with patch("resume_automation.template2.conversion.extract_source", return_value=dict(
                        payload(), full_name="Example Candidate", projects=[], certifications=[], profile_summary=[],
                        technical_skills={}, education=["Bachelor of Science"], email=None, phone=None)):
                    process_slot(store, batch, lease, 2, Path(tmp))
                result = client.get(url).json
                self.assertEqual((result["state"], result["template_id"]), ("partial", "template3"))
                self.assertTrue(result["files"][1]["preview_url"])

    def test_batch_selection_replay_isolation_and_links(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"STUDIO_REQUIRE_AUTH": "false"}):
            settings = replace(Settings.load(), directory=Path(tmp))
            app = create_app(settings)
            client = app.test_client()
            client.get("/api/session")
            store = app.extensions["batch_store"]
            key = str(uuid4())

            def submit(selection, count=5):
                files = [(BytesIO(b"broken"), "bad.docx")] + [
                    (BytesIO(b"Morgan Example\nEducation\nBSc"), "cv.txt") for _ in range(count - 1)
                ]
                return client.post(
                    "/api/batches",
                    headers={"Idempotency-Key": key},
                    data={"template_id": selection, "files": files},
                )

            self.assertEqual(submit("template2", 6).status_code, 422)
            self.assertEqual(submit("unknown").status_code, 422)
            response = submit("template2")
            self.assertEqual(response.status_code, 202)
            batch = response.json["id"]
            self.assertEqual(submit("template_2").json["id"], batch)
            self.assertEqual(submit("template1").status_code, 409)
            _, lease = store.claim()

            def finish(suffix, content, target, master, *, template_id, source_only=False):
                from resume_automation.studio.conversion import Result

                self.assertEqual(template_id, "template_2")
                w = target / "Morgan Example.docx"
                w.write_bytes(b"doc")
                p = w.with_suffix(".pdf")
                p.write_bytes(b"pdf")
                return Result(w, p, 0)

            with patch("resume_automation.studio.worker.convert", side_effect=finish):
                for slot in store.pending(batch):
                    process_slot(store, batch, lease, slot, Path(tmp) / "run")
            status = client.get(response.headers["Location"]).json
            self.assertEqual(
                (status["template_id"], status["state"], status["completed"]), ("template2", "partial", 4)
            )
            self.assertEqual(status["files"][0]["status"], "failed")
            for f in status["files"][1:]:
                self.assertEqual(client.get(f["preview_url"]).data, b"pdf")
                self.assertEqual(client.get(f["download_url"]).data, b"doc")
            self.assertEqual(
                len(ZipFile(BytesIO(client.get(response.headers["Location"] + "/archive").data)).namelist()),
                4,
            )
