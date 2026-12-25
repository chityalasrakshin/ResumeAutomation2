import json
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

from docx import Document
from PIL import Image, ImageDraw, ImageFont
from requests import HTTPError, Response

from resume_automation.core.office import writer_export
from resume_automation.core.sources import load_source
from resume_automation.studio.app import create_app
from resume_automation.studio.config import MIB, Settings
from resume_automation.studio.conversion import convert, render_document
from resume_automation.studio.directory import convert_directory
from resume_automation.studio.store import Store
from resume_automation.studio.uploads import BatchError, Upload, read_upload
from resume_automation.studio.worker import process_slot, run_once

from .canonical_fixtures import canonical_json, canonical_payload, isolate_cache


class BatchTests(unittest.TestCase):
    def setUp(self):
        isolate_cache(self)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = replace(Settings.load(), directory=self.root, file_mb=1, capacity=2)
        self.app = create_app(self.settings)
        self.client = self.app.test_client()
        self.client.get("/api/session")
        self.store = self.app.extensions["batch_store"]
        self.uploads = [Upload("same.pdf", ".pdf", b"%PDF-") for _ in range(5)]

    def post(self, names, key=None):
        return self.client.post(
            "/api/batches",
            headers={"Idempotency-Key": str(key or uuid4())},
            data={"files": [(BytesIO(b"%PDF-1.4"), name) for name in names]},
        )

    def test_optional_hosted_access_authentication(self):
        with patch.dict(os.environ, {"STUDIO_REQUIRE_AUTH": "true"}, clear=False):
            with patch.dict(os.environ, {"STUDIO_ACCESS_USER": "", "STUDIO_ACCESS_PASSWORD": ""}):
                with self.assertRaises(RuntimeError):
                    create_app(self.settings)
            with patch.dict(os.environ, {"STUDIO_ACCESS_USER": "tester", "STUDIO_ACCESS_PASSWORD": "secret"}):
                client = create_app(self.settings).test_client()
                self.assertEqual(client.get("/").status_code, 401)
                self.assertEqual(client.get("/api/session").status_code, 401)
                self.assertEqual(client.get("/health").status_code, 200)
                self.assertEqual(client.get("/", auth=("tester", "wrong")).status_code, 401)
                self.assertEqual(client.get("/api/session", auth=("tester", "secret")).status_code, 200)

    def test_scanned_pdf_full_extraction_retry_repair_and_download(self):
        from resume_automation.core.schema import GatewayResume, Project

        scan = Image.new("RGB", (1000, 320), "white")
        font_path = Path(__file__).parents[1] / "src/resume_automation/studio/static/dm-sans.ttf"
        ImageDraw.Draw(scan).multiline_text((24, 20), "Taylor Example\nClient: Orbit\nTested systems.",
                                            font=ImageFont.truetype(str(font_path), 38), fill="black", spacing=18)
        upload = BytesIO()
        scan.save(upload, format="PDF", resolution=144)
        upload.seek(0)
        submission = self.client.post("/api/batches", headers={"Idempotency-Key": str(uuid4())},
                                      data={"files": (upload, "scan.pdf"), "template_id": "template2"})
        self.assertEqual(submission.status_code, 202)
        batch, lease = self.store.claim()
        self.assertEqual(batch, submission.json["id"])
        full = GatewayResume(candidate_name="Taylor Example", skills=[], summary=[], achievements=[],
                             certifications=[], education=[], projects=[Project(client="Orbit", description="Tested systems.")])
        replies = []
        for status, content in [(401, ""), (403, ""), (200, full.model_dump_json()), (200, '{"edits":[]}')]:
            reply = Response()
            reply.status_code = status
            reply._content = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            replies.append(reply)

        with patch.dict(os.environ, API_KEY="test-primary", FALLBACK_API_KEY="test-backup",
                        RESUME_REPAIR_PASS="on", RESUME_STRICT_PRIMARY="off"), patch(
            "resume_automation.core.gateway.requests.post", side_effect=replies
        ) as post, patch("resume_automation.core.sources.vision_jpeg", side_effect=AssertionError("Unexpected JPEG")):
            os.environ.pop("RESUME_VISION", None)
            self.assertTrue(process_slot(self.store, batch, lease, 1, self.root))
        requests = [call.kwargs for call in post.call_args_list]
        contracts = [r["json"]["response_format"]["json_schema"] for r in requests]
        self.assertEqual([c["name"] for c in contracts], ["CanonicalResume"] * 3 + ["RepairPatch"])
        self.assertEqual([r["headers"]["X-API-KEY"] for r in requests],
                         ["test-primary", "test-primary", "test-backup", "test-primary"])
        self.assertEqual(set(contracts[0]["schema"]["properties"]), set(GatewayResume.model_fields))
        for request in requests:
            self.assertTrue(all(isinstance(m["content"], str) for m in request["json"]["messages"]))
        self.assertIn("Taylor Example", requests[0]["json"]["messages"][-1]["content"])
        self.assertIn("targets", json.loads(requests[-1]["json"]["messages"][-1]["content"]))
        result = self.client.get(submission.headers["Location"]).json
        self.assertEqual(result["state"], "complete")
        download = self.client.get(result["files"][0]["download_url"])
        self.assertEqual(download.status_code, 200)
        doc = Document(BytesIO(download.data))
        self.assertEqual(doc.sections[0].first_page_header._element.xpath(".//w:t/text()"), ["Taylor Example"])

    def test_supported_batch_sizes(self):
        for number in (0, 6):
            with self.subTest(number=number):
                self.assertEqual(self.post(["resume.pdf"] * number).status_code, 422)
                with self.assertRaises(BatchError):
                    convert_directory([Path("unused")] * number, self.root, self.settings.template, 1)
        for number in range(1, 6):
            response = self.post(["resume.PDF"] * number)
            self.assertEqual(response.status_code, 202)
            batch, lease = self.store.claim()
            self.assertEqual(response.json["id"], batch)
            for slot in self.store.pending(batch):
                self.store.save(batch, lease, slot, f"{slot}.docx", b"word", b"pdf", 0)
            result = self.client.get(f"/api/batches/{batch}").json
            self.assertEqual((result["state"], result["completed"], result["total"]), ("complete", number, number))

    def test_idempotent_replay_and_queue_bounds(self):
        key = uuid4()
        first = self.post(["one.pdf"] * 5, key).json
        self.assertEqual(self.post(["one.pdf"] * 5, key).json, first)
        self.assertEqual(self.post(["two.pdf"] * 5, key).status_code, 409)
        second = self.post(["one.pdf"] * 5)
        self.assertNotEqual(second.json, first)
        self.assertEqual(self.post(["third.pdf"] * 5).status_code, 503)

    def test_concurrent_submissions_and_claims(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            ids = list(pool.map(lambda _: self.store.submit("owner", "key", self.uploads), range(5)))
            self.assertEqual(len(set(ids)), 1)
            claims = list(pool.map(lambda _: self.store.claim(), range(5)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_completed_word_files_are_available_while_batch_runs(self):
        batch = self.post(["resume.pdf"] * 5).json["id"]
        url = f"/api/batches/{batch}"
        _, lease = self.store.claim()
        other = self.app.test_client()
        other.get("/api/session")
        for slot in range(1, 6):
            self.assertEqual(self.client.get(url + f"/files/{slot}/download").status_code, 404)
            self.assertEqual(self.client.get(url + "/archive").status_code, 409)
            self.assertNotIn("files", self.client.get(url).json)
            self.store.save(batch, lease, slot, f"resume-{slot}.docx", b"document", b"%PDF-preview", 0)
            if slot < 5:
                link = self.client.get(url).json["progress"][slot - 1]["download_url"]
                self.assertEqual(self.client.get(link).data, b"document")
                self.assertEqual(other.get(link).status_code, 404)
                self.assertEqual(self.client.get(url + "/files/1/preview").status_code, 404)
        self.assertEqual(len(self.client.get(url).json["files"]), 5)
        for path in ("", "/archive", "/files/1/preview", "/files/1/download"):
            self.assertEqual(other.get(url + path).status_code, 404)
        self.assertEqual(self.client.get(url + "/files/1/preview").headers["Cache-Control"], "no-store")
        self.assertIn("attachment", self.client.get(url + "/files/2/download").headers["Content-Disposition"])
        with ZipFile(BytesIO(self.client.get(url + "/archive").data)) as archive:
            self.assertEqual(len(set(archive.namelist())), 5)
        with self.store.connection(write=True) as db:
            db.execute("UPDATE batches SET expires=0")
        self.assertEqual(self.client.get(url + "/files/1/download").status_code, 404)
        self.store.claim()
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_recovery_keeps_progress_and_fences_old_worker(self):
        batch = self.store.submit("a", "b", self.uploads)
        _, old = self.store.claim()
        self.store.save(batch, old, 1, "one.docx", b"x", b"y", 0)
        restarted = Store(self.settings)
        self.assertIsNone(restarted.claim())
        with restarted.connection(write=True) as db:
            db.execute("UPDATE batches SET lease_until=?", (time.time() - 1,))
        _, new = restarted.claim()
        self.assertEqual(restarted.pending(batch), [2, 3, 4, 5])
        with self.assertRaises(RuntimeError):
            self.store.save(batch, old, 2, "stale.docx", b"x", b"y", 0)
        self.store.fail_slot(batch, old, 2, "old worker")
        self.assertEqual(restarted.status(batch, "a")["state"], "processing")
        for slot in restarted.pending(batch):
            restarted.fail_slot(batch, new, slot, "interrupted")
        self.assertEqual(restarted.status(batch, "a")["state"], "partial")

    def test_invalid_upload_and_conversion_error_preserve_other_results(self):
        batch = self.post(["one.docx", "two.pdf", "three.pdf", "four.pdf", "five.pdf"]).json["id"]
        url = f"/api/batches/{batch}"
        _, lease = self.store.claim()
        self.assertEqual(self.store.pending(batch), [2, 3, 4, 5])
        for slot in self.store.pending(batch):
            if slot == 3:
                with patch("resume_automation.studio.worker.convert", side_effect=BatchError("Unreadable scan.")):
                    process_slot(self.store, batch, lease, slot, self.root)
            else:
                self.store.save(batch, lease, slot, f"{slot}.docx", b"x", None if slot == 2 else b"y", 0)
        result = self.client.get(url).json
        self.assertEqual((result["state"], result["completed"], result["failed"]), ("partial", 3, 2))
        self.assertEqual(result["files"][2]["error"], "Unreadable scan.")
        for slot in (1, 3):
            self.assertEqual(self.client.get(url + f"/files/{slot}/download").status_code, 404)
        self.assertEqual(self.client.get(url + "/files/2/preview").status_code, 404)
        self.assertEqual(self.client.get(url + "/files/2/download").data, b"x")
        with ZipFile(BytesIO(self.client.get(url + "/archive").data)) as archive:
            self.assertEqual(archive.namelist(), ["2.docx", "4.docx", "5.docx"])
        with self.store.connection() as db:
            self.assertEqual(
                tuple(
                    db.execute("SELECT count(source),count(document),count(preview) FROM files").fetchone()
                ),
                (0, 3, 2),
            )

    def test_entirely_invalid_submission_is_terminal_and_replayable(self):
        key = uuid4()
        batch = self.post(["one.docx"], key).json["id"]
        self.assertEqual(self.post(["one.docx"], key).json["id"], batch)
        url = f"/api/batches/{batch}"
        result = self.client.get(url).json
        self.assertEqual((result["state"], result["completed"], result["failed"]), ("failed", 0, 1))
        self.assertIn("damaged", result["files"][0]["error"])
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.client.get(url + "/archive").status_code, 409)

    def test_preview_failure_keeps_generated_word_document(self):
        path = self.root / "coforge.docx"
        with patch("resume_automation.templates.template1.render.render_document", return_value=(path, 2)), patch(
            "resume_automation.templates.template1.render.render_preview", side_effect=RuntimeError("render failed")
        ):
            result = convert(".pdf", b"pdf", self.root, self.settings.template)
        self.assertEqual(result.document, path)
        self.assertIsNone(result.preview)

    @patch("resume_automation.studio.worker.memory_limit", return_value=None)
    def test_timeout_and_crash_allow_later_slots_to_finish(self, _limit):
        self.store.settings = replace(self.settings, timeout=1)
        batch = self.store.submit("owner", "test", self.uploads[:3])

        def launch(command, **kwargs):
            _, lease, slot = command[-3:]
            child = Mock(pid=12345)
            if slot == "1":
                child.wait.side_effect = [subprocess.TimeoutExpired(command, 1), 0]
            elif slot == "2":
                # Simulate native preview rendering exiting after the DOCX was published.
                folder = self.settings.directory / "work" / batch / lease / slot
                folder.mkdir()
                (folder / "coforge.docx").write_bytes(b"verified Word document")
                child.wait.return_value = 1
            else:
                self.store.save(batch, lease, int(slot), "third.docx", b"word", b"preview", 0)
                child.wait.return_value = 0
            return child

        with patch("subprocess.Popen", side_effect=launch), patch("subprocess.run"), patch(
            "resume_automation.studio.worker.os.killpg", create=True
        ):
            self.assertTrue(run_once(self.store))
        result = self.store.status(batch, "owner")
        self.assertEqual((result["state"], result["completed"], result["failed"]), ("partial", 2, 1))
        self.assertIn("time limit", result["files"][0]["error"])
        self.assertFalse(result["files"][1]["preview"])
        self.assertTrue(result["files"][2]["preview"])

    @patch("resume_automation.studio.worker.memory_limit", return_value=None)
    def test_template2_extraction_failures_are_reported_and_later_slots_finish(self, _limit):
        self.store.settings = replace(self.settings, timeout=1)
        content = b"Test Candidate\nProfessional Summary\nChecked reports."
        files = [Upload("resume.txt", ".txt", content)] * 3
        batch = self.store.submit("owner", "gateway-failure", files, template_id="template2")
        runs = []

        def launch(command, **kwargs):
            _, lease, slot = command[-3:]
            self.assertNotIn("--source-only", command)
            runs.append(slot)
            child = Mock(pid=12345)
            if slot == "1":
                child.wait.side_effect = [subprocess.TimeoutExpired(command, 1), 0]
            else:
                folder = self.settings.directory / "work" / batch / lease
                process_slot(self.store, batch, lease, int(slot), folder)
                child.wait.return_value = 0
            return child

        extracted = dict(full_name="Test Candidate", projects=[], technical_skills={},
                         certifications=[], profile_summary=["Checked reports."])
        with patch("subprocess.Popen", side_effect=launch), patch("subprocess.run"), patch(
            "resume_automation.studio.worker.os.killpg", create=True
        ), patch("resume_automation.studio.conversion.optional_preview", return_value=None), patch(
            "resume_automation.core.cache.request_resume", side_effect=[HTTPError(), canonical_payload(extracted)]
        ):
            self.assertTrue(run_once(self.store))
        self.assertEqual(runs, ["1", "2", "3"])
        status = self.store.status(batch, "owner")
        self.assertEqual((status["state"], status["completed"], status["failed"]), ("partial", 1, 2))
        self.assertIn("time limit", status["files"][0]["error"])
        self.assertIn("extraction service is unavailable", status["files"][1]["error"])
        for file in status["files"][:2]:
            self.assertIsNone(file["download_url"])
        _, data = self.store.artifact(batch, "owner", 3, preview=False)
        self.assertIn("Checked reports.", [p.text for p in Document(BytesIO(data)).paragraphs])

    def test_existing_database_is_migrated_with_old_downloads_intact(self):
        batch = self.store.submit("owner", "test", self.uploads[:1])
        _, lease = self.store.claim()
        self.store.save(batch, lease, 1, "old.docx", b"old", b"preview", 0)
        with self.store.connection(write=True) as db:
            db.execute("ALTER TABLE files DROP COLUMN error")
        self.store.initialize()
        self.store.initialize()
        result = self.store.status(batch, "owner")
        self.assertEqual((result["state"], result["total"]), ("complete", 1))
        self.assertEqual(self.store.artifact(batch, "owner", 1, preview=False), ("old.docx", b"old"))

    def test_repeated_worker_crashes_terminate_the_batch(self):
        batch = self.store.submit("a", "b", self.uploads)
        for _ in range(3):
            _, lease = self.store.claim()
            self.store.interrupted(batch, lease)
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.store.status(batch, "a")["state"], "failed")

    def test_repeated_interruptions_of_one_file_preserve_later_queue_slots(self):
        batch = self.store.submit("a", "crashes", self.uploads[:3])
        for _ in range(3):
            _, lease = self.store.claim()
            self.store.renew(batch, lease, 1)
            self.store.interrupted(batch, lease)
        _, lease = self.store.claim()
        self.assertEqual(self.store.pending(batch), [2, 3])
        for slot in (2, 3):
            self.store.renew(batch, lease, slot)
            self.store.save(batch, lease, slot, "output.docx", b"word", None, 0)
        result = self.store.status(batch, "a")
        self.assertEqual((result["state"], result["failed"], result["completed"]), ("partial", 1, 2))

    def test_multipart_validation_and_cookie_requirement(self):
        self.assertEqual(self.client.post("/api/batches").status_code, 400)
        self.assertEqual(self.app.test_client().post("/api/batches").status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/batches",
                headers={"Idempotency-Key": str(uuid4())},
                data={"wrong": (BytesIO(b"%PDF-"), "f.pdf")},
            ).status_code,
            422,
        )
        self.assertEqual(
            self.client.post(
                "/api/batches",
                data=b"x" * (self.settings.body_limit + 1),
                headers={"Idempotency-Key": str(uuid4())},
                content_type="multipart/form-data; boundary=test",
            ).status_code,
            413,
        )

    def test_invalid_files_and_size_limits(self):
        for name, data in [
            ("a.pdf", b""),
            ("a.doc", b"data"),
            ("a.docx", b"broken"),
            ("a.jpg", b"%PDF-"),
            ("a.pdf", b"fake"),
            ("a.pdf", b"x" * (MIB + 1)),
            ("~$temp.docx", b"x"),
        ]:
            with self.subTest(name=name), self.assertRaises(BatchError):
                read_upload(name, BytesIO(data), 1)
        self.assertEqual(read_upload("../folder\\resume.PDF", BytesIO(b"%PDF-1.4"), 1).name, "resume.PDF")
        with self.assertRaises(BatchError):
            load_source(".pdf", b"%PDF-invalid")

    def test_supported_images_and_multiframe_ocr(self):
        for ext, fmt in [
            ("gif", "GIF"),
            ("png", "PNG"),
            ("jpeg", "JPEG"),
            ("jpg", "JPEG"),
            ("tif", "TIFF"),
            ("bmp", "BMP"),
            ("webp", "WEBP"),
        ]:
            stream = BytesIO()
            Image.new("RGB", (15, 20)).save(stream, format=fmt)
            upload = read_upload("sample." + ext, BytesIO(stream.getvalue()), 1)
            self.assertEqual(upload.suffix, "." + ext)
            with patch("resume_automation.core.sources.ocr", return_value="Readable image"):
                self.assertEqual(load_source(upload.suffix, upload.content).text, "Readable image")
        stream = BytesIO()
        image = Image.new("RGB", (20, 30))
        image.save(stream, format="TIFF", save_all=True, append_images=[image.copy()])
        with patch("resume_automation.core.sources.ocr", side_effect=["First", "Second"]):
            self.assertEqual(load_source(".tiff", stream.getvalue()).text, "First\n\nSecond")

    def test_additional_document_formats_reach_the_readers(self):
        doc = Document()
        doc.add_paragraph("Test Candidate")
        doc_path = self.root / "resume.docx"
        doc.save(doc_path)
        for spec in ("doc:MS Word 97", "odt:writer8", "rtf:Rich Text Format"):
            path = writer_export(doc_path, self.root, spec)
            with path.open("rb") as stream:
                upload = read_upload(path.name, stream, 1)
            self.assertIn("Test Candidate", load_source(upload.suffix, upload.content).text)
        for extension, content in [(".txt", "Test Candidate".encode("utf-16")), (".md", b"# Test Candidate"),
                                   (".html", b"<div>Test <b>Candidate</b></div><script>hidden()</script>")]:
            up = read_upload("resume" + extension, BytesIO(content), 1)
            value = load_source(up.suffix, up.content).text
            self.assertIn("Test Candidate", value)
            self.assertNotIn("hidden()", value)
        with self.assertRaises(BatchError):
            read_upload("binary.txt", BytesIO(b"bad\x00file"), 1)

    def test_numbered_pdf_project_headings_and_version_numbers(self):
        from resume_automation.compat.table.extraction import _repair_pdf_bullet_wraps
        from resume_automation.compat.table.overviews import sections

        text = _repair_pdf_bullet_wraps(
            "1. Platform upgrade\nTechnologies & Tools: SDK\n4.0.8.5\nProject Description: First engagement\n"
            "continued here.\n2. Customer billing\nDomain: Retail\nProject Description:\n"
            "Second engagement.\nReferences\nContact details"
        )
        self.assertIn("4.0.8.5", text)
        self.assertEqual([r.overview for r in sections(text) if r.overview],
                         ["First engagement continued here.", "Second engagement."])

    @patch("resume_automation.core.extractor.request_json")
    def test_unassigned_project_passages_survive_studio_publication(self, gateway):

        from tests.gateway import facts

        payload = facts("Taylor Example")
        payload.update(projects=[], technical_skills=[], profile_summary=[])
        gateway.return_value = canonical_json(payload)
        source = b"Taylor Example\nClient: Shared\nProject Overview: First passage.\nClient: Shared\nProject Overview: Second passage."
        path, warnings = render_document(".txt", source, self.root, self.settings.template)
        self.assertGreater(warnings, 0)
        extra = Document(path).tables[-1]
        self.assertEqual(extra.cell(0, 0).text, "Additional Information")
        self.assertEqual([row.cells[0].text for row in extra.rows[1:]], ["First passage.", "Second passage."])

    def test_word_source_preserves_lists_tables_and_headers(self):
        stream = BytesIO()
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "Candidate Header"
        doc.add_paragraph("Wrote services.", style="List Bullet")
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Client"
        table.cell(0, 1).text = "Example"
        table.cell(0, 1).add_table(rows=1, cols=1).cell(0, 0).text = "Nested project"
        doc.save(stream)
        source = load_source(".docx", stream.getvalue())
        for expected in ("Candidate Header", "- Wrote services.", "Client | Example", "Nested project"):
            self.assertIn(expected, source.text)

    def test_cli_publishes_successful_files_in_each_batch(self):
        from tests.gateway import NAMES, SUMMARY, Gateway, facts

        gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        self.addCleanup(gateway.server_close)
        Thread(target=gateway.serve_forever, daemon=True).start()
        self.addCleanup(gateway.shutdown)
        inbox, output = self.root / "incoming", self.root / "finished"
        inbox.mkdir()
        for index, name in enumerate(NAMES):
            doc = Document()
            doc.add_paragraph(name)
            doc.add_paragraph(SUMMARY)
            doc.add_paragraph("Languages: Python, SQL")
            for project in facts(name)["projects"]:
                for field in ("project_title", "organization_name", "role"):
                    doc.add_paragraph(project[field])
                for duty in project["responsibilities"]:
                    doc.add_paragraph(duty)
            doc.save(inbox / f"{index}.docx")
        env = {
            **os.environ,
            "API_URL": f"http://127.0.0.1:{gateway.server_port}/extract",
            "API_KEY": "fixture",
        }
        command = [
            sys.executable,
            "-m",
            "resume_automation",
            "--inputs",
            str(inbox),
            "--output",
            str(output),
            "--workers",
            "2",
        ]
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=150)
        self.assertEqual(result.returncode, 0, result.stderr)
        (batch,) = output.iterdir()
        documents = sorted(batch.glob("*.docx"))
        self.assertEqual([Document(p).tables[0].cell(0, 0).text.strip() for p in documents], sorted(NAMES))
        (inbox / "0.docx").write_bytes(b"broken")
        result = subprocess.run(command, env=env, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"0.docx", result.stderr)
        (partial,) = set(output.iterdir()) - {batch}
        self.assertEqual(len(list(partial.glob("*.docx"))), 4)
        self.assertEqual(len(list(batch.glob("*.docx"))), 5)
