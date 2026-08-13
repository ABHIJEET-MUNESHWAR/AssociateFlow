"""Tests for AssociateFlow.

Named as behavioural statements. Each of the interesting ones asserts a
property the design exists to guarantee, not an implementation detail.
"""

from __future__ import annotations

import zipfile
from datetime import date
from io import BytesIO

import pytest
from fastapi.testclient import TestClient

from associateflow.agents import (
    VISIBILITY,
    CitationChecker,
    ContextViolation,
    Drafter,
    IntakeAgent,
    Reviewer,
)
from associateflow.api import create_app
from associateflow.matter import (
    Budget,
    BudgetExceeded,
    Comment,
    Draft,
    Event,
    Issue,
    Matter,
    Role,
    Severity,
    Source,
    Spend,
    normalise,
)
from associateflow.redline import (
    Op,
    build_redline_docx,
    diff_paragraphs,
    diff_words,
    stats_for,
    tokenize,
)
from associateflow.saga import (
    Activity,
    AwaitingHuman,
    Checkpoint,
    Journal,
    NonDeterministicReplay,
    Saga,
    Status,
    StepFailed,
)
from associateflow.workflow import build_saga, demo_matter, run_matter


def _matter() -> Matter:
    return Matter(
        matter_id="M-1",
        client="Alpha Ltd",
        counterparty="Beta LLP",
        summary="a dispute",
    )


# ==========================================================================
# Value objects
# ==========================================================================


class TestMatter:
    def test_a_source_must_name_a_document(self):
        with pytest.raises(ValueError):
            Source(document="  ")

    def test_pages_are_one_based_as_printed(self):
        with pytest.raises(ValueError):
            Source(document="msa.pdf", page=0)

    def test_a_client_cannot_be_their_own_counterparty(self):
        with pytest.raises(ValueError):
            Matter(matter_id="M", client="Alpha", counterparty="alpha ", summary="")

    def test_a_chronology_is_ordered_by_date_not_insertion(self):
        src = Source("f.pdf", 1)
        later = Event(date(2025, 5, 1), "second", src)
        earlier = Event(date(2024, 1, 1), "first", src)
        matter = _matter()
        matter = Matter(
            matter_id="M-1",
            client="A",
            counterparty="B",
            summary="",
            events=(later, earlier),
        )
        assert [e.what for e in matter.chronology()] == ["first", "second"]

    def test_an_event_line_always_carries_its_source(self):
        line = Event(date(2025, 1, 1), "something happened", Source("msa.pdf", 4)).line()
        assert "[msa.pdf p.4]" in line

    def test_normalise_collapses_spaces_but_keeps_paragraphs(self):
        assert normalise("a   b  \nc  ") == "a b\nc"

    def test_a_revision_is_a_new_document(self):
        first = Draft("M-1", "T", "body")
        second = first.revised("new body", author=Role.REVIEWER)
        assert first.body == "body" and first.revision == 1
        assert second.revision == 2 and second.author is Role.REVIEWER


class TestBudget:
    def test_money_is_integer_paise(self):
        assert Spend(paise=12345).rupees == "₹123.45"

    def test_spend_does_not_go_backwards(self):
        with pytest.raises(ValueError):
            Spend(tokens=-1)

    def test_a_ceiling_breach_names_the_step(self):
        budget = Budget(ceiling=Spend(tokens=100, paise=100))
        with pytest.raises(BudgetExceeded) as exc:
            budget.charge(Spend(tokens=500, paise=10), "draft")
        assert exc.value.step == "draft"

    def test_a_partial_charge_is_not_applied_when_it_would_breach(self):
        budget = Budget(ceiling=Spend(tokens=100, paise=100))
        with pytest.raises(BudgetExceeded):
            budget.charge(Spend(tokens=500), "draft")
        assert budget.spent.tokens == 0

    def test_compensation_refunds_cash_but_never_tokens(self):
        # Tokens were burnt. Crediting them back would let a compensated
        # workflow silently overrun its real ceiling.
        budget = Budget(ceiling=Spend(tokens=1000, paise=1000))
        budget.charge(Spend(tokens=300, paise=200), "s")
        budget.refund(Spend(tokens=300, paise=200))
        assert budget.spent == Spend(tokens=300, paise=0)


