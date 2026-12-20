"""SQLite FTS5 (BM25) full-text store for indexed company documents.

Replaces the previous ChromaDB + sentence-transformers vector store: stdlib
``sqlite3`` only, so there is no torch/embedding-model dependency and no model
load on cold start.  Each indexed PDF becomes a set of chunk rows in a single
FTS5 virtual table (BM25-ranked), with document metadata stored alongside.
"""

import logging
import os
import re
import sqlite3
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_DEFAULT_DB_PATH = Path(
    os.getenv("SCREENER_FTS_DB", str(Path.home() / ".screener-mcp" / "fts_index.sqlite3"))
)

# Match quoted phrases first, then any run of non-space/non-quote characters.
_QUERY_TOKEN_RE = re.compile(r'"([^"]*)"|([^\s"]+)')
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)

# Common question words carry no retrieval signal; dropping them keeps BM25
# focused on content terms. Quoted phrases are left untouched.
_STOPWORDS = frozenset("""a an and are as at be been by did do does for from has have how in is it its
of on or that the their this to was were what when where which who why will with about over management
company say says""".split())

_COLUMNS = (
    "text", "symbol", "doc_id", "doc_type", "label",
    "page", "pages", "page_start", "chunk_idx", "indexed_at",
)
_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
    text,
    symbol UNINDEXED,
    doc_id UNINDEXED,
    doc_type UNINDEXED,
    label UNINDEXED,
    page UNINDEXED,
    pages UNINDEXED,
    page_start UNINDEXED,
    chunk_idx UNINDEXED,
    indexed_at UNINDEXED,
    tokenize='porter unicode61'
)
"""


def sanitize_fts_query(query: str) -> str:
    """Turn a natural-language/user query into a safe FTS5 MATCH expression.

    - Bare words are reduced to alphanumerics and joined with OR by default
      (BM25 ranks chunks matching more terms higher); a trailing ``*`` keeps
      its prefix-search meaning.
    - An uppercase ``OR`` / ``AND`` between terms stays a boolean operator.
    - ``"quoted phrases"`` stay phrases (inner punctuation is dropped).
    - Stopwords are skipped for bare words.
    - Returns "" when nothing searchable is left.
    """
    if not query:
        return ""
    out: list[str] = []
    pending_op: Optional[str] = None

    def add_term(term: str):
        nonlocal pending_op
        if out and pending_op:
            out.append(pending_op)
        elif out:
            out.append("OR")
        out.append(term)
        pending_op = None

    for m in _QUERY_TOKEN_RE.finditer(query):
        quoted, bare = m.group(1), m.group(2)
        if quoted is not None:
            words = _WORD_RE.findall(quoted)
            if words:
                add_term('"' + " ".join(words) + '"')
            continue
        if bare in ("OR", "AND"):
            if out:
                pending_op = bare
            continue
        prefix = bare.endswith("*")
        words = _WORD_RE.findall(bare)
        for w in words:
            if w.lower() in _STOPWORDS:
                continue
            term = f"{w}*" if prefix and len(words) == 1 else w
            add_term(term)

    if out and out[-1] in ("OR", "AND"):
        out.pop()
    return " ".join(out)


class FTSStore:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path is not None else _DEFAULT_DB_PATH
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        if not self._ready:
            try:
                conn.execute(_SCHEMA)
                conn.commit()
            except sqlite3.OperationalError as err:
                conn.close()
                raise ImportError(
                    "SQLite FTS5 is not available in this Python build. Use a Python "
                    "with FTS5 compiled in (the official installers and most distro "
                    "packages include it)."
                ) from err
            self._ready = True
        return conn

    def add_document(self, doc_id: str, chunks: list[dict], metadata: dict, indexed_at: str) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
                rows = [
                    (
                        c["text"],
                        metadata.get("symbol", ""),
                        doc_id,
                        metadata.get("doc_type", ""),
                        metadata.get("label", ""),
                        int(c.get("page_start") or 0),
                        str(c.get("pages") or ""),
                        int(c.get("page_start") or 0),
                        int(c.get("chunk_idx") or 0),
                        indexed_at,
                    )
                    for c in chunks
                ]
                conn.executemany(
                    f"INSERT INTO chunks ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)})",
                    rows,
                )
        finally:
            conn.close()

    def delete_document(self, doc_id: str) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
        finally:
            conn.close()

    def has_document(self, doc_id: str) -> bool:
        conn = self._connect()
        try:
            row = conn.execute("SELECT 1 FROM chunks WHERE doc_id = ? LIMIT 1", (doc_id,)).fetchone()
            return row is not None
        finally:
            conn.close()

    def count(self, doc_id: str) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COUNT(*) AS n FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()
            return int(row["n"]) if row else 0
        finally:
            conn.close()

    def list_documents(self, prefix: str = "") -> list[str]:
        conn = self._connect()
        try:
            if prefix:
                rows = conn.execute(
                    "SELECT DISTINCT doc_id FROM chunks WHERE substr(doc_id, 1, ?) = ? ORDER BY doc_id",
                    (len(prefix), prefix),
                ).fetchall()
            else:
                rows = conn.execute("SELECT DISTINCT doc_id FROM chunks ORDER BY doc_id").fetchall()
            return [r["doc_id"] for r in rows]
        finally:
            conn.close()

    def search(self, doc_ids: list[str], query: str, top_k: int = 10) -> list[dict]:
        """BM25-ranked chunks across the given document ids (best first)."""
        expr = sanitize_fts_query(query)
        doc_ids = [d for d in doc_ids if d]
        if not expr or not doc_ids:
            return []
        placeholders = ", ".join("?" for _ in doc_ids)
        sql = (
            "SELECT text, symbol, doc_id, doc_type, label, page, pages, page_start, chunk_idx, "
            "indexed_at, bm25(chunks) AS rank FROM chunks "
            f"WHERE chunks MATCH ? AND doc_id IN ({placeholders}) ORDER BY rank LIMIT ?"
        )
        conn = self._connect()
        try:
            rows = conn.execute(sql, [expr, *doc_ids, int(top_k)]).fetchall()
        except sqlite3.OperationalError:
            logger.debug("FTS5 query failed for %r", expr, exc_info=True)
            return []
        finally:
            conn.close()

        if not rows:
            return []
        best_rank = min(float(r["rank"]) for r in rows)
        chunks = []
        for r in rows:
            delta = max(float(r["rank"]) - best_rank, 0.0)
            score = round(1.0 / (1.0 + delta), 4)
            chunks.append({
                "text": r["text"],
                "score": score,
                "metadata": {
                    "symbol": r["symbol"],
                    "doc_id": r["doc_id"],
                    "doc_type": r["doc_type"],
                    "label": r["label"],
                    "page": r["page"],
                    "pages": r["pages"],
                    "page_start": r["page_start"],
                    "chunk_idx": r["chunk_idx"],
                    "indexed_at": r["indexed_at"],
                },
            })
        return chunks


_store: Optional[FTSStore] = None


def get_fts_store(db_path: Optional[Path] = None) -> FTSStore:
    global _store
    if db_path is not None:
        return FTSStore(db_path)
    if _store is None:
        _store = FTSStore()
    return _store


def reset_fts_store() -> None:
    """Drop the cached store singleton (used by tests that swap the DB path)."""
    global _store
    _store = None
