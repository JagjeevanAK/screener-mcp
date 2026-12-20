"""Offline tests for SQLite FTS5/BM25 document indexing and search."""

import json

import pytest

from screener_mcp.core import rag
from screener_mcp.core.fts_store import FTSStore, sanitize_fts_query

NOW_ISO = "2026-12-20T10:00:00+00:00"


def _chunk(text, idx=0, page=1):
    return {"text": text, "chunk_idx": idx, "pages": [page], "page_start": page}


def _meta(symbol="ATGL"):
    return {"symbol": symbol, "doc_type": "earnings_call", "label": "OCT2026"}


# ─── query sanitization ──────────────────────────────────────────────────────


def test_sanitize_handles_special_characters_without_breaking_fts5():
    assert sanitize_fts_query("Q2-FY27 EBITDA: (margin?) 100%+ up!") == "Q2 OR FY27 OR EBITDA OR margin OR 100 OR up"
    # Quotes, colons, carets, parentheses must never reach FTS5 raw.
    expr = sanitize_fts_query('EBITDA ^ "unclosed - quote:')
    assert "^" not in expr and ":" not in expr and '"' not in expr


def test_sanitize_supports_or_and_phrases_and_prefix():
    assert sanitize_fts_query("APM OR gas cost") == "APM OR gas OR cost"
    assert sanitize_fts_query('"gas cost" OR apm') == '"gas cost" OR apm'
    assert sanitize_fts_query('"gas cost" apm') == '"gas cost" OR apm'
    assert sanitize_fts_query("margin*") == "margin*"
    assert sanitize_fts_query("margin AND ebitda") == "margin AND ebitda"


def test_sanitize_returns_empty_for_stopwords_or_punctuation_only():
    assert sanitize_fts_query("what did management say about the margins?") == "margins"
    assert sanitize_fts_query("the and of ???") == ""
    assert sanitize_fts_query("") == ""
    assert sanitize_fts_query("OR OR") == ""


# ─── indexing + BM25 retrieval ───────────────────────────────────────────────


def test_index_and_bm25_search_returns_relevant_chunk_with_metadata(tmp_path):
    store = FTSStore(tmp_path / "fts.sqlite3")
    store.add_document(
        "ATGL_OCT2026_transcript",
        [
            _chunk("Revenue grew on higher gas volumes and network expansion across cities.", 0, 1),
            _chunk("Operating margins declined because gas sourcing costs rose 43 percent and APM allocation fell.", 1, 5),
            _chunk("Margins and EBITDA were also hurt by spot LNG prices and a weaker rupee.", 2, 8),
        ],
        _meta(),
        NOW_ISO,
    )
    store.add_document(
        "ITC_2026_annual",
        [_chunk("Cigarette taxation and FMCG margins were stable this year.", 0, 12)],
        {"symbol": "ITC", "doc_type": "annual_report", "label": "2026"},
        NOW_ISO,
    )

    chunks = store.search(["ATGL_OCT2026_transcript"], "why did operating margins decline?", top_k=5)
    assert chunks, "BM25 should match the margin chunks"
    top = chunks[0]
    assert "margins declined" in top["text"]
    assert top["metadata"]["symbol"] == "ATGL"
    assert top["metadata"]["doc_id"] == "ATGL_OCT2026_transcript"
    assert top["metadata"]["page"] == 5
    assert top["metadata"]["page_start"] == 5
    assert top["metadata"]["pages"] == "[5]"
    assert top["metadata"]["indexed_at"] == NOW_ISO
    assert 0 < top["score"] <= 1.0
    # Scores must be non-increasing (best match first).
    assert [c["score"] for c in chunks] == sorted((c["score"] for c in chunks), reverse=True)
    # Search is scoped to the requested document ids.
    assert all(c["metadata"]["doc_id"] == "ATGL_OCT2026_transcript" for c in chunks)


def test_bm25_ranks_multi_term_chunk_higher_and_supports_or_phrases(tmp_path):
    store = FTSStore(tmp_path / "fts.sqlite3")
    store.add_document(
        "DOC_annual",
        [
            _chunk("Capital expenditure plans include new plants.", 0, 1),
            _chunk("Capex guidance and capex funding were discussed in detail.", 1, 2),
            _chunk("The company said gas sourcing cost increased sharply.", 2, 3),
        ],
        _meta("DOC"),
        NOW_ISO,
    )
    ranked = store.search(["DOC_annual"], "capex capex", top_k=3)
    assert "capex funding" in ranked[0]["text"]  # more occurrences -> better BM25
    phrase = store.search(["DOC_annual"], '"gas sourcing cost"', top_k=3)
    assert len(phrase) == 1 and "gas sourcing cost" in phrase[0]["text"]
    either = store.search(["DOC_annual"], "capex OR sourcing", top_k=3)
    assert len(either) == 2
    assert all("capex" in c["text"] or "sourcing" in c["text"] for c in either)
    assert store.search(["DOC_annual"], "??? !!!", top_k=3) == []
    assert store.search([], "capex", top_k=3) == []


