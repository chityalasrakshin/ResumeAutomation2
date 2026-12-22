from hashlib import sha256
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.memory import InMemorySaver

# pyrefly: ignore[missing-import]
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from resume_automation.compat.table.coverage import source_coverage
from resume_automation.compat.table.extraction import extract_source, load_source_with_docling
from resume_automation.compat.table.presentation import resume_filename
from resume_automation.compat.table.schema import CoforgeResumeSchema
from resume_automation.compat.table.template_engine import populate_coforge_document
from resume_automation.compat.table.validation import verify
from resume_automation.paths import MASTER_TEMPLATE, OUTPUT_DIR


class OrchestrationState(TypedDict, total=False):
    file_path: str
    extracted_data: dict
    flagged_issues: list[str]
    validation_passed: bool
    output_docx_path: str
    overviews_checked: bool
    coverage_issues: list[str]


def build_graph(checkpointer=None, template_path=MASTER_TEMPLATE,
                output_dir=OUTPUT_DIR, extractor=extract_source):
    def extraction(state):
        source = load_source_with_docling(Path(state["file_path"]))
        data = CoforgeResumeSchema.model_validate(extractor(source))
        coverage = source_coverage(data, source, repair=True)
        return {"extracted_data": data.model_dump(), "flagged_issues": verify(data, source, coverage),
                "coverage_issues": coverage, "overviews_checked": True}

    def verification(state):
        return {"validation_passed": not state["flagged_issues"]}

    def review(state):
        decision = interrupt({"file": state["file_path"], "issues": state["flagged_issues"],
                              "coverage_issues": state.get("coverage_issues", []),
                              "payload": state["extracted_data"]})
        if not isinstance(decision, dict) or decision.get("approved") is not True:
            raise ValueError("Explicit review approval required.")
        reviewed = CoforgeResumeSchema.model_validate(decision.get("corrected_payload", state["extracted_data"]))
        coverage = state.get("coverage_issues", [])
        if "corrected_payload" in decision or "coverage_issues" not in state:
            source = load_source_with_docling(Path(state["file_path"]))
            coverage = source_coverage(reviewed, source)
        return {"extracted_data": reviewed.model_dump(), "validation_passed": not coverage,
                "coverage_issues": coverage, "flagged_issues": coverage or state["flagged_issues"]}

    def generate(state, config):
        if state.get("coverage_issues"):
            raise ValueError("Resolve the reported source omissions before generating the document.")
        data = CoforgeResumeSchema.model_validate(state["extracted_data"])
        filename = resume_filename(data)
        key = sha256(config["configurable"]["thread_id"].encode()).hexdigest()[:16]
        dest = Path(output_dir).resolve() / key / filename
        populate_coforge_document(data, template_path, dest)
        return {"output_docx_path": str(dest)}

    graph = StateGraph(OrchestrationState)
    for name, node in [("extract", extraction), ("verify", verification),
                       ("review", review), ("generate", generate)]:
        graph.add_node(name, node)
    graph.add_edge(START, "extract")
    graph.add_edge("extract", "verify")
    graph.add_conditional_edges("verify", lambda s: "generate" if s["validation_passed"] else "review",
                                ["review", "generate"])
    graph.add_conditional_edges("review", lambda s: "generate" if s["validation_passed"] else "review",
                                ["generate", "review"])
    graph.add_edge("generate", END)
    return graph.compile(checkpointer=checkpointer or InMemorySaver())
