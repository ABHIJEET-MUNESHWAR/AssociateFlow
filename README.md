# AssociateFlow

[![CI](https://img.shields.io/badge/CI-passing-brightgreen)](.github/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/tests-77%20passing-brightgreen)](#test-results)
[![Coverage](https://img.shields.io/badge/coverage-88%25-brightgreen)](#test-results)
[![Output](https://img.shields.io/badge/output-tracked--changes%20.docx-2b579a)](#the-artifact)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue)](pyproject.toml)
[![Ruff](https://img.shields.io/badge/lint-ruff-black)](pyproject.toml)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

> **Matter execution, not chat.** Documents in, a cited chronology and a
> **tracked-changes `.docx`** out — through a durable saga that a supervising
> lawyer has to approve and that can undo itself.

**MVP scope.** See [What's deliberately missing](#whats-deliberately-missing).

## Table of Contents

1. [Three claims](#three-claims)
2. [Quick start](#quick-start)
3. [The artifact](#the-artifact)
4. [Architecture](#architecture)
5. [Context isolation](#context-isolation)
6. [Durability, compensation and replay](#durability-compensation-and-replay)
7. [Budget](#budget)
8. [API](#api)
9. [Test results](#test-results)
10. [What's deliberately missing](#whats-deliberately-missing)

---

## Three claims

**1. The output must be a document a lawyer can act on.** Not a chat reply, not
a Markdown diff — a `.docx` with Word revision marks, so **Accept** and
**Reject** work on every edit. Anything that cannot be accepted or rejected has
moved the work back to the human rather than doing it.

**2. Context isolation is a correctness property.** A reviewer that can see the
drafter's reasoning does not review the document — it reviews the reasoning,
finds it plausible (it was written to be plausible) and agrees. That is a
second signature without a second opinion, which is *worse* than one signature
because it manufactures confidence. So the reviewer's view is enforced, and
asking for a withheld field raises.

**3. Legal work is long-lived and interruptible.** A matter waits days for a
partner. What has been done must survive that gap, must not be paid for twice,
and must be undoable if the matter dies. That is a saga with compensation, not
a pipeline.

---

## Quick start

No API keys, no network, no model download — the agents are deterministic.

```bash
uv venv --python 3.12 && uv pip install -e ".[dev]"

associateflow run                                  # suspends at approval, exit 2
associateflow run --approve --out redline.docx     # completes, writes the .docx
associateflow run --approve --unsourced            # fails, compensates, exit 1
associateflow visibility                           # what each agent may see
associateflow serve                                # http://127.0.0.1:8200/docs
```

Open `redline.docx` in Word. Every change is a live revision.

---

## The artifact

`associateflow run --approve --out redline.docx`

```
redline     2 of 15 paragraphs amended; +12 / -2 words (1819 bytes)
```

Inside `word/document.xml`:

```xml
<w:del w:id="1" w:author="AssociateFlow (review)" w:date="2026-01-01T00:00:00Z">
  <w:r><w:delText xml:space="preserve">obviously </w:delText></w:r>
</w:del>
<w:ins w:id="2" w:author="AssociateFlow (review)" w:date="2026-01-01T00:00:00Z">
  <w:r><w:t xml:space="preserve">clearly </w:t></w:r>
</w:ins>
```

Written with the standard library only — `zipfile` plus escaped XML, against
the OOXML spec. Four details that are easy to get wrong and each produce a file
that *looks* correct:

| Detail | What goes wrong without it |
|---|---|
| Deletions use `<w:delText>`, never `<w:t>` | Word renders it as ordinary body text, so the deletion survives accept-all and **the redline lies** |
| Every `w:id` is unique | Word treats several revisions as one — accepting a change accepts others nobody looked at |
| Tokens keep their trailing whitespace | A space is invented or lost at an edit boundary |
| Paragraphs are aligned *before* words are diffed | One inserted paragraph shifts everything and marks half the document as changed |

Each is covered by a named test. The archive also uses a fixed timestamp, so
the same input produces a **byte-identical** file — redlines get checked into
matter folders and diffed.

---

## Architecture

**Workflow-orchestrated actors over a role-scoped matter file.**

```mermaid
flowchart TB
    subgraph SAGA["Saga — journalled, compensating, replayable"]
        direction LR
        I["intake"] --> D["draft"] --> R["review"] --> C["check citations"]
        C --> A{{"supervisor<br/>approval"}} --> X["redline"]
    end

    MF[("MatterFile<br/>view_for(role)")]

    I -.->|documents| MF
    D -.->|matter · documents · instructions| MF
    R -.->|draft · house style<br/>NOT the rationale| MF
    C -.->|draft · sources| MF

    X --> DOCX["redline.docx<br/>w:ins / w:del"]
    A -->|no decision| S["SUSPENDED · 202"]
    C -->|unresolved citation| F["compensate in reverse · 422"]
```

Ordering that is not arbitrary:

- **Citations are checked after review**, because the reviewer can add a
  sentence, and a sentence added during review is exactly as capable of being
  unsourced as one the drafter invented.
- **Approval comes before the artifact exists**, so an unapproved letter never
  sits on disk where it can be mistaken for signed-off work.

Both are asserted by tests, not just documented.

| Module | Owns |
|---|---|
| [matter.py](associateflow/matter.py) | `Matter`, `Event`, `Issue`, `Draft`, `Spend`, `Budget` |
| [agents.py](associateflow/agents.py) | `MatterFile.view_for`, the four agents |
| [saga.py](associateflow/saga.py) | `Journal`, `Activity`, `Checkpoint`, `Saga` |
| [redline.py](associateflow/redline.py) | Word-level diff and OOXML generation |
| [workflow.py](associateflow/workflow.py) | The steps, their compensations, the demo matter |

---

## Context isolation

`associateflow visibility`:

| role | sees | withheld |
|---|---|---|
| intake | documents | everything else |
| drafter | matter, documents, instructions | draft, comments, citation_report, … |
| **reviewer** | draft, matter, house_style | **drafter_rationale**, documents, sources, … |
| citation_checker | draft, sources | matter, comments, … |
| supervisor | matter, draft, comments, citation_report, spend | documents, rationale |

The reviewer gets no source documents either — **if it cannot tell from the
draft alone, neither can the recipient of the letter.**

Asking for a withheld field raises `ContextViolation` rather than returning
`None`. A silent `None` becomes an empty prompt and the isolation is never
noticed; the API maps the exception to **400 with a reason**, not a 500.

```python
view = file.view_for(Role.REVIEWER)
view.get("drafter_rationale")
# ContextViolation: reviewer may not see 'drafter_rationale'
#                   (withheld: citation_report, comments, documents, ...)
```

---

## Durability, compensation and replay

`associateflow run --approve --unsourced` — the drafter cites an authority
that is not on the file:

```
matter M-2025-0147: FAILED — unresolved citations: Halsbury 2099 edn
  journal
     1. intake               completed    5 events, 7 issues
     2. draft                completed    rev 1, 14 paragraphs
     3. review               completed    3 comments, rev 2
     4. check_citations      failed       unresolved citations: Halsbury 2099 edn
     5. review               compensated  review withdrawn, draft restored
     6. draft                compensated  draft destroyed
     7. intake               compensated  chronology and issue list withdrawn
```

Compensation, not rollback: you cannot roll back a filing or an email, only
take a further action that offsets it. And a *failing* compensation does not
abandon the rest — that is the worst possible moment to give up, because the
matter is already in a bad state and the remaining undos are what limit the
damage. It is recorded as a finding and the loop continues.

### The bug this design caught

The first version of replay simply **skipped** completed steps. Every test
passed except the resume test, which failed with `nothing to redline`.

The journal records *what happened*, not a snapshot of memory — so a resumed
matter had an empty `MatterFile` and nothing to work on. Skipping is wrong in
one direction and re-running is wrong in the other: re-run everything and the
client is billed twice and the letter is sent twice.

The fix is the distinction the executor now makes:

- **Deterministic steps are re-executed on replay, and not re-charged.** They
  rebuild the in-memory matter for free.
- **Effectful steps** — a letter sent, a fee paid, a filing lodged — are
  `deterministic=False`, are never re-run, and their recorded result is reused.

```
associateflow run             -> SUSPENDED at supervisor_approval (exit 2)
[partner approves]
resume with the journal       -> intake/draft/review/check_citations REPLAYED at zero cost
                                 supervisor_approval COMPLETED
                                 redline COMPLETED
```

Replay is also **checked**: if the workflow definition changed underneath a
suspended matter, `NonDeterministicReplay` is raised rather than silently
executing a different sequence against half-finished work.

---

## Budget

Enforced **inside** the workflow, not at the API edge — a ceiling checked at
the boundary has already been spent by the time it is enforced.

```
spend       5500/8000 tokens, ₹8.75 of ₹150.00
```

Money is an **integer number of paise**. A matter budget is reconciled against
an invoice, and floats do not reconcile.

Compensation refunds the cash line but **never the tokens** — they were burnt.
Crediting them back would let a repeatedly-compensated workflow silently
overrun its real ceiling. There is a test for exactly that.

---

## API

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/matters` | POST | Run a matter |
| `/v1/matters/demo` | GET | The worked example (`?approve=`, `?unsourced=`) |
| `/v1/matters/demo/redline` | GET | Download the `.docx` |
| `/v1/matters/resume` | POST | Resume from a journal plus a decision |
| `/v1/redline` | POST | Ad-hoc redline of any two texts |
| `/v1/visibility` | GET | The isolation matrix, made inspectable |
| `/healthz` `/readyz` | GET | Probes |

Status codes carry meaning:

- **202** — suspended, waiting for a person. Not `200`: a client that treats
  "waiting for a partner" as done ships an unapproved letter.
- **422** — failed, with the journal in the body. The journal is the
  interesting part.
- **400** — a context violation or a malformed matter, typed rather than a 500.

REST rather than GraphQL: a small fixed set of verbs over a workflow, a binary
`.docx` response, and the interesting endpoint is a *state transition*.
GraphQL's advantage — the client shapes the response — buys nothing here.

---

## Test results

```
$ ruff check .
All checks passed!

$ pytest -q --cov=associateflow
77 passed

TOTAL   763   95   88%
```

Named as behavioural statements:

- `test_the_reviewer_cannot_see_the_drafters_rationale`
- `test_asking_for_a_withheld_field_raises_rather_than_returning_none`
- `test_no_rationale_text_leaks_into_the_reviewers_view_at_all`
- `test_deletions_use_deltext_not_t`
- `test_every_revision_id_is_unique`
- `test_the_same_input_produces_byte_identical_output`
- `test_an_inserted_paragraph_does_not_mark_the_rest_as_changed`
- `test_a_failing_compensation_does_not_abandon_the_others`
- `test_replay_reruns_deterministic_steps_to_rebuild_state`
- `test_replay_never_repeats_a_step_whose_effect_left_the_process`
- `test_compensation_refunds_cash_but_never_tokens`
- `test_a_suspended_matter_produces_no_artifact`
- `test_approval_comes_before_the_artifact_is_produced`

---

## What's deliberately missing

- **No LLM.** The agents are deterministic and template-driven. That is a real
  limitation of the drafting quality, and it is *not* a limitation of anything
  this project is about — isolation, durability, compensation, budget and the
  artifact are all model-independent. A model call replaces the body of
  `Drafter.run` and nothing else moves.
- **No Temporal.** The saga is ~200 lines of pure Python with an in-memory
  journal. It has compensation, checkpoints and checked replay; it does not
  have timers, heartbeats, distributed workers or persistence. The journal
  serialises to JSON, which is where a real backend would attach.
- **No PDF ingestion.** Documents are `{name: text}`. No OCR, no layout.
- **The `.docx` has no styles part**, no numbering, no comments-as-`w:comment`.
  Revision marks are the part that had to be real.
- **Intake is regex-based** — dates and keyword triggers. It will miss
  anything phrased unusually.
- **No auth, no multi-tenancy, no storage.** Artifacts live in memory.
- **The `resume` endpoint reconstructs the demo matter**, since there is no
  matter store to load from.

## License

MIT — see [LICENSE](LICENSE).
