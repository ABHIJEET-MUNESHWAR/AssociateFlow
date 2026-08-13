"""Tracked changes as a real Word feature, not a rendered diff.

The output of this module opens in Microsoft Word with **Accept / Reject**
live on every edit. It is not a Markdown diff, not a coloured HTML view, and
not a PDF with strikethrough — it is WordprocessingML `<w:ins>` and `<w:del>`
revision marks, which is the only form a lawyer can actually work with.

That distinction is the whole point. A partner will not read a unified diff;
a partner reads the document and accepts or rejects each change. Anything
that cannot be accepted or rejected has moved the work to the human rather
than doing it.

Written against the OOXML spec with the standard library only — `zipfile`
plus escaped XML. Two details that are easy to get wrong and silently
produce a file that *looks* right:

1. Deleted text must be `<w:delText>`, never `<w:t>`. Word renders `<w:t>`
   inside a `<w:del>` as ordinary body text, so the deletion vanishes on
   accept-all and the redline lies.
2. Every revision needs a unique `w:id`. Duplicate ids make Word treat the
   marks as one revision, so accepting one accepts several.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from difflib import SequenceMatcher
from enum import StrEnum
from io import BytesIO
from xml.sax.saxutils import escape

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

# A fixed timestamp inside the archive so the same input produces a
# byte-identical file. Redlines get checked into matter folders and diffed.
_FIXED_ZIP_DATE = (2026, 1, 1, 0, 0, 0)

_WORD = re.compile(r"\S+\s*")


class Op(StrEnum):
    EQUAL = "equal"
    INSERT = "insert"
    DELETE = "delete"


@dataclass(frozen=True)
class Change:
    """One run of text with an edit operation attached."""

    op: Op
    text: str

    @property
    def words(self) -> int:
        return len(self.text.split())


def tokenize(text: str) -> list[str]:
    """Split into words *keeping trailing whitespace on each token*.

    Keeping the space attached means the reassembled text is exactly the
    input — no space is invented at a boundary, and none is lost. A diff
    that drops a space between two accepted edits corrupts the document.
    """
    return _WORD.findall(text)


def diff_words(before: str, after: str) -> list[Change]:
    """Word-level diff, with adjacent same-op runs merged.

    Merging matters: without it a rewritten sentence becomes twenty separate
    revision marks and the reviewer has to click twenty times.
    """
    a, b = tokenize(before), tokenize(after)
    out: list[Change] = []

    def push(op: Op, text: str) -> None:
        if not text:
            return
        if out and out[-1].op is op:
            out[-1] = Change(op, out[-1].text + text)
        else:
            out.append(Change(op, text))

    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            push(Op.EQUAL, "".join(a[i1:i2]))
        elif tag == "delete":
            push(Op.DELETE, "".join(a[i1:i2]))
        elif tag == "insert":
            push(Op.INSERT, "".join(b[j1:j2]))
        else:  # replace -> delete then insert, which is what Word shows
            push(Op.DELETE, "".join(a[i1:i2]))
            push(Op.INSERT, "".join(b[j1:j2]))
    return out


@dataclass(frozen=True)
class ParagraphDiff:
    """One output paragraph and the changes inside it."""

    changes: tuple[Change, ...]

    @property
    def touched(self) -> bool:
        return any(c.op is not Op.EQUAL for c in self.changes)


def diff_paragraphs(before: str, after: str) -> list[ParagraphDiff]:
    """Align paragraphs first, then diff words inside aligned pairs.

    Doing a flat word diff over the whole document instead would let an
    inserted paragraph shift the alignment and mark half the document as
    changed. Aligning at the paragraph level first keeps edits local, which
    is what makes the result reviewable.
    """
    a = [p for p in before.split("\n") if p.strip()]
    b = [p for p in after.split("\n") if p.strip()]
    out: list[ParagraphDiff] = []

    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            out.extend(ParagraphDiff((Change(Op.EQUAL, p),)) for p in a[i1:i2])
        elif tag == "delete":
            out.extend(ParagraphDiff((Change(Op.DELETE, p),)) for p in a[i1:i2])
        elif tag == "insert":
            out.extend(ParagraphDiff((Change(Op.INSERT, p),)) for p in b[j1:j2])
        else:
            old, new = a[i1:i2], b[j1:j2]
            for k in range(max(len(old), len(new))):
                if k < len(old) and k < len(new):
                    out.append(ParagraphDiff(tuple(diff_words(old[k], new[k]))))
                elif k < len(old):
                    out.append(ParagraphDiff((Change(Op.DELETE, old[k]),)))
                else:
                    out.append(ParagraphDiff((Change(Op.INSERT, new[k]),)))
    return out


@dataclass(frozen=True)
class RedlineStats:
    """What actually changed, for the covering note."""

    paragraphs: int
    touched: int
    words_inserted: int
    words_deleted: int

    def summary(self) -> str:
        return (
            f"{self.touched} of {self.paragraphs} paragraphs amended; "
            f"+{self.words_inserted} / -{self.words_deleted} words"
        )


def stats_for(diffs: list[ParagraphDiff]) -> RedlineStats:
    return RedlineStats(
        paragraphs=len(diffs),
        touched=sum(1 for d in diffs if d.touched),
        words_inserted=sum(c.words for d in diffs for c in d.changes if c.op is Op.INSERT),
        words_deleted=sum(c.words for d in diffs for c in d.changes if c.op is Op.DELETE),
    )


# --------------------------------------------------------------------------
# OOXML
# --------------------------------------------------------------------------


def _run(text: str, deleted: bool = False) -> str:
    tag = "w:delText" if deleted else "w:t"
    return f'<w:r><{tag} xml:space="preserve">{escape(text)}</{tag}></w:r>'


class _Ids:
    """Monotonic revision ids. See the module docstring, note 2."""

    def __init__(self) -> None:
        self._n = 0

    def next(self) -> int:
        self._n += 1
        return self._n


def _paragraph_xml(diff: ParagraphDiff, ids: _Ids, author: str, when: str) -> str:
    parts = ['<w:p><w:pPr><w:spacing w:after="120"/></w:pPr>']
    for change in diff.changes:
        if change.op is Op.EQUAL:
            parts.append(_run(change.text))
        elif change.op is Op.INSERT:
            parts.append(
                f'<w:ins w:id="{ids.next()}" w:author="{escape(author)}" '
                f'w:date="{when}">{_run(change.text)}</w:ins>'
            )
        else:
            parts.append(
                f'<w:del w:id="{ids.next()}" w:author="{escape(author)}" '
                f'w:date="{when}">{_run(change.text, deleted=True)}</w:del>'
            )
    parts.append("</w:p>")
    return "".join(parts)


def _heading_xml(text: str) -> str:
    return (
        '<w:p><w:pPr><w:spacing w:after="240"/></w:pPr>'
        f'<w:r><w:rPr><w:b/><w:sz w:val="28"/></w:rPr><w:t xml:space="preserve">'
        f"{escape(text)}</w:t></w:r></w:p>"
    )


_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
    'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/vnd.'
    'openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
)

_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
    '2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>'
)


def build_redline_docx(
    before: str,
    after: str,
    *,
    title: str = "Redline",
    author: str = "AssociateFlow",
    when: datetime | None = None,
) -> tuple[bytes, RedlineStats]:
    """Return `(docx_bytes, stats)`.

    Bytes rather than a path: the caller decides whether this goes to disk,
    to object storage, or straight down an HTTP response. A function that
    writes a file has decided that for them.
    """
    stamp = (when or datetime(2026, 1, 1, tzinfo=UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    diffs = diff_paragraphs(normalise_body(before), normalise_body(after))
    ids = _Ids()

    body = _heading_xml(title) + "".join(_paragraph_xml(d, ids, author, stamp) for d in diffs)
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{W}"><w:body>{body}'
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/>'
        "</w:sectPr></w:body></w:document>"
    )

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in (
            ("[Content_Types].xml", _CONTENT_TYPES),
            ("_rels/.rels", _RELS),
            ("word/document.xml", document),
        ):
            info = zipfile.ZipInfo(name, date_time=_FIXED_ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)

    return buf.getvalue(), stats_for(diffs)


def normalise_body(text: str) -> str:
    return "\n".join(line.strip() for line in text.replace("\r\n", "\n").split("\n"))