# ==========================================================================
# Context isolation — the central claim
# ==========================================================================


class TestContextIsolation:
    def test_the_reviewer_cannot_see_the_drafters_rationale(self):
        file = demo_matter()
        file.drafter_rationale = "I led with the chronology because it is strongest."
        view = file.view_for(Role.REVIEWER)
        assert "drafter_rationale" not in view.visible
        assert "drafter_rationale" in view.withheld

    def test_asking_for_a_withheld_field_raises_rather_than_returning_none(self):
        # A silent None becomes an empty prompt, and the isolation is never
        # noticed. It has to be loud.
        view = demo_matter().view_for(Role.REVIEWER)
        with pytest.raises(ContextViolation) as exc:
            view.get("drafter_rationale")
        assert "reviewer may not see" in str(exc.value)

    def test_no_rationale_text_leaks_into_the_reviewers_view_at_all(self):
        file = demo_matter()
        run_matter(file)
        marker = "Deliberately did not plead quantum"
        assert marker in file.drafter_rationale
        blob = repr(file.view_for(Role.REVIEWER).visible)
        assert marker not in blob

    def test_the_reviewer_does_not_get_the_source_documents(self):
        # If the reviewer cannot tell from the draft alone, neither can the
        # recipient of the letter.
        assert "documents" not in VISIBILITY[Role.REVIEWER]

    def test_every_role_has_an_explicit_visibility_list(self):
        assert set(VISIBILITY) == set(Role)

    def test_the_withheld_list_is_reported_not_hidden(self):
        view = demo_matter().view_for(Role.CITATION_CHECKER)
        assert "matter" in view.withheld and "draft" in view.visible


# ==========================================================================
# Agents
# ==========================================================================


class TestAgents:
    def test_intake_gives_every_event_a_source(self):
        file = demo_matter()
        events, _ = IntakeAgent().run(file.view_for(Role.INTAKE))
        assert events
        assert all(e.source.document for e in events)

    def test_intake_finds_the_issues_the_documents_raise(self):
        file = demo_matter()
        _, issues = IntakeAgent().run(file.view_for(Role.INTAKE))
        headings = {i.heading for i in issues}
        assert "Termination" in headings and "Payment" in headings

    def test_the_drafter_cites_the_chronology_it_relies_on(self):
        file = demo_matter()
        events, issues = IntakeAgent().run(file.view_for(Role.INTAKE))
        file.matter = Matter(
            matter_id=file.matter.matter_id,
            client=file.matter.client,
            counterparty=file.matter.counterparty,
            summary=file.matter.summary,
            events=tuple(events),
            issues=tuple(issues),
        )
        draft, rationale = Drafter().run(file.view_for(Role.DRAFTER))
        assert "[MSA-2024.pdf p.1]" in draft.body
        assert rationale

    def test_the_reviewer_blocks_a_letter_that_cites_nothing(self):
        file = demo_matter()
        file.set_draft(Draft("M-1", "T", "Without prejudice. Client reserves all rights."))
        comments, _ = Reviewer().run(file.view_for(Role.REVIEWER))
        assert any(c.blocking and "sourced" in c.text for c in comments)

    def test_the_reviewer_blocks_a_letter_missing_a_reservation_of_rights(self):
        file = demo_matter()
        file.set_draft(Draft("M-1", "T", "Without prejudice. See [msa.pdf]."))
        comments, _ = Reviewer().run(file.view_for(Role.REVIEWER))
        assert any(c.blocking and "reservation" in c.text for c in comments)

    def test_the_citation_checker_catches_an_authority_not_on_the_file(self):
        file = demo_matter()
        file.set_draft(Draft("M-1", "T", "As held in [Halsbury 2099 edn] the clause is void."))
        report = CitationChecker().run(file.view_for(Role.CITATION_CHECKER))
        assert not report["clean"]
        assert report["unresolved"] == ["Halsbury 2099 edn"]

    def test_a_comment_knows_whether_it_stops_the_matter(self):
        assert Comment(Role.REVIEWER, Severity.BLOCKING, "x").blocking
        assert not Comment(Role.REVIEWER, Severity.SUGGESTION, "x").blocking


