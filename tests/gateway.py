"""Local structured-output gateway for synthetic test resumes."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NAMES = ["Alex Morgan", "Mira Shah", "Robin Taylor", "Sam Parker", "Avery Lane"]
SUMMARY = "Builds reporting tools for service teams."


def facts(name):
    projects = []
    if name == NAMES[-1]:
        for title, role, duty in [
            ("Claims Reporting", "Data Engineer", "Designed validation rules for claims reporting."),
            ("Service Analytics", "Software Engineer", "Built monthly service reports."),
            ("Finance Reporting", "Analyst", "Reconciled daily financial extracts."),
        ]:
            projects.append(
                dict(
                    organization_name="Example Services",
                    project_title=title,
                    descriptive_title=False,
                    role=role,
                    duration="",
                    description="",
                    responsibilities=[duty],
                )
            )
    return dict(
        full_name=name,
        private_names=[],
        email=None,
        phone=None,
        profile_summary=[SUMMARY],
        technical_skills=[dict(category="Languages", items=["Python", "SQL"])],
        certifications=[],
        education=[],
        achievements=[],
        total_experience="",
        projects=projects,
        missing_sections=[],
        confidence_score=1.0,
    )


class Gateway(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        source = payload["messages"][-1]["content"]
        if isinstance(source, list):
            source = "\n".join(part["text"] for part in source if part["type"] == "text")
        source = source.casefold()
        name = next((n for n in NAMES if n.casefold().replace(" ", "") in source.replace(" ", "")), None)
        if not name:
            self.send_error(422)
            return
        from tests.canonical_fixtures import canonical_json
        content = json.dumps(
            {"choices": [{"finish_reason": "stop", "message": {"content": canonical_json(facts(name))}}]}
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(content.encode())

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 9009), Gateway).serve_forever()
