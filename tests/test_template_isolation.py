from hashlib import sha256
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import resume_automation
import resume_automation_template1
from resume_automation.compat.universal import extraction as universal_extraction
from resume_automation.core.gateway import configured_llm as universal_llm
from resume_automation.templates.registry import TEMPLATE_REGISTRY
from resume_automation_template1 import extraction as original_extraction
from resume_automation_template1.extraction import configured_llm as original_llm

from .test_pipeline import payload, router_json


class TemplateIsolationTests(TestCase):
    def test_active_package_owns_runtime_code_and_preview_assets(self):
        root = Path(resume_automation.__file__).parent.resolve()
        for module in root.rglob("*.py"):
            self.assertNotIn("resume_automation_template1", module.read_text(encoding="utf-8"), module)
        for template in TEMPLATE_REGISTRY.values():
            assets = template.studio.asset_directory
            self.assertTrue(assets.resolve().is_relative_to(root / "templates"))
            for name in (template.studio.thumbnail, template.studio.preview_pdf):
                self.assertTrue((assets / name).is_file())

    def test_table_master_and_previews_match_the_reference(self):
        reference = Path(resume_automation_template1.__file__).parent
        bundled = TEMPLATE_REGISTRY["template_1"].studio.asset_directory
        for original in (reference / "resources/master_template.docx",
                         reference / "studio/static/template-page.webp",
                         reference / "studio/static/template-preview.pdf"):
            self.assertEqual((bundled / original.name).read_bytes(), original.read_bytes())

    def test_template_one_snapshot_matches_9172635(self):
        # Digest of relative filenames and original Git blobs from commit
        # 9172635058d5bddeac66fbb8093c12ef8c077e09; works in shallow checkouts.
        expected = "533650ac955a9ee7bf62977ae98345c09d98b6f26568e6e0d1e7a692518a26f0"
        root = Path(resume_automation_template1.__file__).parent
        files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                       if p.is_file() and "__pycache__" not in p.parts)
        digest = sha256()
        for name in files:
            content = (root / name).read_bytes()
            if name.endswith(".py"):
                content = content.replace(b"\r\n", b"\n")
            digest.update(name.encode() + b"\0" + sha256(content).digest())
        self.assertEqual(digest.hexdigest(), expected)

    @patch.dict("os.environ", {"API_KEY": "fixture", "MODEL_NAME": "original", "TEMPLATE2_MODEL_NAME": "universal"})
    def test_template_two_settings_are_private(self):
        self.assertEqual(original_llm().model, "original")
        self.assertEqual(universal_llm().model, "universal")

    def test_template_two_matches_the_original_gateway_contract_and_project_titles(self):
        self.assertEqual(universal_extraction.SYSTEM, original_extraction.SYSTEM)
        self.assertEqual(universal_extraction.schema, original_extraction.schema)
        data = payload()
        for project in data["projects"]:
            project.update(project_title="Customer Billing Platform", descriptive_title=True)
        data["projects"][-1].update(project_title="", descriptive_title=False, role="Engineer")
        evidence = "Org 3\nProject: ePay 2.0\nOrg 2\nOrg 1\nEngineer"
        for engine in (original_extraction, universal_extraction):
            with self.subTest(engine=engine.__name__), patch.object(
                engine, "call_coforge_ai_studio", return_value=router_json(data)
            ), patch.object(engine, "request_captions", return_value=["Retail Invoice Migration"]) as caption:
                resume = engine.extract_source(engine.SourceDocument(evidence, []))
                self.assertEqual([project["project_title"] for project in resume["projects"]],
                                 ["ePay 2.0", "Customer Billing Platform", "Retail Invoice Migration"])
                self.assertEqual([project["descriptive_title"] for project in resume["projects"]],
                                 [False, True, True])
                caption.assert_called_once()
