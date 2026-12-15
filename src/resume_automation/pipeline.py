"""Select a complete template pipeline, including its review and checkpoint behavior."""

from functools import lru_cache, partial

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from resume_automation_template1 import pipeline as original
from resume_automation_template1.validation import verify as verify

from . import template1
from .paths import MASTER_TEMPLATE, OUTPUT_DIR
from .template_registry import DEFAULT_TEMPLATE_ID, canonical_id, get_template


class OrchestrationState(original.OrchestrationState, total=False):
    """Checkpoint fields understood by the historical multi-layout API."""

    template_id: str
    output_pdf_path: str
    master_digest: str
    additional_details: list[str]
    source_records: list[dict]
    reviewed_source_text: str


def build_graph(checkpointer=None, template_path=None, output_dir=OUTPUT_DIR, extractor=None, *,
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
        from .template2.pipeline import build_graph as universal_graph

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
