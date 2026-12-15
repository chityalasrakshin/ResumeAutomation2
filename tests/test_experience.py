from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from docx import Document

from resume_automation import template1
from resume_automation.experience import missing_entries
from resume_automation.studio.conversion import render_document
from resume_automation.template2 import extraction
from resume_automation.template2.preparation import prepare_source_only

from .test_pipeline import payload, router_json

SOURCE = """Test Candidate
Professional Experience
Engineer | Org 3 | Jan 2023 - Mar 2023
- Checked records.
Additional Experience
IT Support | Example College, Melbourne | Nov 2019 – Feb 2020
Provided technical and account support for students and staff and
assisted with software licensing.
Metro Customer Service Representative | Example Recruitment, Melbourne | Jan 2018 – Oct 2018
Responded to customer queries and updated bus replacement
information using a tablet.
Education
Master of Information Technology | Example University | Feb 2017 – Dec 2018
Additional Information
Languages known: English"""


class AdditionalExperienceTests(TestCase):
    def test_missing_roles_become_separate_projects_in_all_three_documents(self):
        data = payload()
        data["projects"] = data["projects"][:1]
        for template in ("template1", "template2", "template3"):
            with (
                self.subTest(template=template),
                TemporaryDirectory() as tmp,
                patch("resume_automation_template1.extraction.call_coforge_ai_studio", return_value=router_json(data)),
                patch("resume_automation_template1.extraction.request_captions", return_value=[]),
                patch.object(extraction, "call_coforge_ai_studio", return_value=router_json(data)),
                patch.object(extraction, "request_captions", return_value=[]),
            ):
                path, _ = render_document(".txt", SOURCE.encode(), Path(tmp), template_id=template)
                doc = Document(path)
                if template == "template1":
                    blocks = [" ".join(t._tbl.xpath(".//w:t/text()")) for t in doc.tables
                              if t.cell(0, 0).text.startswith("Name of the Project/Organization")]
                else:
                    blocks = []
                    for paragraph in doc.paragraphs:
                        if paragraph.style.name == "Coforge Project":
                            blocks.append("")
                        if blocks:
                            blocks[-1] += paragraph.text + "\n"
                self.assertEqual(len(blocks), 3)
                self.assertIn("Org 3", blocks[0])
                self.assertIn("IT Support", blocks[1])
                self.assertIn("Example College", blocks[1])
                self.assertIn("Nov 2019", blocks[1])
                self.assertIn("students and staff and assisted with software licensing.", blocks[1])
                self.assertNotIn("Responded", blocks[1])
                self.assertIn("Metro Customer Service Representative", blocks[2])
                self.assertIn("Example Recruitment", blocks[2])
                self.assertIn("bus replacement information using a tablet.", blocks[2])
                self.assertNotIn("Example University", blocks[2])
                self.assertNotIn("Languages known", blocks[2])

    def test_dated_project_headings_do_not_reappear_after_recovery(self):
        source = """Test Candidate
Employment Summary
Test Analyst Jun 2013 - Aug 2013
PROJECTS UNDERTAKEN:
Project 1: Order Management System 2 Jun 2026 – Till Date
Organisation: Store
Industry: Retail
Environment: Agile
Responsibilities:
- Automated order checks.
Project 2: Migration Jun 2021 –Jan 2022
Organisation: Bank
Responsibilities:
- Tested data migration.
Project 3: Portal Stage 2 Jun 2013 to Jul 2013
Organisation: Power
Responsibilities:
- Checked account balances.
Additional Projects
Project 1: Archive Index | Jan 2010 - May 2010
Client: Museum
Responsibilities:
- Indexed exhibits."""
        projects = [
            dict(project_title=title, duration=duration, organization_name=client, role="Test Analyst",
                 description="", descriptive_title=False, responsibilities=[duty])
            for title, duration, client, duty in (
                ("Order Management System 2", "June 2026 - Present", "Store", "Automated order checks."),
                ("Migration", "Jun 2021 - Jan 2022", "Bank", "Tested data migration."),
                ("Portal Stage 2", "Jun 2013 - Aug 2013", "Power", "Checked account balances."),
            )
        ]
        brief = dict(projects[1], project_title="Migration Jun 2021 –Jan 2022",
                     duration="", role="", responsibilities=[])
        response = router_json(dict(payload(), projects=[brief, *projects]))
        expected = [p["project_title"] for p in projects] + ["Archive Index"]
        for template in ("template1", "template2", "template3"):
            with (
                self.subTest(template=template),
                TemporaryDirectory() as tmp,
                patch("resume_automation_template1.extraction.call_coforge_ai_studio", return_value=response),
                patch.object(extraction, "call_coforge_ai_studio", return_value=response),
            ):
                path, _ = render_document(".txt", source.encode(), Path(tmp), template_id=template)
                doc = Document(path)
                if template == "template1":
                    tables = [t for t in doc.tables if t.cell(0, 0).text.startswith("Name of the Project/Organization")]
                    self.assertEqual([t.cell(2, 3).text for t in tables], expected)
                    lines = [line for t in tables for line in t._tbl.xpath(".//w:t/text()")]
                else:
                    lines = [p.text for p in doc.paragraphs]
                    self.assertEqual([p.text for p in doc.paragraphs if p.style.name == "Coforge Project"],
                                     [f"Project {i}: {name}" for i, name in enumerate(expected, 1)])
                text = "\n".join(lines).replace("–", "-")
                self.assertIn("Jun 2013 - Jul 2013", text)
                self.assertIn("Jan 2010 - May 2010", text)
                for duty in ("Automated order checks.", "Tested data migration.", "Checked account balances.",
                             "Indexed exhibits."):
                    self.assertEqual(text.count(duty), 1)

    def test_sparse_roles_in_other_sections_and_repeat_appointments(self):
        text = """## Earlier Employment
Cashier | City Store
## Volunteer Experience
Coordinator | City Hall | Jan 2022 – Mar 2022
Coordinator | City Hall | Jan 2020 – Mar 2020
## Other
Assistant | Library | Dec 2018 – Feb 2019
## Other Projects
Project: Archive Index
Education
Bachelor of Arts | University | Jan 2015 – Dec 2018"""
        source = extraction.SourceDocument(text, [], text.replace("–", "-"))
        data = dict(payload(), projects=[])
        for resume in (template1.extract_source(source, lambda _: data), prepare_source_only(source)[0]):
            with self.subTest(engine=type(resume)):
                self.assertEqual([p.role for p in resume.projects],
                                 ["Cashier", "Coordinator", "Coordinator", "Assistant", ""])
                self.assertEqual(resume.projects[0].organization_name, "City Store")
                self.assertEqual(resume.projects[0].duration, "")
                self.assertEqual(resume.projects[0].responsibilities, [])
                self.assertEqual(resume.projects[-1].project_title, "Archive Index")

    def test_partial_extraction_location_and_native_pdf_do_not_duplicate(self):
        source = extraction.SourceDocument(SOURCE, [], SOURCE.replace("–", "to"))
        data = payload()
        data["projects"] = [data["projects"][0], dict(
            data["projects"][0], role="IT Support", organization_name="Example College",
            duration="November 2019 to February 2020", project_title="Technical Account Support",
            responsibilities=["Handled support requests."],
        )]
        with (patch.object(extraction, "call_coforge_ai_studio", return_value=router_json(data)),
              patch.object(extraction, "request_captions", return_value=["Bus Replacement Information Updates"])):
            projects = extraction.extract_source(source)["projects"]
        self.assertEqual(len(projects), 3)
        self.assertEqual(projects[1]["project_title"], "Technical Account Support")
        self.assertEqual(projects[-1]["role"], "Metro Customer Service Representative")
        self.assertEqual(projects[-1]["project_title"], "Bus Replacement Information Updates")

    def test_employment_header_with_client_projects_is_not_an_extra_assignment(self):
        source = """Employment History
Analyst | Example Systems | Feb 2018 - Jan 2020
Project: Audit
Client: Bank
Project: Reports
Client: Market"""
        self.assertEqual([e.project_title for e in missing_entries([], [source])], ["Audit", "Reports"])

    def test_raw_layout_recovers_sparse_rows_without_table_headings_or_contacts(self):
        source = extraction.SourceDocument("Test Candidate", [], project_text=(
            "## Other Experience\n| Role | Employer | Dates |\n| --- | --- | --- |\n"
            "| IT Support | Example College | Jan 2022 - Feb 2022 |\n"
            "## Other\nAssistant | Local Library\nReferences\n"
            "Director | Another Library | Jan 2017 - Mar 2021\nEmail: contact@example.org"
        ))
        with (patch.object(extraction, "call_coforge_ai_studio", return_value=router_json(dict(payload(), projects=[]))),
              patch.object(extraction, "request_captions") as captions):
            projects = extraction.extract_source(source)["projects"]
        captions.assert_not_called()
        self.assertEqual([(p["role"], p["organization_name"]) for p in projects],
                         [("IT Support", "Example College"), ("Assistant", "Local Library")])
        self.assertTrue(all(not p["project_title"] and not p["responsibilities"] for p in projects))
