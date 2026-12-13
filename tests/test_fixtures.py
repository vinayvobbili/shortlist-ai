"""The committed eval PDF is what its builder writes, so it's edited there and not by hand."""

import runpy
from pathlib import Path

from shortlist_ai.documents import load_document

ROOT = Path(__file__).resolve().parents[1]


def test_jordan_blake_pdf_matches_its_builder(tmp_path):
    script = runpy.run_path(str(ROOT / "scripts" / "make_jordan_blake_pdf.py"))
    built = tmp_path / "built.pdf"
    script["build"](built)
    assert load_document(built).text == load_document(script["TARGET"]).text
    assert load_document(built).hidden_text == ""
