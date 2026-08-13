"""AssociateFlow — multi-agent matter execution with a real tracked-changes redline."""

from .agents import AgentView, CitationChecker, ContextViolation, Drafter, MatterFile, Reviewer
from .matter import Budget, BudgetExceeded, Draft, Matter, Role, Severity, Source, Spend
from .redline import build_redline_docx, diff_paragraphs, diff_words
from .saga import AwaitingHuman, Journal, Saga, Status, StepFailed
from .workflow import demo_matter, run_matter

__version__ = "0.1.0"

__all__ = [
    "AgentView",
    "AwaitingHuman",
    "Budget",
    "BudgetExceeded",
    "CitationChecker",
    "ContextViolation",
    "Draft",
    "Drafter",
    "Journal",
    "Matter",
    "MatterFile",
    "Reviewer",
    "Role",
    "Saga",
    "Severity",
    "Source",
    "Spend",
    "Status",
    "StepFailed",
    "build_redline_docx",
    "demo_matter",
    "diff_paragraphs",
    "diff_words",
    "run_matter",
]
