"""The matter workflow: intake → draft → review → citations → approval → redline.

The ordering is not arbitrary and the comments say why at each step. The two
that matter most:

* **Citations are checked after review**, not before. The reviewer can add a
  sentence, and a sentence added during review is exactly as capable of being
  unsourced as one the drafter invented.
* **Approval comes before the artifact is produced**, so an unapproved matter
  never leaves a file on disk that someone can mistake for signed-off work.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from .agents import CitationChecker, Drafter, IntakeAgent, MatterFile, Reviewer
from .matter import (
    Budget,
    Draft,
    Matter,
    Role,
    Severity,
    Spend,
)
from .redline import RedlineStats, build_redline_docx
from .saga import Activity, Checkpoint, Journal, Saga, SagaResult, StepFailed

HOUSE_STYLE = ("All correspondence is subject to our engagement letter.",)


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------


def _intake(file: MatterFile) -> str:
    events, issues = IntakeAgent().run(file.view_for(Role.INTAKE))
    file.matter = replace(file.matter, events=tuple(events), issues=tuple(issues))
    return f"{len(events)} events, {len(issues)} issues"


def _undo_intake(file: MatterFile) -> str:
    file.matter = replace(file.matter, events=(), issues=())
    return "chronology and issue list withdrawn"


def _draft(file: MatterFile) -> str:
    draft, rationale = Drafter().run(file.view_for(Role.DRAFTER))
    file.set_draft(draft)
    file.drafter_rationale = rationale
    return f"rev {draft.revision}, {len(draft.paragraphs())} paragraphs"


def _undo_draft(file: MatterFile) -> str:
    file.versions.clear()
    file.draft = None
    file.drafter_rationale = ""
    return "draft destroyed"


def _review(file: MatterFile) -> str:
    if file.draft is None:
        raise StepFailed("nothing to review")
    comments, revised = Reviewer().run(file.view_for(Role.REVIEWER))
    blocking = [c for c in comments if c.blocking]
    file.comments = tuple(comments)
    if blocking:
        # A blocking comment is not advice. It stops the matter, and the
        # partner is told why rather than handed a quietly-patched draft.
        raise StepFailed("; ".join(c.text for c in blocking))
    file.set_draft(file.draft.revised(revised, author=Role.REVIEWER))
    return f"{len(comments)} comments, rev {file.draft.revision}"


def _undo_review(file: MatterFile) -> str:
    file.comments = ()
    if len(file.versions) > 1:
        file.versions.pop()
        file.draft = file.versions[-1]
    return "review withdrawn, draft restored"


def _check_citations(file: MatterFile) -> str:
    report = CitationChecker().run(file.view_for(Role.CITATION_CHECKER))
    file.citation_report = report
    if not report["clean"]:
        raise StepFailed(f"unresolved citations: {', '.join(report['unresolved'])}")
    return f"{report['citations']} citations, all resolved"


def _undo_citations(file: MatterFile) -> str:
    file.citation_report = {}
    return "citation report withdrawn"


def _redline(file: MatterFile) -> str:
    if file.draft is None or not file.versions:
        raise StepFailed("nothing to redline")
    blob, stats = build_redline_docx(
        file.versions[0].body,
        file.draft.body,
        title=file.draft.title,
        author="AssociateFlow (review)",
    )
    file.artifacts["redline.docx"] = blob
    file.artifacts["stats"] = stats.summary().encode()
    return stats.summary()


def _undo_redline(file: MatterFile) -> str:
    file.artifacts.pop("redline.docx", None)
    file.artifacts.pop("stats", None)
    return "artifact deleted"


def build_saga() -> Saga:
    return Saga(
        "matter",
        [
            Activity("intake", _intake, _undo_intake, IntakeAgent.cost),
            Activity("draft", _draft, _undo_draft, Drafter.cost),
            Activity("review", _review, _undo_review, Reviewer.cost),
            Activity("check_citations", _check_citations, _undo_citations, CitationChecker.cost),
            Checkpoint(
                "supervisor_approval",
                "a supervising lawyer must approve before the redline is produced",
                lambda file: file.approval,
            ),
            Activity("redline", _redline, _undo_redline, Spend(tokens=0, paise=5)),
        ],
    )


# --------------------------------------------------------------------------
# Running a matter
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class MatterOutcome:
    result: SagaResult
    file: MatterFile
    budget: Budget

    @property
    def redline(self) -> bytes | None:
        return self.file.artifacts.get("redline.docx")

    def summary(self) -> dict[str, Any]:
        draft = self.file.draft
        return {
            "matterId": self.file.matter.matter_id,
            "status": self.result.status.value,
            "detail": self.result.detail,
            "events": len(self.file.matter.events),
            "issues": len(self.file.matter.issues),
            "revision": draft.revision if draft else 0,
            "comments": [
                {"severity": c.severity.value, "text": c.text} for c in self.file.comments
            ],
            "citations": self.file.citation_report,
            "spend": {
                "tokens": self.budget.spent.tokens,
                "rupees": self.budget.spent.rupees,
                "ceilingTokens": self.budget.ceiling.tokens,
                "ceilingRupees": self.budget.ceiling.rupees,
            },
            "redlineBytes": len(self.redline or b""),
            "redlineSummary": self.file.artifacts.get("stats", b"").decode() or None,
            "journal": [e.to_dict() for e in self.result.journal.entries],
        }


DEFAULT_CEILING = Spend(tokens=8000, paise=150_00)


def run_matter(
    file: MatterFile,
    *,
    ceiling: Spend = DEFAULT_CEILING,
    journal: Journal | None = None,
    budget: Budget | None = None,
) -> MatterOutcome:
    budget = budget or Budget(ceiling=ceiling)
    result = build_saga().run(file, budget, journal)
    return MatterOutcome(result, file, budget)


# --------------------------------------------------------------------------
# A demo matter, so the thing runs with no input at all
# --------------------------------------------------------------------------

DEMO_DOCUMENTS: dict[str, str] = {
    "MSA-2024.pdf": (
        "2024-03-14 The parties executed a master services agreement.\n"
        "Clause 7.1 Either party may terminate for material breach on ninety (90) days notice.\n"
        "Clause 12 Each party shall keep confidential information confidential for three years.\n"
        "Clause 18 Any dispute shall be referred to arbitration seated in Mumbai."
    ),
    "Invoices.pdf": (
        "2025-01-09 Invoice INV-1187 raised for services rendered in December.\n"
        "2025-02-11 Invoice INV-1204 raised; both invoices remain unpaid.\n"
    ),
    "Correspondence.pdf": (
        "2025-04-02 The counterparty purported to terminate with immediate effect.\n"
        "2025-04-19 Our client wrote noting the breach of clause 7.1 and reserving its position.\n"
    ),
}


def demo_matter(*, unsourced: bool = False) -> MatterFile:
    """A worked matter. `unsourced=True` breaks the citation check on purpose."""
    matter = Matter(
        matter_id="M-2025-0147",
        client="Ardent Logistics Pvt Ltd",
        counterparty="Kestrel Freight Services",
        summary="purported termination of the 2024 master services agreement",
    )
    # The "obviously" and "asap" are there on purpose: they trip the house
    # style rules, so the demo redline contains real deletions as well as
    # insertions rather than only additions.
    instructions = (
        "the client obviously wishes to preserve the commercial relationship if the "
        "arrears are cleared, and requires a response asap."
    )
    if unsourced:
        instructions += " Counsel advises the clause is void [Halsbury 2099 edn]."
    return MatterFile(
        matter=matter,
        documents=dict(DEMO_DOCUMENTS),
        instructions=instructions,
        house_style=HOUSE_STYLE,
    )


__all__ = [
    "DEMO_DOCUMENTS",
    "DEFAULT_CEILING",
    "Budget",
    "Draft",
    "MatterOutcome",
    "RedlineStats",
    "Severity",
    "build_saga",
    "date",
    "demo_matter",
    "run_matter",
]
