import json
import os
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pypdfium2 as pdfium
from docx import Document
from PIL import Image

from resume_automation.core.cache import cached_pdf_sections, cached_resume, save_review, transaction
from resume_automation.core.cleaning import clean_text
from resume_automation.core.schema import Project, Resume
from resume_automation.core.sources import MAX_VISION_BYTES, MAX_VISION_EDGE, SourceDocument, load_source
from resume_automation.core.validation import verify_resume
from resume_automation.studio.conversion import render_document

from .canonical_fixtures import isolate_cache


def resume(**fields):
    return Resume(
        **dict(
            dict(
                candidate_name="Taylor Example",
                summary=[],
                certifications=[],
                skills={},
                achievements=[],
                education=[],
                languages=[],
                projects=[],
            ),
            **fields,
        )
    )


class CanonicalTests(TestCase):
    def setUp(self):
        isolate_cache(self)

    def test_text_only_pdf_sections_have_independent_schema_and_cache(self):
        content = (Path(__file__).parent / "fixtures" / "layered-profile.pdf").read_bytes()
        keys = {"candidate_name", "summary", "certifications", "skills", "achievements", "education"}
        payload = resume().model_dump(include=keys)
        payload["skills"] = []
        with patch("resume_automation.core.extractor.configured_llm") as gateway, patch(
            "resume_automation.core.sources.vision_jpeg", side_effect=AssertionError("Unexpected image")
        ):
            gateway.return_value.invoke.return_value = json.dumps(payload)
            result, issues = cached_pdf_sections(content)
            self.assertEqual(cached_pdf_sections(content), (result, issues))
            gateway.return_value.invoke.assert_called_once()
            call = gateway.return_value.invoke.call_args
            self.assertIsInstance(call.args[0], str)
            self.assertNotIn("page_images", call.kwargs)
            self.assertEqual(set(call.kwargs["output_schema"]["properties"]), keys)
            self.assertEqual(set(result.model_dump()), keys)
        with transaction(sha256(content).hexdigest()) as db:
            self.assertIsNone(db.execute("SELECT payload FROM extraction").fetchone())

    @patch.dict(os.environ, RESUME_VISION="on")
    def test_native_pdf_images_skip_blank_page_and_cache_only_text(self):
        original = (Path(__file__).parent / "fixtures" / "layered-profile.pdf").read_bytes()
        upload = BytesIO()
        with pdfium.PdfDocument(original) as pdf:
            count = len(pdf)
            pdf.new_page(612, 792)
            pdf.save(upload)
        content = upload.getvalue()
        with patch("resume_automation.core.sources.ocr") as recognize, patch(
            "resume_automation.core.cache.request_resume", return_value=resume()
        ) as extract:
            cached_resume(".pdf", content)
            cached_resume(".pdf", content)
            recognize.assert_not_called()
            extract.assert_called_once()
        text, images = extract.call_args.args[0]
        self.assertEqual(len(images), count)
        self.assertEqual(text, clean_text(load_source(".pdf", original, preserve_layout=True).text))
        with transaction(sha256(content).hexdigest()) as db:
            self.assertEqual(db.execute("SELECT evidence FROM extraction").fetchone(), (text,))

    def test_vision_cap_keeps_ocr_from_remaining_frames_and_pages(self):
        sheet = Image.new("RGB", (2100, 300), "white")
        sheet.paste("black", (5, 10, 80, 16))
        for suffix, fmt in ((".tiff", "TIFF"), (".pdf", "PDF")):
            upload = BytesIO()
            sheet.save(upload, fmt, save_all=True, append_images=[sheet])
            with self.subTest(fmt=fmt), patch("resume_automation.core.sources.MAX_VISION_PAGES", 1), patch(
                "resume_automation.core.sources.ocr", side_effect=["First page", "Second page"]
            ):
                source = load_source(suffix, upload.getvalue(), preserve_layout=True, include_images=True)
                self.assertIn("Second page", source.text)
                self.assertEqual(len(source.page_images), 1)
                self.assertLessEqual(len(source.page_images[0]), MAX_VISION_BYTES)
                with Image.open(BytesIO(source.page_images[0])) as image:
                    self.assertEqual(image.format, "JPEG")
                    self.assertLessEqual(max(image.size), MAX_VISION_EDGE)

    def test_word_running_stories_and_independent_columns(self):
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "Taylor Example"
        doc.sections[0].footer.paragraphs[0].text = "Confidential copy"
        doc.sections[0].footer.add_paragraph("Certifications")
        doc.sections[0].footer.add_paragraph("Internal use only")
        doc.add_paragraph("Summary")
        doc.add_paragraph("Built databases.")
        table = doc.add_table(rows=0, cols=2)
        for left, right in [("Certifications", "Education"), ("AWS", "BSc"), ("Azure", "MSc")]:
            a, b = table.add_row().cells
            a.text, b.text = left, right
        doc.add_paragraph("Skills")
        table = doc.add_table(rows=0, cols=3)
        for values in [("Programming Languages", "Databases", "Tools"), ("Python", "Oracle", "Git")]:
            for cell, value in zip(table.add_row().cells, values):
                cell.text = value
        upload = BytesIO()
        doc.save(upload)
        source = load_source(".docx", upload.getvalue(), preserve_layout=True)
        self.assertEqual(source.page_images, [])
        text = clean_text(source.text)
        self.assertIn("[Header] Taylor Example", text)
        self.assertIn("[Footer] Confidential copy", text)
        self.assertIn("Certifications\nAWS\nAzure\nEducation\nBSc\nMSc", text)
        self.assertIn("Programming Languages | Python\nDatabases | Oracle\nTools | Git", text)
        data = resume(candidate_name="")
        verify_resume(data, text, source.tables)
        self.assertEqual(data.candidate_name, "Taylor Example")
        self.assertEqual(data.summary, ["Built databases."])
        self.assertEqual(data.certifications, ["AWS", "Azure"])
        self.assertEqual(data.education, ["BSc", "MSc"])

    def test_sparse_canonical_projects_and_pagination(self):
        from resume_automation.templates.registry import get_template

        data = resume(skills={"Languages": ["SQL", "Python"]}, languages=["French"],
                      additional_info=["Available in June"], total_experience="5 years", projects=[
            Project(employer="Example Ltd", role="senior QA engineer",
                    responsibilities=["• - Reviewed releases."],
                    sub_projects=[dict(title="Billing", client="Example Bank")]),
        ]).model_dump()
        with TemporaryDirectory() as tmp:
            for name in ("template1", "template2", "template3"):
                document = Document(get_template(name).write(data, Path(tmp) / name))
                body = document.element.body
                text = "\n".join(body.xpath(".//w:t/text()"))
                skills = ("SQL", "Python") if name == "template1" else ("SQL, Python",)
                for fact in (*skills, "Senior QA Engineer", "Reviewed releases.",
                             "Example Ltd", "Example Bank", "Billing", "French", "Available in June",
                             "5 years", "Total Experience", "Additional Information"):
                    self.assertEqual(text.count(fact), 1)
                for label in ("Description", "Achievements", "Certifications", "Project 1:"):
                    self.assertNotIn(label, text)
                self.assertNotIn("• -", text)
                if name == "template1":
                    skills_table = next(t for t in document.tables if t.cell(0, 0).text == "Technical Skills")
                    category, *items = [row.cells[0].paragraphs[0] for row in skills_table.rows[1:]]
                    self.assertEqual(category.text, "Languages")
                    self.assertTrue(category.runs[0].bold)
                    self.assertTrue(category.paragraph_format.keep_with_next)
                    self.assertEqual([p.text for p in items], ["SQL", "Python"])
                    self.assertTrue(all(p._p.xpath("./w:pPr/w:numPr") for p in items))
                    self.assertFalse(body.xpath(".//w:tr[not(w:trPr/w:cantSplit)]"))
                    experience = next(t for t in document.tables if t.cell(0, 0).text == "Total Experience")
                    self.assertFalse(experience._tbl.xpath(".//w:numPr"))
                    for table in document.tables:
                        self.assertFalse(table._tbl.xpath("./w:tblPr/w:tblInd"))
                        self.assertEqual(table._tbl.xpath("./w:tblPr/w:tblW[@w:type='dxa']/@w:w"), ["9344"])
                        self.assertEqual(sum(c.width.twips for c in table.columns), 9344)
                        for row in table.rows:
                            self.assertEqual(sum(c.width.twips for c in row._tr.tc_lst), 9344)
                else:
                    self.assertFalse(body.xpath(".//w:bookmarkStart | .//w:bookmarkEnd"))
                    header = document.sections[0].first_page_header._element
                    self.assertEqual(header.xpath(".//w:t/text()"), ["Taylor Example"])
                    skill = next(p for p in document.paragraphs if p.text == "Languages: SQL, Python")
                    self.assertEqual([r.text for r in skill.runs], ["Languages", ": ", "SQL, Python"])
                    self.assertTrue(skill.runs[0].bold)
                    labels = [p for p in document.paragraphs if p.text in ("Project 1", "Key Contributions:")]
                    self.assertEqual(len(labels), 2)
                    self.assertTrue(all(p.paragraph_format.keep_with_next for p in labels))

    def test_template1_can_break_between_skills_and_between_long_duties(self):
        from resume_automation.templates.registry import get_template

        duties = ["Reviewed release reports. " * 10, "1. Checked totals.", "Published results."]
        data = resume(skills={"Languages": ["Python"], "Databases": ["PostgreSQL", "SQLite"]},
                      projects=[Project(title="Billing", responsibilities=duties)])
        with TemporaryDirectory() as tmp:
            doc = Document(get_template("template1").write(data, Path(tmp)))
        _, skills, project = doc.tables
        for row in skills.rows[1:]:
            p = row.cells[0].paragraphs[0]
            self.assertEqual(bool(p.paragraph_format.keep_with_next), p.text in data.skills)
        self.assertFalse(project._tbl.xpath("./w:tr[1]/w:tc/w:tcPr/w:tcBorders/"
                                           "*[self::w:left or self::w:right][@w:val='nil']"))
        rows = project.rows[1:]
        self.assertEqual([row.cells[1].text for row in rows], [d.strip() for d in duties])
        self.assertEqual([bool(row.cells[1]._tc.xpath(".//w:numPr")) for row in rows], [True, False, True])
        for row in rows:
            self.assertTrue(row._tr.xpath("./w:trPr/w:cantSplit"))
            self.assertFalse(row._tr.xpath(".//w:keepNext"))

    def test_clean_headers_and_keep_continuation_boundaries(self):
        raw = (
            "Taylor Example | | Page 2 of 3\nOFFICIAL: Sensitive\nTools & Technology\n"
            "Objective\nDelivery\nKey Projects\n▸ ● Collected  requirements » and\n"
            "documented skills. .\nEDUCATION, CERTIFICATIONS & PROFESSIONAL DEVELOPMENT\n| |"
        )
        text = clean_text(raw)
        self.assertEqual(
            text,
            "[Skills]\nObjective\nDelivery\n[Projects]\n- Collected requirements and "
            "documented skills.\n[Qualifications]",
        )

    def test_recover_wrapped_summary_and_employer_achievements(self):
        source = (
            "Taylor Example\nSenior QA | Data\nPROFESSIONAL SUMMARY\n"
            "Built systems. Tested\nreleases.\nTARGET ROLE ALIGNMENT\n- Data delivery.\n"
            "PROFESSIONAL EXPERIENCE\nAcme\nKey Achievements\n- Released products.\n"
            "EDUCATION\nBSc\nTECHNICAL ENVIRONMENT\nPostman | Git | SQL"
        )
        data = resume(summary=["Built systems.", "Tested releases.", "Senior QA | Data"],
                      additional_info=["Data delivery.", "TECHNICAL ENVIRONMENT"])
        verify_resume(data, source)
        self.assertEqual(data.summary, ["Built systems.", "Tested releases."])
        self.assertEqual(data.additional_info, [])
        self.assertEqual(data.achievements, [])
        self.assertEqual(data.education, ["BSc"])
        self.assertEqual(data.skills["Tools"], ["Postman", "Git", "SQL"])

    def test_summary_aliases_end_the_contact_banner(self):
        for heading in (
            "Personal Summary",
            "Professional Profile",
            "Executive Summary",
            "Career Objective",
            "Summary of Qualifications",
            "About Me",
        ):
            with self.subTest(heading=heading):
                data = resume(summary=["QA Lead | Data", "Built services.", "Acme"])
                verify_resume(
                    data,
                    f"Taylor Example\nQA Lead | Data\n## **{heading}:**\n"
                    "☐ Built services.\n✓ Tested releases.\n✔ Mentored staff.\nWork History\nAcme",
                )
                self.assertEqual(data.summary, ["Built services.", "Tested releases.", "Mentored staff."])
        self.assertEqual(clean_text("☐ One\n☑ Two\n✓Three\n✔ Four"), "- One\n- Two\n- Three\n- Four")

    def test_section_stops_at_fields_and_adjacent_headings(self):
        for boundary in (
            "Name: Alex",
            "Email: test@example.org",
            "Phone: 12345678",
            "Location: London",
            "Technical Summary",
            "Technical Skill Set",
            "Core Competencies",
            "Roles & Responsibilities",
            "Areas of Expertise",
            "Work History",
            "Organizational Experience",
            "Major Project Summary",
            "Project 12",
            "Name of the Project: Billing",
            "Accomplishments",
            "Professional Awards / Achievements",
            "Educational Qualifications",
            "Academic Details",
            "Business Domains",
            "Availability",
            "Visa status",
            "References",
            "#HRJ#ABC",
        ):
            with self.subTest(boundary=boundary):
                data = resume(summary=["Wrong section"], certifications=["Wrong section"])
                verify_resume(
                    data,
                    f"Profile\n✓ Built APIs.\n{boundary}\nWrong section\n"
                    f"Certifications\n☑ ISTQB\n{boundary}\nWrong section",
                )
                self.assertEqual(data.summary, ["Built APIs."])
                self.assertEqual(data.certifications, ["ISTQB"])

    def test_source_assignment_in_both_modes_and_after_summary_repair(self):
        text = ("Taylor Example\nProfile: Built services.\nPage 2 of 3\nLed releases.\n"
                "Skill Sets / Methods:\n- Tested systems.\nCertifications: Level One\n"
                "- Level Two\nProjects Undertaken:\nBuilt a portal.\n"
                "Education\n- Graduate Diploma\nProfessional Development:\n- Attended conference.")
        for sections_only in (False, True):
            with self.subTest(sections_only=sections_only):
                data = resume(summary=["Built services.", "Tested systems."],
                              certifications=["Projects Undertaken:", "Built a portal."],
                              education=["Graduate Diploma", "Attended conference."])
                verify_resume(data, text, sections_only=sections_only)
                self.assertEqual(data.summary, ["Built services. Led releases."])
                self.assertEqual(data.certifications, ["Level One", "Level Two"])
                self.assertEqual(data.education, ["Graduate Diploma"])
                patched = data.model_copy(update={"summary": ["Tested systems."]})
                with self.assertRaisesRegex(ValueError, "Unsupported repaired"):
                    verify_resume(patched, text, baseline=data, flags=["Review summary: missing."])

    def test_labeled_columns_keep_their_source_assignment(self):
        data = resume(education=["Level One"], certifications=["Graduate Diploma"])
        verify_resume(data, "Taylor Example\nCertifications | Education\nLevel One | Graduate Diploma")
        self.assertEqual(data.education, ["Graduate Diploma"])
        self.assertEqual(data.certifications, ["Level One"])

    def test_qualification_columns_noise_and_duplicate_rows(self):
        noise = [
            "Availability: Now",
            "Notice Period: 30 days",
            "Visa status: valid",
            "Citizenship: UK",
            "References available on request",
            "Page 2 of 4",
            "#HRJ#123",
            "Name: Alex",
        ]
        data = resume(
            education=["BSc |", "MSc | PMP", *noise],
            certifications=["ISTQB", "AWS", *noise],
            achievements=["Star Award"],
            additional_info=["French", *noise],
        )
        verify_resume(
            data,
            "Qualification and Certifications\nBSc | ISTQB\nMSc | PMP\n"
            "Certifications\nAWS | 2022\nAwards\nStar Award | 2023\n"
            "Additional Information\nFrench\n" + "\n".join(noise),
        )
        self.assertEqual(data.education, ["BSc", "MSc"])
        self.assertEqual(data.certifications, ["ISTQB", "AWS", "PMP"])
        self.assertEqual(data.achievements, ["Star Award"])
        self.assertEqual(data.additional_info, ["French"])

    def test_organization_requires_evidence_outside_links(self):
        data = resume(
            projects=[
                Project(employer="Coforge", client="Real Ltd", title="Billing"),
                Project(employer="Real Ltd", client="FakeCo", title="Reports"),
            ]
        )
        verify_resume(
            data,
            "Taylor Example\ntaylor@coforge.com\nhttps://fakeco.org/about\n"
            "Employment\nReal Ltd\nBilling\nReports",
        )
        self.assertFalse(any(p.employer == "Coforge" or p.client == "FakeCo" for p in data.projects))
        self.assertTrue(any(p.employer == "Real Ltd" for p in data.projects))

    def test_explicit_skill_evidence_and_pdf_wraps(self):
        category = "Cloud, Build & Release / Deployment Tools"
        data = resume(
            skills={
                "Soft skills": ["Negotiation"],
                "Skills": [
                    "Djed Application",
                    "Whereis.com",
                    "7.0",
                    "9.x",
                    "11.x",
                    "Jm",
                    "etc",
                    "Stakeholder Engagement",
                    "Interpersonal Skills",
                    "Other Skills",
                    "Industry Experience",
                    "Educational Qualifications",
                    "Qualification and Certifications",
                    "Management",
                    "Facilitation",
                ],
            }
        )
        verify_resume(
            data,
            f"Technical Skill Set\n{category}: Git, Jenkins -\n"
            "Testing: - Release & Deployment\nManagement, and Risk-Based Testing, 9.x, 11.x, Jm, etc\n"
            "Tools: Software Performance Monitors &\nProfilers, Postman\n"
            "Soft skills: Negotiation\nInterpersonal Skills\nFacilitation\nStakeholder Engagement\n"
            "Industry Experience\nOther Skills\nEducational Qualifications\nQualification and Certifications\n"
            "Project 1: Whereis.com\nTechnology: Djed Application, 7.0\nEnvironment: Tomcat, etc",
        )
        self.assertEqual(
            data.skills,
            {
                category: ["Git", "Jenkins"],
                "Testing": ["Release & Deployment Management", "Risk-Based Testing"],
                "Tools": ["Software Performance Monitors & Profilers", "Postman"],
            },
        )

    def test_named_skill_rows_own_their_items_in_both_modes(self):
        text = ("Skills\nTesting Methods: regression testing\n"
                "Application Software: Office (Word, Excel and PowerPoint) and Microsoft Outlook\n"
                "Release Tools: Git\nVersion Control: Git\n"
                "## A chapter abroad\nAutomated API tests with Postman and Playwright.")
        for sections_only in (False, True):
            data = resume(skills={"Tools": ["Postman", "Playwright", "Git"],
                                  "Applications": ["Office (Word, Excel and PowerPoint) and Microsoft Outlook"]})
            verify_resume(data, text, sections_only=sections_only)
            self.assertEqual(list(data.skills.items()), [
                ("Testing Methods", ["regression testing"]),
                ("Application Software", ["Office (Word, Excel and PowerPoint)", "Microsoft Outlook"]),
                ("Release Tools", ["Git"]), ("Version Control", ["Git"]),
            ])

    def test_mixed_skills_rejoin_wraps_and_scope_narrative_suggestions(self):
        data = resume(skills={"Tools": ["Git", "Postman", "JMeter"],
                              "Analysis": ["root-cause", "analysis", "root-cause analysis"]})
        verify_resume(data, "Skills\nTools & CI/CD: Git\n- Automated checks using Postman.\n"
                      "- Investigated defects using root-cause\nanalysis.\n"
                      "**Selected engagements**\n- Performed tests using JMeter.")
        self.assertEqual(data.skills, {"Tools & CI/CD": ["Git", "Postman"],
                                      "Analysis": ["root-cause analysis"]})

    def test_pipe_continuation_stays_in_its_named_row(self):
        text = "Key Skills\nAutomation: Playwright | CI/CD\n| Agent evaluation | API automation"
        data = resume(skills={"Agent evaluation": ["API automation"]})
        verify_resume(data, text)
        self.assertEqual(data.skills, {"Automation": ["Playwright", "CI/CD", "Agent evaluation", "API automation"]})

    def test_no_usable_skills_section_requires_descriptive_evidence(self):
        from resume_automation.core.evidence.skill_evidence import selected_skills

        titles = "Skills\nN/A\nExperience\nPostman and Playwright Engineer"
        model = {"Tools": ["Postman", "Playwright"]}
        self.assertEqual(selected_skills(model, titles), {})
        self.assertEqual(selected_skills({}, titles + "\nAutomated API tests with Postman and Playwright."),
                         model)

    def test_skill_columns_and_project_only_fallback(self):
        data = resume()
        verify_resume(
            data,
            "Technical Skills\nProgramming Languages | Databases\nGo | PostgreSQL\n"
            "Testing - Release & Deployment\nManagement\nProject 1\nEnvironment: OldTool",
        )
        self.assertEqual(
            data.skills,
            {
                "Programming Languages": ["Go"],
                "Databases": ["PostgreSQL"],
                "Testing": ["Release & Deployment Management"],
            },
        )
        data = resume()
        verify_resume(data, "Project 1: Billing\nEnvironment: SQL, Oracle 9.x, 7.0, etc")
        self.assertEqual(data.skills, {"Tools": ["SQL", "Oracle 9.x"]})

    def test_repeated_highlights_and_empty_assignments(self):
        duty = "Delivered testing for the Reel Star mobile app."
        highlight = "Reel Star mobile app."
        source = (
            f"Taylor Example\nProfessional Experience\nAcme\n- {duty}\n"
            f"Beta\nSelected Project Highlights\n- {highlight}\n- New project."
        )
        data = resume(projects=[
            Project(employer="Acme", client="Acme", description=duty, responsibilities=[duty],
                    sub_projects=[dict(title="Reel Star")]),
            Project(employer="Beta", responsibilities=[highlight, "New project."]),
        ])
        verify_resume(data, source)
        first, second = data.projects
        self.assertEqual(first.responsibilities, [duty])
        self.assertEqual(first.description, "")
        self.assertEqual(first.client, "")
        self.assertEqual(first.sub_projects, [])
        self.assertEqual(second.responsibilities, ["New project."])

    def test_inline_tool_list_stops_before_project_duties(self):
        data = resume()
        verify_resume(data, (
            "Taylor Example\nTech Stack: Postman, GitHub Copilot (Chat,\nAgent mode), SQL\n"
            "- Tested core workflows, including customer onboarding, order management.\n"
            "- Directed accessibility checks, maximizing test coverage across critical digital journeys."
        ))
        self.assertEqual(data.skills, {"Technical Skills": ["Postman", "GitHub Copilot (Chat, Agent mode)", "SQL"]})

    def test_verify_products_domains_and_aliases(self):
        raw = (
            "Taylor Example\nSkills\nTools: SOAP UI, SoapUI, TestRail, Test Rail, HP- ALM, ALM, "
            "MSVS Load Tester, MSVS Load Test, MS SQL Server, MS SQL Server2005/2008, InSpec\n"
            "Cloud: AWS\nERP: SAP S/4HANA, AP, AR, Fixed Assets\nTesting: mobile testing, Salesforce\n"
            "Health Insurance: Claims\nGeneral Insurance: Underwriting\nEducation\nBSc\nWon award."
        )
        data = resume(
            skills={"Cloud": ["AWS (EC2, S3)", "GCP"]},
            education=["BSc", "BSc."],
            achievements=["Won award.", "Won award"],
        )
        warnings = verify_resume(data, raw)
        self.assertEqual(data.skills["Cloud"], ["AWS"])
        self.assertEqual(
            data.skills["Tools"],
            ["SOAP UI", "TestRail", "HP- ALM", "MSVS Load Tester", "MS SQL Server", "InSpec"],
        )
        self.assertEqual(data.skills["Testing"], ["mobile testing", "Salesforce"])
        self.assertEqual(data.skills["ERP"], ["SAP S/4HANA", "AP", "AR", "Fixed Assets"])
        self.assertEqual(data.skills["Health Insurance"], ["Claims"])
        self.assertEqual(data.skills["General Insurance"], ["Underwriting"])
        self.assertEqual(data.achievements, ["Won award."])
        self.assertEqual(data.education, ["BSc"])
        self.assertTrue(any("GCP" in warning for warning in warnings))

    def test_dates_stay_with_roles_and_descriptions_stay_with_clients(self):
        source = (
            "Employer A | QA | Apil 2020 – Jun 2021\nParent duty.\n"
            "Client: Bupa\nProject: Claims\nProject Description: Claims overview.\n"
            "Responsibilities:\n- Ran checks.\n1. Collect\n2. Verify\n"
            "Client: Bank\nProject: Cards\nProject Description: Cards overview.\n"
            "Employer B | QA | Jul 2021 – Present"
        )
        data = resume(
            projects=[
                Project(
                    employer="Employer A",
                    role="QA",
                    responsibilities=["Parent duty."],
                    sub_projects=[
                        dict(
                            client="Bupa",
                            title="Claims",
                            duration="Jul 2021 – Present",
                            responsibilities=["Parent duty.", "Ran checks.\n1. Collect\n2. Verify"],
                        ),
                        dict(client="Bank", title="Cards", responsibilities=["Parent duty."]),
                    ],
                ),
                Project(employer="Employer B", role="QA"),
                Project(role="QA"),
            ]
        )
        issues = verify_resume(data, source)
        self.assertEqual(len(data.projects), 2)
        parent = data.projects[0]
        self.assertEqual(parent.duration, "Apr 2020 – Jun 2021")
        self.assertEqual(parent.responsibilities, ["Parent duty."])
        self.assertEqual([c.duration for c in parent.sub_projects], ["", ""])
        self.assertEqual(
            [c.description for c in parent.sub_projects], ["Claims overview.", "Cards overview."]
        )
        self.assertEqual(parent.sub_projects[0].responsibilities, ["Ran checks.\n1. Collect\n2. Verify"])
        self.assertTrue(issues)

    def test_clientless_word_projects_keep_complete_overviews_and_duties(self):
        doc = Document()
        doc.add_paragraph("Taylor Example")
        for title, period in (("Ledger", "MAR22 - Till now"), ("Archive", "Jan 2010 - Apr\n2018")):
            table = doc.add_table(rows=0, cols=2)
            for label, value in (
                ("Name of the Project:", title), ("Project Duration :", period), ("Role", "Developer"),
                ("Project Overview", f"{title} handles records.\nFunctions listed below:\nSearch and export."),
                ("My Responsibilities", "Checked records.\nBuilt reports."),
            ):
                left, right = table.add_row().cells
                left.text, right.text = label, value
        upload = BytesIO()
        doc.save(upload)
        source = load_source(".docx", upload.getvalue(), preserve_layout=True)
        data = resume(projects=[Project(title="Ledger", role="Developer")])
        issues = verify_resume(data, clean_text(source.text), source.tables)
        self.assertEqual([p.title for p in data.projects], ["Ledger", "Archive"])
        self.assertEqual([p.duration for p in data.projects], ["Mar 2022 \u2013 Present", "Jan 2010 \u2013 Apr 2018"])
        for p in data.projects:
            self.assertEqual(p.role, "Developer")
            self.assertEqual(p.description, f"{p.title} handles records. Functions listed below: Search and export.")
            self.assertEqual(p.responsibilities, ["Checked records.", "Built reports."])
        self.assertFalse(data.additional_info)
        self.assertFalse(issues)

    def test_history_and_numbered_projects_with_the_same_client(self):
        text = (
            "Taylor Example\nEmployment History\nEngineer | Systems | Jan 2010 - Present\nPROJECTS\n"
            "Project 1: Ledger\nEmployer: Systems\nClient: NBN\nRole: Engineer\n"
            "Project Period: MAR22 - Till now\nMy Responsibilities:\n- Checked records.\n"
            "Project 2: Archive\nEmployer: Systems\nClient: NBN\nRole: Engineer\n"
            "Dates: Jan 2010 - Apr\n2018\nMy Responsibilities:\n- Checked records."
        )
        data = resume(projects=[
            Project(employer="Systems", client="NBN", title=t, role="Engineer")
            for t in ("Archive", "Ledger")
        ])
        verify_resume(data, text)
        self.assertEqual([(p.title, p.duration) for p in data.projects], [
            ("Archive", "Jan 2010 \u2013 Apr 2018"), ("Ledger", "Mar 2022 \u2013 Present"),
        ])
        self.assertTrue(all(p.responsibilities == ["Checked records."] for p in data.projects))

    def test_repeated_employer_appointments_are_verified_before_grouping(self):
        data = resume(projects=[Project(employer="NBN", role="Engineer") for _ in range(2)])
        verify_resume(data, "Taylor Example\nExperience\nEngineer | NBN | MAR22 - Till now\n"
                      "Engineer | NBN | Jan 2010 - Apr\n2018")
        self.assertEqual([p.duration for p in data.projects], ["Mar 2022 \u2013 Present", "Jan 2010 \u2013 Apr 2018"])

    def test_repeated_subproject_duties_belong_to_each_child(self):
        data = resume(projects=[Project(employer="Systems", role="Engineer", sub_projects=[
            dict(title=t, responsibilities=["Ran checks."]) for t in ("Loans", "Claims")
        ])])
        verify_resume(data, "Taylor Example\nEngineer | Systems | Jan 2021 - Present\n"
                      "Project: Loans\nResponsibilities:\n- Ran checks.\n"
                      "Project: Claims\nResponsibilities:\n- Ran checks.")
        parent, = data.projects
        self.assertFalse(parent.responsibilities)
        self.assertEqual([c.responsibilities for c in parent.sub_projects], [["Ran checks."], ["Ran checks."]])

    def test_role_only_and_listed_overview(self):
        data = resume(projects=[Project(role="Analyst", duration="MAR22 Till now"), Project(title="Atlas")])
        verify_resume(data, "Taylor Example\nRole: Analyst\nProject Duration: MAR22 Till now\n"
                      "Name of the Project: Atlas\nRole: Developer\nProject Overview: Modules listed below:\n"
                      "- Search\n- Export\nMy Responsibilities:\n- Maintained search.")
        role, project = data.projects
        self.assertEqual(role.duration, "Mar 2022 \u2013 Present")
        self.assertEqual(project.role, "Developer")
        self.assertEqual(project.description, "Modules listed below: Search Export")
        self.assertEqual(project.responsibilities, ["Maintained search."])

    def test_extracted_location_row_is_not_a_second_employer(self):
        data = resume(projects=[
            Project(role="Engineer", employer="Systems", responsibilities=["Built reports."]),
            Project(role="Melbourne", employer="Australia", responsibilities=["Built reports."]),
        ])
        verify_resume(data, "Taylor Example\nExperience\nEngineer | Systems\n"
                      "Melbourne, Australia | Jan 2020 - Present\n- Built reports.")
        job, = data.projects
        self.assertEqual(job.employer, "Systems")
        self.assertEqual(job.duration, "Jan 2020 \u2013 Present")

    def test_recovered_client_projects_do_not_repeat_overviews_as_duties(self):
        data = resume()
        verify_resume(data, "Taylor Example\nProject 1: Core\nClient: Lloyds Banking Group\n"
                      "Duration: Jan 2018 - Feb 2019\nProject Overview: First system.\n"
                      "My Responsibilities:\n- Checked totals.\n"
                      "Project 2: Core Services\nClient: Lloyds Banking Group\n"
                      "Duration: Feb 2020 - MAR22\nProject Overview: Second system.\n"
                      "My Responsibilities:\n- Checked totals.")
        self.assertEqual([p.duration for p in data.projects], ["Jan 2018 \u2013 Feb 2019", "Feb 2020 \u2013 Mar 2022"])
        self.assertEqual([p.description for p in data.projects], ["First system.", "Second system."])
        self.assertTrue(all(p.responsibilities == ["Checked totals."] for p in data.projects))

    def test_clientless_project_columns_keep_each_rows_dates_and_overview(self):
        doc = Document()
        table = doc.add_table(rows=0, cols=4)
        for row in (
            ("Project Overview", "Project", "Duration", "Role"),
            ("First part.\nSecond part.", "Ledger", "Jan 2020 - Feb 2021", "Analyst"),
            ("Archive records.", "Archive", "MAR22 - Till now", "Engineer"),
        ):
            for cell, value in zip(table.add_row().cells, row):
                cell.text = value
        upload = BytesIO()
        doc.save(upload)
        source = load_source(".docx", upload.getvalue(), preserve_layout=True)
        data = resume(candidate_name="")
        verify_resume(data, clean_text(source.text), source.tables)
        self.assertEqual([(p.title, p.duration, p.description) for p in data.projects], [
            ("Ledger", "Jan 2020 \u2013 Feb 2021", "First part. Second part."),
            ("Archive", "Mar 2022 \u2013 Present", "Archive records."),
        ])

    def test_conflicting_periods_are_flagged(self):
        source = "Employment Summary\nVML Jun 2022 – Jun 2026\nExperience\nVML Nov 2021 – Till Date"
        data = resume(projects=[Project(employer="VML", duration="Nov 2021 – Till Date")])
        self.assertTrue(any("conflicting duration" in issue for issue in verify_resume(data, source)))
        self.assertEqual(data.projects[0].duration, "Nov 2021 \u2013 Present")

    def test_concurrent_duplicate_upload_and_three_real_word_layouts(self):
        doc = Document()
        for line in (
            "Taylor Example",
            "Skills",
            "Tools: Python",
            "VML | QA | Jan 2020 – Jun 2021",
            "Parent duty.",
            "Client: Bupa",
            "Project: Claims",
            "Tested claims.",
        ):
            doc.add_paragraph(line)
        stream = BytesIO()
        doc.save(stream)
        content = stream.getvalue()
        result = resume(
            projects=[
                Project(
                    employer="VML",
                    role="QA",
                    responsibilities=["Parent duty."],
                    sub_projects=[dict(client="Bupa", title="Claims", responsibilities=["Tested claims."])],
                )
            ]
        )
        with (
            TemporaryDirectory() as tmp,
            patch("resume_automation.core.cache.load_source", wraps=load_source) as parse,
            patch("resume_automation.core.cache.request_resume", return_value=result) as extract,
        ):
            with ThreadPoolExecutor(max_workers=3) as pool:
                entries = list(
                    pool.map(lambda _: cached_resume(".docx", content)[0].model_dump_json(), range(3))
                )
            self.assertEqual(len(set(entries)), 1)
            for template in ("template1", "template2", "template3"):
                path, _ = render_document(".docx", content, Path(tmp) / template, template_id=template)
                text = "\n".join(Document(path).element.body.xpath(".//w:t/text()"))
                for fact in ("Parent duty.", "Tested claims.", "VML", "Bupa"):
                    self.assertEqual(text.count(fact), 1)
            parse.assert_called_once()
            extract.assert_called_once()

    def test_native_word_numbering_preserves_all_six_substeps(self):
        doc = Document()
        doc.add_paragraph("Test procedure", style="List Bullet")
        for n in range(1, 7):
            doc.add_paragraph(f"Verify case {n}", style="List Number")
        upload = BytesIO()
        doc.save(upload)
        source = load_source(".docx", upload.getvalue(), preserve_layout=True)
        for n in range(1, 7):
            self.assertIn(f"{n}. Verify case {n}", source.text)

    def test_omitted_employer_recovered_from_one_dated_role_block(self):
        text = (
            "Experience\nQuality Engineer | Planit Testing | Jan 2020 - Dec 2022\n"
            "- Managed quality.\nClient: Bank One\nProject: Billing\n"
            "Project Description: Processes payments.\nClient: Bank Two\nProject: Claims\n"
            "Project Description: Tracks claims."
        )
        data = resume(
            projects=[
                Project(client="Bank One", title="Billing", role="Quality Engineer"),
                Project(client="Bank Two", title="Claims", role="Quality Engineer"),
            ]
        )
        verify_resume(data, text)
        self.assertEqual(len(data.projects), 1)
        parent = data.projects[0]
        self.assertEqual(parent.employer, "Planit Testing")
        self.assertEqual(parent.responsibilities, ["Managed quality."])
        self.assertEqual([c.client for c in parent.sub_projects], ["Bank One", "Bank Two"])
        self.assertEqual(
            [c.description for c in parent.sub_projects], ["Processes payments.", "Tracks claims."]
        )
        self.assertFalse(any(c.duration for c in parent.sub_projects))

    def test_recovers_all_five_table_descriptions_under_the_employer(self):
        doc = Document()
        doc.add_paragraph("Taylor Example")
        doc.add_paragraph("Engineer | VML | Jan 2020 - Dec 2022")
        table = doc.add_table(rows=1, cols=3)
        for cell, label in zip(table.rows[0].cells, ("Project Description", "Project", "Client")):
            cell.text = label
        children = []
        expected = []
        for n in range(5):
            title, client, description = f"Module {n}", f"Client {n}", f"Processes records for region {n}."
            expected.append(description)
            for cell, value in zip(table.add_row().cells, (description, title, client)):
                cell.text = value
            children.append({"title": title, "client": client})
        upload = BytesIO()
        doc.save(upload)
        with patch(
            "resume_automation.core.cache.request_resume",
            return_value=resume(projects=[Project(role="Engineer", employer="VML", sub_projects=children)]),
        ):
            data, _ = cached_resume(".docx", upload.getvalue())
        self.assertEqual(len(data.projects), 1)
        self.assertEqual([child.description for child in data.projects[0].sub_projects], expected)

    def test_review_is_shared_and_stale_correction_is_rejected(self):
        content = b"Taylor Example\nUses Python and SQL."
        with patch(
            "resume_automation.core.cache.request_resume",
            return_value=resume(skills={"Languages": ["SQL"]}),
        ) as extract:
            original, _ = cached_resume(".txt", content)
            corrected = original.model_copy(update={"skills": {"Languages": ["Python", "SQL"]}})
            digest = sha256(content).hexdigest()
            saved, _ = save_review(digest, original.model_dump(), corrected.model_dump())
            self.assertEqual(cached_resume(".txt", content)[0], saved)
            self.assertEqual(saved.skills["Languages"], ["Python", "SQL"])
            with self.assertRaisesRegex(ValueError, "changed"):
                save_review(digest, original.model_dump(), original.model_dump())
            extract.assert_called_once()

    def test_failed_extraction_is_retryable(self):
        content = b"Taylor Example\nSkills\nTools: Python"
        with patch(
            "resume_automation.core.cache.request_resume", side_effect=[ValueError(), resume()]
        ) as extract:
            with self.assertRaises(ValueError):
                cached_resume(".txt", content)
            for _ in range(2):
                self.assertEqual(cached_resume(".txt", content)[0].skills, {"Tools": ["Python"]})
            self.assertEqual(extract.call_count, 2)

    def test_clientless_and_nested_details_survive_roster_and_location(self):
        text = (
            "Taylor Example\nCareer Summary\nAnalyst | Old Company | 2010 - 2012\n"
            "Experience\nVienna, Austria | 2020 - 2021\nLedger\nEngineer\nBuilt reports.\n"
            "Loans\nChecked loan requests.\nClaims\nChecked claim requests.\n"
            "Analyst\nReviewed records."
        )
        data = resume(projects=[
            Project(title="Ledger", role="Engineer", responsibilities=["Built reports."], sub_projects=[
                dict(title="Loans", responsibilities=["Checked loan requests."]),
                dict(title="Claims", responsibilities=["Checked claim requests."]),
            ]),
            Project(role="Analyst", description="Reviewed records."),
        ])
        verify_resume(data, text)
        ledger, analyst = data.projects
        self.assertEqual((ledger.title, analyst.description), ("Ledger", "Reviewed records."))
        self.assertEqual([c.responsibilities for c in ledger.sub_projects],
                         [["Checked loan requests."], ["Checked claim requests."]])

    def test_complete_summary_and_grounded_description(self):
        data = resume(summary=["Built services."], projects=[Project(title="Ledger", description="Tracks balances.")])
        verify_resume(data, "Taylor Example\nSummary\nBuilt services. More information.\n"
                      "Project: Ledger\nProject Overview: Tracks balances. More details.")
        self.assertEqual(data.summary, ["Built services. More information."])
        self.assertEqual(data.projects[0].description, "Tracks balances.")

    @patch("resume_automation.core.extractor.configured_llm")
    def test_targeted_duration_repair_and_cache(self, gateway):
        os.environ.pop("RESUME_REPAIR_PASS")
        data = resume(projects=[Project(client="Shared", title=name) for name in ("Ledger", "Archive")])
        evidence = ("Ledger\nArchive\nClient: Shared\nDuration: 2020 - 2021\n"
                    "Client: Shared\nDuration: 2022 - 2023")
        source = SourceDocument("Taylor Example\ntest@example.org\n" + evidence, ["OCR warning"],
                                page_images=[b"other", b"dates"], image_texts=("Education", evidence))
        invoke = gateway.return_value.invoke
        invoke.side_effect = [
            json.dumps({**data.model_dump(), "skills": []}),
            json.dumps({"edits": [
                {"target": "projects.0.duration", "values": ["2022 - 2023"]},
                {"target": "projects.1.duration", "values": ["2020 - 2021"]},
            ]}),
        ]
        with patch("resume_automation.core.cache.load_source", return_value=source):
            result, issues = cached_resume(".pdf", b"shared")
            self.assertEqual(cached_resume(".pdf", b"shared"), (result, issues))
        self.assertEqual(issues, ["OCR warning"])
        self.assertEqual([p.duration for p in result.projects], ["2022 \u2013 2023", "2020 \u2013 2021"])
        self.assertEqual(invoke.call_count, 2)
        repair = invoke.call_args
        self.assertEqual(repair.kwargs["page_images"], [b"dates"])
        self.assertEqual(repair.kwargs["schema_name"], "RepairPatch")
        self.assertNotIn("test@example.org", repair.args[0])
        self.assertEqual(set(json.loads(repair.args[0])["targets"]), {"projects.0.duration", "projects.1.duration"})

    @patch.dict(os.environ, RESUME_REPAIR_PASS="on")
    @patch("resume_automation.core.extractor.configured_llm")
    def test_bad_repairs_are_atomic_and_bounded(self, gateway):
        data = resume(projects=[Project(role="Developer", responsibilities=["Ran checks."], duration="2000 - 2001")])
        invoke = gateway.return_value.invoke
        for index, reply in enumerate([
            RuntimeError("offline"), "invalid",
            '{"edits":[{"target":"candidate_name","values":["Developer"]}]}',
            '{"edits":[{"target":"projects.0.title","values":["Atlas"]},'
            '{"target":"projects.0.duration","values":["2025 - 2026"]}]}',
            '{"edits":[{"target":"projects.0.title","values":["Invented"]}]}',
        ]):
            with self.subTest(reply=reply):
                content = f"Taylor Example\nDeveloper\nAtlas\nRan checks.\n{index}".encode()
                invoke.reset_mock()
                invoke.side_effect = [json.dumps({**data.model_dump(), "skills": []}), reply]
                result, issues = cached_resume(".txt", content)
                self.assertTrue(issues)
                self.assertEqual((result.projects[0].title, result.projects[0].duration), ("", ""))
                self.assertEqual(cached_resume(".txt", content), (result, issues))
                self.assertEqual(invoke.call_count, 2)

    @patch("resume_automation.core.cache.request_repair")
    def test_repair_skipped_for_clean_disabled_and_custom(self, repair):
        with patch("resume_automation.core.cache.request_resume", return_value=resume(projects=[Project(
            client="Shared", description="Ran checks.")])):
            cached_resume(".txt", b"Taylor Example\nShared\nRan checks.")
        with patch.dict(os.environ, RESUME_REPAIR_PASS="on"):
            with patch("resume_automation.core.cache.request_resume", return_value=resume(summary=["Ran checks."])):
                cached_resume(".txt", b"Taylor Example\nRan checks.")
            cached_resume(".txt", b"Taylor Example\nDeveloper\nRan checks.",
                          lambda _: resume(projects=[Project(role="Developer", description="Ran checks.")]))
        repair.assert_not_called()

    @patch.dict(os.environ, RESUME_REPAIR_PASS="on")
    @patch("resume_automation.core.extractor.configured_llm")
    def test_repair_attributes_an_overview_without_duplicating_it(self, gateway):
        data = resume(projects=[Project(title=name, client="Shared") for name in ("Alpha", "Beta")])
        content = b"Taylor Example\nAlpha\nBeta\nClient: Shared\nProject Overview: Processes orders."
        gateway.return_value.invoke.side_effect = [
            json.dumps({**data.model_dump(), "skills": []}),
            '{"edits":[{"target":"projects.1.description","values":["Processes orders."]}]}',
        ]
        result, issues = cached_resume(".txt", content)
        self.assertFalse(issues)
        self.assertEqual([p.description for p in result.projects], ["", "Processes orders."])
        self.assertFalse(result.additional_info)

    @patch.dict(os.environ, RESUME_REPAIR_PASS="on")
    @patch("resume_automation.core.extractor.configured_llm")
    def test_repair_missing_summary_and_misclassified_certificate(self, gateway):
        content = (b"Taylor Example\nSummary\n2020 - 2022 Built APIs.\nSkills\nTools: SQL\n"
                   b"Certifications\nSQL\nISTQB")
        data = resume(certifications=["SQL", "ISTQB"])
        gateway.return_value.invoke.side_effect = [
            json.dumps({**data.model_dump(), "skills": [{"category": "Tools", "items": ["SQL"]}]}),
            '{"edits":[{"target":"summary","values":["2020 - 2022 Built APIs."]},'
            '{"target":"certifications","values":["SQL"]}]}',
        ]
        result, issues = cached_resume(".txt", content)
        self.assertFalse(issues)
        self.assertEqual(result.summary, ["2020 - 2022 Built APIs."])
        self.assertEqual(result.skills, {"Tools": ["SQL"]})
        self.assertEqual(result.certifications, ["ISTQB"])
