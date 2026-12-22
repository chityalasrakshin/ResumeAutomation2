from io import BytesIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import pypdfium2 as pdfium
from PIL import Image

from resume_automation.compat.table.studio import sources
from resume_automation.templates.template1.sources import load_source
from resume_automation_template1.studio.sources import load_source as reference_source


class TemplateOnePdfTests(TestCase):
    def test_blank_export_pages_do_not_start_ocr(self):
        content = (Path(__file__).parent / "fixtures" / "layered-profile.pdf").read_bytes()
        expected = reference_source(".pdf", content)
        extended = BytesIO()
        with pdfium.PdfDocument(content) as pdf:
            pdf.new_page(612, 792, index=0).close()
            pdf.new_page(612, 792).close()
            pdf.save(extended)
        with patch.object(sources, "ocr") as recognize:
            result = load_source(".pdf", extended.getvalue())
        recognize.assert_not_called()
        self.assertEqual(result.text.strip(), expected.text.strip())
        self.assertEqual(result.warnings, expected.warnings)

    def test_scan_after_blank_page_still_uses_ocr(self):
        scan = Image.new("RGB", (100, 100), "white")
        scan.paste("black", (5, 10, 80, 16))
        output = BytesIO()
        Image.new("RGB", scan.size, "white").save(output, "PDF", save_all=True, append_images=[scan])
        with patch("resume_automation.templates.template1.sources.tesseract_text", return_value="Scanned resume") as recognize, \
                patch.dict("os.environ", STUDIO_OCR_ENGINE="tesseract"):
            source = load_source(".pdf", output.getvalue())
        recognize.assert_called_once()
        self.assertEqual(source.text, "Scanned resume")
        self.assertTrue(source.warnings)

    def test_blank_only_pdf_fails_without_ocr(self):
        output = BytesIO()
        with pdfium.PdfDocument.new() as pdf:
            pdf.new_page(612, 792).close()
            pdf.save(output)
        with self.assertRaisesRegex(sources.BatchError, "No readable text"):
            load_source(".pdf", output.getvalue())

    def test_invalid_pdf_and_oversized_page_do_not_start_ocr(self):
        output = BytesIO()
        with pdfium.PdfDocument.new() as pdf:
            pdf.new_page(3000, 3000).close()
            pdf.save(output)
        with patch.object(sources, "ocr") as recognize:
            for data in (b"%PDF-broken", output.getvalue()):
                with self.assertRaises(sources.BatchError):
                    load_source(".pdf", data)
            recognize.assert_not_called()

    def test_blank_grayscale_frames_skip_ocr(self):
        output = BytesIO()
        frame = Image.new("L", (100, 100), "white")
        frame.save(output, "TIFF", save_all=True, append_images=[frame.copy()])
        with patch.object(sources, "ocr") as recognize, self.assertRaisesRegex(sources.BatchError, "No readable text"):
            load_source(".tiff", output.getvalue())
        recognize.assert_not_called()
