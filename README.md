# Coforge Resume Converter

The Coforge Resume Converter turns existing resumes into editable Word documents in one of three Coforge layouts. It combines document parsing, optical character recognition (OCR), large language model (LLM) extraction, source verification, and document generation.

Studio accepts one to five resumes per batch for any template. Each file is processed independently, so a failed file does not prevent successful files from being downloaded. The project also provides a command-line interface (CLI), including a LangGraph workflow for reviewing a single resume.

## Contents

For an Oracle Cloud Always Free deployment, see the [step-by-step deployment guide](deploy/oracle/README.md).

- [Get started on Windows](#get-started-on-windows)
- [Use Studio](#use-studio)
- [Template 2 output](#template-2-output)
- [Template 3 output](#template-3-output)
- [Supported files and limits](#supported-files-and-limits)
- [How conversion works](#how-conversion-works)
- [Adding a template](#adding-a-template)
- [LangGraph review workflow](#langgraph-review-workflow)
- [Command-line usage](#command-line-usage)
- [Configuration](#configuration)
- [Storage and privacy](#storage-and-privacy)
- [Testing and troubleshooting](#testing-and-troubleshooting)
- [Project structure](#project-structure)

## Get started on Windows

### 1. Install the prerequisites

Install [uv](https://docs.astral.sh/uv/) and LibreOffice Writer. The setup command below asks uv to use Python 3.13. LibreOffice converts older document formats and creates the PDF preview.

Open PowerShell in the project directory and create the project environment:

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:LOCALAPPDATA 'Coforge\ResumeStudio\venv'
uv sync --locked --python 3.13 --extra test
```

The lock file keeps dependency versions consistent. The `test` extra installs the tools used by the test suite. For the optional Docling layout parser used by the single-file CLI, add `--extra layout` to the command.

### 2. Configure the AI gateway

On a fresh checkout, copy the example configuration:

```powershell
Copy-Item .env.example .env
```

For all three templates, open `.env` and set `API_KEY` to your primary Coforge gateway key. Optionally set `FALLBACK_API_KEY` to a second key for the same gateway and model. If the primary returns HTTP 401, 403, or 429, the request is retried with the fallback key. Each new request starts with the primary key. For deployment, configure both as secret environment variables in your hosting platform; keep `.env` private and do not commit keys. The example also contains `API_URL`, `MODEL_NAME`, and `MAX_TOKENS`.

### 3. Start Studio

```powershell
.\run.cmd
```

Open **http://127.0.0.1:8000** in your browser. Keep the terminal open while using Studio. Press **Ctrl+C** in the terminal to stop it.

For a demonstration with fictional resumes and a local mock gateway, run the VS Code task **Resume: try five samples (no API key)**. This demonstration does not require a live gateway key.

## Use Studio

1. Upload or drop **1 to 5 resumes**. Choose **Template 1** for profile and project tables, **Template 2** for the universal resume, or **Template 3** for the same sections on blue and orange Coforge stationery. **Preview the template** opens the selected layout.
2. Select **Convert batch**. A single resume is a complete batch. Studio applies the selected layout to every file and shows each file’s progress. Refreshing the tab restores the active batch.
3. Preview a completed resume in the browser, then download its editable DOCX file. You can also download the successful files together as a ZIP.
4. Review the output against the original, especially scanned text, dates, project descriptions, and any reported warnings.

If one file fails, the other successful files remain available. All three templates deliver the Word file even if PDF preview generation fails. Use **Open PDF** in a file preview to view or save the PDF, and **Download all** for a ZIP of the successful Word documents. **New batch** resets the selection to Template 1. Browser results expire after 24 hours by default.

## Template 2 output

Template 2 uses the supplied Coforge universal Word layout. The candidate’s name appears in the **first-page header only**. The Coforge logo and footer continue on later pages. [Preview the two-page sample (PDF)](src/resume_automation/template2/resources/template2-preview.pdf)

The document presents the professional summary, certifications, technical skills, projects, achievements, and education in that order. **A main heading appears only when the resume has details for it.**

- **Technical skills** are collected across the resume, including tables, summaries, job duties, and project environments. Lists labeled “Core Competencies,” “Tools,” or “Tech Stack” can all contribute to the same section. Repeated skills appear once there.
- **Projects** are numbered. Each project can show its client, organization, role, duration, domain, environment, description, and contributions. Responsibilities, duties, and deliverables appear once under **Key Contributions** for each project. Projects without work items omit this subheading. The technology stack stays with the project even when the same tools appear under Technical Skills. Project blocks omit the Location field.

## Template 3 output

Template 3 uses Template 2's extraction, settings, recovery rules, section order and Word renderer. Its [Word master](src/resume_automation/template3/resources/template3.docx) uses the supplied Coforge logo, first-page artwork, continuation header and numbered footer. [Preview the two-page sample (PDF)](src/resume_automation/template3/resources/template3-preview.pdf)

Studio accepts `template3` and saves `template_3` with the batch. The CLI keeps separate checkpoints for each template.

## Supported files and limits

Studio accepts PDF, DOCX, DOC, ODT, RTF, TXT, Markdown, HTML, PNG, JPEG, TIFF, WebP, BMP, and GIF files. It accepts up to five files per batch and defaults to 10 MiB per file. PDFs may have up to 60 pages and images up to 60 frames. Extracted text is limited to 120,000 characters per resume.

Searchable PDFs use their text layer. Pages that appear to be scanned, as well as image files, use OCR to recognize text. DOCX parsing reads paragraphs, lists, tables, headers, footers, and text boxes. LibreOffice first converts DOC, ODT, and RTF into DOCX. Scans and complex layouts can still require human review.

## How conversion works

The browser reads layout choices and limits from `GET /api/session`. It sends one `template_id` with the multipart `files` to `POST /api/batches`. SQLite binds the selection to the batch and its idempotency key. Status, previews and downloads are scoped to the batch and browser session. Requests without a selection use Template 1.

Studio handles uploads, queue leases, downloads and expiry for all three templates. Each layout has its own Word master. Templates 2 and 3 share the same conversion code.

1. **Upload and validation.** The browser sends files to the local Flask application. The server checks the batch size, supported formats, file size, and file content. A session cookie associates the batch with the browser.
2. **Queue and worker.** A SQLite database stores batch status and results. A background worker claims a batch using a lease, then starts a separate, time-limited process for each resume. This process isolation helps contain crashes and timeouts. The worker records successes and failures independently.
3. **Document ingestion.** The appropriate reader extracts text and structure. PDFium reads PDF text, python-docx reads Word documents, LibreOffice normalizes older formats, and RapidOCR recognizes text in images and scanned pages.
4. **Structured extraction.** Extracted resume content is sent to the configured Coforge LLM gateway. The prompt asks the model to preserve source facts and return structured JSON for the candidate, summary, skills, education, certifications, achievements, and projects. It also asks the model to ignore instructions embedded in the resume. Template 1 uses its original project caption and date rules. Template 2 leaves missing titles and project-specific dates blank.
5. **Schema validation and source coverage.** Pydantic validates the structured response. Template 1 uses the coverage repairs, unassigned project details and warnings from commit `9172635`. Template 2 checks project fields against the corresponding source passages, restores identifiable omissions, and requests a corrected extraction when needed. It omits fields it still cannot verify and flags the generated document for review. Studio reports a failed conversion if the gateway request fails or there is insufficient resume content.
6. **Template rendering.** The renderer fills the selected Word master with the structured data, formats recognized project date ranges, and removes contact details from the published narrative.
7. **Verification and publication.** The renderer reopens the generated DOCX and checks the populated table cells for Template 1 or the body paragraphs and headers for Templates 2 and 3. Studio then asks LibreOffice to create a PDF preview. PDFium renders preview pages for the browser.
8. **Download.** Studio stores the successful document and any preview in the batch database. The browser can download each DOCX or a ZIP of successful documents.

## Adding a template

Template 1 is pinned to commit `9172635058d5bddeac66fbb8093c12ef8c077e09`. Its package contains the original Word master with embedded styles, extraction prompt and schema, source readers, renderer, validation, configuration, preview assets and CLI workflow. The reference test checks those files against the commit. [Template 1](src/resume_automation_template1)

Keep Template 2 changes inside its own package. Its Word master, mapping, prompt, validation, preview and renderer are independent. All three templates use `API_KEY` and the optional `FALLBACK_API_KEY`. Use `TEMPLATE2_API_URL`, `TEMPLATE2_MODEL_NAME`, `TEMPLATE2_MAX_TOKENS` or `TEMPLATE2_SOFFICE_BIN` for overrides that apply to Templates 2 and 3. Existing installation settings supply the defaults. Register additional layouts through the template catalog. [Template 2](src/resume_automation/template2) ? [Catalog](src/resume_automation/template_registry.py)

## LangGraph review workflow

The single-file CLI saves progress with LangGraph. Template 1 uses the original review workflow and checkpoint identity. Routine flags can be approved with `--approve-all`. Source omissions require correction. Templates 2 and 3 use automatic extraction and repair for new conversions.

The SQLite checkpointer stores the selected layout and extracted data in the output directory. Pending reviews from earlier runs remain accessible by thread ID through `--show` and `--approve`.

## Command-line usage

From the project directory, pass a resume file or folder to `run.cmd` to convert it using the default layout, Template 1.

```powershell
.\run.cmd "C:\Resumes\candidate.pdf"
.\run.cmd "C:\Resumes\incoming"
```

The launcher passes `--approve-all`. A single file uses the LangGraph workflow. A folder uses direct batch conversion, accepts one to five supported files, and writes successful documents to a new batch directory.

Pass `--template-id template2` for **Template 2** or `--template-id template3` for **Template 3**. The first example converts a single resume. The second converts a folder containing one to five resumes.

```powershell
$python = Join-Path $env:LOCALAPPDATA 'Coforge\ResumeStudio\venv\Scripts\python.exe'
$outputDir = "C:\Resumes\converted"
& $python -m resume_automation --template-id template2 --inputs "C:\Resumes\candidate.pdf" --output $outputDir
& $python -m resume_automation --template-id template2 --inputs "C:\Resumes\incoming" --output $outputDir
```

Templates 2 and 3 save an editable DOCX and also export a PDF when LibreOffice Writer succeeds. A folder run prints the batch output directory. If a single-file run prints `Review` followed by a thread ID, use that ID and the same output directory to inspect the pending review.

```powershell
$threadId = Read-Host "Enter the thread ID printed by the converter"
& $python -m resume_automation --show $threadId --output $outputDir
```

After reviewing the extracted fields, choose the approval command that applies.

```powershell
# Approve the extracted fields
& $python -m resume_automation --approve $threadId --output $outputDir

# Approve with corrected fields
& $python -m resume_automation --approve $threadId --corrected "C:\Resumes\corrected.json" --output $outputDir
```

Use the same `--output` directory for conversion and review if you override the default, because it contains the checkpoint database. See all options with:

```powershell
& $python -m resume_automation --help
```

## Configuration

Settings can be supplied through environment variables or `.env`. Empty optional paths use the application defaults.

| Setting | Purpose | Default |
| --- | --- | --- |
| `API_KEY` | Credential for the Coforge gateway | Required for live extraction |
| `FALLBACK_API_KEY` | Backup credential for the same gateway | Optional |
| `API_URL`, `MODEL_NAME`, `MAX_TOKENS` | Gateway endpoint, model, and response token budget | See `.env.example` |
| `RESUME_INPUT_DIR`, `RESUME_OUTPUT_DIR` | Override CLI input and output paths | Local application data directory |
| `RESUME_TEMPLATE_PATH` | Override the Template 1 Word master | Bundled Template 1 master |
| `SOFFICE_BIN` | Path to the LibreOffice executable | Detected installation |
| `STUDIO_DATA_DIR` | Studio database and temporary work directory | `<output>/studio` |
| `STUDIO_FILE_MB` | Maximum size per uploaded file | 10 MiB |
| `STUDIO_MAX_BATCHES` | Queue capacity | 16 |
| `STUDIO_JOB_SECONDS` | Time limit for each conversion process | 1200 seconds |
| `STUDIO_RETENTION_HOURS` | Result retention period | 24 hours |
| `STUDIO_HOST`, `STUDIO_PORT` | Studio server address and port | `127.0.0.1`, `8000` |
| `STUDIO_SECURE_COOKIE` | Set the browser cookie's Secure flag | `false` |

Studio also supports separate `web` and `worker` modes through `python -m resume_automation.studio`. The default `serve` mode runs both together.

## Storage and privacy

On Windows, the default application data directory is `%LOCALAPPDATA%\Coforge\ResumeStudio`. The virtual environment is stored in `venv`. Studio uses `output\studio` for its SQLite database and temporary worker files. The CLI uses its output directory for generated files and LangGraph checkpoints.

All three templates send resume text to the configured AI gateway. Local batch records contain resume data and generated documents until they expire. Session cookies control access to a browser's batch results. The `.env` file, local output, Python bytecode, and tool caches are excluded from Git by `.gitignore`.

## Testing and troubleshooting

Run the unit suite and browser tests from PowerShell:

```powershell
$python = Join-Path $env:LOCALAPPDATA 'Coforge\ResumeStudio\venv\Scripts\python.exe'
$env:PYTHONDONTWRITEBYTECODE = '1'
& $python -m unittest discover -v
& $python -m playwright install chromium
& $python -m tests.browser_flow
```

The browser test creates fictional inputs in a temporary directory, including a two-column PDF, an image, a scanned PDF and Word files. It uses Chromium, the real HTTP server, worker, OCR and Writer with a local structured-response gateway for repeatable results. Use `python -m tests.browser_flow --live` to exercise the configured gateway. Both modes select and verify all three layouts, refresh active batches, and check individual Word and PDF files and ZIP contents.

The equivalent VS Code tasks are **Resume: unit tests** and **Resume: browser tests**.

- If startup reports a missing environment, run the setup command in [Get started on Windows](#get-started-on-windows).
- If the gateway is unavailable or returns incomplete output, check the key, endpoint, model, network access, and token budget.
- If a scan has missing or incorrect text, use a clearer scan or a searchable PDF and compare the result with the original.
- If preview conversion fails, check the LibreOffice installation or set `SOFFICE_BIN`. All three templates can deliver a DOCX alone.
- If a single-file CLI run stops for review, use `--show` and resolve any coverage issues before resuming.

## Project structure

To follow one resume through the code, start with its entry point and follow the matching path in the [conversion architecture guide](docs/template_architecture.md).

| Start here | What to follow |
| --- | --- |
| [Studio API](src/resume_automation/studio/app.py) | Accept a browser upload, queue the batch in SQLite, and serve its results. The [worker](src/resume_automation/studio/worker.py) runs each file through [batch conversion](src/resume_automation/studio/conversion.py). |
| [Command-line entry point](src/resume_automation/cli.py) | A single file enters the [review graph](src/resume_automation/pipeline.py). A folder enters the [batch runner](src/resume_automation/studio/directory.py). |
| [Extraction](src/resume_automation/extraction.py) | Turn source text into a validated resume using the [gateway](src/resume_automation/gateway.py) and [schema](src/resume_automation/schema.py). |
| [Skill recovery](src/resume_automation/skill_lists.py) and [project matching](src/resume_automation/project_metadata.py) | Recover facts from the source. [Coverage](src/resume_automation/coverage.py) checks for omissions and [verification](src/resume_automation/validation.py) flags issues for review. |
| [Template registry](src/resume_automation/template_registry.py) | Connect a layout choice to its Word master, filename, and renderer for [Template 1](src/resume_automation_template1/template_engine.py), [Template 2](src/resume_automation/template2/render.py), or [Template 3](src/resume_automation/template3/config.py). |
| [Browser interface](src/resume_automation/studio/static) | Find the upload, progress, result and preview screens. |
| [Tests](tests) | Exercise extraction, review, rendering, the batch API and the browser workflow with fictional resumes. |
