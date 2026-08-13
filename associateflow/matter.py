"""Domain vocabulary for a matter.

Everything here is a value object: frozen, validated at construction, and
free of I/O. A `Matter` that exists is a `Matter` that is well-formed.

The two rules encoded here that are specific to legal work:

* Every `Event` on a chronology must carry a source. A chronology with an
  uncited date is worse than no chronology, because it looks authoritative.
* Money is an integer number of paise. A budget that drifts by floating point
  rounding is a budget that cannot be reconciled against a bill.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date
from enum import StrEnum

# --------------------------------------------------------------------------
# Roles
# --------------------------------------------------------------------------


class Role(StrEnum):
    """Who is acting. Roles are also the unit of context isolation.

    See `MatterFile.view_for` — a role does not get the whole file, it gets
    the slice its job needs.
    """

    INTAKE = "intake"
    DRAFTER = "drafter"
    REVIEWER = "reviewer"
    CITATION_CHECKER = "citation_checker"
    SUPERVISOR = "supervisor"


class Severity(StrEnum):
    """How badly a reviewer wants a change made."""

    SUGGESTION = "suggestion"
    IMPORTANT = "important"
    BLOCKING = "blocking"


# --------------------------------------------------------------------------
# Facts and chronology
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    """Where a fact came from. Required — see the module docstring."""

    document: str
    page: int | None = None
    quote: str = ""

    def __post_init__(self) -> None:
        if not self.document.strip():
            raise ValueError("a source must name a document")
        if self.page is not None and self.page < 1:
            raise ValueError("pages are 1-based as printed on the document")

    def cite(self) -> str:
        return self.document if self.page is None else f"{self.document} p.{self.page}"


@dataclass(frozen=True)
class Event:
    """A dated event on the chronology."""

    when: date
    what: str
    source: Source

    def __post_init__(self) -> None:
        if not self.what.strip():
            raise ValueError("an event must say what happened")

    def line(self) -> str:
        return f"{self.when.isoformat()} — {self.what} [{self.source.cite()}]"


@dataclass(frozen=True)
class Issue:
    """A legal issue identified during intake."""

    issue_id: str
    heading: str
    question: str
    severity: Severity = Severity.IMPORTANT
    sources: tuple[Source, ...] = ()

    def __post_init__(self) -> None:
        if not self.issue_id.strip():
            raise ValueError("an issue needs an id")


# --------------------------------------------------------------------------
# Money and budget
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Spend:
    """Integer paise and integer tokens. Never a float.

    A matter budget is reconciled against an invoice. Floats do not reconcile.
    """

    tokens: int = 0
    paise: int = 0

    def __post_init__(self) -> None:
        if self.tokens < 0 or self.paise < 0:
            raise ValueError("spend does not go backwards")

    def __add__(self, other: Spend) -> Spend:
        return Spend(self.tokens + other.tokens, self.paise + other.paise)

    @property
    def rupees(self) -> str:
        return f"₹{self.paise // 100}.{self.paise % 100:02d}"


class BudgetExceeded(RuntimeError):
    """Raised inside the workflow, not at the edge.

    A budget checked only at the API boundary is a budget that has already
    been spent by the time it is enforced.
    """

    def __init__(self, spent: Spend, ceiling: Spend, step: str) -> None:
        self.spent, self.ceiling, self.step = spent, ceiling, step
        super().__init__(
            f"step {step!r} would take the matter to {spent.tokens} tokens / "
            f"{spent.rupees} against a ceiling of {ceiling.tokens} / {ceiling.rupees}"
        )


@dataclass
class Budget:
    """A per-matter ceiling. Mutable by design: it is a running total."""

    ceiling: Spend
    spent: Spend = field(default_factory=Spend)

    def would_exceed(self, cost: Spend) -> bool:
        after = self.spent + cost
        return after.tokens > self.ceiling.tokens or after.paise > self.ceiling.paise

    def charge(self, cost: Spend, step: str) -> None:
        after = self.spent + cost
        if after.tokens > self.ceiling.tokens or after.paise > self.ceiling.paise:
            raise BudgetExceeded(after, self.ceiling, step)
        self.spent = after

    def refund(self, cost: Spend) -> None:
        """Used by compensation. Tokens are *not* refunded — they were burnt.

        Only the cash line is credited back, and only to the extent a
        provider would credit it. Pretending a compensated step cost nothing
        is how a budget silently overruns.
        """
        self.spent = Spend(self.spent.tokens, max(0, self.spent.paise - cost.paise))


# --------------------------------------------------------------------------
# Documents
# --------------------------------------------------------------------------

_WS = re.compile(r"[ \t]+")


def normalise(text: str) -> str:
    """Collapse runs of spaces and strip trailing whitespace per line.

    Applied to both sides of a redline so the diff shows substantive edits
    rather than reflowed whitespace.
    """
    return "\n".join(_WS.sub(" ", line).rstrip() for line in text.replace("\r\n", "\n").split("\n"))


@dataclass(frozen=True)
class Draft:
    """A document version. Immutable — a revision is a new `Draft`."""

    matter_id: str
    title: str
    body: str
    revision: int = 1
    author: Role = Role.DRAFTER

    def __post_init__(self) -> None:
        if self.revision < 1:
            raise ValueError("revisions are 1-based")
        object.__setattr__(self, "body", normalise(self.body))

    def revised(self, body: str, author: Role = Role.DRAFTER) -> Draft:
        return replace(self, body=body, revision=self.revision + 1, author=author)

    def paragraphs(self) -> list[str]:
        return [p.strip() for p in self.body.split("\n") if p.strip()]


@dataclass(frozen=True)
class Comment:
    """A reviewer's note against a draft."""

    author: Role
    severity: Severity
    text: str
    anchor: str = ""

    @property
    def blocking(self) -> bool:
        return self.severity is Severity.BLOCKING


@dataclass(frozen=True)
class Matter:
    """The client engagement itself."""

    matter_id: str
    client: str
    counterparty: str
    summary: str
    events: tuple[Event, ...] = ()
    issues: tuple[Issue, ...] = ()

    def __post_init__(self) -> None:
        if not self.matter_id.strip():
            raise ValueError("a matter needs an id")
        if self.client.strip().lower() == self.counterparty.strip().lower():
            raise ValueError("a client cannot be their own counterparty")

    def chronology(self) -> list[Event]:
        """Sorted by date. Ties keep insertion order, which is the order the
        documents were produced — a deliberate, stable choice."""
        return sorted(self.events, key=lambda e: e.when)
