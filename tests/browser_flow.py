"""Exercise deployed HTTP, worker, Word rendering and OCR from a real browser.

Run python -m tests.browser_flow [--live]. Only the default gateway is a local fixture.
"""

import argparse
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager, nullcontext
from hashlib import sha256
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from zipfile import ZipFile

import pypdfium2 as pdfium
import requests
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, RGBColor
from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import expect, sync_playwright

from resume_automation.studio.conversion import render_preview

from .gateway import NAMES, SUMMARY, Gateway, facts


def fixtures(root):
    paths = []
    for i, name in enumerate(NAMES):
        folder = root / str(i)
        folder.mkdir()
        lines = [name, "Professional Summary", SUMMARY, "Technical Skills", "Languages: Python, SQL"]
        for project in facts(name)["projects"]:
            lines.extend(
                [
                    "Project: " + project["project_title"],
                    "Client: Example Services",
                    "Role: " + project["role"],
                    "Responsibilities:",
                    "- " + project["responsibilities"][0],
                ]
            )
        path = folder / "resume.docx"
        document = Document()
        if i == 1:
            # A design-tool-style export: searchable, independently positioned
            # text in two columns, with a colored title band and a side panel.
            table = document.add_table(rows=1, cols=2)
            table.autofit = False
            left, right = table.rows[0].cells
            for cell, width, color in [(left, 4.3, "EDF2F7"), (right, 2.1, "D6E7ED")]:
                cell.width = Inches(width)
                shade = OxmlElement("w:shd")
                shade.set(qn("w:fill"), color)
                cell._tc.get_or_add_tcPr().append(shade)
            left.paragraphs[0].add_run(name).bold = True
            left.add_paragraph(lines[1])
            left.add_paragraph(lines[2])
            # Offset the sidebar so the text layer has distinct reading regions.
            right.paragraphs[0].paragraph_format.space_before = Inches(1.5)
            right.paragraphs[0].add_run(lines[3]).font.color.rgb = RGBColor.from_string("214F62")
            right.add_paragraph(lines[4])
        else:
            for line in lines:
                document.add_paragraph(line)
        document.save(path)
        if i == 1:
            path = render_preview(path, folder)
        if i in (2, 3):
            image = Image.new("RGB", (1100, 470), "white")
            draw = ImageDraw.Draw(image)
            font_path = (
                Path(__file__).resolve().parents[1] / "src/resume_automation/studio/static/dm-sans.ttf"
            )
            font = ImageFont.truetype(str(font_path), size=35)
            for line_number, line in enumerate(lines):
                draw.text((32, 28 + 78 * line_number), line, font=font, fill="black")
            path = path.with_suffix(".png" if i == 2 else ".pdf")
            image.save(path)
        paths.append(path)
    return paths


