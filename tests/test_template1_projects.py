from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from docx import Document

from resume_automation.studio.conversion import render_document
from resume_automation.templates.template1 import render as template1
from resume_automation_template1.extraction import SourceDocument

from .canonical_fixtures import canonical_json, isolate_cache
from .test_pipeline import payload


def project(client, title, role, duration, **fields):
    return dict(payload()["projects"][0], organization_name=client, project_title=title,
                role=role, duration=duration, description="", **fields)


class TemplateOneProjectTests(TestCase):
    def setUp(self):
        isolate_cache(self)

    def test_render_uses_list_for_typo_and_keeps_only_detailed_assignment(self):
        source = """Test Candidate
Projects
• Games Co, Quality Engineer, 04/2026 to till date
• Example Systems, Test Engineer, 04/2013 to 07/2016
Experience
Games Co Apil 2026 to till date
Draw Platform
Quality Engineer
- Checked records.
Example Systems November 2014 to July 2016
Claims Portal
Test Engineer
- Checked records.
- Verified fixes."""
        doc = Document()
        for line in source.splitlines():
            doc.add_paragraph(line)
        buf = BytesIO()
        doc.save(buf)
        for period in ("", "Apil 2026 to till date"):
            projects = [
                project("Games Co", "Draw Platform", "Quality Engineer", period),
                project("Claims Portal", "Insurance Policy Testing", "Test Engineer",
                        "Nov 2014 - Jul 2016", descriptive_title=True,
                        responsibilities=["Checked records.", "Verified fixes."]),
                project("Example Systems", "Quality Assurance Services", "Test Engineer",
                        "04/2013 to 07/2016", descriptive_title=True, responsibilities=[]),
            ]
            with (
                self.subTest(period=period),
                TemporaryDirectory() as tmp,
                patch("resume_automation.core.extractor.request_json",
                      return_value=canonical_json(dict(payload(), projects=projects))),
            ):
                path, _ = render_document(".docx", buf.getvalue(), Path(tmp), template_id="template1")
                tables = [t for t in Document(path).tables
                          if t.cell(0, 0).text.startswith("Name of the Project/Organization")]
                self.assertEqual([t.cell(0, 0).text.rsplit(": ", 1)[-1] for t in tables],
                                 ["Draw Platform", "Claims Portal"])
                fields = []
                for table in tables:
                    date_row = table.rows[1]
                    self.assertEqual(date_row.cells[0].text, "Duration")
                    self.assertIn(date_row.cells[2].text, ("Employer", "Client"))
                    project_fields = {}
                    for row in table.rows[1:]:
                        cells = [c.text for c in {c._tc: c for c in row.cells}.values()]
                        project_fields.update(zip(cells[::2], cells[1::2]))
                    fields.append(project_fields)
                self.assertEqual([f["Duration"] for f in fields], ["Apr 2026 \u2013 Present", "Nov 2014 \u2013 Jul 2016"])
                self.assertIn("Example Systems", fields[1].values())
                duties = tables[1].rows[-2:]
                self.assertEqual([r.cells[0].text for r in duties], ["My Responsibilities", ""])
                self.assertEqual([r.cells[1].text for r in duties], ["Checked records.", "Verified fixes."])
                for row, edge in zip(duties, ("bottom", "top")):
                    self.assertTrue(row._tr.xpath("./w:trPr/w:cantSplit"))
                    self.assertTrue(row.cells[1]._tc.xpath("./w:p/w:pPr/w:numPr"))
                    self.assertEqual(row._tr.xpath(f"./w:tc/w:tcPr/w:tcBorders/w:{edge}/@w:val"), ["nil", "nil"])

    def test_preview_copies_only_pdf_and_removes_writer_profile(self):
        def export(document, folder, *, template2_overrides):
            self.assertFalse(template2_overrides)
            (folder / "office").mkdir()
            pdf = folder / document.with_suffix(".pdf").name
            pdf.write_bytes(b"preview")
            return pdf

        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            document = folder / "resume.docx"
            document.touch()
            with patch.object(template1, "render_document", return_value=(document, 2)), patch.object(
                template1, "render_preview", side_effect=export
            ) as render:
                result = template1.convert(".docx", b"", folder, None)
            self.assertFalse(render.call_args.args[1].exists())
            self.assertEqual(set(folder.iterdir()), {document, document.with_suffix(".pdf")})
            self.assertEqual(result.preview.read_bytes(), b"preview")
            self.assertEqual(result.warnings, 2)

    def test_only_unique_period_and_assignment_can_fill_a_gap(self):
        current = project("Org", "Billing", "Engineer", "")
        other = project("Org", "Archive", "Engineer", "Jan 2024 - Mar 2024")
        listed = "Project Summary\n1. Org, Engineer, 04/2026 to till date"
        table = "## Projects\n| Org | Engineer | Apr 2026 to Present |"

        def durations(text, native="", projects=(current,)):
            source = SourceDocument(text, [], native)
            result = template1.extract_source(source, lambda _: dict(payload(), projects=list(projects)))
            return [p.duration for p in result.projects]

        self.assertEqual(durations(listed, projects=[current, other]), ["", other["duration"]])
        sparse = dict(other, duration="Apr 2026 to Present", descriptive_title=True, responsibilities=[])
        self.assertEqual(durations(listed, projects=[current, sparse]), ["", sparse["duration"]])
        self.assertEqual(durations(listed, table.replace("Apr", "May")), [""])
        self.assertEqual(durations(listed.replace("Engineer", "Lead Engineer")), [""])
        self.assertEqual(durations("Projects\nEmployment History\n• Org, Engineer, Apr 2026 to Present")[0], "")
        self.assertEqual(durations("", table), ["Apr 2026 to Present"])
        typo = dict(current, duration="Apil 2026 to till date")
        self.assertEqual(durations("", table, [typo]), ["Apr 2026 to Present"])
        self.assertEqual(durations(listed, table), ["04/2026 to till date"])
        self.assertEqual(durations(listed, projects=[other]), [other["duration"]])

    def test_keep_separate_explicit_project_even_when_its_period_matches_the_list(self):
        source = SourceDocument("Projects\n• Org, Engineer, Jan 2023 to Dec 2024\n"
                                "Experience\nOrg May 2024 to Jun 2024\nBilling\nEngineer", [])
        projects = [project("Org", "Billing", "Engineer", "May 2024 to Jun 2024"),
                    project("Org", "Migration", "Engineer", "Jan 2023 to Dec 2024", responsibilities=[])]
        result = template1.extract_source(source, lambda _: dict(payload(), projects=projects))
        self.assertEqual([p.project_title for p in result.projects], ["Billing", "Migration"])
