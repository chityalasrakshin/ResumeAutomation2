# Coforge Resume Converter

Studio converts existing resumes into editable Coforge Word documents. Each batch accepts one to five files and uses one of three templates. Run a separate batch for each layout you need.

## Run Studio

Install uv and LibreOffice Writer. Run the setup commands in PowerShell from the project directory.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:LOCALAPPDATA 'Coforge\ResumeStudio\venv'
uv sync --locked --python 3.13
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set `API_KEY` in `.env` for the Coforge gateway. The optional `FALLBACK_API_KEY` is used when the primary key receives HTTP 401, 403, or 429. Run `.\run.cmd` and open **http://127.0.0.1:8000**. Outside Windows, use `uv run --locked python -m resume_automation.studio`.

Test each layout in Studio by uploading your resume, selecting a template, and clicking **Convert batch**. Use **New batch** to repeat with another layout. Studio retries an ambiguous primary 401 before switching keys during normal extraction. If authentication keeps failing, check the configured credentials and restart Studio after changing `.env`. A spending-quota error requires an available gateway allowance.

## Follow a resume through the code

| Step | What happens | Where to start |
| --- | --- | --- |
| 1. Add files | Choose files or drag them into Studio. The browser checks the advertised limits and shows the selection. | [Browser interface](src/resume_automation/studio/static/studio.js) |
| 2. Confirm the selection | Keep the files you want to process. Studio uploads that selection when you click **Convert batch**. The server validates each upload. | [API routes](src/resume_automation/studio/api/routes.py), [upload validation](src/resume_automation/studio/uploads.py) |
| 3. Choose the layout | Template 1 uses profile and project tables. Template 2 uses the universal resume layout. Template 3 puts the same sections on blue and orange Coforge stationery. SQLite records the template with the batch. | [Template registry](src/resume_automation/templates/registry.py), [batch store](src/resume_automation/studio/store.py) |
| 4. Generate and download | The worker looks up the upload by its SHA-256 digest. On a miss it parses the file, requests one structured extraction, verifies it against the source and saves the canonical JSON. The selected template renders those facts. Studio shows progress and offers DOCX downloads, available PDF previews, and a ZIP of successful DOCX files. | [Worker](src/resume_automation/studio/worker.py), [conversion dispatch](src/resume_automation/studio/conversion.py) |

Searchable PDFs use their text layer. Scanned PDFs and images use OCR. Word files can supply text from tables, headers, footers, and text boxes. LibreOffice handles DOC, ODT, and RTF conversion and produces PDF previews. Studio also accepts text, Markdown, and HTML. The default upload limit is 10 MiB per file.

## Folder structure

```text
src/
  resume_automation/
    cli.py, paths.py         CLI entry point and installation paths
    core/                    Canonical schema, extraction, validation, cache and graph
      evidence/              Section, skill, education and project recovery
      sources.py, ocr.py     Document readers and OCR
    templates/               Layout registry, DOCX rendering and PDF export
      template1/resources/   Table master and preview files
      template2/resources/   Universal master and preview files
      template3/resources/   Stationery master and preview files
    studio/                  Flask app, uploads, queue, worker and browser assets
    compat/                  Earlier table and universal contracts and checkpoint nodes
  resume_automation_template1/  Frozen reference used by source-checkout tests only
tests/                      Unit, integration, and browser tests
```

Template 1 renders the shared facts with the pinned table master. Templates 2 and 3 use the universal Word renderer with their respective masters. The CLI keeps a separate publication checkpoint for each layout. Review corrections to a canonical extraction are available to subsequent conversions of the same input.

The cache defaults to `STUDIO_DATA_DIR/canonical-v1`. Set `RESUME_CACHE_DIR` to share a different persistent directory between Studio and CLI workers. Identical file bytes share the same entry even after a rename. Each digest has one SQLite file. Its `extraction` table stores the canonical JSON in `payload`, validation findings in `issues`, and cleaned source text for verifying review corrections. These files contain resume data and persist independently of the Studio batch retention period. Removing a cache file while workers are stopped causes the next conversion of that input to extract it again.

## Command line and deployment

`.\run.cmd "C:\Resumes\incoming"` converts a file or folder using Template 1. For all three templates, the CLI accepts a file or folder and an optional output directory.

```powershell
uv run --locked python -m resume_automation --template-id template2 --inputs "C:\Resumes\incoming" --output "C:\Resumes\converted"
uv run --locked python -m resume_automation --template-id template3 --inputs "C:\Resumes\incoming" --output "C:\Resumes\converted"
uv run --locked python -m resume_automation --help
```

For a pending single-file review, use `--show THREAD_ID` and `--approve THREAD_ID` with the original `--output`. Add `--corrected FILE.json` to approve corrected fields.

Studio's default `serve` mode runs the web server and worker together. Separate `web` and `worker` modes use the same `STUDIO_DATA_DIR`. The repository root contains the Dockerfile and Render configuration.

Each finished Word file is available to the submitting browser during processing. Previews and the ZIP become available when the batch finishes. The supervisor renews its reservation every 15 seconds. After a crash, a running worker can reclaim the unfinished files once the 45-second reservation expires. After three interrupted attempts on the same file, Studio marks it failed and moves on. Recovery requires the SQLite database to survive the restart. The Docker default is temporary storage at `/tmp/resume-studio`.