# ==========================================================================
# Saga
# ==========================================================================


class _Ctx:
    def __init__(self) -> None:
        self.log: list[str] = []


def _step(name: str, fail: bool = False, cost: Spend | None = None) -> Activity:
    def action(ctx: _Ctx) -> str:
        if fail:
            raise StepFailed(f"{name} failed")
        ctx.log.append(name)
        return name

    def undo(ctx: _Ctx) -> str:
        ctx.log.append(f"-{name}")
        return f"undo {name}"

    return Activity(name, action, undo, cost or Spend())


class TestSaga:
    def test_steps_run_in_order(self):
        ctx = _Ctx()
        result = Saga("s", [_step("a"), _step("b")]).run(ctx, Budget(Spend(9, 9)))
        assert result.ok and ctx.log == ["a", "b"]

    def test_failure_compensates_in_reverse(self):
        ctx = _Ctx()
        saga = Saga("s", [_step("a"), _step("b"), _step("c", fail=True)])
        result = saga.run(ctx, Budget(Spend(9, 9)))
        assert result.status is Status.FAILED
        assert ctx.log == ["a", "b", "-b", "-a"]

    def test_a_failing_compensation_does_not_abandon_the_others(self):
        # This is the worst moment to give up: the matter is already in a bad
        # state and the remaining undos are what limit the damage.
        def boom(_ctx):
            raise RuntimeError("undo exploded")

        ctx = _Ctx()
        saga = Saga(
            "s",
            [_step("a"), Activity("b", lambda c: "b", boom), _step("c", fail=True)],
        )
        result = saga.run(ctx, Budget(Spend(9, 9)))
        assert result.status is Status.FAILED
        assert "-a" in ctx.log  # a was still compensated
        assert any("compensation failed" in e.detail for e in result.journal.entries)

    def test_a_checkpoint_suspends_rather_than_failing(self):
        saga = Saga("s", [_step("a"), Checkpoint("gate", "approve?", lambda c: None)])
        result = saga.run(_Ctx(), Budget(Spend(9, 9)))
        assert result.suspended
        assert result.journal.outcome_of("gate") is Status.SUSPENDED

    def test_a_suspension_does_not_compensate_the_work_already_done(self):
        ctx = _Ctx()
        saga = Saga("s", [_step("a"), Checkpoint("gate", "approve?", lambda c: None)])
        saga.run(ctx, Budget(Spend(9, 9)))
        assert ctx.log == ["a"]  # no "-a"

    def test_a_rejection_at_the_checkpoint_fails_and_compensates(self):
        ctx = _Ctx()
        saga = Saga("s", [_step("a"), Checkpoint("gate", "approve?", lambda c: "reject")])
        result = saga.run(ctx, Budget(Spend(9, 9)))
        assert result.status is Status.FAILED and ctx.log == ["a", "-a"]

    def test_replay_reruns_deterministic_steps_to_rebuild_state(self):
        # The journal records what happened, not a memory snapshot. If replay
        # merely skipped, the resumed workflow would carry on against an
        # empty matter — which is exactly the bug this test was written for.
        ctx = _Ctx()
        journal = Journal()
        journal.record("a", Status.COMPLETED, "done earlier")
        Saga("s", [_step("a"), _step("b")]).run(ctx, Budget(Spend(9, 9)), journal)
        assert ctx.log == ["a", "b"]

    def test_replay_never_repeats_a_step_whose_effect_left_the_process(self):
        # A letter sent twice cannot be unsent.
        sent: list[str] = []
        journal = Journal()
        journal.record("send", Status.COMPLETED, "letter sent")
        saga = Saga(
            "s",
            [Activity("send", lambda c: sent.append("sent") or "sent", deterministic=False)],
        )
        saga.run(_Ctx(), Budget(Spend(9, 9)), journal)
        assert sent == []

    def test_a_replayed_step_is_not_charged_twice(self):
        journal = Journal()
        journal.record("a", Status.COMPLETED)
        budget = Budget(Spend(tokens=100, paise=100))
        Saga("s", [_step("a", cost=Spend(tokens=90))]).run(_Ctx(), budget, journal)
        assert budget.spent.tokens == 0

    def test_replaying_a_journal_that_already_failed_is_refused(self):
        journal = Journal()
        journal.record("a", Status.FAILED, "went wrong")
        with pytest.raises(NonDeterministicReplay):
            Saga("s", [_step("a")]).run(_Ctx(), Budget(Spend(9, 9)), journal)

    def test_duplicate_step_names_are_refused_at_construction(self):
        # Two steps with one name makes the journal ambiguous and replay
        # resumes at the wrong place.
        with pytest.raises(ValueError):
            Saga("s", [_step("a"), _step("a")])

    def test_a_budget_breach_mid_saga_compensates_what_was_done(self):
        ctx = _Ctx()
        saga = Saga("s", [_step("a", cost=Spend(tokens=50)), _step("b", cost=Spend(tokens=500))])
        result = saga.run(ctx, Budget(Spend(tokens=100, paise=100)))
        assert result.status is Status.FAILED and ctx.log == ["a", "-a"]

    def test_the_journal_round_trips_through_json(self):
        journal = Journal()
        journal.record("a", Status.COMPLETED, "detail", Spend(10, 20))
        restored = Journal.from_json(journal.to_json())
        assert restored.entries == journal.entries

    def test_a_compensated_step_is_not_treated_as_completed(self):
        journal = Journal()
        journal.record("a", Status.COMPLETED)
        journal.record("a", Status.COMPENSATED)
        assert journal.completed_steps() == []

    def test_awaiting_human_carries_the_prompt(self):
        exc = AwaitingHuman("gate", "approve?")
        assert exc.step == "gate" and "approve?" in str(exc)


