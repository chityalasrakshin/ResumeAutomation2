import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile

from docx import Document
from docx.oxml.ns import qn
from huggingface_hub.errors import LocalEntryNotFoundError
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from lxml import etree

from resume_automation.cli import discover, main, process
from resume_automation.compat.table.coverage import source_coverage
from resume_automation.compat.table.extraction import SourceDocument, extract_source, load_source_with_docling
from resume_automation.compat.table.overviews import sections
from resume_automation.compat.table.presentation import display_duration, resume_filename
from resume_automation.compat.table.schema import CoforgeResumeSchema
from resume_automation.compat.table.template_engine import populate_coforge_document
from resume_automation.core.extractor import request_json
from resume_automation.core.pipeline import _legacy_graph, build_graph, verify
from resume_automation.paths import MASTER_TEMPLATE as MASTER
from resume_automation.paths import resolve_input_path
from resume_automation.templates.registry import TEMPLATE_REGISTRY, ResumeTemplate

from .canonical_fixtures import canonical_json, canonical_payload, isolate_cache


def payload():
    projects = [dict(organization_name=f"Org {i}", project_title=f"Project {i}", descriptive_title=False,
                     role="Engineer", duration=f"January 202{i} to March 202{i}", description="Reviewed data.",
                     responsibilities=["Checked records."]) for i in (3, 2, 1)]
    return dict(full_name="Test Candidate", private_names=[], email="candidate@example.org", phone="555-0102", profile_summary=["Builds tools."],
                technical_skills={"Languages": ["Python"]}, education=[], achievements=[], total_experience="", certifications=["Certificate A"],
                projects=projects, missing_sections=[], confidence_score=0.9)


def router_json(data):
    return json.dumps({**data, "technical_skills": [
        {"category": category, "items": items} for category, items in data["technical_skills"].items()
    ]})


