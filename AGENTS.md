# Template ownership

Preserve the Template 1 reference at `src/resume_automation_template1/` and its reference tests. The snapshot is pinned to commit `9172635058d5bddeac66fbb8093c12ef8c077e09`. Only source-checkout tests should import it.

Keep the canonical Resume schema, extraction, validation, cache, source readers and graph in `src/resume_automation/core/`. All three layouts consume the same verified facts. Preserve the legacy checkpoint nodes and payload adapters in `compat/` for earlier callers and saved reviews.

Keep each layout's configuration, master and preview assets in `src/resume_automation/templates/templateN/`. Shared rendering and the registry belong in `templates/`. Studio owns uploads, the queue, the worker and delivery of the finished documents.