# ==========================================================================
# Redline
# ==========================================================================


class TestRedline:
    def test_tokenize_keeps_the_whitespace_so_nothing_is_invented(self):
        assert "".join(tokenize("a  b\tc ")) == "a  b\tc "

    def test_an_unchanged_document_produces_no_revisions(self):
        assert all(c.op is Op.EQUAL for c in diff_words("a b c", "a b c"))

    def test_a_replacement_is_a_delete_then_an_insert(self):
        ops = [c.op for c in diff_words("ninety days", "thirty days")]
        assert ops == [Op.DELETE, Op.INSERT, Op.EQUAL]

    def test_adjacent_changes_are_merged_into_one_revision(self):
        # Otherwise a rewritten sentence is twenty clicks for the reviewer.
        changes = diff_words("a b c d", "x y z d")
        assert len([c for c in changes if c.op is Op.DELETE]) == 1

    def test_an_inserted_paragraph_does_not_mark_the_rest_as_changed(self):
        before = "one\ntwo\nthree"
        after = "one\nNEW\ntwo\nthree"
        diffs = diff_paragraphs(before, after)
        assert sum(1 for d in diffs if d.touched) == 1

    def test_the_docx_is_a_valid_zip_with_the_required_parts(self):
        blob, _ = build_redline_docx("one two", "one three")
        with zipfile.ZipFile(BytesIO(blob)) as z:
            names = set(z.namelist())
            assert {"[Content_Types].xml", "_rels/.rels", "word/document.xml"} <= names
            assert z.testzip() is None

    def test_deletions_use_deltext_not_t(self):
        # w:t inside w:del renders as ordinary body text in Word, so the
        # deletion silently survives accept-all and the redline lies.
        blob, _ = build_redline_docx("keep remove", "keep")
        with zipfile.ZipFile(BytesIO(blob)) as z:
            xml = z.read("word/document.xml").decode()
        assert "<w:delText" in xml
        assert "<w:del " in xml and "<w:t xml:space" in xml

    def test_insertions_are_marked_as_revisions(self):
        blob, _ = build_redline_docx("keep", "keep added")
        with zipfile.ZipFile(BytesIO(blob)) as z:
            xml = z.read("word/document.xml").decode()
        assert "<w:ins " in xml and "added" in xml

    def test_every_revision_id_is_unique(self):
        # Duplicate ids make Word treat several revisions as one, so
        # accepting a change accepts others the reviewer did not look at.
        import re

        blob, _ = build_redline_docx("a b c d e", "v w x y z")
        with zipfile.ZipFile(BytesIO(blob)) as z:
            xml = z.read("word/document.xml").decode()
        ids = re.findall(r'w:id="(\d+)"', xml)
        assert len(ids) == len(set(ids)) and len(ids) >= 2

    def test_xml_special_characters_are_escaped(self):
        blob, _ = build_redline_docx("plain", 'a < b & "c"')
        with zipfile.ZipFile(BytesIO(blob)) as z:
            xml = z.read("word/document.xml").decode()
        assert "&lt;" in xml and "&amp;" in xml
        # And it is still parseable, which is the actual requirement.
        import xml.etree.ElementTree as ET

        ET.fromstring(xml)

    def test_the_same_input_produces_byte_identical_output(self):
        # Redlines get checked into matter folders and diffed.
        a, _ = build_redline_docx("one two", "one three")
        b, _ = build_redline_docx("one two", "one three")
        assert a == b

    def test_the_stats_describe_what_actually_changed(self):
        stats = stats_for(diff_paragraphs("one two three", "one four three"))
        assert stats.words_inserted == 1 and stats.words_deleted == 1
        assert "1 of 1 paragraphs" in stats.summary()