class PipelineTests(unittest.TestCase):
    @patch.dict(os.environ, {"API_KEY": "test-key"})
    @patch("resume_automation.core.gateway.requests.post")
    def test_vision_payload_and_text_inputs(self, post):
        response = post.return_value
        response.status_code = 200
        response.is_redirect = False
        response.json.return_value = {"choices": [{"message": {"content": "{}"}}]}
        self.assertEqual(request_json(("Taylor Example", [b"abc", b"def"])), "{}")
        self.assertEqual(post.call_args.kwargs["json"]["messages"][1], {
            "role": "user", "content": [
                {"type": "text", "text": "Taylor Example"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,YWJj", "detail": "high"}},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,ZGVm", "detail": "high"}},
            ],
        })
        for source in ("Taylor Example", ("Taylor Example", [])):
            request_json(source)
            self.assertEqual(post.call_args.kwargs["json"]["messages"][1]["content"], "Taylor Example")
        self.assertEqual(post.call_count, 3)

    @patch.dict(os.environ, {"API_KEY": "test-key"})
    @patch("resume_automation.core.gateway.requests.post")
    def test_vision_rejection_retries_once_as_text(self, post):
        success = Mock(status_code=200, is_redirect=False)
        success.json.return_value = {"choices": [{"message": {"content": "{}"}}]}
        for status in (400, 415, 422):
            with self.subTest(status=status):
                post.reset_mock()
                post.side_effect = [Mock(status_code=status), success]
                self.assertEqual(request_json(("Taylor Example", [b"abc"])), "{}")
                first, retry = [call.kwargs["json"] for call in post.call_args_list]
                self.assertIsInstance(first["messages"][1]["content"], list)
                self.assertEqual(retry["messages"][1]["content"], "Taylor Example")
                self.assertEqual(first["response_format"], retry["response_format"])
                self.assertEqual(first["messages"][0], retry["messages"][0])

    def test_template_one_package_matches_pre_registry_output(self):
        # Hash every uncompressed part of the pre-refactor DOCX (including media
        # and relationships). ZIP compression can differ between platforms.
        expected = "4f3d7165b6a0b448c95f606c150e14cca096a3f916328a3dc87eb3e9acaa852d"
        bundled = Path(__file__).resolve().parents[1] / "src/resume_automation_template1/resources/master_template.docx"
        source = SourceDocument(self.markdown, [])
        graph = _legacy_graph(template_path=bundled, output_dir=self.folder, extractor=lambda _: self.data)
        with patch("resume_automation.compat.table.pipeline.load_source_with_docling", return_value=source):
            status = process(graph, self.source, True)
        from resume_automation_template1.studio import conversion as pinned
        with patch.object(pinned, "extract_source", return_value=self.data):
            studio, _ = pinned.render_document(".txt", self.markdown.encode(), self.folder, bundled)
        for path in (Path(status.removeprefix("Generated ")), studio):
            with self.subTest(path=path):
                self.assertEqual(path.name, "Test Candidate - Engineer.docx")
                digest = sha256()
                with ZipFile(path) as package:
                    for name in sorted(package.namelist()):
                        digest.update(name.encode() + b"\0" + sha256(package.read(name)).digest())
                self.assertEqual(digest.hexdigest(), expected)

    def test_registry_selects_layout_and_isolates_checkpoints(self):
        universal = TEMPLATE_REGISTRY["template_2"]
        renderer = Mock(side_effect=universal.renderer)
        fixture = ResumeTemplate(universal.master, lambda _: "Alternate.docx", renderer)
        graph = build_graph(output_dir=self.folder, extractor=lambda _: self.data)
        with patch.dict(TEMPLATE_REGISTRY, fixture=fixture):
            default = process(graph, self.source, True)
            with patch("resume_automation.compat.universal.pipeline.load_source_with_docling", return_value=SourceDocument(self.markdown, [])):
                alternate = process(graph, self.source, True, template_id="fixture")
            self.assertNotEqual(Path(default).parent, Path(alternate).parent)
            self.assertEqual(Path(alternate).name, "Alternate.docx")
            self.assertEqual(process(graph, self.source, template_id="fixture"), alternate)
            renderer.assert_called_once()
        with self.assertRaisesRegex(ValueError, "Unknown resume template"):
            process(graph, self.source, template_id="fixture")

    def test_builtin_layouts_pass_the_same_cached_resume_to_the_renderer(self):
        from resume_automation.templates.registry import DEFAULT_TEMPLATE_ID, TEMPLATE2_ID, TEMPLATE3_ID
        from resume_automation.templates.renderer import write_canonical

        extract = Mock(return_value=self.data)
        graph = build_graph(output_dir=self.folder, extractor=extract)
        with patch("resume_automation.templates.renderer.write_canonical", wraps=write_canonical) as render, patch(
            "resume_automation.templates.preview.optional_preview", return_value=None
        ):
            for template in (DEFAULT_TEMPLATE_ID, TEMPLATE2_ID, TEMPLATE3_ID):
                process(graph, self.source, True, template_id=template)
        extract.assert_called_once()
        calls = render.call_args_list
        self.assertEqual([call.kwargs["table"] for call in calls], [True, False, False])
        self.assertEqual(calls[0].args[0], calls[1].args[0])
        self.assertEqual(calls[1].args[0], calls[2].args[0])

    def test_discover_single_resume_and_folder(self):
        other = self.folder / "another resume.PDF"
        other.touch()
        legacy = self.folder / "legacy.doc"
        legacy.touch()
        self.assertEqual(discover(other), [other])
        self.assertEqual(discover(self.folder), sorted([self.source, other, legacy]))
        self.assertEqual(discover(legacy), [legacy])
        unknown = self.folder / "unknown.bin"
        unknown.touch()
        with self.assertRaisesRegex(ValueError, "Unsupported resume"):
            discover(unknown)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            discover(self.folder / "missing.pdf")

    def test_legacy_inputs_path_redirects_to_local_inbox(self):
        legacy_dir = self.folder / "Inputs"
        inbox_dir = self.folder / "local_data" / "incoming"
        legacy_file = legacy_dir / "resume.pdf"
        inbox_file = inbox_dir / legacy_file.name
        legacy_dir.mkdir(parents=True)
        inbox_dir.mkdir(parents=True)
        (legacy_dir / "still-open.pdf").touch()
        inbox_file.touch()
        with patch("resume_automation.paths.LEGACY_INPUT_DIR", legacy_dir), patch(
                "resume_automation.paths.INPUT_DIR", inbox_dir), patch(
                "resume_automation.cli.LEGACY_INPUT_DIR", legacy_dir), patch(
                "resume_automation.cli.INPUT_DIR", inbox_dir):
            self.assertEqual(resolve_input_path(legacy_file), inbox_file)
            self.assertEqual({path.name for path in discover(legacy_dir)}, {
                "resume.pdf", "still-open.pdf"
            })
            self.assertEqual({path.name for path in discover(inbox_dir)}, {
                "resume.pdf", "still-open.pdf"
            })

    @patch("resume_automation.core.extractor.request_json")
    def test_cli_single_document_goes_to_default_output(self, gateway):
        gateway.return_value = canonical_json(self.data)
        target = self.folder / "output"
        with patch("resume_automation.cli.OUTPUT_DIR", target), patch.object(
                sys, "argv", ["batch_run.py", "--inputs", str(self.source), "--approve-all"]
        ), redirect_stdout(StringIO()):
            self.assertEqual(main(), 0)
        generated, = target.glob("*/Test Candidate - Engineer.docx")
        projects = [t for t in Document(generated).tables if t.cell(0, 0).text.startswith("Name of the Project")]
        self.assertEqual(len(projects), len(self.data["projects"]))
        self.assertTrue((target / "checkpoints.sqlite").is_file())

    def setUp(self):
        isolate_cache(self)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.source = self.folder / "input.docx"
        self.data = payload()
        doc = Document()
        doc.add_paragraph("Test Candidate\ncandidate@example.org\n555-0102\nBuilds tools.\nPython\nCertificate A")
        for project in self.data["projects"]:
            for value in (v for v in project.values() if isinstance(v, (str, list))):
                doc.add_paragraph(value if isinstance(value, str) else value[0])
        doc.save(self.source)
        converter_patch = patch("resume_automation.compat.table.extraction.get_converter")
        self.converter = converter_patch.start().return_value
        self.addCleanup(converter_patch.stop)
        self.conversion = self.converter.convert.return_value
        self.conversion.status.value = "success"
        self.conversion.errors = []
        self.markdown = "\n".join(p.text for p in doc.paragraphs)
        self.conversion.document.export_to_markdown.return_value = self.markdown

    def test_project_table_row0_organization_header(self):
        self.data["projects"][1]["duration"] = ""
        target = self.folder / "out.docx"
        populate_coforge_document(self.data, MASTER, target)
        doc = Document(target)
        self.assertEqual(len(doc.tables), 6)
        skills = doc.tables[1].rows[1].cells[0].paragraphs
        self.assertEqual([(p.text, p.runs[0].bold) for p in skills],
                         [("Languages", True), ("Python", False)])
        master = Document(MASTER).tables[3]
        for tbl, org in zip(doc.tables[3:], (3, 1, 2)):
            self.assertEqual(tbl.cell(0, 0).text, "Name of the Project/Organization: Org " + str(org))
            self.assertEqual(tbl.rows[4].cells[-1].paragraphs[0].style.name, "List Paragraph")
            for xpath in ("./w:tblPr", "./w:tblGrid", "./w:tr/w:tc/w:tcPr"):
                self.assertEqual([etree.tostring(e) for e in tbl._tbl.xpath(xpath)],
                                 [etree.tostring(e) for e in master._tbl.xpath(xpath)])
        self.assertEqual(doc.tables[5].rows[2].cells[1].text, "")
        self.assertEqual(doc.tables[5].rows[2].cells[-1].text, "Project 2")

    def test_empty_header_footer_layout_tables_are_removed(self):
        template = Document(MASTER)
        template.sections[0].header.paragraphs[0].text = "Candidate contact"
        template.sections[0].footer.paragraphs[0].text = "Resume footer"
        source = self.folder / "template.docx"
        template.save(source)

        generated = Document(populate_coforge_document(self.data, source, self.folder / "clean.docx"))
        section = generated.sections[0]
        self.assertEqual(section.header.tables, [])
        self.assertEqual(section.footer.tables, [])
        self.assertEqual(section.header.paragraphs[0].text, "Candidate contact")
        self.assertEqual(section.footer.paragraphs[0].text, "Resume footer")

    def test_role_only_and_display_dates(self):
        self.data["private_names"] = ["Banking"]
        self.data["projects"][0].update(role="Developer, HSN Tech Solutions", duration="03/2016 – 09/2017",
                                        description="Delivered reports for Org 3 in Banking.")
        self.data["projects"][1].update(role="Consultant | Banking", duration="Sept. 2021 to current")
        self.data["projects"][2].update(duration="2019-2021")
        doc = Document(populate_coforge_document(self.data, MASTER, self.folder / "roles.docx"))
        for table, role, dates in zip(doc.tables[3:], ["Consultant | Banking", "Engineer", "Developer, HSN Tech Solutions"],
                                      ["Sep 2021 - Present", "", "Mar 2016 - Sep 2017"]):
            self.assertEqual(table.rows[3].cells[-1].text, role)
            self.assertEqual(table.rows[2].cells[1].text, dates)
        self.assertEqual(doc.tables[5].rows[1].cells[-1].text, "Delivered reports for Org 3 in Banking.")

    def test_projects_ordered_by_end_date_with_undated_last(self):
        durations = ["2020 - 2022", "Jan 2023 - Present", "03/2021 - 04/2022", "", "2024"]
        self.data["projects"] = [dict(self.data["projects"][0], organization_name=str(i), duration=duration)
                                 for i, duration in enumerate(durations)]
        doc = Document(populate_coforge_document(self.data, MASTER, self.folder / "ordered.docx"))
        self.assertEqual([table.cell(0, 0).text for table in doc.tables[3:]],
                         [f"Name of the Project/Organization: {i}" for i in (1, 4, 2, 0, 3)])

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_source_date_ranges_and_candidate_filename(self, gateway):
        for project in self.data["projects"]:
            project["duration"] = ""
        self.data["projects"][0]["role"] = "Sr. Performance Lead Consultant"
        self.data["full_name"] = 'Test: Candi?date'
        gateway.return_value = router_json(self.data)
        source = SourceDocument("Client: Org 1\nPeriod:\nMar'25 to March 2026\n"
                                "Client: Org 2\nDuration: 2025-03 - ongoing\n"
                                "Client: Org 3 (03/2025 to 03/2026)", [])
        data = CoforgeResumeSchema.model_validate(extract_source(source))
        self.assertEqual(resume_filename(data), "Test Candidate - Performance Lead.docx")
        self.assertEqual([display_duration(p.duration) for p in data.projects], [
            "Mar 2025 - Mar 2026", "Mar 2025 - Present", "Mar 2025 - Mar 2026"])
        for i, month in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1):
            self.assertEqual(display_duration(f"{i:02}/2025 to 2026-{i:02}"), f"{month} 2025 - {month} 2026")
        for start in ("23/08/2024", "2024-08-23", "23rd August 2024", "August 23, 2024", "Aug2024"):
            with self.subTest(start=start):
                self.assertEqual(display_duration(f"{start} to Current"), "Aug 2024 - Present")

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_shared_employment_dates_survive_client_split(self, gateway):
        entries = [("Retail Co", "Built retail dashboards."), ("Bank Co", "Moved historical records."),
                   ("Utility Co", "Designed billing extracts."), ("Retail Co", "Reviewed historical invoices.")]
        self.data["projects"] = [dict(self.data["projects"][0], organization_name=name,
                                      project_title=duty.split()[1].title() + " Analysis",
                                      duration="", responsibilities=[duty]) for name, duty in entries]
        gateway.return_value = router_json(self.data)
        source = SourceDocument("Employment history\nConsulting Firm\nPeriod: 23/08/2024 - Till Date\n"
                                "- Retail Co\nBuilt retail dashboards.\n- Bank Co\n"
                                "Project dates: Oct2024 - Feb2025\nMoved historical records.\n"
                                "- Utility Co\nDesigned billing extracts.\nEarlier Firm\n"
                                "Period: Oct2023 - July2024\no Retail Co – Reviewed historical invoices.", [])
        data = CoforgeResumeSchema.model_validate(extract_source(source))
        self.assertEqual([p.organization_name for p in data.projects], [name for name, _ in entries])
        doc = Document(populate_coforge_document(data, MASTER, self.folder / "shared-period.docx"))
        self.assertEqual([t.rows[2].cells[1].text for t in doc.tables if len(t.rows) >= 5
                          and t.rows[2].cells[0].text.strip() == "Duration"],
                         ["Aug 2024 - Present", "Aug 2024 - Present", "Oct 2024 - Feb 2025",
                          "Oct 2023 - Jul 2024"])

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_source_names_awards_degrees_and_contacts_in_generated_resume(self, gateway):
        self.data["projects"] = [self.data["projects"][0]]
        self.data["projects"][0].update(organization_name="Banking Client",
                                        responsibilities=["Supported VISA, Mastercard, PULSE and Ethoca."])
        self.data["profile_summary"].append("candidate@example.org")
        self.data["education"] = ["Class XII"]
        self.data["total_experience"] = "13.5 years"
        gateway.return_value = router_json(self.data)
        source = SourceDocument(
            "Project Title: Project 3\nClient: Citi Bank\nResponsibilities\n"
            "- Supported VISA, Mastercard, PULSE and Ethoca.\n"
            "Professional Achievements/Awards\n- Earned the client excellence award.\n"
            "Educational Qualifications\n- MCA (PG)\n- BCA (UG)\n- Class XII", [])
        resume = CoforgeResumeSchema.model_validate(extract_source(source))
        self.assertEqual(source_coverage(resume, source, repair=True), [])
        resume.achievements.append("555 0102")
        target = self.folder / "restored.docx"
        doc = Document(populate_coforge_document(resume, MASTER, target))
        self.assertIn("Citi Bank", doc.tables[3].cell(0, 0).text)
        self.assertEqual(doc.tables[3].rows[4].cells[-1].text, "Supported VISA, Mastercard, PULSE and Ethoca.")
        self.assertEqual(doc.tables[4].cell(1, 0).text, "Earned the client excellence award.")
        self.assertEqual(doc.tables[5].cell(1, 0).text, "MCA (PG)\nBCA (UG)")
        for text in ("Class XII", "candidate@example.org", "555 0102", "13.5 years"):
            self.assertNotIn(text, doc.element.body.xml)

        template = Document(MASTER)
        table = template.add_table(rows=2, cols=1)
        table.cell(0, 0).text = "Total Experience"
        path = self.folder / "experience-template.docx"
        template.save(path)
        doc = Document(populate_coforge_document(resume, path, target))
        self.assertEqual(doc.tables[4].cell(1, 0).text, "13.5 years")

    def test_reference_list_formatting(self):
        self.data["profile_summary"] = ["Career Objective", "Builds tools. Tests APIs.", "Professional Summary:",
                                        "Sr.", "Worked as a Sr.", "Performance Lead."]
        self.data["technical_skills"] = {"Platforms": ["Sales Cloud, AWS (EC2, S3)"]}
        doc = Document(populate_coforge_document(self.data, MASTER, self.folder / "lists.docx"))
        summary = doc.tables[0].cell(1, 0).paragraphs[1:]
        category, *skills = doc.tables[1].cell(1, 0).paragraphs
        self.assertEqual([p.text for p in summary], ["Builds tools.", "Tests APIs.", "Worked as a Sr. Performance Lead."])
        for root in (doc.element.body, doc.styles.element):
            self.assertFalse(root.xpath(".//w:tblHeader | .//w:cantSplit | .//w:keepNext | .//w:keepLines"
                                        " | .//w:pageBreakBefore | .//w:br[@w:type='page']"))
        gaps = [p for p in doc.paragraphs if not p.text.strip() and not p._p.xpath(".//w:drawing | .//w:pict")]
        self.assertEqual(len(gaps), 4)  # Profile to skills, skills to certifications, and two project gaps.
        for gap in gaps:
            self.assertEqual(gap._p.getprevious().tag, qn("w:tbl"))
            self.assertEqual(gap._p.getnext().tag, qn("w:tbl"))
            self.assertEqual(gap.paragraph_format.line_spacing.pt, 24)
        heading, = [p for p in doc.paragraphs if p.text == "Project Experience"]
        self.assertEqual(heading.paragraph_format.space_before.pt, 24)
        self.assertEqual([p.text for p in skills], ["Sales Cloud", "AWS (EC2, S3)"])
        self.assertTrue(category.runs[0].bold)
        self.assertIsNone(category._p.pPr.numPr)
        for p in [*summary, *skills, doc.tables[3].rows[4].cells[-1].paragraphs[0]]:
            n = doc.part.numbering_part.element
            num = n.num_having_numId(p._p.pPr.numPr.numId.val)
            lvl = f"./w:abstractNum[@w:abstractNumId='{num.abstractNumId.val}']/w:lvl[@w:ilvl='0']"
            self.assertTrue(n.xpath(lvl + "/w:numFmt[@w:val='bullet']"))
            self.assertTrue(n.xpath(lvl + "/w:pPr/w:ind[@w:left='720'][@w:hanging='360']"))
        self.assertEqual(skills[0].runs[0].font.name, "Cambria")
        self.assertEqual(skills[0].runs[0].font.size.pt, 12)

    def test_word_header_evidence(self):
        doc = Document(self.source)
        doc.sections[0].header.paragraphs[0].text = "Candidate contact in header"
        doc.save(self.source)
        source = load_source_with_docling(self.source)
        self.assertTrue(source.text.startswith("Candidate contact in header\n"))

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_missing_project_metadata_from_pdf_layer(self, gateway):
        for project in self.data["projects"]:
            project.update(project_title="", duration="")
        gateway.return_value = router_json(self.data)
        native = ("Client: Org 1\nProject Title: Migration\n03/2020 – 04/2022\n"
                  "Client: Org 2\n| Duration | May 2022 - Present | Title | Reporting |\n"
                  "Client: Org 3\nEducation\n2015 - 2019")
        recovered = extract_source(SourceDocument("Org 1\nOrg 2\nOrg 3", [], native))
        self.assertEqual([(p["project_title"], p["duration"]) for p in recovered["projects"]],
                         [("", ""), ("Reporting", "May 2022 - Present"), ("Migration", "03/2020 – 04/2022")])

    def test_empty_description_leaves_cell_blank(self):
        self.data["projects"][0]["description"] = ""
        self.data["education"] = ["Degree A"]
        self.data["certifications"].append("Degree A.")
        self.data["profile_summary"].append("Degree A")
        doc = Document(populate_coforge_document(self.data, MASTER, self.folder / "blank.docx"))
        self.assertEqual(doc.tables[3].rows[1].cells[-1].text, "")
        self.assertEqual(doc.tables[-1].cell(1, 0).text, "Degree A")
        self.assertNotIn("Degree A", doc.tables[0].cell(1, 0).text)
        self.assertNotIn("Degree A", doc.tables[2].cell(1, 0).text)

    def test_empty_sections_disappear_after_display_cleanup(self):
        template = Document(MASTER)
        for heading in ("Education", "Professional Achievements/Awards", "Total Experience", "Additional Project Details"):
            template.add_table(rows=2, cols=1).cell(0, 0).text = heading
        path = self.folder / "optional.docx"
        template.save(path)
        self.data.update(profile_summary=["Professional Summary:"], technical_skills={"Languages": [" "]},
                         certifications=["candidate@example.org"], projects=[])
        doc = Document(populate_coforge_document(self.data, path, self.folder / "sparse.docx"))
        profile, = doc.tables
        self.assertEqual(len(profile.rows), 1)
        self.assertEqual(profile.cell(0, 0).text.strip(), self.data["full_name"])
        self.assertFalse(any(p.text or not p._p.xpath(".//w:drawing | .//w:pict") for p in doc.paragraphs))

    def test_missing_certifications_preserves_project_rows_and_generated_sections(self):
        self.data.update(certifications=[], education=["Degree A"])
        project = self.data["projects"][0]
        project.update(description="", responsibilities=[])
        empty_project = dict(organization_name="", project_title="", role="", duration="Unknown", responsibilities=[])
        self.data["projects"] = [empty_project, project]
        doc = Document(populate_coforge_document(self.data, MASTER, self.folder / "partial.docx"))
        self.assertEqual([table.cell(0, 0).text.strip() for table in doc.tables], [
            self.data["full_name"], "Technical Skills", "Name of the Project/Organization: Org 3",
            "Educational Qualifications",
        ])
        self.assertEqual(doc.tables[2].rows[1].cells[0].text, "Description")
        self.assertEqual(doc.tables[2].rows[1].cells[-1].text, "")
        self.assertEqual(doc.tables[2].rows[4].cells[-1].text, "")
        self.assertEqual(doc.tables[-1].cell(1, 0).text, "Degree A")

    def test_education_evidence_and_optional_template_table(self):
        self.data["education"] = ["Degree A"]
        self.data["projects"][0]["description"] = ""
        resume = CoforgeResumeSchema.model_validate(self.data)
        issues = verify(resume, SourceDocument(self.markdown, []))
        self.assertEqual(issues, ["Inspect education: 'Degree A'."])
        self.assertEqual(verify(resume, SourceDocument("Degree A\n" + self.markdown, [])), [])
        template = Document(MASTER)
        table = template.add_table(rows=2, cols=1)
        table.cell(0, 0).text = "Education"
        path = self.folder / "template.docx"
        template.save(path)
        rendered = Document(populate_coforge_document(resume, path, self.folder / "education.docx"))
        self.assertEqual(rendered.tables[-1].cell(1, 0).text, "Degree A")

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_description_provenance(self, gateway):
        for p, description in zip(self.data["projects"], ["Built a billing service.", "IDMC", "Reviewed tickets."]):
            p["description"] = description
        gateway.return_value = router_json(self.data)
        source = SourceDocument("Org 3\nProject overview: Built a billing service.\nOrg 2\nEnvironment: IDMC\n"
                                "Org 1\nResponsibilities\nReviewed tickets.", [])
        self.assertEqual([p["description"] for p in extract_source(source)["projects"]],
                         ["Built a billing service.", "", ""])

    def test_responsibilities_grammar_preservation(self):
        lines = ["Interfaced with Barclays team", "Automated Verizon billing system",
                 "Reported to Citi leadership"]
        self.data["private_names"] = ["Barclays", "Verizon", "Citi"]
        self.data["projects"][0]["responsibilities"] = lines
        doc = Document(populate_coforge_document(self.data, MASTER, self.folder / "grammar.docx"))
        self.assertEqual([p.text for p in doc.tables[3].rows[4].cells[-1].paragraphs], lines)

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_combined_technical_and_key_skills(self, gateway):
        self.data["technical_skills"] = {"Languages": ["Python"], "Tools": ["python, AWS (EC2, S3)", "Teamwork"]}
        gateway.return_value = router_json(self.data)
        result = extract_source(SourceDocument("Technical Skills: Python\nKey Skills: python, AWS (EC2, S3)\n"
                                               "Methodologies: Scrum\nEnvironment: Git", []))
        self.assertEqual(result["technical_skills"], {"Languages": ["Python"], "Tools": ["AWS (EC2, S3)"],
                         "Methodologies & Frameworks": ["Scrum"], "Tools & Technologies": ["Git"]})

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_title_decision_logic(self, gateway):
        for p in self.data["projects"]:
            p.update(project_title="Customer Billing Platform", descriptive_title=True)
        self.data["projects"][2].update(project_title="Name of the Project: Explicit Name", descriptive_title=False)
        gateway.return_value = router_json(self.data)
        source = SourceDocument("Org 3\nProject: ePay 2.0\nOrg 2\nOrg 1\nTitle: Other", [])
        projects = extract_source(source)["projects"]
        self.assertEqual([(p["project_title"], p["descriptive_title"]) for p in projects],
                         [("ePay 2.0", False), ("Customer Billing Platform", True), ("Explicit Name", False)])

    @patch("resume_automation.compat.table.extraction.request_captions")
    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_role_and_tool_titles_receive_project_specific_captions(self, gateway, captions):
        self.data["projects"][0]["project_title"] = "Engineer"
        self.data["projects"][1]["project_title"] = "Python"
        gateway.return_value = router_json(self.data)
        captions.return_value = ["Customer Records Validation", "Transaction Data Reconciliation"]
        projects = extract_source(SourceDocument(self.markdown, []))["projects"]
        self.assertEqual([p["project_title"] for p in projects[:2]], captions.return_value)
        self.assertTrue(all(p["descriptive_title"] for p in projects[:2]))
        self.assertEqual([p["organization"] for p in captions.call_args.args[0]], ["Org 3", "Org 2"])
        captions.return_value = ["Engineer", "Python"]
        source = SourceDocument(self.markdown, [])
        result = extract_source(source)
        self.assertEqual([p["project_title"] for p in result["projects"][:2]], ["", ""])
        self.assertTrue(source.warnings)

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_optional_experience_returns_from_gateway_as_a_list(self, gateway):
        for value, expected in [(["around 15 years"], "around 15 years"), (None, ""), ([], "")]:
            with self.subTest(value=value):
                gateway.return_value = router_json({**self.data, "total_experience": value})
                self.assertEqual(extract_source(SourceDocument(self.markdown, []))["total_experience"], expected)
        self.assertEqual(gateway.call_count, 3)
        gateway.side_effect = [router_json({**self.data, "total_experience": ["3 years", "5 years"]}),
                               router_json(self.data)]
        self.assertEqual(extract_source(SourceDocument(self.markdown, []))["total_experience"], "")
        self.assertIn("total_experience", gateway.call_args.args[0])

    @patch.dict(os.environ, RESUME_REPAIR_PASS="on", API_KEY="test-key")
    @patch("resume_automation.core.gateway.requests.post")
    def test_graph_repair_has_one_http_attempt(self, post):
        source = self.folder / "repair.txt"
        source.write_text("Test Candidate\nDeveloper\nAtlas\nChecked records.", encoding="utf8")
        data = dict(self.data, projects=[dict(self.data["projects"][0], project_title="", role="Developer",
                    organization_name="", duration="", description="")], profile_summary=[], technical_skills={},
                    email=None, phone=None, certifications=[])

        def reply(content):
            response = Mock(status_code=200, is_redirect=False)
            response.json.return_value = {"choices": [{"message": {"content": content}}]}
            return response

        patch_json = '{"edits":[{"target":"projects.0.title","values":["Atlas"]}]}'
        post.side_effect = [reply(canonical_json(data)), reply(patch_json)]
        graph = build_graph(output_dir=self.folder)
        config = {"configurable": {"thread_id": "repaired"}}
        result = graph.invoke({"file_path": str(source)}, config)
        self.assertEqual(result["extracted_data"]["projects"][0]["title"], "Atlas")
        self.assertFalse(result["flagged_issues"])
        self.assertTrue(Path(result["output_docx_path"]).is_file())
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.kwargs["json"]["response_format"]["json_schema"]["name"], "RepairPatch")

        source.write_text(source.read_text() + "\nMore evidence.")
        failure = Mock(status_code=429)
        failure.raise_for_status.side_effect = RuntimeError("rate limited")
        post.side_effect = [reply(canonical_json(data)), failure]
        pending = graph.invoke({"file_path": str(source)}, {"configurable": {"thread_id": "failed"}})
        self.assertTrue(pending["flagged_issues"])
        self.assertEqual(post.call_count, 4)

    def test_automatic_and_repeat(self):
        extractor = Mock(return_value=self.data)
        graph = build_graph(template_path=MASTER, output_dir=self.folder, extractor=extractor)
        status = process(graph, self.source)
        self.assertTrue(status.startswith("Generated "), status)
        self.assertTrue(Path(status.removeprefix("Generated ")).is_file())
        self.assertEqual(process(graph, self.source), status)
        renamed = self.folder / "identical.docx"
        renamed.write_bytes(self.source.read_bytes())
        self.assertEqual(process(graph, renamed), status)
        path = Path(status.removeprefix("Generated "))
        original = path.read_bytes()
        with ZipFile(path) as package:
            self.assertEqual({m.date_time for m in package.infolist()}, {(1980, 1, 1, 0, 0, 0)})
        path.unlink()
        self.assertEqual(process(graph, renamed), status)
        self.assertEqual(path.read_bytes(), original)
        extractor.assert_called_once()

    def test_persistent_review(self):
        self.data["projects"][1]["duration"] = "January 2023 to March 2023"  # belongs to another project
        database = str(self.folder / "state.sqlite")
        with SqliteSaver.from_conn_string(database) as saver:
            graph = _legacy_graph(saver, MASTER, self.folder, lambda _: self.data)
            status = process(graph, self.source)
            self.assertTrue(status.startswith("Review "), status)
            self.assertEqual(list(self.folder.rglob("Test Candidate - Engineer.docx")), [])
        with SqliteSaver.from_conn_string(database) as saver:
            graph = build_graph(saver, MASTER, self.folder)
            config = {"configurable": {"thread_id": status.split()[1]}}
            self.assertIn("duration", str(graph.get_state(config).interrupts[0].value["issues"]))
            self.data["projects"][1]["duration"] = ""
            result = graph.invoke(Command(resume={"approved": True, "corrected_payload": self.data}), config)
            self.assertTrue(Path(result["output_docx_path"]).is_file())

    @patch.dict(os.environ, {"API_KEY": "test-key", "MODEL_NAME": "gpt-5-2",
                             "API_URL": "https://quasarmarket.coforge.com/qag/llmrouter-api/v2/chat/completions"})
    @patch("resume_automation.compat.table.extraction.requests.post")
    def test_structured_outputs_payload_conformance(self, post):
        response = post.return_value
        response.is_redirect = False
        choice = {"finish_reason": "stop", "message": {"content": canonical_json(self.data)}}
        response.json.return_value = {"choices": [choice]}
        graph = build_graph(template_path=MASTER, output_dir=self.folder)
        status = process(graph, self.source)
        self.assertTrue(status.startswith("Generated "), status)
        self.converter.convert.assert_not_called()
        args, kwargs = post.call_args
        self.assertEqual(args[0], os.environ["API_URL"])
        self.assertEqual(kwargs["headers"]["X-API-KEY"], "test-key")
        self.assertEqual(kwargs["json"]["model"], "gpt-5-2")
        payload = kwargs["json"]
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
        self.assertEqual((payload["temperature"], payload["top_p"]), (0.0, 1.0))
        response_format = payload["response_format"]
        self.assertEqual(response_format["type"], "json_schema")
        self.assertIs(response_format["json_schema"]["strict"], True)
        schema = response_format["json_schema"]["schema"]
        for obj in [schema, *schema["$defs"].values()]:
            self.assertEqual(set(obj["required"]), set(obj["properties"]))
            self.assertIs(obj["additionalProperties"], False)
        self.assertIn("Test Candidate", kwargs["json"]["messages"][1]["content"])
        choice["finish_reason"] = "length"
        with self.assertRaisesRegex(ValueError, "Incomplete Coforge response"):
            extract_source(SourceDocument(self.markdown, []))

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_incomplete_or_invalid_json(self, gateway):
        incomplete = dict(self.data)
        del incomplete["confidence_score"]
        for content in (router_json(incomplete), "invalid", router_json({**self.data, "confidence_score": 2}),
                        "```json\n" + router_json(self.data) + "\n```", json.dumps(self.data)):
            with self.subTest(content=content), self.assertRaises(ValueError):
                gateway.return_value = content
                extract_source(SourceDocument(self.markdown, []))

    @patch.dict(os.environ, {"API_KEY": "primary", "FALLBACK_API_KEY": "backup"})
    @patch("resume_automation.compat.table.extraction.requests.post")
    def test_gateway_falls_back_on_auth_or_quota_errors(self, post):
        from resume_automation.compat.table.extraction import configured_llm

        for status in (401, 403, 429):
            with self.subTest(status=status):
                post.reset_mock()
                failed = Mock(status_code=status)
                success = Mock(status_code=200, is_redirect=False)
                success.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}
                post.side_effect = [failed, success]
                self.assertEqual(configured_llm().invoke("test"), "ok")
                self.assertEqual([call.kwargs["headers"]["X-API-KEY"] for call in post.call_args_list],
                                 ["primary", "backup"])

    def test_partial_conversion_requires_review(self):
        self.conversion.status.value = "partial_success"
        graph = _legacy_graph(template_path=MASTER, output_dir=self.folder, extractor=lambda _: self.data)
        self.assertTrue(process(graph, self.source).startswith("Review "))

    @patch("resume_automation.core.extractor.request_json")
    def test_batch_show_and_approve(self, gateway):
        gateway.return_value = canonical_json(dict(self.data, technical_skills={"Languages": ["Unsupported tool"]}))
        output = self.folder / "output"

        def run(*args):
            argv = ["batch_run.py", "--inputs", str(self.source), "--output", str(output), *args]
            with patch.object(sys, "argv", argv), redirect_stdout(StringIO()) as stream:
                self.assertEqual(main(), 0)
                return stream.getvalue().strip()

        thread = run().split("Review ")[1]
        pending = json.loads(run("--show", thread))
        self.assertTrue(any("Unsupported skill" in issue for issue in pending["issues"]))
        self.assertEqual(pending["payload"]["candidate_name"], self.data["full_name"])
        corrected = self.folder / "corrected.json"
        corrected.write_text(canonical_payload(self.data).model_dump_json(), encoding="utf-8")
        generated = run("--approve", thread, "--corrected", str(corrected))
        self.assertTrue(Path(generated).is_file())
        self.assertIn(generated, run())
        gateway.assert_called_once()

    @patch("resume_automation.compat.table.extraction.requests.post")
    def test_failed_and_empty_conversion(self, post):
        self.conversion.document.export_to_markdown.return_value = ""
        for status in ("failure", "success"):
            self.conversion.status.value = status
            with self.subTest(status=status), self.assertRaises(ValueError):
                load_source_with_docling(self.source)
        post.assert_not_called()

    def test_pdf_uses_native_text_when_docling_model_is_unavailable(self):
        source_file = self.folder / "input.pdf"
        source_file.touch()
        self.converter.convert.side_effect = LocalEntryNotFoundError("Model not cached")
        page = Mock()
        page.get_textpage.return_value.get_text_bounded.return_value = (
            "\uf076 First responsibility wraps\ncontinued here.\n"
            "\uf0b7 Second responsibility."
        )
        with patch("pypdfium2.PdfDocument") as pdf_document:
            pdf_document.return_value.__enter__.return_value = [page]
            source = load_source_with_docling(source_file)
        self.assertEqual(source.text, "")
        self.assertEqual(
            source.pdf_text,
            "• First responsibility wraps continued here.\n• Second responsibility.",
        )
        self.assertTrue(any("extracted the PDF text locally" in warning for warning in source.warnings))

    def test_pdf_without_native_text_reports_model_download_failure(self):
        source_file = self.folder / "scanned.pdf"
        source_file.touch()
        self.converter.convert.side_effect = LocalEntryNotFoundError("Model not cached")
        page = Mock()
        page.get_textpage.return_value.get_text_bounded.return_value = ""
        with patch("pypdfium2.PdfDocument") as pdf_document:
            pdf_document.return_value.__enter__.return_value = [page]
            with self.assertRaisesRegex(ValueError, "no extractable text"):
                load_source_with_docling(source_file)

    def test_pdf_does_not_fallback_for_unrelated_docling_errors(self):
        source_file = self.folder / "input.pdf"
        source_file.touch()
        self.converter.convert.side_effect = RuntimeError("Unexpected conversion error")
        with self.assertRaisesRegex(RuntimeError, "Unexpected conversion error"):
            load_source_with_docling(source_file)

    def test_source_coverage_restores_original_bullet_boundaries(self):
        resume = CoforgeResumeSchema.model_validate(self.data)
        resume.profile_summary = ["First summary point", "continues on a wrapped line.", "Second point."]
        resume.projects[0].responsibilities = ["First responsibility", "continues here.", "Second responsibility."]
        source = SourceDocument(
            "",
            [],
            "Professional Summary\n• First summary point continues on a wrapped line.\n• Second point.\n"
            "Project: Project 3\nResponsibilities\n- First responsibility continues here.\n"
            "- Second responsibility.\n",
        )
        self.assertEqual(source_coverage(resume, source, repair=True), [])
        self.assertEqual(resume.profile_summary, ["First summary point continues on a wrapped line.", "Second point."])
        self.assertEqual(resume.projects[0].responsibilities,
                         ["First responsibility continues here.", "Second responsibility."])

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_all_eight_word_overviews_from_original_cells(self, gateway):
        source_file = self.folder / "eight-projects.docx"
        source_doc = Document()
        table = source_doc.add_table(rows=1, cols=6)
        for cell, label in zip(table.rows[0].cells, (
                "Project Description", "Client", "Project", "Role", "Duration", "Responsibilities")):
            cell.text = label
        for number in range(1, 9):
            cells = table.add_row().cells
            cells[0].text = f"Overview for Org {number}."
            cells[1].text = f"Org {number}"
            cells[2].text = f"Project {number}"
            cells[3].text = "Engineer"
            cells[4].text = f"January 202{number % 10}"
            cells[5].text = f"Delivered duty {number}."
        source_doc.save(source_file)
        self.data["projects"] = [
            dict(self.data["projects"][0], organization_name=f"Org {number}",
                 project_title=f"Portfolio {number}", descriptive_title=True, role="Engineer",
                 duration=f"January 202{number % 10}", description="",
                 responsibilities=[f"Delivered duty {number}."])
            for number in range(8, 0, -1)
        ]
        expected = [f"Overview for Org {number}." for number in range(8, 0, -1)]
        gateway.return_value = router_json(self.data)
        self.conversion.document.export_to_markdown.return_value = "Tables lost during conversion"
        with patch("resume_automation.compat.table.extraction.request_captions") as captions:
            data = extract_source(load_source_with_docling(source_file))
            captions.assert_not_called()
        self.assertEqual([p["project_title"] for p in data["projects"]],
                         [f"Project {number}" for number in range(8, 0, -1)])
        doc = Document(populate_coforge_document(data, MASTER, self.folder / "recovered.docx"))
        self.assertEqual([t.rows[1].cells[-1].text for t in doc.tables[3:]], expected)

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_wrapped_pdf_overviews_and_empty_section(self, gateway):
        for project in self.data["projects"]:
            project.update(description="", organization_name="Shared Client")
        gateway.return_value = router_json(self.data)
        native = ("Project 1: Project 1\nClient: Shared Client\nProject Description: First line\ncontinued here.\n"
                  "Responsibilities:\nBuild reports.\nProject 2: Project 2\nClient: Shared Client\n"
                  "Project Overview\nSecond overview.\nEnvironment: SQL\nProject 3: Project 3\n"
                  "Client: Shared Client\nProject Overview\nRoles and Responsibilities\nBuild tools.")
        result = extract_source(SourceDocument("", [], native))
        self.assertEqual([p["description"] for p in result["projects"]], ["", "Second overview.", "First line continued here."])

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_ambiguous_overviews_require_review(self, gateway):
        projects = self.data["projects"][:2]
        for project in projects:
            project.update(organization_name="Shared", description="", duration="")
        self.data["projects"] = projects
        gateway.return_value = router_json(self.data)
        tables = tuple(sections("Client: Shared\nProject Overview | First.\nClient: Shared\nProject Overview | Second."))
        source = SourceDocument("", [], tables=tables)
        data = CoforgeResumeSchema.model_validate(extract_source(source))
        self.assertEqual([p.description for p in data.projects], ["", ""])
        self.assertEqual(sum("Match source overview" in s for s in verify(data, source)), 2)

    def test_existing_checkpoint_recovers_missing_overview_once(self):
        self.data["projects"][0]["description"] = ""
        self.conversion.document.export_to_markdown.return_value = self.markdown.replace(
            "Reviewed data.", "Project Overview: Original source overview.", 1)
        extractor = Mock(return_value=self.data)
        graph = _legacy_graph(template_path=MASTER, output_dir=self.folder, extractor=extractor)
        status = process(graph, self.source, True)
        key = sha256(b"coforge-v7\0" + self.source.read_bytes()).hexdigest()
        config = {"configurable": {"thread_id": key}}
        graph.update_state(config, {"overviews_checked": False}, as_node="generate")
        self.assertEqual(process(graph, self.source, True), status)
        doc = Document(status.removeprefix("Generated "))
        self.assertEqual(doc.tables[3].rows[1].cells[-1].text, "Original source overview.")
        self.assertEqual(doc.tables[4].rows[1].cells[-1].text, "Reviewed data.")
        self.assertTrue(graph.get_state(config).values["overviews_checked"])
        self.assertEqual(process(graph, self.source), status)
        self.assertEqual(self.converter.convert.call_count, 2)
        extractor.assert_called_once()

    @patch("resume_automation.compat.table.extraction.call_coforge_ai_studio")
    def test_word_overview_column_preceding_client_column(self, gateway):
        doc = Document()
        table = doc.add_table(rows=4, cols=3)
        rows = [("Project Description", "Client", "Responsibilities"),
                ("First overview.", "Org 1", "First duty."),
                ("", "Org 2", "Second duty."),
                ("Third overview.", "Org 3", "Third duty.")]
        for row, values in zip(table.rows, rows):
            for cell, value in zip(row.cells, values):
                cell.text = value
        doc.save(self.source)
        self.conversion.document.export_to_markdown.return_value = "Columns unavailable"
        for project in self.data["projects"]:
            project["description"] = ""
        gateway.return_value = router_json(self.data)
        result = extract_source(load_source_with_docling(self.source))
        self.assertEqual([p["description"] for p in result["projects"]], ["Third overview.", "", "First overview."])

    def test_bulk_approval_stops_until_omitted_project_is_restored(self):
        self.data["projects"] = self.data["projects"][:1]
        self.conversion.document.export_to_markdown.return_value = (
            "Client: Org 3\nProject Overview: Claims processing.\n"
            "Client: Other Client\nProject Overview: Billing reconciliation.")
        graph = _legacy_graph(output_dir=self.folder, extractor=lambda _: self.data)
        status = process(graph, self.source, True)
        self.assertTrue(status.startswith("Review "))
        config = {"configurable": {"thread_id": status.split()[1]}}
        result = graph.invoke(Command(resume={"approved": True}), config)
        self.assertTrue(result["__interrupt__"])
        reviewed = result["__interrupt__"][0].value["payload"]
        reviewed["projects"].append(dict(reviewed["projects"][0], organization_name="Other Client",
                                         project_title="Billing", description="Billing reconciliation."))
        reviewed["projects"][0]["description"] = "Claims"
        result = graph.invoke(Command(resume={"approved": True, "corrected_payload": reviewed}), config)
        self.assertTrue(result["__interrupt__"])
        self.assertFalse(list(self.folder.rglob("Test Candidate - Engineer.docx")))
        reviewed["projects"][0]["description"] = "Claims processing."
        result = graph.invoke(Command(resume={"approved": True, "corrected_payload": reviewed}), config)
        doc = Document(result["output_docx_path"])
        self.assertEqual([t.rows[1].cells[-1].text for t in doc.tables[3:]],
                         ["Claims processing.", "Billing reconciliation."])

    def test_source_list_coverage_restores_missing_items_in_order(self):
        data = CoforgeResumeSchema.model_validate(self.data)
        data.profile_summary = ["First.", "Third."]
        source = SourceDocument("## Profile Summary\n- First.\n- Second.\n- Third.\n"
                                "## Certifications\n- Certificate B\nTechnical Skills: SQL\n"
                                "Org 3\nResponsibilities\n- Built the payment platform.", [])
        self.assertEqual(source_coverage(data, source, repair=True), [])
        self.assertEqual(data.profile_summary, ["First.", "Second.", "Third."])
        self.assertIn("Certificate B", data.certifications)
        self.assertIn("SQL", [s for values in data.technical_skills.values() for s in values])
        self.assertIn("Built the payment platform.", data.projects[0].responsibilities)
        self.assertEqual(source_coverage(data, source), [])

    def test_missing_serialized_cell_preserves_previous_output(self):
        from resume_automation.compat.table import template_engine
        original = template_engine._write
        def faulty_write(paragraph, value):
            return original(paragraph, "" if value == "Reviewed data." else value)
        dest = self.folder / "existing.docx"
        dest.write_bytes(b"previous document")
        with patch.object(template_engine, "_write", side_effect=faulty_write):
            with self.assertRaisesRegex(ValueError, "project 1 description"):
                populate_coforge_document(self.data, MASTER, dest)
        self.assertEqual(dest.read_bytes(), b"previous document")

    def test_source_overview_counts_and_full_paragraphs(self):
        data = CoforgeResumeSchema.model_validate(self.data)
        data.projects = data.projects[:1]
        paragraph = "First paragraph.\n\nSecond paragraph."
        native = (f"Client: Org 3\nProject Overview: {paragraph}\nResponsibilities:\n- Duty A\n"
                  f"Client: Another Client\nProject Overview: {paragraph}\nResponsibilities:\n- Duty B")
        additional = []
        issues = source_coverage(data, SourceDocument("", [], native), repair=True, additional_details=additional)
        self.assertEqual(data.projects[0].description, "First paragraph. Second paragraph.")
        self.assertTrue(any("(1 missing)" in issue for issue in issues))
        self.assertEqual(additional, [])

    def test_overview_ends_before_responsibility_heading_in_second_reading(self):
        from resume_automation.compat.table.overviews import Section

        data = CoforgeResumeSchema.model_validate(self.data)
        data.projects = data.projects[:1]
        overview = "Tracks claims. Supports renewal."
        table = Section("Client | Org 3\nProject Overview | " + overview, overview)
        for heading in ("My Responsibilities", "KEY RESPONSIBILITIES:", "Project Responsibilities",
                        "Key Roles and Responsibilities"):
            with self.subTest(heading=heading):
                source = SourceDocument(
                    f"Client: Org 3\nProject Overview\nTracks claims.\nSupports renewal.\n{heading}\n- Reviewed claims.",
                    [], tables=(table,))
                additional = []
                source_coverage(data, source, repair=True, additional_details=additional)
                self.assertEqual(data.projects[0].description, overview)
                self.assertEqual(additional, [])

    def test_unassigned_duties_only_add_new_bullets_once(self):
        from resume_automation.compat.table.overviews import Section

        data = CoforgeResumeSchema.model_validate(self.data)
        record = Section("My Responsibilities\n- Checked records.\n- Audited releases.", "")
        additional = []
        source_coverage(data, SourceDocument("", [], tables=(record, record)),
                        repair=True, additional_details=additional)
        self.assertEqual(additional, ["Audited releases."])
