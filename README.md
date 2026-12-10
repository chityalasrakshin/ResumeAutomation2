# Coforge Resume Converter

Studio converts existing resumes into editable Coforge Word documents. Each batch accepts one to five files and uses one of two templates. Run the same files in a second batch to get both layouts.

## Run Studio

Install uv and LibreOffice Writer. Run the setup commands in PowerShell from the project directory.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:LOCALAPPDATA 'Coforge\ResumeStudio\venv'
uv sync --locked --python 3.13
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set `API_KEY` in `.env` for the Coforge gateway. The optional `FALLBACK_API_KEY` is used when the primary key receives HTTP 401, 403, or 429. Run `.\run.cmd` and open **http://127.0.0.1:8000**. Outside Windows, use `uv run --locked python -m resume_automation.studio`.

## Follow a resume through the code

| Step | What happens | Where to start |
| --- | --- | --- |
| 1. Add files | Choose files or drag them into Studio. The browser checks the advertised limits and shows the selection. | [Browser interface](src/resume_automation/studio/static/studio.js) |
| 2. Confirm the selection | Keep the files you want to process. Studio uploads that selection when you click **Convert batch**. The server validates each upload. | [API routes](src/resume_automation/studio/api/routes.py), [upload validation](src/resume_automation/studio/uploads.py) |
| 3. Choose the layout | Pick Template 1 for profile and project tables or Template 2 for the universal resume. SQLite records the template with the batch. | [Template registry](src/resume_automation/template_registry.py), [batch store](src/resume_automation/studio/store.py) |
| 4. Generate and download | The worker sends the original upload to the selected template. Studio shows progress and offers DOCX downloads, available PDF previews, and a ZIP of successful DOCX files. | [Worker](src/resume_automation/studio/worker.py), [conversion dispatch](src/resume_automation/studio/conversion.py) |

Searchable PDFs use their text layer. Scanned PDFs and images use OCR. Word files can supply text from tables, headers, footers, and text boxes. LibreOffice handles DOC, ODT, and RTF conversion and produces PDF previews. Studio also accepts text, Markdown, and HTML. The default upload limit is 10 MiB per file.

## Folder structure

```text
src/
  resume_automation/
    studio/
      api/                   HTTP endpoints for uploads, status, and downloads
      static/                Browser interface
      app.py, config.py      Flask setup and Studio settings
      uploads.py, store.py   Upload validation and SQLite storage
      worker.py              Queue supervision and per-file subprocesses
      conversion.py          Dispatch to the selected template
      directory.py           Folder CLI batch runner
    template2/
      evidence/             Section, skill, summary, education, and project recovery
      resources/            Word master and preview assets
      sources.py            File readers and OCR routing
      gateway.py, schema.py AI gateway prompt and extraction contract
      extraction.py         Source and gateway response parsing
      preparation.py        Assemble and verify source-backed fields
      render.py             Fill and verify the Word document
    cli.py, pipeline.py     CLI entry point and review dispatch
    template_registry.py    Template catalog and lookup
  resume_automation_template1/
                            Pinned Template 1 code, Word master, and previews
tests/                      Unit, integration, and browser tests
```

For Template 1, follow its conversion entry point to the Word renderer. [Conversion](src/resume_automation_template1/studio/conversion.py) · [Renderer](src/resume_automation_template1/template_engine.py)

For Template 2, follow conversion through source preparation and then into the Word renderer. [Conversion](src/resume_automation/template2/conversion.py) · [Preparation](src/resume_automation/template2/preparation.py) · [Renderer](src/resume_automation/template2/render.py) · [Sample PDF](src/resume_automation/template2/resources/template2-preview.pdf)

## Command line and deployment

`.\run.cmd "C:\Resumes\incoming"` converts a file or folder using Template 1. For either template, the CLI accepts a file or folder and an optional output directory.

```powershell
uv run --locked python -m resume_automation --template-id template2 --inputs "C:\Resumes\incoming" --output "C:\Resumes\converted"
uv run --locked python -m resume_automation --help
```

For a pending single-file review, use `--show THREAD_ID` and `--approve THREAD_ID` with the original `--output`. Add `--corrected FILE.json` to approve corrected fields. Install the optional `layout` extra to use Docling for single-file CLI runs.

Studio's default `serve` mode runs the web server and worker together. Separate `web` and `worker` modes use the same `STUDIO_DATA_DIR`. The repository root contains the Dockerfile and Render configuration.

## Configuration and local data

| Settings | Purpose |
| --- | --- |
| `API_KEY`, `FALLBACK_API_KEY`, `API_URL`, `MODEL_NAME`, `MAX_TOKENS` | Gateway credentials, endpoint, model, and token budget |
| `TEMPLATE2_API_URL`, `TEMPLATE2_MODEL_NAME`, `TEMPLATE2_MAX_TOKENS`, `TEMPLATE2_SOFFICE_BIN` | Optional Template 2 overrides |
| `RESUME_INPUT_DIR`, `RESUME_OUTPUT_DIR`, `RESUME_TEMPLATE_PATH`, `SOFFICE_BIN` | CLI paths, Template 1 Word master, and Writer executable |
| `STUDIO_DATA_DIR`, `STUDIO_FILE_MB`, `STUDIO_MAX_BATCHES`, `STUDIO_JOB_SECONDS`, `STUDIO_RETENTION_HOURS` | SQLite/work directory, upload limit, queue capacity, job timeout, and result retention |
| `STUDIO_HOST`, `STUDIO_PORT`, `STUDIO_SECURE_COOKIE`, `STUDIO_REQUIRE_AUTH`, `STUDIO_ACCESS_USER`, `STUDIO_ACCESS_PASSWORD` | Server address and access settings |

Both templates send extracted resume text to the configured gateway. On Windows, the default application data directory is `%LOCALAPPDATA%\Coforge\ResumeStudio`. Studio stores uploads and results under `output\studio`, with a default result retention of 24 hours. Share `.env.example` with the source and keep `.env`, local Python environments, and resume data private.

## Verify

```powershell
uv sync --locked --python 3.13 --extra test
uv run --locked --extra test python -m unittest discover -v
uv run --locked --extra test python -m playwright install chromium
uv run --locked --extra test python -m tests.browser_flow
```

The browser test uses fictional resumes and a local gateway. It exercises both layouts, OCR, previews, downloads, and partial batch failures. To try the same files manually, run `uv run --locked --extra test python -m tests.demo`.

The refactor produced matching contents for 10 Word documents and both batch archives. All 11 PDF preview pages matched in dimensions, text, and rendered pixels.