# ==========================================================================
# Workflow
# ==========================================================================


class TestWorkflow:
    def test_a_matter_without_approval_suspends_at_the_checkpoint(self):
        outcome = run_matter(demo_matter())
        assert outcome.result.suspended
        assert outcome.result.journal.outcome_of("supervisor_approval") is Status.SUSPENDED

    def test_a_suspended_matter_produces_no_artifact(self):
        # An unapproved letter must not exist as a file someone can mistake
        # for signed-off work.
        assert run_matter(demo_matter()).redline is None

    def test_an_approved_matter_runs_to_completion_with_a_redline(self):
        file = demo_matter()
        file.approval = "approved"
        outcome = run_matter(file)
        assert outcome.result.ok
        assert outcome.redline and outcome.redline[:2] == b"PK"

    def test_the_workflow_builds_a_cited_chronology(self):
        file = demo_matter()
        file.approval = "approved"
        outcome = run_matter(file)
        assert outcome.summary()["events"] >= 5
        assert all(e.source.document for e in file.matter.events)

    def test_an_unsourced_citation_fails_the_matter_and_undoes_the_draft(self):
        file = demo_matter(unsourced=True)
        file.approval = "approved"
        outcome = run_matter(file)
        assert outcome.result.status is Status.FAILED
        assert "Halsbury" in outcome.result.detail
        assert file.draft is None  # the draft step was compensated

    def test_citations_are_checked_after_review_not_before(self):
        steps = [s.name for s in build_saga().steps]
        assert steps.index("check_citations") > steps.index("review")

    def test_approval_comes_before_the_artifact_is_produced(self):
        steps = [s.name for s in build_saga().steps]
        assert steps.index("supervisor_approval") < steps.index("redline")

    def test_a_matter_that_cannot_afford_the_workflow_fails_cleanly(self):
        file = demo_matter()
        file.approval = "approved"
        outcome = run_matter(file, ceiling=Spend(tokens=1000, paise=100))
        assert outcome.result.status is Status.FAILED
        assert "ceiling" in outcome.result.detail
        assert outcome.redline is None

    def test_a_suspended_matter_resumes_from_its_journal_without_redoing_work(self):
        first = run_matter(demo_matter())
        assert first.result.suspended

        resumed_file = demo_matter()
        resumed_file.approval = "approved by the supervising partner"
        second = run_matter(resumed_file, journal=first.result.journal)

        assert second.result.ok
        replayed = [e.step for e in second.result.journal.entries if e.status is Status.REPLAYED]
        assert {"intake", "draft", "review", "check_citations"} <= set(replayed)
        # ...and the replayed work was free.
        assert all(e.cost.tokens == 0 for e in second.result.journal.entries
                   if e.status is Status.REPLAYED)

    def test_resuming_does_not_pay_for_the_replayed_steps_again(self):
        first = run_matter(demo_matter())
        file = demo_matter()
        file.approval = "approved"
        second = run_matter(file, journal=first.result.journal)
        assert second.budget.spent.tokens < first.budget.spent.tokens

    def test_the_journal_records_every_step(self):
        file = demo_matter()
        file.approval = "approved"
        entries = run_matter(file).result.journal.entries
        assert [e.step for e in entries] == [s.name for s in build_saga().steps]

    def test_the_summary_reports_spend_against_the_ceiling(self):
        file = demo_matter()
        file.approval = "approved"
        spend = run_matter(file).summary()["spend"]
        assert spend["tokens"] > 0 and spend["rupees"].startswith("₹")


