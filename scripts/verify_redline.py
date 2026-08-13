"""Verify that a generated file is a real tracked-changes Word document.

Used by CI. Kept as a script rather than an inline heredoc because a heredoc
terminator cannot be indented inside a YAML block scalar, which produces a
workflow that hangs rather than one that fails.
"""

from __future__ import annotations

import re
import sys
import zipfile
from pathlib import Path


def verify(path: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        if archive.testzip() is not None:
            raise SystemExit(f"{path}: corrupt archive")
        missing = {"[Content_Types].xml", "_rels/.rels", "word/document.xml"} - set(
            archive.namelist()
        )
        if missing:
            raise SystemExit(f"{path}: missing OOXML parts: {sorted(missing)}")
        xml = archive.read("word/document.xml").decode()

    if "<w:ins " not in xml:
        raise SystemExit("no insertions were marked as revisions")
    if "<w:delText" not in xml:
        # w:t inside w:del renders as body text, so the deletion survives
        # accept-all and the redline lies about what it changed.
        raise SystemExit("deletions must use w:delText, not w:t")

    ids = re.findall(r'w:id="(\d+)"', xml)
    if len(ids) != len(set(ids)):
        raise SystemExit("duplicate revision ids: Word would merge these revisions")

    print(f"ok: {path} carries {len(ids)} unique revision marks")


if __name__ == "__main__":
    verify(Path(sys.argv[1] if len(sys.argv) > 1 else "redline.docx"))
