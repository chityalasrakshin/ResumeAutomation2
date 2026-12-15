import os
import secrets
import zipfile
from functools import partial
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Lock
from uuid import UUID

import pypdfium2 as pdfium
from flask import Flask, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

from ..template_registry import DEFAULT_TEMPLATE_ID, TEMPLATE_REGISTRY, canonical_id, get_template
from .config import FORMATS, MAX_BATCH_SIZE, Settings
from .store import Store
from .uploads import BatchError, batch_member_name, read_batch_upload, require_batch_size

STATIC = Path(__file__).with_name("static")
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
COOKIE = "resume_session"
_pdf_lock = Lock()


def create_app(settings=None):
    settings = settings or Settings.load()
    access_user = os.getenv("STUDIO_ACCESS_USER", "")
    access_password = os.getenv("STUDIO_ACCESS_PASSWORD", "")
    if bool(access_user) != bool(access_password) or (
        os.getenv("STUDIO_REQUIRE_AUTH", "false").lower() == "true" and not access_user
    ):
        raise RuntimeError("Set both STUDIO_ACCESS_USER and STUDIO_ACCESS_PASSWORD.")
    store = Store(settings)
    store.initialize()
    app = Flask(__name__, static_folder=str(STATIC), static_url_path="/assets")
    for layout in TEMPLATE_REGISTRY.values():
        card = layout.studio
        if card and card.asset_directory:
            # Some Windows installations have no registered WebP media type.
            for name, mime in ((card.thumbnail, "image/webp"), (card.preview_pdf, "application/pdf")):
                if name and name not in app.view_functions:
                    app.add_url_rule("/assets/" + name, endpoint=name,
                                     view_func=partial(send_file, card.asset_directory / name, mimetype=mime))
    app.config.update(MAX_CONTENT_LENGTH=settings.body_limit, MAX_FORM_PARTS=10)
    app.extensions["batch_store"] = store

    @app.before_request
    def authenticate():
        if not access_user or request.path == "/health":
            return None
        credentials = request.authorization
        username = credentials.username if credentials and credentials.type.lower() == "basic" else ""
        password = credentials.password if credentials and credentials.type.lower() == "basic" else ""
        if (secrets.compare_digest((username or "").encode(), access_user.encode())
                and secrets.compare_digest((password or "").encode(), access_password.encode())):
            return None
        return ("Authentication required", 401, {"WWW-Authenticate": 'Basic realm="Resume Studio"'})

    def owner():
        token = request.cookies.get(COOKIE)
        if not token or len(token) != 64:
            raise BatchError("Enable session cookies and reload the page to continue.", 401)
        return sha256(token.encode()).hexdigest()

    @app.after_request
    def headers(response):
        response.headers.update(
            {
                "Cache-Control": "no-store" if not request.path.startswith("/assets/") else "no-cache",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'self'; form-action 'self'",
            }
        )
        return response

    @app.errorhandler(BatchError)
    def user_error(error):
        response = jsonify(error=str(error))
        response.status_code = error.status
        if error.status == 503:
            response.headers["Retry-After"] = "10"
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(error=error.description), error.code

    @app.errorhandler(Exception)
    def unavailable(error):
        app.logger.error("Request failed endpoint=%s error_type=%s", request.endpoint, type(error).__name__)
        return jsonify(error="The service could not complete the request. Try again shortly."), 500

    @app.get("/")
    def index():
        return send_file(STATIC / "index.html")

    @app.get("/health")
    def health():
        with store.connection() as db:
            db.execute("SELECT 1 FROM batches LIMIT 1")
        return jsonify(status="ok")

    @app.get("/api/session")
    def session():
        response = jsonify(
            batchSize=MAX_BATCH_SIZE,
            minBatchSize=1,
            maxBatchSize=MAX_BATCH_SIZE,
            defaultTemplateId=get_template(DEFAULT_TEMPLATE_ID).studio.public_id,
            templates=[
                dict(id=card.public_id, title=card.title, description=card.description,
                     thumbnail="/assets/" + card.thumbnail,
                     previewPdf="/assets/" + card.preview_pdf if card.preview_pdf else None,
                     minBatchSize=card.min_files, maxBatchSize=MAX_BATCH_SIZE)
                for layout in TEMPLATE_REGISTRY.values() if (card := layout.studio)
            ],
            fileMB=settings.file_mb,
            extensions=sorted(FORMATS),
            retentionHours=settings.retention_hours,
        )
        if len(request.cookies.get(COOKIE, "")) != 64:
            response.set_cookie(
                COOKIE,
                secrets.token_hex(32),
                secure=settings.secure_cookie,
                httponly=True,
                samesite="Strict",
                path="/",
            )
        return response

    @app.post("/api/batches")
    def submit():
        client = owner()
        try:
            key = UUID(request.headers.get("Idempotency-Key", ""))
        except ValueError as exc:
            raise BatchError("Provide a UUID submission key.", 400) from exc
        files = request.files.getlist("files")
        if set(request.files) - {"files"} or set(request.form) - {"template_id"}:
            raise BatchError("Upload resumes using the files field.")
        selections = request.form.getlist("template_id") + request.args.getlist("template_id")
        if len(selections) > 1:
            raise BatchError("Choose one template_id for the batch.")
        template_id = canonical_id(selections[0] if selections else DEFAULT_TEMPLATE_ID)
        try:
            get_template(template_id)
        except ValueError as exc:
            raise BatchError("Unknown template_id. Choose a template listed by the session endpoint.") from exc
        require_batch_size(files, template_id)
        uploads = [read_batch_upload(f, settings.file_mb) for f in files]
        batch = store.submit(client, str(key), uploads, template_id)
        return jsonify(id=batch), 202, {"Location": f"/api/batches/{batch}"}

    @app.get("/api/batches/<batch>")
    def status(batch):
        return jsonify(store.status(batch, owner()))

    @app.get("/api/batches/<batch>/files/<int:slot>/<kind>")
    def artifact(batch, slot, kind):
        if kind not in {"preview", "download"}:
            raise BatchError("Unknown file action.", 404)
        preview = kind == "preview"
        name, content = store.artifact(batch, owner(), slot, preview=preview)
        return send_file(
            BytesIO(content),
            mimetype="application/pdf" if preview else DOCX,
            download_name=Path(name).with_suffix(".pdf").name if preview else name,
            as_attachment=not preview,
            conditional=True,
        )

    @app.get("/api/batches/<batch>/archive")
    def archive(batch):
        client = owner()
        info = store.status(batch, client)
        if info["state"] not in ("complete", "partial"):
            raise BatchError("No completed batch documents are available to download.", 409)
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as output:
            used = set()
            for file in info["files"]:
                if file["error"]:
                    continue
                name, content = store.artifact(batch, client, file["slot"], preview=False)
                output.writestr(batch_member_name(file["slot"], name, used), content)
        buffer.seek(0)
        return send_file(
            buffer, mimetype="application/zip", download_name="Coforge resumes.zip", as_attachment=True
        )

    @app.get("/api/batches/<batch>/files/<int:slot>/pages/<int:number>")
    def page_image(batch, slot, number):
        _, content = store.artifact(batch, owner(), slot, preview=True)
        buffer = BytesIO()
        # PDFium requires serialized access within a web process.
        with _pdf_lock, pdfium.PdfDocument(content) as pdf:
            total = len(pdf)
            if not 1 <= number <= total:
                raise BatchError("This page is unavailable.", 404)
            page = pdf[number - 1]
            bitmap = page.render(scale=1.65)
            try:
                bitmap.to_pil().convert("RGB").save(buffer, format="PNG")
            finally:
                bitmap.close()
                page.close()
        buffer.seek(0)
        response = send_file(buffer, mimetype="image/png")
        response.headers["X-Page-Count"] = str(total)
        return response

    return app