@contextmanager
def server(folder, live):
    with ExitStack() as cleanup:
        env = {**os.environ, "STUDIO_DATA_DIR": str(folder / "data"), "STUDIO_SECURE_COOKIE": "false"}
        if not live:
            gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
            cleanup.callback(gateway.server_close)
            Thread(target=gateway.serve_forever, daemon=True).start()
            cleanup.callback(gateway.shutdown)
            env.update(API_KEY="fixture", API_URL=f"http://127.0.0.1:{gateway.server_port}/extract")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        proc = subprocess.Popen(
            [sys.executable, "-m", "resume_automation.studio", "--host", "127.0.0.1", "--port", str(port)],
            env=env,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            for _ in range(120):
                if proc.poll() is not None:
                    raise RuntimeError("Studio process exited during startup.")
                try:
                    if requests.get(url + "/health", timeout=1).ok:
                        break
                except requests.ConnectionError:
                    pass
                time.sleep(0.5)
            else:
                raise TimeoutError("Studio did not start.")
            yield url
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def verify_files(page, total=5, successful=range(5), template="Template 1"):
    expect(page.locator("#applied-template")).to_have_text(template)
    packages = {}
    rows = page.locator("#outputs li")
    expect(rows).to_have_count(total)
    for i in successful:
        name = NAMES[i]
        item = rows.nth(i)
        item.get_by_role("button", name="Preview").click()
        frame = page.locator("#frame")
        expect(frame).to_be_visible()
        expect(frame).to_have_js_property("complete", True)
        assert frame.evaluate("img => img.naturalWidth") > 0
        response = page.request.get(page.locator("#open-preview").get_attribute("href"))
        assert response.ok and response.headers["content-type"].startswith("application/pdf")
        with pdfium.PdfDocument(response.body()) as pdf:
            text = pdf[0].get_textpage().get_text_bounded()
            assert name in text, (i + 1, name, text[:75])
            if template == "Template 2":
                assert "2024 Coforge" in text and "Professional Summary:" in text
            if template == "Template 3":
                assert "www.coforge.com" in text and "Professional Summary:" in text
            if len(pdf) > 1:
                page.get_by_role("button", name="Next page").click()
                expect(page.locator("#page-number")).to_contain_text("Page 2")
                page.get_by_role("button", name="Previous page").click()
                expect(page.locator("#page-number")).to_contain_text("Page 1")
        page.get_by_role("button", name="Close preview").click()
        with page.expect_download() as event:
            item.get_by_role("link", name="Download").click()
        doc = Document(event.value.path())
        if template == "Template 1":
            assert doc.tables[0].cell(0, 0).text.strip() == name
            summary, = [t for t in doc.tables if t.cell(0, 0).text == "Professional Summary"]
            assert SUMMARY in summary.cell(1, 0).text
            if i == 4:
                project_tables = [t for t in doc.tables if t.cell(0, 0).text.startswith("Name of the Project/Organization:")]
                assert len(project_tables) == 3
                for project, table in zip(facts(name)["projects"], project_tables):
                    cells = " ".join(c.text for row in table.rows for c in row.cells)
                    assert project["project_title"] in cells, project["project_title"]
        else:
            assert doc.sections[0].first_page_header._element.xpath(".//w:t/text()") == [name]
            headings = [p.text for p in doc.paragraphs if p.style.name == "Coforge Section"]
            expected = ["Professional Summary:", "Technical Skills:"]
            if facts(name)["projects"]:
                expected.append("Project Experience:")
            assert headings == expected, headings
            assert any(SUMMARY in p.text for p in doc.paragraphs)
            assert len(doc.tables) == 0
        with ZipFile(event.value.path()) as package:
            digest = sha256()
            for part in sorted(package.namelist()):
                digest.update(part.encode() + b"\0" + sha256(package.read(part)).digest())
            packages[name] = digest.hexdigest()
    with page.expect_download() as event:
        page.get_by_role("link", name="Download all").click()
    with ZipFile(event.value.path()) as archive:
        assert len(set(archive.namelist())) == len(successful)
        for i, filename in zip(successful, archive.namelist()):
            doc = Document(BytesIO(archive.read(filename)))
            if template == "Template 1":
                assert doc.tables[0].cell(0, 0).text.strip() == NAMES[i]
            else:
                assert doc.sections[0].first_page_header._element.xpath(".//w:t/text()") == [NAMES[i]]
    return packages


def run(live=False, screenshots=None, base_url=None):
    with TemporaryDirectory() as tmp, sync_playwright() as playwright:
        folder = Path(tmp)
        paths = fixtures(folder)
        with (nullcontext(base_url) if base_url else server(folder, live)) as url:
            browser = playwright.chromium.launch()
            context = browser.new_context(base_url=url, viewport={"width": 1440, "height": 980})
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("/")
            expect(page.get_by_role("button", name="Choose files")).to_be_enabled()
            if screenshots:
                screenshots.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=screenshots / "desktop.png", full_page=True)
            page.get_by_role("button", name="Quick guide").click()
            page.get_by_role("button", name="Close guide").click()
            page.get_by_role("button", name="Preview the template").click()
            expect(page.locator("#frame")).to_be_visible()
            page.keyboard.press("Escape")
            page.locator("#picker").set_input_files({
                "name": "unsupported.zip", "mimeType": "application/zip", "buffer": b"test"
            })
            expect(page.get_by_role("alert")).to_contain_text("unsupported format")
            page.locator("#picker").set_input_files(paths[:4])
            expect(page.get_by_role("button", name="Convert batch")).to_be_enabled()
            page.locator("#picker").set_input_files(paths[3:])
            expect(page.get_by_role("alert")).to_contain_text("five")
            page.locator("#picker").set_input_files(paths[-1])
            page.get_by_role("button", name="Convert batch").click()
            expect(page.locator("#stage-title")).to_have_text("Processing resumes")
            page.reload()
            if not live:
                early = page.locator("#slot-progress li").first.get_by_role("link", name="Download")
                expect(early).to_be_visible(timeout=150_000)
                with page.expect_download() as event:
                    early.click()
                assert Document(event.value.path()).tables[0].cell(0, 0).text.strip() == NAMES[0]
            expect(page.locator("#stage-title")).to_have_text(
                re.compile("^(Your resumes are ready|Some resumes are ready|No resumes were converted|Batch unavailable)$"),
                timeout=1_200_000,
            )
            assert page.locator("#stage-title").inner_text() == "Your resumes are ready", page.locator(
                "#message"
            ).inner_text()
            baseline = verify_files(page)
            first = page.evaluate("sessionStorage.getItem('coforge.activeBatch')")
            batches = {"template1": first}
            previous = baseline
            for number in (2, 3):
                title, template_id = f"Template {number}", f"template{number}"
                page.get_by_role("button", name="New batch").click()
                page.locator("#picker").set_input_files(paths[:4])
                page.get_by_role("radio", name=re.compile(title)).check()
                expect(page.locator("#convert")).to_be_enabled()
                expect(page.locator("#layout-hint")).to_contain_text("1–5 resumes")
                page.locator("#picker").set_input_files(paths[4:])
                if screenshots and number == 3:
                    page.screenshot(path=screenshots / "template-selection.png", full_page=True)
                page.get_by_role("button", name="Preview the template").click()
                expect(page.locator("#frame")).to_have_attribute("src", f"/assets/{template_id}-page.webp")
                page.keyboard.press("Escape")
                with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/batches")) as post:
                    page.locator("#convert").click()
                batches[template_id] = post.value.json()["id"]
                expect(page.locator("#slot-progress li")).to_have_count(5)
                page.reload()
                expect(page.locator("#stage-title")).to_have_text("Your resumes are ready", timeout=300_000)
                converted = verify_files(page, template=title)
                assert all(previous[n] != converted[n] for n in NAMES)
                previous = converted
            for template_id, batch in batches.items():
                assert page.request.get("/api/batches/" + batch).json()["template_id"] == template_id
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            if screenshots:
                page.screenshot(path=screenshots / "mobile-results.png", full_page=True)
            page.get_by_role("button", name="New batch").click()
            if not live:
                page.locator("#picker").set_input_files(paths[0])
                page.get_by_role("button", name="Convert batch").click()
                expect(page.locator("#stage-title")).to_have_text("Your resumes are ready", timeout=150_000)
                expect(page.locator("#count")).to_have_text("1 / 1")
                again = verify_files(page, 1, [0])
                assert again[NAMES[0]] == baseline[NAMES[0]]
                page.get_by_role("button", name="New batch").click()
                paths[1].write_bytes(b"%PDF-corrupt")
                paths[3].write_bytes(b"damaged")
                page.locator("#picker").set_input_files(paths)
                page.get_by_role("button", name="Convert batch").click()
                expect(page.locator("#stage-title")).to_have_text("Some resumes are ready", timeout=240_000)
                page.reload()
                expect(page.locator("#count")).to_have_text("3 / 5")
                for index in (1, 3):
                    failed = page.locator("#outputs li").nth(index)
                    expect(failed).to_contain_text("Failed")
                    expect(failed.get_by_role("link")).to_have_count(0)
                verify_files(page, 5, [0, 2, 4])
                page.get_by_role("button", name="New batch").click()
                page.locator("#picker").set_input_files(paths[3])
                page.get_by_role("button", name="Convert batch").click()
                expect(page.locator("#stage-title")).to_have_text("No resumes were converted")
                expect(page.get_by_role("link", name="Download all")).not_to_be_visible()
                page.get_by_role("button", name="New batch").click()
                expect(page.get_by_role("button", name="Choose files")).to_be_enabled()
            assert not errors, errors
            browser.close()
    print("Passed all three five-file layouts, template switching, refresh, per-file previews, Word and ZIP.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--url", help="Exercise an already running test deployment")
    args = parser.parse_args()
    run(args.live, args.screenshots, args.url)