On Linux with a finite cgroup v2 memory limit, Studio checks memory while a conversion runs. If the remaining headroom falls below 10% of the limit or 48 MiB, whichever is smaller, it stops the current conversion and retains any published Word document. A sudden memory spike can still interrupt the service.

## Configuration and local data

| Settings | Purpose |
| --- | --- |
| `API_KEY`, `FALLBACK_API_KEY`, `API_URL`, `MODEL_NAME`, `MAX_TOKENS` | Gateway credentials, endpoint, model, and token budget |
| `RESUME_REPAIR_PASS` | Defaults to `on`. Set to `off` to skip the optional repair request on new extractions. |
| `TEMPLATE2_API_URL`, `TEMPLATE2_MODEL_NAME`, `TEMPLATE2_MAX_TOKENS`, `TEMPLATE2_SOFFICE_BIN` | Optional overrides shared by Templates 2 and 3 |
| `RESUME_INPUT_DIR`, `RESUME_OUTPUT_DIR`, `RESUME_TEMPLATE_PATH`, `SOFFICE_BIN` | CLI paths, Template 1 Word master, and Writer executable |
| `STUDIO_DATA_DIR`, `STUDIO_FILE_MB`, `STUDIO_MAX_BATCHES`, `STUDIO_JOB_SECONDS`, `STUDIO_RETENTION_HOURS` | SQLite/work directory, upload limit, queue capacity, job timeout, and result retention |
| `STUDIO_OCR_ENGINE` | Studio and folder conversions use RapidOCR locally by default. Docker sets `tesseract` for English PDF scans and image uploads. This runs the installed Tesseract executable once per page. |
| `STUDIO_HOST`, `STUDIO_PORT`, `STUDIO_SECURE_COOKIE`, `STUDIO_REQUIRE_AUTH`, `STUDIO_ACCESS_USER`, `STUDIO_ACCESS_PASSWORD` | Server address and access settings |

On a cache miss, Studio and the CLI send cleaned resume text to the configured gateway. For PDFs and image uploads, the request also includes JPEG images of nonblank pages among the first 12 pages or frames. These can include photos, signatures and other details absent from the text. Each image is limited to 2,000 pixels on its longest side and 512 KiB. If the gateway returns HTTP 400, 415 or 422, extraction retries with text alone. Verification and cached evidence still use text from the full document. Existing cache entries remain valid.

If verification flags ambiguous dates, missing project details, a missing summary or possible section mix-ups, the worker can make one additional gateway request. It sends the flagged fields, assignment identifiers, a source excerpt and matching page images when available. This request has no retries or fallback key. The worker checks proposed edits against the original text and discards the entire patch if any edit is unsupported. A failed repair leaves the first verified result and its review issues in the cache. Cache hits, custom extractors and manual review corrections skip repair.

On Windows, the default application data directory is `%LOCALAPPDATA%\Coforge\ResumeStudio`. Studio stores uploads and results under `output\studio`, with a default result retention of 24 hours. Share `.env.example` with the source and keep `.env`, local Python environments, and resume data private.

## Verify

```powershell
uv sync --locked --python 3.13 --extra test
uv run --locked --extra test python -m unittest discover -v
uv run --locked --extra test python -m playwright install chromium
uv run --locked --extra test python -m tests.browser_flow
```

The browser test uses fictional resumes and a local gateway. It exercises all three layouts, OCR, previews, downloads, and partial batch failures. To try the same files manually, run `uv run --locked --extra test python -m tests.demo`.

### Audit a folder of resumes

Run these commands from a source checkout with LibreOffice installed. Choose a new output directory for each run.

```powershell
python -m tests.resume_regression --folder .\resumes --run artifacts\audit
python -m tests.resume_regression --folder .\resumes --run artifacts\visual --visual-audit
python -m tests.resume_regression .\Projects --run artifacts\originals
```

Folder mode reads supported files directly inside the directory, including Word, PDF, ODT, RTF, text, HTML and scans. The positional project root keeps the original five PDFs in `Inputs/1512` and three in `Inputs/1612`, their assignment checks and optional `Outputs` baselines.

The runner verifies a single cached extraction per unique input, renders all three layouts, and groups PDF exports by LibreOffice executable. Each invocation uses a private profile seeded from a clean initialization in the current process. Set `RESUME_OFFICE_SEED=0` to disable seeding.

Read `summary.md` for page counts and outcomes. Inspect `report.json` for raw, proposed repair and canonical data, validation issues, per-template Word and PDF findings, and source lines with low token coverage. A null repair means no proposal reached verification. Coverage gaps are review hints. Failures produce a nonzero exit code. Keep the entire run directory private because the report, extraction cache and documents can contain personal information.

Visual critique is optional. `--visual-audit` or `RESUME_VISUAL_AUDIT=1` sends the first ten pages at most from each completed PDF as PNGs to the configured gateway. Deterministic checks inspect every page. To replay extraction, pass `--responses DIR` with one `<cleaned-source-sha256>.response` per input. For offline replay also disable repair with `RESUME_REPAIR_PASS=off` and leave visual critique disabled.
