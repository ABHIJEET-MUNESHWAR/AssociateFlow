"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .agents import MatterFile
from .matter import Matter, Role, Spend
from .saga import Status
from .workflow import HOUSE_STYLE, demo_matter, run_matter


def _load(path: Path) -> MatterFile:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return MatterFile(
        matter=Matter(
            matter_id=raw["matterId"],
            client=raw["client"],
            counterparty=raw["counterparty"],
            summary=raw.get("summary", ""),
        ),
        documents=dict(raw.get("documents", {})),
        instructions=raw.get("instructions", ""),
        house_style=HOUSE_STYLE,
        approval=raw.get("approval"),
    )


def _print(outcome, as_json: bool) -> None:
    summary = outcome.summary()
    if as_json:
        print(json.dumps(summary, indent=2))
        return

    print(f"matter {summary['matterId']}: {summary['status'].upper()} — {summary['detail']}")
    print(f"  intake      {summary['events']} events, {summary['issues']} issues")
    print(f"  draft       revision {summary['revision']}")
    if summary["citations"]:
        print(
            f"  citations   {summary['citations']['citations']} found, "
            f"resolution {summary['citations']['resolution_rate']:.4f}"
        )
    for comment in summary["comments"]:
        print(f"  comment     [{comment['severity']}] {comment['text']}")
    spend = summary["spend"]
    print(
        f"  spend       {spend['tokens']}/{spend['ceilingTokens']} tokens, "
        f"{spend['rupees']} of {spend['ceilingRupees']}"
    )
    if summary["redlineSummary"]:
        print(f"  redline     {summary['redlineSummary']} ({summary['redlineBytes']} bytes)")
    print("  journal")
    for entry in summary["journal"]:
        print(f"    {entry['sequence']:>2}. {entry['step']:<20} {entry['status']:<12} {entry['detail']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="associateflow", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a matter end to end")
    run.add_argument("--matter", type=Path, help="a matter JSON file; omit for the demo matter")
    run.add_argument("--approve", action="store_true", help="supply the supervisor's approval")
    run.add_argument("--unsourced", action="store_true", help="demo an unresolvable citation")
    run.add_argument("--ceiling-tokens", type=int, default=8000)
    run.add_argument("--ceiling-paise", type=int, default=15000)
    run.add_argument("--out", type=Path, help="write the redline .docx here")
    run.add_argument("--json", action="store_true")

    sub.add_parser("visibility", help="show what each agent role can and cannot see")

    serve = sub.add_parser("serve", help="run the HTTP API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8200)

    args = parser.parse_args(argv)

    if args.command == "visibility":
        file = demo_matter()
        for role in Role:
            view = file.view_for(role)
            print(f"{role.value}")
            print(f"  sees     {', '.join(sorted(view.visible)) or '-'}")
            print(f"  withheld {', '.join(view.withheld) or '-'}")
        return 0

    if args.command == "serve":
        import uvicorn

        uvicorn.run("associateflow.api:app", host=args.host, port=args.port)
        return 0

    file = _load(args.matter) if args.matter else demo_matter(unsourced=args.unsourced)
    if args.approve:
        file.approval = "approved by the supervising partner"

    outcome = run_matter(
        file, ceiling=Spend(tokens=args.ceiling_tokens, paise=args.ceiling_paise)
    )
    _print(outcome, args.json)

    if args.out and outcome.redline:
        args.out.write_bytes(outcome.redline)
        print(f"  written     {args.out}")

    # A suspended matter is not a failure — it is waiting for a person. Exit 2
    # so a script can tell "needs a human" apart from "went wrong".
    return {Status.COMPLETED: 0, Status.SUSPENDED: 2}.get(outcome.result.status, 1)


if __name__ == "__main__":
    sys.exit(main())
