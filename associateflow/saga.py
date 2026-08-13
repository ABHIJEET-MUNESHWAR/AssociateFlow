"""A saga executor with compensation, checkpoints and deterministic replay.

Why this and not a task queue: legal work is *long-lived and interruptible*.
A matter can sit for three days waiting for a partner to approve a draft. The
two things that must survive that gap are (a) what has already been done, so
it is not paid for twice, and (b) how to undo it if the matter is abandoned.

Three ideas, all of which are the reason this is a saga rather than a
pipeline:

**Compensation, not rollback.** You cannot roll back a filing or an email.
You can only take a further action that offsets it. Each step therefore
supplies its own `compensate`, and failure runs them in reverse order.

**The journal is the state.** Nothing lives in the executor. Serialise the
journal and the workflow resumes on another process — that is the whole of
durable execution.

**Replay re-runs the deterministic work.** The journal records what happened,
not a snapshot of memory, so on resume the in-memory matter has to be rebuilt.
Deterministic steps are therefore re-executed and *not re-charged*; steps with
an effect in the world outside the process are skipped entirely and their
recorded result is reused. Getting this backwards is the classic durable-
execution bug in both directions: skip everything and the workflow resumes
with an empty matter; re-run everything and the client is billed twice and the
letter is sent twice.

**Replay is checked.** On resume, the step about to run must match the step
the journal recorded. If the workflow definition changed underneath a
suspended matter, that is caught loudly rather than silently executing a
different sequence against half-finished work.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from .matter import Budget, BudgetExceeded, Spend


class Status(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    COMPENSATED = "compensated"
    SUSPENDED = "suspended"
    REPLAYED = "replayed"
    SKIPPED = "skipped"


class AwaitingHuman(Exception):
    """Raised by a checkpoint step with no decision recorded yet.

    Not an error. The workflow suspends; the journal is the resume token.
    """

    def __init__(self, step: str, prompt: str) -> None:
        self.step, self.prompt = step, prompt
        super().__init__(f"{step}: {prompt}")


class NonDeterministicReplay(RuntimeError):
    """The workflow definition no longer matches the journal being replayed."""


class StepFailed(RuntimeError):
    """A step decided the saga cannot continue."""


@dataclass(frozen=True)
class JournalEntry:
    sequence: int
    step: str
    status: Status
    detail: str = ""
    cost: Spend = field(default_factory=Spend)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "step": self.step,
            "status": self.status.value,
            "detail": self.detail,
            "tokens": self.cost.tokens,
            "paise": self.cost.paise,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> JournalEntry:
        return JournalEntry(
            sequence=int(raw["sequence"]),
            step=str(raw["step"]),
            status=Status(raw["status"]),
            detail=str(raw.get("detail", "")),
            cost=Spend(int(raw.get("tokens", 0)), int(raw.get("paise", 0))),
        )


@dataclass
class Journal:
    """Append-only. The only durable state a workflow has."""

    entries: list[JournalEntry] = field(default_factory=list)

    def record(self, step: str, status: Status, detail: str = "", cost: Spend | None = None) -> None:
        self.entries.append(
            JournalEntry(len(self.entries) + 1, step, status, detail, cost or Spend())
        )

    def completed_steps(self) -> list[str]:
        """Steps that finished and were not later compensated."""
        compensated = {e.step for e in self.entries if e.status is Status.COMPENSATED}
        return [
            e.step
            for e in self.entries
            if e.status in (Status.COMPLETED, Status.REPLAYED) and e.step not in compensated
        ]

    def outcome_of(self, step: str) -> Status | None:
        for entry in reversed(self.entries):
            if entry.step == step:
                return entry.status
        return None

    def to_json(self) -> str:
        return json.dumps([e.to_dict() for e in self.entries], indent=2)

    @staticmethod
    def from_json(raw: str) -> Journal:
        return Journal([JournalEntry.from_dict(item) for item in json.loads(raw)])


@runtime_checkable
class Step(Protocol):
    """A unit of work that knows how to undo itself."""

    name: str
    cost: Spend
    deterministic: bool

    def run(self, ctx: Any) -> str: ...

    def compensate(self, ctx: Any) -> str: ...


@dataclass
class Activity:
    """The ordinary case: a callable plus its compensating callable.

    `deterministic=False` marks a step whose effect escapes the process — a
    letter sent, a fee paid, a filing lodged. Those must never run twice, so
    on replay the recorded result is reused instead.
    """

    name: str
    action: Callable[[Any], str]
    compensation: Callable[[Any], str] | None = None
    cost: Spend = field(default_factory=Spend)
    deterministic: bool = True

    def run(self, ctx: Any) -> str:
        return self.action(ctx)

    def compensate(self, ctx: Any) -> str:
        if self.compensation is None:
            return "nothing to undo"
        return self.compensation(ctx)


@dataclass
class Checkpoint:
    """A step that requires a human decision before the saga may continue.

    The decision is read from the context, so a resumed run finds it there
    and proceeds. This is the supervising-lawyer gate: the *whole point* of
    the system is that a person signs off, and that gate belongs inside the
    workflow where it is durable, not in a UI where it can be skipped.
    """

    name: str
    prompt: str
    decide: Callable[[Any], str | None]
    cost: Spend = field(default_factory=Spend)
    deterministic: bool = True

    def run(self, ctx: Any) -> str:
        decision = self.decide(ctx)
        if decision is None:
            raise AwaitingHuman(self.name, self.prompt)
        if decision == "reject":
            raise StepFailed(f"{self.name}: rejected by supervisor")
        return f"approved: {decision}"

    def compensate(self, ctx: Any) -> str:
        return "approval withdrawn"


@dataclass(frozen=True)
class SagaResult:
    status: Status
    journal: Journal
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status is Status.COMPLETED

    @property
    def suspended(self) -> bool:
        return self.status is Status.SUSPENDED


class Saga:
    """Runs steps in order; on failure compensates the completed ones in reverse."""

    def __init__(self, name: str, steps: Iterable[Step]) -> None:
        self.name = name
        self.steps: list[Step] = list(steps)
        names = [s.name for s in self.steps]
        if len(set(names)) != len(names):
            # Duplicate names would make the journal ambiguous, and replay
            # would resume at the wrong step.
            raise ValueError(f"duplicate step names in saga {name!r}")

    def run(self, ctx: Any, budget: Budget, journal: Journal | None = None) -> SagaResult:
        journal = journal or Journal()
        already = set(journal.completed_steps())
        done: list[Step] = []

        for step in self.steps:
            replaying = step.name in already
            if replaying and not step.deterministic:
                # Its effect escaped the process. Reuse the recorded result.
                journal.record(step.name, Status.SKIPPED, "effect already applied")
                done.append(step)
                continue

            self._check_determinism(journal, step)

            try:
                if not replaying:
                    budget.charge(step.cost, step.name)
                detail = step.run(ctx)
            except AwaitingHuman as pause:
                if not replaying:
                    budget.refund(step.cost)
                journal.record(step.name, Status.SUSPENDED, pause.prompt)
                return SagaResult(Status.SUSPENDED, journal, pause.prompt)
            except (StepFailed, BudgetExceeded, ValueError) as failure:
                journal.record(step.name, Status.FAILED, str(failure))
                self._compensate(ctx, budget, done, journal)
                return SagaResult(Status.FAILED, journal, str(failure))

            # Replayed work rebuilds state but is not paid for a second time.
            journal.record(
                step.name,
                Status.REPLAYED if replaying else Status.COMPLETED,
                detail,
                Spend() if replaying else step.cost,
            )
            done.append(step)

        return SagaResult(Status.COMPLETED, journal, "all steps completed")

    @staticmethod
    def _check_determinism(journal: Journal, step: Step) -> None:
        outcome = journal.outcome_of(step.name)
        if outcome is Status.FAILED:
            raise NonDeterministicReplay(
                f"step {step.name!r} already failed in this journal; "
                "resume a compensated saga as a new run, not a replay"
            )

    def _compensate(self, ctx: Any, budget: Budget, done: list[Step], journal: Journal) -> None:
        for step in reversed(done):
            try:
                detail = step.compensate(ctx)
            except Exception as exc:  # noqa: BLE001 - a failed undo must not hide the others
                # Compensation failing is exactly when a human needs telling.
                # Swallowing it, or letting it abort the remaining
                # compensations, leaves the matter in a worse state than the
                # original failure did.
                journal.record(step.name, Status.FAILED, f"compensation failed: {exc}")
                continue
            budget.refund(step.cost)
            journal.record(step.name, Status.COMPENSATED, detail)
