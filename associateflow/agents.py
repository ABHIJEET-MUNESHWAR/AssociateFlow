"""The agents, and the thing that keeps them apart.

The central design claim of this project is that **context isolation is a
correctness property, not a privacy nicety**.

A reviewer that can see the drafter's reasoning does not review the document.
It reviews the reasoning, finds it plausible — it was written to be plausible
— and agrees. You get a second signature and no second opinion, which is
strictly worse than one signature because it manufactures confidence. The
same failure has a name in the human version of this work, which is why a
second set of eyes is supposed to be a *fresh* set.

So the matter file does not hand out itself. Every agent asks for a view, and
`MatterFile.view_for` decides what that role is allowed to see. The reviewer's
view contains the draft and the issue list. It does not contain the drafter's
rationale, and asking for it raises rather than returning `None` — a silent
`None` becomes an empty prompt and the isolation is never noticed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .matter import (
    Comment,
    Draft,
    Event,
    Issue,
    Matter,
    Role,
    Severity,
    Source,
    Spend,
)

# What each role may see. Anything not listed is withheld, and the withholding
# is recorded so it can be shown in an audit rather than being invisible.
VISIBILITY: dict[Role, frozenset[str]] = {
    Role.INTAKE: frozenset({"documents"}),
    Role.DRAFTER: frozenset({"matter", "documents", "instructions"}),
    # No `documents`: the reviewer reads the draft as a reader would.
    # No `drafter_rationale`: see the module docstring.
    Role.REVIEWER: frozenset({"matter", "draft", "house_style"}),
    Role.CITATION_CHECKER: frozenset({"draft", "sources"}),
    Role.SUPERVISOR: frozenset({"matter", "draft", "comments", "citation_report", "spend"}),
}


class ContextViolation(RuntimeError):
    """An agent asked for something its role is not permitted to see."""


@dataclass(frozen=True)
class AgentView:
    """A role-scoped slice of the matter file."""

    role: Role
    visible: dict[str, Any]
    withheld: tuple[str, ...]

    def get(self, key: str) -> Any:
        if key not in self.visible:
            raise ContextViolation(
                f"{self.role.value} may not see {key!r} "
                f"(withheld: {', '.join(self.withheld) or 'nothing'})"
            )
        return self.visible[key]


@dataclass
class MatterFile:
    """Everything known about the matter. Never passed to an agent whole."""

    matter: Matter
    documents: dict[str, str] = field(default_factory=dict)
    instructions: str = ""
    house_style: tuple[str, ...] = ()
    draft: Draft | None = None
    # Every version, oldest first. The redline is versions[0] against the
    # current draft, so the partner sees the whole machine's effect on the
    # document rather than only the last agent's edit.
    versions: list[Draft] = field(default_factory=list)
    drafter_rationale: str = ""
    comments: tuple[Comment, ...] = ()
    citation_report: dict[str, Any] = field(default_factory=dict)
    spend: Spend = field(default_factory=Spend)
    approval: str | None = None
    artifacts: dict[str, bytes] = field(default_factory=dict)

    def _all(self) -> dict[str, Any]:
        return {
            "matter": self.matter,
            "documents": self.documents,
            "instructions": self.instructions,
            "house_style": self.house_style,
            "draft": self.draft,
            "drafter_rationale": self.drafter_rationale,
            "comments": self.comments,
            "citation_report": self.citation_report,
            "spend": self.spend,
            "sources": self.sources(),
        }

    def set_draft(self, draft: Draft) -> None:
        self.draft = draft
        self.versions.append(draft)

    def sources(self) -> list[Source]:
        seen: list[Source] = []
        for event in self.matter.events:
            seen.append(event.source)
        for issue in self.matter.issues:
            seen.extend(issue.sources)
        return seen

    def view_for(self, role: Role) -> AgentView:
        allowed = VISIBILITY[role]
        everything = self._all()
        return AgentView(
            role=role,
            visible={k: v for k, v in everything.items() if k in allowed},
            withheld=tuple(sorted(k for k in everything if k not in allowed)),
        )


# --------------------------------------------------------------------------
# Agents
# --------------------------------------------------------------------------

_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_CITE = re.compile(r"\[([^\[\]]+?)\]")


class IntakeAgent:
    """Turns raw documents into a cited chronology and an issue list."""

    role = Role.INTAKE
    cost = Spend(tokens=900, paise=140)

    def run(self, view: AgentView) -> tuple[list[Event], list[Issue]]:
        from datetime import date

        documents: dict[str, str] = view.get("documents")
        events: list[Event] = []
        issues: list[Issue] = []

        for name, text in sorted(documents.items()):
            for page, line in enumerate(
                (ln.strip() for ln in text.split("\n") if ln.strip()), start=1
            ):
                match = _DATE.search(line)
                if match:
                    y, m, d = (int(g) for g in match.groups())
                    events.append(
                        Event(
                            when=date(y, m, d),
                            what=_DATE.sub("", line).strip(" .-—"),
                            source=Source(document=name, page=1, quote=line[:120]),
                        )
                    )
                lowered = line.lower()
                for keyword, heading, question, severity in _TRIGGERS:
                    if keyword in lowered:
                        issues.append(
                            Issue(
                                issue_id=f"{name}-{page}-{keyword.replace(' ', '-')}",
                                heading=heading,
                                question=question,
                                severity=severity,
                                sources=(Source(document=name, page=1, quote=line[:120]),),
                            )
                        )
                        break
        return events, issues


_TRIGGERS: tuple[tuple[str, str, str, Severity], ...] = (
    ("terminate", "Termination", "Was notice given in the form the contract requires?", Severity.BLOCKING),
    ("invoice", "Payment", "Are the invoices due and payable, and is interest running?", Severity.IMPORTANT),
    ("breach", "Breach", "Which obligation was breached, and when?", Severity.BLOCKING),
    ("confidential", "Confidentiality", "Does the confidentiality obligation survive?", Severity.SUGGESTION),
    ("arbitration", "Dispute resolution", "What is the seat, and is the clause binding?", Severity.IMPORTANT),
)


class Drafter:
    """Produces the first draft. Deterministic and template-driven.

    A real deployment swaps the body of `run` for a model call. The template
    is not the interesting part — the interesting part is that whatever
    produces the text records a rationale that the reviewer will never see.
    """

    role = Role.DRAFTER
    cost = Spend(tokens=2400, paise=380)

    def run(self, view: AgentView) -> tuple[Draft, str]:
        matter: Matter = view.get("matter")
        instructions: str = view.get("instructions")

        lines = [
            f"WITHOUT PREJUDICE — {matter.client} v {matter.counterparty}",
            f"Dear Sirs, We act for {matter.client} in the matter of {matter.summary}.",
        ]

        chronology = matter.chronology()
        if chronology:
            lines.append("The material facts are as follows.")
            lines.extend(f"{i}. {e.line()}" for i, e in enumerate(chronology, start=1))

        blocking = [i for i in matter.issues if i.severity is Severity.BLOCKING]
        for issue in blocking or list(matter.issues)[:2]:
            cite = issue.sources[0].cite() if issue.sources else "the file"
            lines.append(f"On {issue.heading.lower()}: {issue.question} [{cite}]")

        lines.append(
            f"Our client requires a substantive response within 14 days, failing which "
            f"{matter.client} reserves all rights, including the right to commence proceedings "
            f"without further notice."
        )
        if instructions:
            lines.append(f"We are instructed that {instructions}")
        lines.append("Yours faithfully,")

        rationale = (
            f"Led with the chronology because {len(chronology)} dated events are all sourced; "
            f"pressed {len(blocking)} blocking issue(s) first; used a 14-day deadline as the "
            "house default. Deliberately did not plead quantum — the invoices are not yet agreed."
        )
        draft = Draft(
            matter_id=matter.matter_id,
            title=f"Letter before action — {matter.client} v {matter.counterparty}",
            body="\n".join(lines),
        )
        return draft, rationale


class Reviewer:
    """Reviews the draft as a reader, not as a collaborator.

    Its view contains no drafter rationale and no source documents. If it
    cannot tell from the draft alone, neither can the recipient.
    """

    role = Role.REVIEWER
    cost = Spend(tokens=1500, paise=240)

    def run(self, view: AgentView) -> tuple[list[Comment], str]:
        draft: Draft = view.get("draft")
        house_style: tuple[str, ...] = view.get("house_style")
        comments: list[Comment] = []
        body = draft.body

        revised: list[str] = []
        for para in body.split("\n"):
            line = para
            for banned, preferred in _STYLE:
                if banned in line.lower():
                    comments.append(
                        Comment(
                            Role.REVIEWER,
                            Severity.SUGGESTION,
                            f"house style prefers {preferred!r} over {banned!r}",
                            anchor=line[:60],
                        )
                    )
                    line = re.sub(banned, preferred, line, flags=re.IGNORECASE)
            revised.append(line)

        if "reserves all rights" not in body:
            comments.append(
                Comment(Role.REVIEWER, Severity.BLOCKING, "no reservation of rights", "")
            )
        if "without prejudice" not in body.lower():
            comments.append(
                Comment(Role.REVIEWER, Severity.BLOCKING, "letter is not marked without prejudice", "")
            )
        if not _CITE.search(body):
            comments.append(
                Comment(
                    Role.REVIEWER,
                    Severity.BLOCKING,
                    "no assertion in this letter is sourced",
                    "",
                )
            )
        for rule in house_style:
            if rule.lower() not in body.lower():
                comments.append(
                    Comment(Role.REVIEWER, Severity.IMPORTANT, f"house style requires: {rule}", "")
                )
                revised.append(rule)

        return comments, "\n".join(revised)


_STYLE: tuple[tuple[str, str], ...] = (
    ("very ", ""),
    ("obviously", "clearly"),
    ("asap", "within 14 days"),
)


class CitationChecker:
    """Every bracketed citation in the draft must resolve to a document on file.

    This runs on the *revised* text, after the reviewer, because the reviewer
    can introduce a sentence — and an unsourced sentence added during review
    is exactly as bad as one the drafter invented.
    """

    role = Role.CITATION_CHECKER
    cost = Spend(tokens=700, paise=110)

    def run(self, view: AgentView) -> dict[str, Any]:
        draft: Draft = view.get("draft")
        sources: list[Source] = view.get("sources")
        known = {s.cite() for s in sources} | {s.document for s in sources}

        found = _CITE.findall(draft.body)
        unresolved = sorted({c for c in found if c not in known and c != "the file"})
        return {
            "citations": len(found),
            "unresolved": unresolved,
            "resolution_rate": 1.0 if not found else (len(found) - len(unresolved)) / len(found),
            "clean": not unresolved,
        }