def test_delete_document_and_list_documents(tmp_path):
    store = FTSStore(tmp_path / "fts.sqlite3")
    store.add_document("ATGL_X_transcript", [_chunk("gas cost")], _meta(), NOW_ISO)
    store.add_document("ATGL_Y_annual", [_chunk("capex plan")], _meta(), NOW_ISO)
    store.add_document("TCS_Z_annual", [_chunk("margins")], _meta("TCS"), NOW_ISO)
    assert store.list_documents() == ["ATGL_X_transcript", "ATGL_Y_annual", "TCS_Z_annual"]
    assert store.list_documents(prefix="ATGL_") == ["ATGL_X_transcript", "ATGL_Y_annual"]
    assert store.has_document("ATGL_X_transcript") and store.count("ATGL_X_transcript") == 1
    store.delete_document("ATGL_X_transcript")
    assert not store.has_document("ATGL_X_transcript")
    assert store.count("ATGL_X_transcript") == 0


# ─── text cache + process_document pipeline (no pdfplumber needed) ───────────


@pytest.fixture
def isolated_rag(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENER_CACHE_CLEANUP", "0")
    monkeypatch.setattr(rag, "_PDF_CACHE_DIR", tmp_path / "pdf_cache")
    monkeypatch.setattr(rag, "_TEXT_CACHE_DIR", tmp_path / "text_cache")
    monkeypatch.setattr(rag, "_MANIFEST_PATH", tmp_path / "index_manifest.json")
    monkeypatch.setattr(rag, "_INDEX_DB_PATH", tmp_path / "fts_index.sqlite3")
    monkeypatch.setattr(rag, "_store", None)
    return tmp_path


async def test_process_document_writes_text_cache_and_indexes_fts(isolated_rag, monkeypatch):
    pages = [
        {"page": 1, "text": "Cover page and chairman message about volumes."},
        {"page": 2, "text": "Operating margins declined due to APM allocation cuts and gas sourcing cost."},
    ]

    async def fake_download(url, force=False):
        return b"%PDF-fake", {}

    monkeypatch.setattr(rag, "_download_pdf", fake_download)
    monkeypatch.setattr(rag, "_parse_pdf_sync", lambda pdf_bytes: pages)

    status = await rag.process_document(
        "https://x/atgl-oct.pdf",
        "ATGL_OCT2026_transcript",
        extra_metadata=_meta(),
    )
    assert status["status"] == "processed"
    assert status["chunks"] == 1 and status["pages"] == 2
    assert status["freshness"]["index_version"] == rag.INDEX_VERSION

    # Plain-text cache with page markers for grep/read.
    text_file = isolated_rag / "text_cache" / "ATGL_OCT2026_transcript.txt"
    assert text_file.exists()
    content = text_file.read_text(encoding="utf-8")
    assert "=== Page 1 ===" in content and "=== Page 2 ===" in content
    assert "Operating margins declined due to APM allocation cuts" in content

    # Manifest + FTS rows.
    manifest = json.loads((isolated_rag / "index_manifest.json").read_text(encoding="utf-8"))
    assert manifest["ATGL_OCT2026_transcript"]["text_cache_file"] == "ATGL_OCT2026_transcript.txt"
    assert rag.indexed_documents(prefix="ATGL_") == ["ATGL_OCT2026_transcript"]

    hits = await rag.query_document("ATGL_OCT2026_transcript", "why did operating margins decline?", top_k=3)
    assert hits and "margins declined" in hits[0]["text"]
    assert hits[0]["metadata"]["symbol"] == "ATGL"
    assert hits[0]["metadata"]["page_start"] == 1
    assert hits[0]["metadata"]["pages"] == "[1, 2]"

    # Second call hits the cached index (no re-download/re-parse).
    async def fail_download(url, force=False):
        raise AssertionError("should not download when cached")

    monkeypatch.setattr(rag, "_download_pdf", fail_download)
    cached = await rag.process_document("https://x/atgl-oct.pdf", "ATGL_OCT2026_transcript")
    assert cached["status"] == "cached" and cached["chunks"] == 1


async def test_query_documents_across_multiple_docs(isolated_rag, monkeypatch):
    async def fake_download(url, force=False):
        return b"%PDF-fake", {}

    monkeypatch.setattr(rag, "_download_pdf", fake_download)
    pages_by_url = {
        "https://x/atgl.pdf": [{"page": 3, "text": "Gas sourcing cost rose sharply on higher LNG prices."}],
        "https://x/itc.pdf": [{"page": 7, "text": "Cigarette volumes were steady and margins flat."}],
    }
    current_url = ["https://x/atgl.pdf"]
    monkeypatch.setattr(rag, "_parse_pdf_sync", lambda b: pages_by_url[current_url[0]])
    await rag.process_document("https://x/atgl.pdf", "ATGL_OCT2026_transcript", extra_metadata=_meta("ATGL"))
    current_url[0] = "https://x/itc.pdf"
    await rag.process_document(
        "https://x/itc.pdf", "ITC_2026_annual",
        extra_metadata={"symbol": "ITC", "doc_type": "annual_report", "label": "2026"},
    )
    hits = await rag.query_documents(
        ["ATGL_OCT2026_transcript", "ITC_2026_annual"], "gas sourcing cost", top_k=2, top_k_per_collection=2
    )
    assert hits and hits[0]["metadata"]["doc_id"] == "ATGL_OCT2026_transcript"
    assert hits[0]["metadata"]["page_start"] == 3
