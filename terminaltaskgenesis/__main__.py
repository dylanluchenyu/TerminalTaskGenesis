import argparse
from datetime import datetime
import os
import shutil
from pathlib import Path

from . import web
from .core import save
from .model import Model
from .pipeline import AGENTS, Pipeline


def main():
    parser = argparse.ArgumentParser(
        prog="python3 -m terminaltaskgenesis",
        description="Research a topic and generate an original, independently graded terminal task.",
    )
    parser.add_argument("--topic", required=True, help="Workflow or research direction")
    parser.add_argument(
        "--source",
        type=Path,
        action="append",
        default=[],
        help="Use these local materials instead of the web",
    )
    parser.add_argument("--model", default=os.getenv("MODEL"))
    parser.add_argument("--auditor-model", help="Case generation model and default for the three judges")
    parser.add_argument(
        "--judge-models",
        nargs=3,
        metavar=("J1", "J2", "J3"),
        help="Three independent solution judges, defaulting to the auditor model",
    )
    parser.add_argument("--base-url", help="Chat Completions endpoint base, including /v1")
    parser.add_argument("--solutions", type=int, default=4, help="Blind attempts per round")
    parser.add_argument("--steps", type=int, default=3, help="Terminal turns per attempt")
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--until", choices=list(AGENTS), help="Stop at this stage and leave a draft")
    parser.add_argument("--research-only", action="store_true", help="Search the topic without a model")
    parser.add_argument(
        "--out", type=Path, default=Path("runs") / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    )
    args = parser.parse_args()
    try:
        if args.research_only:
            if args.source:
                parser.error("--research-only searches online. For local sources use --until research")
            report = web.search(args.topic)
            args.out.mkdir(parents=True)
            save(args.out / "research.json", report)
            print(len(report["sources"]), "sources in", args.out.resolve() / "research.json")
            return 0 if report["sources"] else 1
        if not args.model:
            parser.error("Set MODEL or --model. For search alone use --research-only")
        model = Model(args.model, args.auditor_model, args.base_url, judge_models=args.judge_models)
        if args.until not in {"research", "planning"} and not shutil.which("docker"):
            parser.error("Docker is required from environment onward. Use --until planning for a draft")
        pipeline = Pipeline(
            args.out, args.topic, model, sources=args.source, solutions=args.solutions, steps=args.steps
        )
        result = pipeline.run(args.retries, args.until)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(result["result"], args.out.resolve())
    if result["result"] == "archived":
        print(result["history"][-1]["reason"])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
