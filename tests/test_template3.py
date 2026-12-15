from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import pypdfium2 as pdfium
from docx import Document
from docx.oxml.ns import qn
from docx.shared import Pt
from langgraph.checkpoint.sqlite import SqliteSaver

from resume_automation.cli import process
from resume_automation.pipeline import build_graph
from resume_automation.studio.app import create_app
from resume_automation.studio.config import Settings
from resume_automation.studio.worker import process_slot
from resume_automation.template2.cli import _source_digest
from resume_automation.template2.conversion import render_document
from resume_automation.template2.extraction import SourceDocument, recover_listed_durations
from resume_automation.template2.schema import ProjectBlock
from resume_automation.template_registry import TEMPLATE_REGISTRY, canonical_id, get_template

from .test_pipeline import payload, router_json

SOURCE = (
    b"Test Candidate\nProfessional Summary\nBuilds tools.\nCertifications\nCertificate A\n"
    b"Technical Skills\nLanguages: Python\nProject: Billing Platform\nClient: Org 3\n"
    b"Role: Engineer\nResponsibilities:\n- Checked records.\n"
    b"Key Achievements\nReceived a delivery award.\nEducation\nBachelor of Science"
)


class Template3Tests(TestCase):
    def assert_corner_graphics_fit(self, word):
        section = word.sections[0]
        for header in (section.first_page_header, section.header):
            # Word can move an off-page circle fully onto the page, displacing body text.
            self.assertFalse(header._element.xpath(".//a:prstGeom[@prst='ellipse']"))
            corners = header._element.xpath(".//wp:anchor[wp:positionV/wp:posOffset='0']")
            self.assertEqual(len(corners), 1)
            corner = corners[0]
            self.assertEqual(len(corner.xpath(".//pic:pic")), 1)
            self.assertEqual(corner.find(qn("wp:positionH")).get("relativeFrom"), "page")
            self.assertEqual(corner.find(qn("wp:positionV")).get("relativeFrom"), "page")
            left = int(corner.xpath("wp:positionH/wp:posOffset/text()")[0])
            extent = corner.find(qn("wp:extent"))
            self.assertGreaterEqual(left, 0)
            self.assertLessEqual(left + int(extent.get("cx")), section.page_width)
            self.assertLessEqual(int(extent.get("cy")), Pt(116))
        self.assertTrue(section.header._element.xpath(".//wp:anchor/wp:wrapSquare"))

    def test_corner_graphics_fit_inside_the_page(self):
        self.assert_corner_graphics_fit(Document(get_template("template3").master))

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        data = payload()
        data.update(projects=[dict(data["projects"][0], project_title="Billing Platform")],
                    education=["Bachelor of Science"], achievements=["Received a delivery award."])
        self.data = data

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_project_list_recovers_missing_or_misspelled_period_in_both_layouts(self, gateway):
        current = self.data["projects"][0]
        self.data["projects"].append(dict(current, project_title="Mobile Platform",
                                          organization_name="Org 2", duration="May 2024 to Jun 2024"))
        source = (
            "Test Candidate\nProjects\n"
            "• Org 3, Engineer, 04/2026 to till date\n"
            "• Org 2, Engineer, 01/2024 to 12/2024\n"
            "Experience\nOrg 3 Apil 2026 to till date\nBilling Platform\nEngineer\n"
            "Checked records.\nOrg 2\nMobile Platform\nEngineer\nChecked records."
        )
        for template in ("template2", "template3"):
            for value in ("", "Apil 2026 to till date"):
                with self.subTest(template=template, value=value):
                    current["duration"] = value
                    gateway.return_value = router_json(self.data)
                    path, _ = render_document(".txt", source.encode(), self.root, get_template(template))
                    dates = [p.text for p in Document(path).paragraphs if p.text.startswith("Duration:")]
                    self.assertEqual(dates, ["Duration: Apr 2026 – Present", "Duration: May 2024 – Jun 2024"])
        self.assertEqual(gateway.call_count, 4)

    def test_project_list_requires_one_assignment_and_one_matching_period(self):
        project = ProjectBlock(**dict(self.data["projects"][0], duration=""))
        source = SourceDocument("Projects\n• Org 3, Engineer, 04/2026 to Present", [])
        other = project.model_copy(update={"project_title": "Second", "duration": "May 2025 to Jun 2025"})
        recover_listed_durations([project, other], source)
        self.assertEqual(project.duration, "")
        source.pdf_text = "Projects\n• Org 3, Engineer, May 2026 to Present"
        recover_listed_durations([project], source)
        self.assertEqual(project.duration, "")
        source.text = "Projects\n• Org 3, Lead Engineer, Apr 2026 to Present\nEmployment History\n" \
                      "• Org 3, Engineer, Apr 2026 to Present"
        source.pdf_text = ""
        recover_listed_durations([project], source)
        self.assertEqual(project.duration, "")
        source.pdf_text = "## Projects\n| Org 3 | Engineer | Apr 2026 to Present |"
        recover_listed_durations([project], source)
        self.assertEqual(project.duration, "Apr 2026 to Present")

    @patch("resume_automation.template2.preview.optional_preview", return_value=None)
    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_replacing_master_refreshes_cached_export_without_reextracting(self, gateway, preview):
        gateway.return_value = router_json(self.data)
        path = self.root / "resume.txt"
        path.write_bytes(SOURCE)
        layout = get_template("template3")
        master = self.root / "master.docx"
        old = Document(layout.master)
        old.sections[0].header._element.xpath(".//wp:positionV/wp:posOffset")[0].text = "-1200000"
        old.save(master)
        with patch.dict(TEMPLATE_REGISTRY, {canonical_id("template3"): replace(layout, master=master)}):
            graph = build_graph(output_dir=self.root, automatic=True, template_id="template3")
            status = process(graph, path, template_id="template3")
            output = Path(status.removeprefix("Generated "))
            self.assertTrue(output.is_file())
            master.write_bytes(layout.master.read_bytes())
            self.assertEqual(process(graph, path, template_id="template3"), status)
            self.assert_corner_graphics_fit(Document(output))
            self.assertEqual(process(graph, path, template_id="template3"), status)
        gateway.assert_called_once()
        self.assertEqual(preview.call_count, 2)

    @patch("resume_automation.template2.preview.optional_preview", return_value=None)
    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_same_extraction_and_sections_with_separate_sqlite_checkpoints(self, gateway, preview):
        gateway.return_value = router_json(self.data)
        path = self.root / "resume.txt"
        path.write_bytes(SOURCE)
        states, bodies = [], []
        for selection in ("template2", "template3", "template_3"):
            with SqliteSaver.from_conn_string(str(self.root / "checkpoints.sqlite")) as saver:
                graph = build_graph(saver, output_dir=self.root, automatic=True, template_id=selection)
                status = process(graph, path, template_id=selection)
                key = _source_digest(path, canonical_id(selection))
                state = graph.get_state({"configurable": {"thread_id": key}}).values
                self.assertEqual(state["template_id"], canonical_id(selection))
                self.assertEqual(status, "Generated " + state["output_docx_path"])
                states.append(state)
                doc = Document(state["output_docx_path"])
                bodies.append([(p.style.name, p.text) for p in doc.paragraphs])
        self.assertEqual(gateway.call_count, 2)
        self.assertEqual(preview.call_count, 2)
        self.assertEqual(gateway.call_args_list[0], gateway.call_args_list[1])
        for field in ("extracted_data", "additional_details", "flagged_issues", "coverage_issues"):
            self.assertEqual(states[0][field], states[1][field])
        self.assertNotEqual(states[0]["output_docx_path"], states[1]["output_docx_path"])
        self.assertEqual(states[1], states[2])
        self.assertEqual(bodies[1], [
            ("Coforge Section", "Project Experience:") if row == ("Coforge Section", "Project Details:") else row
            for row in bodies[0]
        ])
        self.assertEqual([text for style, text in bodies[1] if style == "Coforge Section"], [
            "Professional Summary:", "CERTIFICATIONS", "TECHNICAL SKILLS",
            "Project Experience:", "KEY ACHIEVEMENTS", "Education:",
        ])

    @patch("resume_automation.template2.extraction.call_coforge_ai_studio")
    def test_studio_catalog_queue_and_multipage_delivery(self, gateway):
        duties = [f"Validated account number {i}." for i in range(100)]
        self.data["projects"][0]["responsibilities"] = duties
        gateway.return_value = router_json(self.data)
        app = create_app(replace(Settings.load(), directory=self.root))
        client = app.test_client()
        session = client.get("/api/session").json
        self.assertEqual(session["defaultTemplateId"], "template1")
        card = next(t for t in session["templates"] if t["id"] == "template3")
        self.assertEqual((card["title"], card["minBatchSize"], card["maxBatchSize"]), ("Template 3", 1, 5))
        for field, mime in (("thumbnail", "image/webp"), ("previewPdf", "application/pdf")):
            with client.get(card[field]) as asset:
                self.assertEqual(asset.mimetype, mime)
                self.assertEqual(asset.status_code, 200)
        source = SOURCE.replace(b"Checked records.", "\n- ".join(duties).encode())
        submission = client.post("/api/batches", headers={"Idempotency-Key": str(uuid4())},
                                 data={"template_id": "template3", "files": (BytesIO(source), "resume.txt")})
        self.assertEqual(submission.status_code, 202)
        store = app.extensions["batch_store"]
        batch, lease = store.claim()
        queued = store.source(batch, 1)
        self.assertEqual((queued["template_id"], queued["source"]), ("template_3", source))
        store.renew(batch, lease, 1)
        process_slot(store, batch, lease, 1, self.root / "work")
        self.assertIsNone(store.source(batch, 1)["source"])
        result = client.get(submission.headers["Location"]).json
        self.assertEqual((result["template_id"], result["state"]), ("template3", "complete"))
        item = result["files"][0]
        word = Document(BytesIO(client.get(item["download_url"]).data))
        self.assert_corner_graphics_fit(word)
        section = word.sections[0]
        for root in (word.element.body, section.first_page_header._element, section.header._element):
            self.assertFalse(root.xpath(".//w:bookmarkStart | .//w:bookmarkEnd"))
        # The web editor can repeat a text box's cached page number on every page.
        for footer in (section.first_page_footer, section.footer):
            self.assertEqual(footer._element.xpath("w:p/w:r/w:instrText/text()"), ["PAGE"])
            self.assertEqual(footer._element.xpath(".//w:t/text()"), ["www.coforge.com"])
        self.assertEqual(word.sections[0].first_page_header._element.xpath(".//w:t/text()"), ["Test Candidate"])
        self.assertFalse(word.sections[0].header._element.xpath(".//w:t/text()"))
        self.assertEqual([p.text for p in word.paragraphs].count("Project Experience:"), 1)
        with pdfium.PdfDocument(client.get(item["preview_url"]).data) as pdf:
            pages = []
            for index, page in enumerate(pdf):
                text = page.get_textpage()
                pages.append(text.get_text_bounded())
                self.assertEqual(text.get_text_bounded(left=540, top=45).strip(), str(index + 1))
                if index:
                    # Body text now fills the space previously reserved for the running title.
                    self.assertTrue(text.get_text_bounded(bottom=page.get_height() - 100).strip())
        self.assertGreater(len(pages), 1)
        self.assertIn("Test Candidate", pages[0])
        self.assertIn(duties[-1], "".join(pages))
        self.assertTrue(all("www.coforge.com" in page for page in pages))
        self.assertEqual("".join(pages).count("Project Experience"), 1)
        self.assertNotIn("Project Details", "".join(pages))
        self.assertTrue(all("Test Candidate" not in page for page in pages[1:]))
