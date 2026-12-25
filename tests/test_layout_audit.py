import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pypdfium2 as pdfium
from docx import Document
from docx.shared import Twips
from pydantic import ValidationError

from resume_automation.core import office
from resume_automation.core.schema import Resume
from resume_automation.templates.audit import audit_docx, audit_pdf, render_page_images, visual_audit
from resume_automation.templates.registry import get_template
from resume_automation.templates.renderer import write_canonical


class LayoutTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.resume = Resume(
            candidate_name="Jane Example",
            summary=["✓ Built reliable systems."],
            skills={"Tools": ["Python"]},
            certifications=[],
            projects=[],
            education=[],
            achievements=[],
            phone="0123456789",
        )
        self.path = self.root / "resume.docx"

    def write(self, number):
        write_canonical(self.resume, get_template(f"template{number}").master, self.path, table=number == 1)

    def test_education_order_and_spacing_in_all_layouts(self):
        self.resume.education = [
            "2018-2020 | Example University, Melbourne | Master of Computing | GPA: 3.9",
            "Bachelor of Science (Physics) from North College, 08/2015",
            "Graduate Diploma\nWest Institute",
            "Master of Engineering – 2022",
            "Diploma in Design",
        ]
        expected = [
            "Master of Computing | Example University | 2018 – 2020",
            "Bachelor of Science (Physics) | North College | 2015",
            "Graduate Diploma | West Institute",
            "Master of Engineering | 2022",
            "Diploma in Design",
        ]
        for number in (1, 2, 3):
            with self.subTest(template=number):
                self.write(number)
                body = Document(self.path).element.body
                paragraphs = ["".join(p.xpath(".//w:t/text()")) for p in body.xpath(".//w:p")]
                heading = "Education" if number == 1 else "Education:"
                start = paragraphs.index(heading) + 1
                self.assertEqual(paragraphs[start:start + len(expected)], expected)

    def test_table_defects(self):
        self.write(1)
        text = "Jane Example\nProfessional Summary\nBuilt reliable systems.\nTechnical Skills\nTools\nPython"
        self.assertEqual(audit_pdf(self.path, [text], self.resume, True), [])
        doc = Document(self.path)
        table = doc.tables[-1]
        table.columns[0].width = Twips(120)
        table.cell(1, 0).paragraphs[0].runs[0].bold = False
        for tag in table.rows[1]._tr.xpath("w:trPr/w:cantSplit"):
            tag.getparent().remove(tag)
        doc.save(self.path)
        errors = " ".join(audit_docx(self.path, self.resume, True))
        for error in ("widths", "bolding", "cantSplit"):
            self.assertIn(error, errors)

    def test_stationery_and_page_breaks(self):
        for number in (2, 3):
            self.write(number)
            text = "Jane Example\nProfessional Summary:\nBuilt reliable systems.\nTechnical Skills:\nTools: Python"
            self.assertEqual(audit_pdf(self.path, [text], self.resume, False), [])
            sheets = [
                "Jane Example\nProfessional Summary:",
                "Built reliable",
                "systems.\nTechnical Skills:\nTools: Python\n☐ ✓ • - 012 345 6789",
            ]
            errors = " ".join(audit_pdf(self.path, sheets, self.resume, False))
            for error in ("contact", "Unstripped", "Orphan", "Split bullet"):
                self.assertIn(error, errors)

    @patch.dict(os.environ, RESUME_VISUAL_AUDIT="0")
    @patch("resume_automation.templates.audit.configured_llm")
    def test_visual_gate_png_limit_and_strict_response(self, model):
        pdf = self.root / "pages.pdf"
        self.assertIsNone(visual_audit(pdf, self.resume, "template1"))
        model.assert_not_called()
        with pdfium.PdfDocument.new() as document:
            for _ in range(2):
                document.new_page(72, 72).close()
            document.save(pdf)
        self.assertEqual(len(render_page_images(pdf, max_pages=1)), 1)
        invoke = model.return_value.invoke
        invoke.return_value = '{"passed":false,"defects":["clipped"]}'
        self.assertEqual(visual_audit(pdf, self.resume, "template1", enabled=True).defects, ["clipped"])
        kwargs = invoke.call_args.kwargs
        self.assertTrue(kwargs["page_images"][0].startswith(b"\x89PNG"))
        self.assertFalse(kwargs["output_schema"]["additionalProperties"])
        self.assertTrue(kwargs["single_attempt"])
        invoke.return_value = '{"passed":"true","defects":[]}'
        with self.assertRaises(ValidationError):
            visual_audit(pdf, self.resume, "template1", enabled=True)

    @patch.dict(os.environ, RESUME_OFFICE_SEED="0")
    @patch.object(office, "executable", return_value="soffice")
    @patch.object(office.subprocess, "Popen")
    @patch.object(office.subprocess, "run")
    @patch.object(office.os, "killpg", create=True)
    def test_export_timeout_reaps_tree_and_cleans_profile(self, killpg, run, popen, executable):
        self.path.write_bytes(b"input")
        process = popen.return_value.__enter__.return_value
        process.pid = 12345
        process.wait.side_effect = [subprocess.TimeoutExpired("office", 80), 1]
        with self.assertRaises(subprocess.TimeoutExpired):
            office.writer_export(self.path, self.root, "pdf")
        if os.name == "nt":
            self.assertEqual(run.call_args.args[0], ["taskkill.exe", "/PID", "12345", "/T", "/F"])
        else:
            killpg.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(process.wait.call_count, 2)
        self.assertFalse(Path(popen.call_args.args[0][-1]).parent.exists())

    @patch.dict(os.environ, RESUME_OFFICE_SEED="1")
    @patch.object(office, "executable", return_value="test-office")
    def test_concurrent_profiles(self, executable):
        profiles = set()
        self.path.write_bytes(b"input")

        def fake(command):
            profiles.add(command[1])
            source = Path(command[-1])
            seed = source.parent / "office/user/test"
            self.assertEqual(seed.read_bytes(), b"clean")
            seed.write_bytes(b"dirty")
            source.with_suffix(".pdf").write_bytes(b"pdf")
            return 0

        def export(index):
            folder = self.root / str(index)
            folder.mkdir()
            return office.writer_export(self.path, folder, "pdf").read_bytes()

        with (
            patch.object(office, "_profile_seed", return_value=((Path("user/test"), b"clean"),)),
            patch.object(office, "_run_writer", side_effect=fake),
            ThreadPoolExecutor(3) as pool,
        ):
            self.assertEqual(list(pool.map(export, range(3))), [b"pdf"] * 3)
        self.assertEqual(len(profiles), 3)

    @patch.dict(os.environ, RESUME_VISUAL_AUDIT="0", RESUME_REPAIR_PASS="off")
    def test_folder_replay_duplicates_and_same_stem(self):
        import json
        from hashlib import sha256

        from resume_automation.core.cleaning import clean_text
        from tests import resume_regression as runner

        inputs = self.root / "inputs"
        inputs.mkdir()
        output = self.root / "report"
        text = "Jane Example\nProfessional Summary\nBuilt reliable systems."
        for name in ("sample.TXT", "sample.md"):
            (inputs / name).write_bytes(text.encode())
        raw = dict(self.resume.model_dump(), skills=[], summary=["Built reliable systems."], phone=None)
        key = sha256(clean_text(text).encode()).hexdigest()
        (self.root / (key + ".response")).write_text(json.dumps(raw))

        def previews(results):
            for result in results.values():
                result.preview = result.document.with_suffix(".pdf")
            return {}

        def sheets(pdf):
            colon = "" if "T1" == pdf.parent.name else ":"
            return [f"Jane Example\nProfessional Summary{colon}\nBuilt reliable systems."]

        argv = ["runner", "--folder", str(inputs), "--run", str(output), "--responses", str(self.root)]
        with (
            patch("sys.argv", argv),
            patch.object(runner, "batch_previews", previews),
            patch.object(runner, "pages", sheets),
            patch("builtins.print"),
        ):
            status = runner.main()
        rows = json.loads((output / "report.json").read_text("utf8"))
        self.assertEqual(status, 0, [r["failures"] for r in rows])
        self.assertEqual([r["gateway"] for r in rows], ["recorded", "cache"])
        self.assertEqual(rows[0]["raw"], raw)
        self.assertEqual(rows[1]["after"], {"T1": 1, "T2": 1, "T3": 1})
        self.assertIn("sample.TXT", (output / "summary.md").read_text("utf8"))
