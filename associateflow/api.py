"""HTTP surface.

REST, not GraphQL, for the same reason as the other two services: this is a
small fixed set of verbs over a workflow, the artifact response is a binary
`.docx`, and the interesting endpoint is a *state transition* (approve a
matter) rather than a query. GraphQL's advantage — the client shapes the
response — buys nothing here and costs a resolver layer.

Two deliberate status-code choices:

* A **suspended** matter is `202 Accepted`, not `200`. It is genuinely
  incomplete, and a client that treats it as done ships an unapproved letter.
* A **failed** matter is `422`, with the journal in the body. The journal is
  the interesting part: it shows what was done and what was compensated.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

from .agents import ContextViolation, MatterFile
from .matter import Matter, Role, Spend
from .redline import build_redline_docx
from .saga import Journal, Status
from .workflow import HOUSE_STYLE, MatterOutcome, demo_matter, run_matter

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class MatterRequest(BaseModel):
    matter_id: str = Field(alias="matterId", min_length=1)
    client: str = Field(min_length=1)
    counterparty: str = Field(min_length=1)
    summary: str = ""
    documents: dict[str, str] = Field(default_factory=dict)
    instructions: str = ""
    approval: str | None = None
    ceiling_tokens: int = Field(default=8000, alias="ceilingTokens", ge=0)
    ceiling_paise: int = Field(default=15000, alias="ceilingPaise", ge=0)

    model_config = {"populate_by_name": True}

    def to_file(self) -> MatterFile:
        return MatterFile(
            matter=Matter(
                matter_id=self.matter_id,
                client=self.client,
                counterparty=self.counterparty,
                summary=self.summary,
            ),
            documents=dict(self.documents),
            instructions=self.instructions,
            house_style=HOUSE_STYLE,
            approval=self.approval,
        )


class RedlineRequest(BaseModel):
    before: str
    after: str
    title: str = "Redline"


def _respond(outcome: MatterOutcome) -> Any:
    body = outcome.summary()
    if outcome.result.status is Status.SUSPENDED:
        return Response(
            content=_json(body), media_type="application/json", status_code=202
        )
    if outcome.result.status is Status.FAILED:
        return Response(content=_json(body), media_type="application/json", status_code=422)
    return body


def _json(payload: dict[str, Any]) -> str:
    import json

    return json.dumps(payload)


def create_app() -> FastAPI:
    app = FastAPI(
        title="AssociateFlow",
        version="0.1.0",
        summary="Multi-agent matter execution with a supervising-lawyer checkpoint.",
    )

    @app.exception_handler(ContextViolation)
    async def _context_violation(_request: Any, exc: ContextViolation) -> Response:
        # Typed, so an isolation breach is a 400 with a reason rather than a
        # 500 with a stack trace. The distinction matters: this is the class
        # of bug the whole design exists to prevent, and it should be legible.
        return Response(content=_json({"detail": str(exc)}), media_type="application/json",
                        status_code=400)

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"])
    async def readyz() -> dict[str, Any]:
        outcome = run_matter(demo_matter())
        ready = outcome.result.status is Status.SUSPENDED
        return {"status": "ready" if ready else "degraded", "workflow": "matter"}

    @app.post("/v1/matters", tags=["matters"])
    async def create_matter(request: MatterRequest) -> Any:
        try:
            file = request.to_file()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _respond(
            run_matter(file, ceiling=Spend(request.ceiling_tokens, request.ceiling_paise))
        )

    @app.get("/v1/matters/demo", tags=["matters"])
    async def demo(approve: bool = False, unsourced: bool = False) -> Any:
        file = demo_matter(unsourced=unsourced)
        if approve:
            file.approval = "approved by the supervising partner"
        return _respond(run_matter(file))

    @app.get("/v1/matters/demo/redline", tags=["matters"], response_class=Response)
    async def demo_redline() -> Response:
        file = demo_matter()
        file.approval = "approved by the supervising partner"
        outcome = run_matter(file)
        if outcome.redline is None:
            raise HTTPException(status_code=409, detail="the matter produced no artifact")
        return Response(
            content=outcome.redline,
            media_type=DOCX,
            headers={"Content-Disposition": 'attachment; filename="redline.docx"'},
        )

    @app.post("/v1/redline", tags=["redline"], response_class=Response)
    async def redline(request: RedlineRequest) -> Response:
        blob, stats = build_redline_docx(request.before, request.after, title=request.title)
        return Response(
            content=blob,
            media_type=DOCX,
            headers={
                "Content-Disposition": 'attachment; filename="redline.docx"',
                "X-Redline-Summary": stats.summary(),
            },
        )

    @app.get("/v1/visibility", tags=["agents"])
    async def visibility() -> dict[str, Any]:
        """What each role can and cannot see. The isolation, made inspectable."""
        file = demo_matter()
        return {
            role.value: {
                "visible": sorted(file.view_for(role).visible),
                "withheld": list(file.view_for(role).withheld),
            }
            for role in Role
        }

    @app.post("/v1/matters/resume", tags=["matters"])
    async def resume(payload: dict[str, Any]) -> Any:
        """Resume a suspended matter from its journal plus a decision."""
        try:
            journal = Journal.from_json(_json(payload.get("journal", [])))
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"unusable journal: {exc}") from exc
        file = demo_matter()
        file.approval = payload.get("approval") or "approved by the supervising partner"
        return _respond(run_matter(file, journal=journal))

    return app


app = create_app()