# ==========================================================================
# API
# ==========================================================================


class TestApi:
    @pytest.fixture
    def client(self) -> TestClient:
        return TestClient(create_app())

    def test_health_and_readiness(self, client):
        assert client.get("/healthz").json()["status"] == "ok"
        assert client.get("/readyz").json()["status"] == "ready"

    def test_a_suspended_matter_is_202_not_200(self, client):
        # A client that treats "waiting for a partner" as done ships an
        # unapproved letter.
        response = client.get("/v1/matters/demo")
        assert response.status_code == 202
        assert response.json()["status"] == "suspended"

    def test_an_approved_matter_is_200(self, client):
        response = client.get("/v1/matters/demo?approve=true")
        assert response.status_code == 200 and response.json()["status"] == "completed"

    def test_a_failed_matter_is_422_with_the_journal(self, client):
        response = client.get("/v1/matters/demo?approve=true&unsourced=true")
        assert response.status_code == 422
        assert response.json()["journal"]

    def test_the_redline_downloads_as_a_word_document(self, client):
        response = client.get("/v1/matters/demo/redline")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(
            "application/vnd.openxmlformats-officedocument"
        )
        assert response.content[:2] == b"PK"

    def test_an_ad_hoc_redline_reports_its_stats_in_a_header(self, client):
        response = client.post(
            "/v1/redline", json={"before": "ninety days", "after": "thirty days"}
        )
        assert response.status_code == 200
        assert "words" in response.headers["x-redline-summary"]

    def test_the_visibility_matrix_is_inspectable(self, client):
        body = client.get("/v1/visibility").json()
        assert "drafter_rationale" in body["reviewer"]["withheld"]
        assert "drafter_rationale" not in body["reviewer"]["visible"]

    def test_a_bad_matter_is_a_400_not_a_500(self, client):
        response = client.post(
            "/v1/matters",
            json={"matterId": "M", "client": "Same", "counterparty": "same", "summary": ""},
        )
        assert response.status_code == 400
        assert "counterparty" in response.json()["detail"]

    def test_a_submitted_matter_runs(self, client):
        response = client.post(
            "/v1/matters",
            json={
                "matterId": "M-9",
                "client": "Alpha",
                "counterparty": "Beta",
                "summary": "a dispute",
                "documents": {"file.pdf": "2025-01-01 The counterparty sought to terminate."},
                "approval": "approved",
            },
        )
        assert response.status_code == 200
        assert response.json()["redlineBytes"] > 0

    def test_a_matter_resumes_over_http(self, client):
        suspended = client.get("/v1/matters/demo").json()
        response = client.post(
            "/v1/matters/resume",
            json={"journal": suspended["journal"], "approval": "approved"},
        )
        assert response.status_code == 200

    def test_an_unusable_journal_is_a_400(self, client):
        response = client.post("/v1/matters/resume", json={"journal": [{"nope": 1}]})
        assert response.status_code == 400


# ==========================================================================
# Issues
# ==========================================================================


def test_an_issue_needs_an_id():
    with pytest.raises(ValueError):
        Issue(issue_id=" ", heading="H", question="Q")


def test_an_event_must_say_what_happened():
    with pytest.raises(ValueError):
        Event(date(2025, 1, 1), "   ", Source("f.pdf"))
