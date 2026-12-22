import argparse
import json
import sys
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from resume_automation.compat.table import cli as original_cli
from resume_automation.core.errors import BatchError
from resume_automation.core.pipeline import build_graph
from resume_automation.paths import (
    INPUT_DIR,
    LEGACY_INPUT_DIR,
    MASTER_TEMPLATE,
    OUTPUT_DIR,
    resolve_input_path,
)
from resume_automation.studio.config import FORMATS
from resume_automation.studio.directory import convert_directory
from resume_automation.templates.registry import (
    DEFAULT_TEMPLATE_ID,
    TEMPLATE_REGISTRY,
    canonical_id,
)


def discover(folder):
    folder = resolve_input_path(folder)
    extensions = FORMATS
    if folder.is_file():
        if folder.name.startswith("~$") or folder.suffix.lower() not in extensions:
            raise ValueError(f"Unsupported resume: {folder.name}. Supported extensions: {', '.join(sorted(extensions))}.")
        return [folder]
    if folder.resolve() == INPUT_DIR.resolve() and not folder.exists() and LEGACY_INPUT_DIR.is_dir():
        folder = LEGACY_INPUT_DIR
    if not folder.is_dir():
        raise ValueError(f"Input file or directory does not exist: {folder}")
    folders = [folder]
    if folder.resolve() == LEGACY_INPUT_DIR.resolve() and INPUT_DIR.is_dir():
        folders.insert(0, INPUT_DIR)
    elif folder.resolve() == INPUT_DIR.resolve() and LEGACY_INPUT_DIR.is_dir():
        folders.append(LEGACY_INPUT_DIR)
    return sorted(
        p for source in folders for p in source.iterdir()
        if p.is_file() and not p.name.startswith("~$") and p.suffix.lower() in extensions
    )


def process(graph, path, approve_all=False, *, template_id=DEFAULT_TEMPLATE_ID):
    if graph.name != "canonical_resume" and canonical_id(template_id) == DEFAULT_TEMPLATE_ID:
        return original_cli.process(graph, path, approve_all)
    from resume_automation.core.checkpoints import process as process_universal

    return process_universal(graph, path, approve_all, template_id=template_id)


def _argument_parser():
    parser = argparse.ArgumentParser(description="Generate or review Coforge resumes")
    parser.add_argument("--inputs", type=Path, default=INPUT_DIR,
                        help="Resume file or directory (default: local_data/incoming)")
    parser.add_argument("--template", type=Path, default=MASTER_TEMPLATE)
    parser.add_argument("--template-id", type=canonical_id, choices=tuple(TEMPLATE_REGISTRY),
                        default=DEFAULT_TEMPLATE_ID, help="Registered layout (default: template1)")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    parser.add_argument("--workers", type=int, default=3)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--show", metavar="THREAD_ID")
    mode.add_argument("--approve", metavar="THREAD_ID")
    mode.add_argument("--approve-all", action="store_true",
                      help="Approve routine review flags. Detected source omissions require a corrected payload.")
    parser.add_argument("--corrected", type=Path, help="Reviewed resume payload JSON for --approve")
    return parser


def _convert_single(graph, files, args):
    try:
        status = process(graph, files[0], args.approve_all, template_id=args.template_id)
        print(status)
        return int(args.approve_all and status.startswith("Review "))
    except Exception as exc:
        print(f"Conversion failed ({type(exc).__name__}).", file=sys.stderr)
        return 1


def _corrected_payload(path, pending, selected):
    raw = path.read_text(encoding="utf-8-sig")
    if pending.get("canonical_version"):
        from resume_automation.core.schema import Resume
        return Resume.model_validate_json(raw).model_dump()
    if "source_records" in pending:
        return json.loads(raw)
    if canonical_id(selected) == DEFAULT_TEMPLATE_ID:
        return original_cli.CoforgeResumeSchema.model_validate_json(raw).model_dump()
    from resume_automation.compat.universal.schema import CoforgeResumeSchema

    return CoforgeResumeSchema.model_validate_json(raw).model_dump()


def _review_thread(graph, config, args, parser, selected):
    pending = graph.get_state(config).interrupts
    if not pending:
        parser.error("No pending review for this thread.")
    if args.show:
        print(json.dumps(pending[0].value, indent=2))
        return 0

    decision = {"approved": True}
    if args.corrected:
        decision["corrected_payload"] = _corrected_payload(args.corrected, pending[0].value, selected)
    result = graph.invoke(Command(resume=decision), config)
    if result.get("__interrupt__"):
        print(json.dumps(result["__interrupt__"][0].value, indent=2))
        return 1
    print(result["output_docx_path"])
    return 0


def main():
    parser = _argument_parser()
    args = parser.parse_args()
    if args.workers < 1 or (args.corrected and not args.approve):
        parser.error("Use positive --workers and use --corrected only with --approve.")
    thread = args.show or args.approve
    if not thread:
        try:
            files = discover(args.inputs)
            if not resolve_input_path(args.inputs).is_file():
                print(f"Generated {convert_directory(files, args.output, args.template, args.workers, args.template_id)}")
                return 0
        except (ValueError, BatchError) as exc:
            parser.error(str(exc))
    args.output.mkdir(parents=True, exist_ok=True)
    with SqliteSaver.from_conn_string(str(args.output / "checkpoints.sqlite")) as saver:
        selected = args.template_id
        config = {"configurable": {"thread_id": thread}} if thread else None
        if config:
            checkpoint = saver.get(config)
            if checkpoint:
                selected = checkpoint["channel_values"].get("template_id", DEFAULT_TEMPLATE_ID)
        graph = build_graph(saver, args.template, args.output, automatic=not thread, template_id=selected)
        if config is None:
            return _convert_single(graph, files, args)
        return _review_thread(graph, config, args, parser, selected)


if __name__ == "__main__":
    sys.exit(main())
