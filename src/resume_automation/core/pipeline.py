"""Select a complete template pipeline, including its review and checkpoint behavior."""

from functools import lru_cache, partial

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from resume_automation.compat.table import pipeline as original
from resume_automation.compat.table.validation import verify as verify
from resume_automation.paths import MASTER_TEMPLATE, OUTPUT_DIR
from resume_automation.templates.registry import (
    DEFAULT_TEMPLATE_ID,
    TEMPLATE2_ID,
    TEMPLATE3_ID,
    canonical_id,
    get_template,
)
from resume_automation.templates.template1 import render as template1


class OrchestrationState(original.OrchestrationState, total=False):
    """Checkpoint fields understood by the historical multi-layout API."""

    canonical_key: str
    canonical_version: int
    template_id: str
    output_pdf_path: str
    layout_version: int
    master_digest: str
    additional_details: list[str]
    source_records: list[dict]
    reviewed_source_text: str


def _legacy_graph(checkpointer=None, template_path=None, output_dir=OUTPUT_DIR, extractor=None, *,
                automatic=False, template_id=None):
    """Bind a native graph up front, or route per thread for existing graph API callers."""
    saver = checkpointer if checkpointer is not None else InMemorySaver()

    @lru_cache(maxsize=None)
    def native(selected):
        get_template(selected)
        options = {"extractor": extractor} if extractor is not None else {}
        if selected == DEFAULT_TEMPLATE_ID:
            prepare = partial(template1.extract_source, extractor=extractor)
            return original.build_graph(saver, template_path or MASTER_TEMPLATE, output_dir, extractor=prepare)
        from resume_automation.compat.universal.pipeline import _legacy_graph as universal_graph

        return universal_graph(saver, output_dir=output_dir, template_id=selected, automatic=automatic, **options)

    if template_id is not None:
        return native(canonical_id(template_id))

    # Older callers supply the choice in the input state. Keep the public node names
    # so checkpoints can resume at the very same native review or generation step.
    def selected(state):
        return canonical_id(state.get("template_id", DEFAULT_TEMPLATE_ID))

    def operation(name):
        def run(state, config):
            action = native(selected(state)).builder.nodes[name].runnable
            return action.invoke(state, config)
        return run

    def first(state):
        return "map_template2" if get_template(selected(state)).evidence_mapper else "extract"

    def after_check(state):
        return "generate" if state["validation_passed"] else "review"

    graph = StateGraph(OrchestrationState)
    for name in ("extract", "verify", "review", "generate", "map_template2"):
        graph.add_node(name, operation(name))
    graph.add_conditional_edges(START, first, ["extract", "map_template2"])
    graph.add_edge("extract", "verify")
    graph.add_edge("map_template2", "verify")
    graph.add_conditional_edges("verify", after_check, ["generate", "review"])
    graph.add_conditional_edges("review", after_check, ["generate", "review"])
    graph.add_edge("generate", END)
    return graph.compile(checkpointer=saver)

def build_graph(checkpointer=None, template_path=None, output_dir=OUTPUT_DIR, extractor=None, *,
                automatic=False, template_id=None):
    """Read the shared extraction once. Keep layout publication and review checkpoints separate."""
    from hashlib import sha256
    from pathlib import Path

    from langgraph.types import interrupt

    from resume_automation.core.cache import cached_resume, save_review
    from resume_automation.core.schema import Resume
    from resume_automation.templates.fields import LAYOUT_VERSION, render_fields

    saver = checkpointer if checkpointer is not None else InMemorySaver()
    @lru_cache(maxsize=1)
    def legacy():
        return _legacy_graph(saver, template_path, output_dir, automatic=automatic, template_id=template_id)

    def selection(state):
        selected = canonical_id(state.get("template_id", template_id or DEFAULT_TEMPLATE_ID))
        if template_id and selected != canonical_id(template_id):
            raise ValueError("The checkpoint template must match the selected layout.")
        return selected

    def extract(state):
        path = Path(state["file_path"])
        selected = selection(state)
        get_template(selected)
        content = path.read_bytes()
        # Interactive runs stop at review on a failed repair. Automatic runs
        # must fail before a layout can publish an unreviewed extraction.
        resume, issues = cached_resume(path.suffix, content, extractor, require_primary=automatic)
        return dict(template_id=selected, canonical_key=sha256(content).hexdigest(), canonical_version=1, extracted_data=resume.model_dump(),
                    additional_details=resume.additional_info, overviews_checked=True, flagged_issues=issues, coverage_issues=[])

    def old(name, state, config):
        return legacy().builder.nodes[name].runnable.invoke(state, config)

    def verify_fields(state, config):
        if "canonical_version" not in state:
            return old("verify", state, config)
        return {"validation_passed": (automatic and selection(state) != DEFAULT_TEMPLATE_ID) or not state["flagged_issues"]}

    def review(state, config):
        if "canonical_version" not in state:
            return old("review", state, config)
        decision = interrupt(dict(file=state["file_path"], issues=state["flagged_issues"],
                                  coverage_issues=[], canonical_version=1, payload=state["extracted_data"]))
        if not isinstance(decision, dict) or decision.get("approved") is not True:
            raise ValueError("Explicit review approval required.")
        if "corrected_payload" in decision:
            reviewed, issues = save_review(state["canonical_key"], state["extracted_data"], decision["corrected_payload"])
            return {"validation_passed": True, "extracted_data": reviewed.model_dump(), "flagged_issues": issues}
        return {"validation_passed": True}

    def generate(state, config):
        if "canonical_version" not in state:
            return old("generate", state, config)
        selected = selection(state)
        layout = get_template(selected)
        data = Resume.model_validate(state["extracted_data"])
        details = ()
        if selected not in (DEFAULT_TEMPLATE_ID, TEMPLATE2_ID, TEMPLATE3_ID):
            data, details = render_fields(data, table_layout=False)
        folder = Path(output_dir).resolve() / sha256(config["configurable"]["thread_id"].encode()).hexdigest()[:16]
        master = template_path if selected == DEFAULT_TEMPLATE_ID and template_path else layout.master
        document = layout.write(data, folder, master=master, additional_details=details)
        result = dict(layout_version=LAYOUT_VERSION, output_docx_path=str(document), master_digest=sha256(Path(master).read_bytes()).hexdigest())
        if layout.export_cli_pdf:
            from resume_automation.templates.preview import optional_preview
            preview = optional_preview(document, folder)
            result["output_pdf_path"] = str(preview) if preview else ""
        return result

    graph = StateGraph(OrchestrationState)
    graph.add_node("extract", extract)
    graph.add_node("verify", verify_fields)
    graph.add_node("review", review)
    graph.add_node("generate", generate)
    graph.add_node("map_template2", lambda state, config: old("map_template2", state, config))
    graph.add_edge(START, "extract")
    graph.add_edge("extract", "verify")
    graph.add_edge("map_template2", "verify")
    for node in ("verify", "review"):
        graph.add_conditional_edges(node, lambda state: "generate" if state["validation_passed"] else "review",
                                    ["generate", "review"])
    graph.add_edge("generate", END)
    return graph.compile(checkpointer=saver, name="canonical_resume")
