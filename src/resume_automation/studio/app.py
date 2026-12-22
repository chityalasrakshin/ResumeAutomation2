"""Create the Flask application and configure its request handling."""

import os
import secrets
from functools import partial
from pathlib import Path

from flask import Flask, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

from resume_automation.studio.api.routes import COOKIE as COOKIE
from resume_automation.studio.api.routes import DOCX as DOCX
from resume_automation.studio.api.routes import register_routes
from resume_automation.studio.config import Settings
from resume_automation.studio.store import Store
from resume_automation.studio.uploads import BatchError
from resume_automation.templates.registry import TEMPLATE_REGISTRY

STATIC = Path(__file__).with_name("static")


def create_app(settings: Settings | None = None) -> Flask:
    """Initialize Studio storage and assemble the web application."""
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

    register_routes(app, store, settings, STATIC)
    return app
